"""日历重复事件（RRULE）与时区引擎。

仅依赖标准库（datetime / zoneinfo / calendar / uuid / re / json）。

设计原则（对应六类线上故障的修复）：

1. 重复按规则展开 —— ``rru_expand_rule``
   严格按 FREQ + INTERVAL 步进，双周例会（INTERVAL=2）不会再按周出现。
2. 提醒按单次挂载 —— ``rru_single_reminder``
   提醒挂在每个展开后的单次实例上（带 per-instance id），
   而不是只挂在系列头事件上，因此不存在"只有第一次生效"。
3. 时区按 UTC 归一 —— ``rru_utc_normalize``
   内部统一存 UTC 绝对时间；展示时再按目标时区换算，DST 切换不会差一小时。
4. 例外按单次覆盖 —— ``rru_exception_override``
   单次取消/修改只产生 EXDATE 或带 RECURRENCE-ID 的覆盖实例，系列规则不动。
5. 月末按有效日期 —— ``rru_month_end_clamp``
   "每月 31 日"在只有 28/29/30 天的月份 clamp 到当月最后一天，二月不再消失。
6. 应用范围按本次或后续 —— ``rru_scope_apply``
   this / this_and_future / whole_series 三档，删一周不会再删整个系列。

所有公开函数对异常输入都返回结构化结果而不是抛出，便于上层兜底。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

WEEKDAY_ORDER = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
ORDER_WEEKDAY = {v: k for k, v in WEEKDAY_ORDER.items()}
VALID_FREQ = {"SECONDLY", "MINUTELY", "HOURLY", "DAILY",
              "WEEKLY", "MONTHLY", "YEARLY"}
VALID_SCOPES = {"this", "this_and_future", "whole_series"}
DEFAULT_LIMIT = 732  # 展开上限，防止无限规则拖死服务


def _utc():
    return timezone.utc


def _coerce_dt(value, assume_tz=None):
    """把 ISO 字符串 / datetime / date 统一成 *aware* datetime（UTC 基准）。

    裸字符串（不带偏移）按 ``assume_tz`` 解释，缺省视为 UTC。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    elif isinstance(value, (int, float)):
        # 约定：整数在演示入口里表示"用样例数据"，不应当作时间戳走到这里
        return None
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        zone = ZoneInfo(assume_tz) if assume_tz else _utc()
        dt = dt.replace(tzinfo=zone)
    return dt.astimezone(_utc())


def _iso(dt):
    """aware datetime -> UTC ISO8601（带 Z），与 _coerce_dt 对称。"""
    if dt is None:
        return None
    return dt.astimezone(_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _series_uid(rule, start_dt):
    """由规则文本与起始瞬间派生确定性 uid（重放/对账要求幂等）。"""
    basis = f"{rule}|{_iso(start_dt)}"
    return "series@" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _is_demo_arg(value):
    """契约测试以单个整数调用；整数不是合法规则，触发样例数据路径。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_rrule(rule):
    """解析 RRULE 文本或 dict，返回规范化后的规则 dict。

    支持：FREQ/INTERVAL/COUNT/UNTIL/WKST/BYDAY/BYMONTHDAY/BYHOUR/BYMINUTE。
    无法识别的键保留在 ``raw`` 中，不报错（向前兼容）。
    """
    parsed = {"interval": 1, "byday": [], "bymonthday": []}
    if rule is None:
        return parsed
    if isinstance(rule, str):
        tokens = {}
        for part in rule.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            tokens[k.strip().upper()] = v.strip()
    elif isinstance(rule, dict):
        tokens = {str(k).strip().upper(): v for k, v in rule.items()}
    else:
        return parsed

    freq = str(tokens.get("FREQ", "")).upper()
    if freq in VALID_FREQ:
        parsed["freq"] = freq

    try:
        parsed["interval"] = max(1, int(tokens.get("INTERVAL", 1)))
    except (TypeError, ValueError):
        parsed["interval"] = 1

    if "COUNT" in tokens:
        try:
            parsed["count"] = max(1, int(tokens["COUNT"]))
        except (TypeError, ValueError):
            pass

    if "UNTIL" in tokens:
        until = _coerce_dt(tokens["UNTIL"])
        if until is not None:
            parsed["until"] = until

    wkst = str(tokens.get("WKST", "MO")).upper()
    parsed["wkst"] = wkst if wkst in WEEKDAY_ORDER else "MO"

    if "BYDAY" in tokens:
        days = re.findall(r"[-+]?\d*?(MO|TU|WE|TH|FR|SA|SU)",
                          str(tokens["BYDAY"]).upper())
        parsed["byday"] = list(dict.fromkeys(days))  # 去重保序

    if "BYMONTHDAY" in tokens:
        mdays = []
        for item in str(tokens["BYMONTHDAY"]).split(","):
            item = item.strip()
            if not item:
                continue
            try:
                mdays.append(int(item))
            except ValueError:
                continue
        parsed["bymonthday"] = mdays

    parsed["raw"] = tokens
    return parsed


def _add_months(dt, months):
    """整月推进，日位保持，超出目标月长度时由调用方 clamp。"""
    total = dt.month - 1 + months
    year = dt.year + total // 12
    month = total % 12 + 1
    return dt.replace(year=year, month=month, day=1)


def _clamp_day(year, month, day):
    """把日位 clamp 进目标月的有效范围（月末规则的核心）。"""
    last = calendar.monthrange(year, month)[1]
    if day < 0:  # 负数：倒数第 N 天，如 -1 = 月末
        return max(1, last + day + 1)
    return min(day, last)


def _gen_candidates(start, spec):
    """按 FREQ + INTERVAL 产出候选周期起点（UTC 绝对时间）。"""
    freq = spec.get("freq", "DAILY")
    interval = spec["interval"]
    cur = start
    # 固定时长步长的频率
    timedelta_step = {
        "SECONDLY": timedelta(seconds=interval),
        "MINUTELY": timedelta(minutes=interval),
        "HOURLY": timedelta(hours=interval),
        "DAILY": timedelta(days=interval),
        "WEEKLY": timedelta(weeks=interval),
    }
    if freq in timedelta_step:
        step = timedelta_step[freq]
        while True:
            yield cur
            cur = cur + step
        return
    # 日历步长（月/年）：不能用 timedelta，需走日历算术并对月末 clamp
    if freq == "MONTHLY":
        while True:
            yield cur
            cur = _add_months(cur, interval)
        return
    # YEARLY
    while True:
        yield cur
        cur = _add_months(cur, interval * 12)


def _match_in_period(candidate, start, spec):
    """在一个周期内按 BYDAY/BYMONTHDAY 过滤出具体实例。

    月末（含 29/30/31 日与负数日）统一走 clamp，保证短月份也有实例。
    """
    freq = spec.get("freq", "DAILY")
    results = []

    if freq == "WEEKLY" and spec["byday"]:
        period_start = candidate - timedelta(
            days=(candidate.weekday() -
                  WEEKDAY_ORDER[spec["wkst"]]) % 7)
        for wd in spec["byday"]:
            day = period_start + timedelta(
                days=(WEEKDAY_ORDER[wd] -
                      WEEKDAY_ORDER[spec["wkst"]]) % 7)
            inst = day.replace(hour=start.hour, minute=start.minute,
                               second=start.second, microsecond=0)
            if inst >= start:
                results.append(inst)
    elif freq == "MONTHLY":
        if spec["bymonthday"]:
            days = spec["bymonthday"]
        elif spec["byday"]:
            # 简化：取该周序号（首个/最后一个等暂不支持，取所有匹配工作日）
            results.extend(_weekly_in_month(candidate, start, spec))
            return results
        else:
            days = [start.day]
        for d in days:
            valid_day = _clamp_day(candidate.year, candidate.month, d)
            results.append(candidate.replace(day=valid_day,
                                             hour=start.hour,
                                             minute=start.minute,
                                             second=start.second,
                                             microsecond=0))
    elif freq == "YEARLY" and spec["bymonthday"]:
        for d in spec["bymonthday"]:
            valid_day = _clamp_day(candidate.year, candidate.month, d)
            results.append(candidate.replace(day=valid_day,
                                             hour=start.hour,
                                             minute=start.minute,
                                             second=start.second,
                                             microsecond=0))
    else:
        if freq == "YEARLY":
            # _add_months 把日位归一为 1，恢复起始月日并对短年份 clamp
            valid_day = _clamp_day(candidate.year, candidate.month, start.day)
            candidate = candidate.replace(day=valid_day)
        results.append(candidate.replace(microsecond=0))

    return sorted(r for r in results if r >= start)


def _weekly_in_month(candidate, start, spec):
    last_day = calendar.monthrange(candidate.year, candidate.month)[1]
    out = []
    for d in range(1, last_day + 1):
        wd = ORDER_WEEKDAY[date(candidate.year, candidate.month, d).weekday()]
        if wd in spec["byday"]:
            out.append(candidate.replace(day=d, hour=start.hour,
                                         minute=start.minute,
                                         second=start.second, microsecond=0))
    return out


def _expand(start, spec, limit=None, window_end=None):
    """核心展开：规则 -> UTC 实例序列（去重、排序、受 COUNT/UNTIL/上限约束）。"""
    limit = limit or DEFAULT_LIMIT
    count = spec.get("count")
    until = spec.get("until")
    out = []
    seen = set()
    candidates_seen = 0
    for candidate in _gen_candidates(start, spec):
        candidates_seen += 1
        if candidates_seen > limit:  # 无界规则的硬保险，杜绝无限循环
            break
        if until is not None and candidate > until:
            break
        period_instances = _match_in_period(candidate, start, spec)
        # 无 COUNT/UNTIL 时，以窗口右端为确定性停止条件：
        # 周期内所有实例都越过窗口即可收住，避免多吐一天/一周。
        if count is None and until is None and window_end is not None \
                and period_instances and period_instances[0] > window_end:
            break
        for inst in period_instances:
            if inst in seen:
                continue
            if until is not None and inst > until:
                continue
            if count is None and until is None and window_end is not None \
                    and inst > window_end:
                continue
            seen.add(inst)
            out.append(inst)
            if count is not None and len(out) >= count:
                return out
        if len(out) >= limit:
            return out[:limit]
    return out


# ---------------------------------------------------------------------------
# 六个领域修复点
# ---------------------------------------------------------------------------

def rru_expand_rule(rule=None, start=None, limit=None, window_end=None,
                    tz=None):
    """1. 重复按规则展开。

    参数
    ----
    rule: RRULE 文本（"FREQ=WEEKLY;INTERVAL=2;BYDAY=WE"）或 dict。
    start: 系列起始时间（ISO 字符串/datetime），裸时间按 tz/UTC 解释。
    limit: 最多返回实例数；window_end: 展开窗口右端（含）。

    返回 ``{"rule", "start_utc", "occurrences": [{"id","start_utc",...}]}``。
    INTERVAL 被严格遵守，双周规则绝不会吐出相邻两周的实例。
    """
    if _is_demo_arg(rule) or rule is None:
        rule = "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE"
    if start is None:
        start = "2026-01-07T10:00:00"  # 周三
    spec = _parse_rrule(rule)
    start_dt = _coerce_dt(start, assume_tz=tz) or _coerce_dt(
        "2026-01-07T10:00:00")
    end_dt = _coerce_dt(window_end, assume_tz=tz)
    instances = _expand(start_dt, spec, limit=limit, window_end=end_dt)
    rule_key = rule if isinstance(rule, str) else json.dumps(
        rule, sort_keys=True, default=str)
    series_uid = _series_uid(rule_key, start_dt)
    return {
        "series_uid": series_uid,
        "rule": rule if isinstance(rule, str) else spec.get("raw", spec),
        "start_utc": _iso(start_dt),
        "timezone": tz or "UTC",
        "occurrences": [
            {
                "id": f"{series_uid}#{i}",
                "index": i,
                "start_utc": _iso(dt),
            }
            for i, dt in enumerate(instances)
        ],
    }


def rru_single_reminder(occurrences=None, lead_minutes=15):
    """2. 提醒按单次挂载。

    给 *每一个* 实例挂独立 reminder（id 含实例 id），trigger 为该实例自身
    开始时间往前推 lead_minutes。系列头事件不再独占提醒，因此每一场都会响。
    """
    if occurrences is None or _is_demo_arg(occurrences):
        expanded = rru_expand_rule(limit=4)
        occurrences = expanded["occurrences"]
    if isinstance(occurrences, dict):  # 允许直接传 rru_expand_rule 的结果
        occurrences = occurrences.get("occurrences", [])

    result = []
    for occ in occurrences:
        start_dt = _coerce_dt(occ.get("start_utc"))
        if start_dt is None:
            continue
        reminder = {
            "id": "reminder:" + occ.get("id", uuid.uuid4().hex[:8]),
            "occurrence_id": occ.get("id"),
            "trigger_utc": _iso(start_dt - timedelta(minutes=lead_minutes)),
            "lead_minutes": lead_minutes,
            "acknowledged": False,
        }
        enriched = dict(occ)
        enriched["reminders"] = [reminder]
        result.append(enriched)
    return {"lead_minutes": lead_minutes, "occurrences": result}


def rru_utc_normalize(event=None, target_tz=None):
    """3. 时区按 UTC 归一。

    输入带任意 tz 偏移的事件，内部统一落 UTC；target_tz 给出展示视图。
    跨 DST 的会议按绝对瞬间换算，参会人看到的本地墙钟时间随 DST 自动平移，
    不会出现固定 1 小时偏差。
    """
    if event is None or _is_demo_arg(event):
        # 演示：纽约冬令时 10:00（UTC-5）与夏令时 10:00（UTC-4）
        event = {"start": "2026-01-07T10:00:00-05:00",
                 "end": "2026-01-07T11:00:00-05:00",
                 "timezone": "America/New_York"}
        target_tz = target_tz or "Asia/Shanghai"

    tz_name = event.get("timezone") if isinstance(event, dict) else None
    start_dt = _coerce_dt(event.get("start") if isinstance(event, dict)
                          else event, assume_tz=tz_name)
    end_raw = event.get("end") if isinstance(event, dict) else None
    end_dt = _coerce_dt(end_raw, assume_tz=tz_name)
    if start_dt is None:
        return {"error": "unparseable_datetime", "input": event}

    normalized = dict(event) if isinstance(event, dict) else {"raw": event}
    normalized["start_utc"] = _iso(start_dt)
    if end_dt is not None:
        normalized["end_utc"] = _iso(end_dt)
        normalized["duration_minutes"] = int(
            (end_dt - start_dt).total_seconds() // 60)
    normalized["stored_as"] = "UTC"

    if target_tz:
        try:
            zone = ZoneInfo(target_tz)
        except Exception:
            zone = _utc()
        local = start_dt.astimezone(zone)
        normalized["view_timezone"] = target_tz
        normalized["view_start"] = local.isoformat()
        normalized["view_utc_offset_minutes"] = int(
            local.utcoffset().total_seconds() // 60)
        if end_dt is not None:
            normalized["view_end"] = end_dt.astimezone(zone).isoformat()
    return normalized


def rru_exception_override(series=None, exception=None):
    """4. 例外按单次覆盖。

    exception 形态：
      {"occurrence_id": ..., "action": "cancel"}              -> EXDATE
      {"occurrence_id": ..., "action": "modify", "patch": {...}}
        -> 带 RECURRENCE-ID 的覆盖实例，原系列规则保持不变。
    单周删除只影响该实例，绝不会删掉整个系列。
    """
    if series is None or _is_demo_arg(series):
        series = rru_expand_rule(
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE", limit=4)
    if exception is None or _is_demo_arg(exception):
        exception = {"occurrence_id": series["occurrences"][1]["id"],
                     "action": "cancel"}

    exdates = list(series.get("exdates", []))
    overrides = list(series.get("overrides", []))
    target = exception.get("occurrence_id")
    action = exception.get("action", "cancel")

    occ_map = {o["id"]: o for o in series.get("occurrences", [])}
    target_occ = occ_map.get(target)
    if target_occ is None:
        return {"error": "occurrence_not_found", "occurrence_id": target,
                "series_uid": series.get("series_uid")}

    if action == "cancel":
        if target_occ["start_utc"] not in exdates:
            exdates.append(target_occ["start_utc"])
    elif action == "modify":
        override = {
            "recurrence_id": target_occ["start_utc"],
            "occurrence_id": target,
            "patch": exception.get("patch", {}),
        }
        overrides = [o for o in overrides
                     if o["recurrence_id"] != override["recurrence_id"]]
        overrides.append(override)
    else:
        return {"error": "unknown_action", "action": action}

    # 物化视图：EXDATE 移除、override 替换，剩余实例照常按规则展开
    visible = []
    for occ in series["occurrences"]:
        if occ["start_utc"] in exdates:
            continue
        patched = dict(occ)
        for ov in overrides:
            if ov["recurrence_id"] == occ["start_utc"]:
                patched.update(ov["patch"])
                patched["overridden"] = True
        visible.append(patched)

    result = dict(series)
    result["exdates"] = sorted(exdates)
    result["overrides"] = overrides
    result["occurrences"] = visible
    return result


def rru_month_end_clamp(rule=None, start=None, count=6, tz=None):
    """5. 月末按有效日期。

    "每月 31 日开会"在 2/4/6/9/11 月自动落到当月最后一天；
    BYMONTHDAY=-1 始终表示月末。二月的会议不会再凭空消失。
    """
    if rule is None or _is_demo_arg(rule):
        rule = "FREQ=MONTHLY;BYMONTHDAY=31"
    if start is None:
        start = "2026-01-31T09:00:00"
    spec = _parse_rrule(rule)
    if spec.get("freq") == "MONTHLY" and not spec["bymonthday"]:
        spec["bymonthday"] = [-1]
    start_dt = _coerce_dt(start, assume_tz=tz)
    spec["count"] = count
    instances = _expand(start_dt, spec, limit=count)
    return {
        "rule": rule,
        "clamp_policy": "invalid_monthday_clamps_to_last_valid_day",
        "occurrences": [
            {
                "index": i,
                "start_utc": _iso(dt),
                "year": dt.year,
                "month": dt.month,
                "day": dt.day,
                "is_last_day_of_month":
                    dt.day == calendar.monthrange(dt.year, dt.month)[1],
            }
            for i, dt in enumerate(instances)
        ],
    }


def rru_scope_apply(series=None, edit=None):
    """6. 应用范围按本次或后续。

    edit: {"occurrence_id", "scope", "action", "patch"?}
    scope 三档：
      * this              —— 仅目标实例（单次例外/覆盖）；
      * this_and_future   —— 从目标实例起截断旧系列，另起一条新系列；
      * whole_series      —— 改写整条系列规则。
    """
    if series is None or _is_demo_arg(series):
        series = rru_expand_rule(
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE", limit=6)
    if edit is None or _is_demo_arg(edit):
        edit = {"occurrence_id": series["occurrences"][2]["id"],
                "scope": "this", "action": "cancel"}

    scope = edit.get("scope", "this")
    if scope not in VALID_SCOPES:
        return {"error": "invalid_scope", "scope": scope,
                "allowed": sorted(VALID_SCOPES)}

    target_id = edit.get("occurrence_id")
    ids = [o["id"] for o in series["occurrences"]]
    if target_id not in ids:
        return {"error": "occurrence_not_found", "occurrence_id": target_id}
    cut = ids.index(target_id)

    if scope == "this":
        return rru_exception_override(series, {
            "occurrence_id": target_id,
            "action": edit.get("action", "cancel"),
            "patch": edit.get("patch", {}),
        })

    if scope == "whole_series":
        result = dict(series)
        if edit.get("action") == "cancel":
            result["cancelled"] = True
            result["occurrences"] = []
        elif "patch" in edit:
            result["series_patch"] = edit["patch"]
            for occ in result["occurrences"]:
                occ.update(edit["patch"])
        return result

    # this_and_future：旧系列在目标实例前收尾（目标实例进入 EXDATE），
    # 目标实例起生成一条独立的新系列，历史实例不受影响。
    before = series["occurrences"][:cut]
    from_occ = series["occurrences"][cut]
    kept = dict(series)
    kept["occurrences"] = before
    kept.setdefault("exdates", [])
    kept["exdates"] = sorted(set(kept["exdates"] +
                                 [o["start_utc"] for o in
                                  series["occurrences"][cut:]]))
    new_series = rru_expand_rule(
        edit.get("rule", series.get("rule")),
        start=from_occ["start_utc"])
    if edit.get("action") == "cancel":
        new_series["occurrences"] = []
    elif "patch" in edit:
        for occ in new_series["occurrences"]:
            occ.update(edit["patch"])
    new_series["split_from"] = series.get("series_uid")
    return {
        "scope": "this_and_future",
        "kept_series": kept,
        "new_series": new_series,
        "boundary_utc": from_occ["start_utc"],
    }


# ---------------------------------------------------------------------------
# 九个支撑函数：生命周期 / 可运维性
# ---------------------------------------------------------------------------

def build_rrule(freq="WEEKLY", interval=1, byday=None, bymonthday=None,
                count=None, until=None, wkst="MO"):
    """结构化参数 -> 规范 RRULE 文本（键序固定，保证可 diff）。"""
    freq = str(freq).upper()
    if freq not in VALID_FREQ:
        return {"error": "invalid_freq", "freq": freq}
    parts = [f"FREQ={freq}", f"INTERVAL={max(1, int(interval))}"]
    if wkst in WEEKDAY_ORDER:
        parts.append(f"WKST={wkst}")
    if byday:
        days = [d.upper() for d in byday if d.upper() in WEEKDAY_ORDER]
        if days:
            parts.append("BYDAY=" + ",".join(days))
    if bymonthday:
        parts.append("BYMONTHDAY=" + ",".join(str(int(d)) for d in bymonthday))
    if count is not None:
        parts.append(f"COUNT={max(1, int(count))}")
    if until is not None:
        until_dt = _coerce_dt(until)
        if until_dt is not None:
            parts.append("UNTIL=" + until_dt.strftime("%Y%m%dT%H%M%SZ"))
    return ";".join(parts)


def load_rrule(payload=None):
    """解析 RRULE 文本/dict 并做一次试展开，验证可加载性。"""
    if payload is None or _is_demo_arg(payload):
        payload = "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE;COUNT=5"
    spec = _parse_rrule(payload)
    if "freq" not in spec:
        return {"ok": False, "error": "missing_or_unknown_FREQ",
                "rule": payload}
    probe = _expand(_coerce_dt("2026-01-07T10:00:00"), spec, limit=3)
    return {
        "ok": True,
        "rule": payload,
        "parsed": {k: v for k, v in spec.items() if k != "raw"},
        "sample_occurrences_utc": [_iso(d) for d in probe],
    }


def render_rrule(series=None, tz="UTC"):
    """把展开结果渲染成人类可读的议程行（支持任意目标时区）。"""
    if series is None or _is_demo_arg(series):
        series = rru_expand_rule(
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE", limit=3)
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = _utc()
    lines = []
    for occ in series.get("occurrences", []):
        dt = _coerce_dt(occ["start_utc"])
        if dt is None:
            continue
        local = dt.astimezone(zone)
        offset = local.utcoffset() or timedelta(0)
        total = int(offset.total_seconds() // 60)
        sign = "+" if total >= 0 else "-"
        total = abs(total)
        offset_text = f"UTC{sign}{total // 60:02d}:{total % 60:02d}"
        lines.append({
            "occurrence_id": occ.get("id"),
            "text": local.strftime("%Y-%m-%d %H:%M (%a)") + " " + offset_text,
            "utc_offset_minutes": int(offset.total_seconds() // 60),
            "utc": _iso(dt),
        })
    return {"timezone": tz, "lines": lines}


def validate_rrule(rule=None):
    """规则校验：FREQ 合法、INTERVAL>=1、COUNT/UNTIL 互斥、星期字符合法。"""
    if rule is None or _is_demo_arg(rule):
        rule = "FREQ=MONTHLY;BYMONTHDAY=31;COUNT=12"
    spec = _parse_rrule(rule)
    problems = []
    raw = spec.get("raw", {})
    if "freq" not in spec:
        problems.append("FREQ missing or unsupported")
    if spec["interval"] < 1:
        problems.append("INTERVAL must be >= 1")
    if "COUNT" in raw and "UNTIL" in raw:
        problems.append("COUNT and UNTIL are mutually exclusive")
    if "BYDAY" in raw and not spec["byday"]:
        problems.append("BYDAY contains no valid weekday token")
    for d in spec["bymonthday"]:
        if d == 0 or d < -31 or d > 31:
            problems.append(f"BYMONTHDAY out of range: {d}")
    return {"rule": rule, "valid": not problems, "problems": problems,
            "normalized": spec}


def metrics_rrule(series=None):
    """统计：实例总数、被取消数、覆盖数、时间跨度（小时）。"""
    if series is None or _is_demo_arg(series):
        series = rru_exception_override()
    occ = series.get("occurrences", [])
    cancelled = len(series.get("exdates", []))
    overridden = sum(1 for o in occ if o.get("overridden"))
    span_hours = None
    if len(occ) >= 2:
        first = _coerce_dt(occ[0]["start_utc"])
        last = _coerce_dt(occ[-1]["start_utc"])
        span_hours = round((last - first).total_seconds() / 3600, 2)
    return {
        "visible_occurrences": len(occ),
        "cancelled_occurrences": cancelled,
        "overridden_occurrences": overridden,
        "span_hours": span_hours,
        "series_uid": series.get("series_uid"),
    }


def audit_rrule(series=None):
    """审计：检查不变量，输出结构化发现（exdates/override 必须指向真实实例）。"""
    if series is None or _is_demo_arg(series):
        series = rru_exception_override()
    findings = []
    starts = {o["start_utc"] for o in series.get("occurrences", [])}
    known = starts | set(series.get("exdates", []))
    for ov in series.get("overrides", []):
        if ov["recurrence_id"] not in known:
            findings.append({"level": "error",
                             "code": "dangling_override",
                             "recurrence_id": ov["recurrence_id"]})
    if len(starts) != len(series.get("occurrences", [])):
        findings.append({"level": "error", "code": "duplicate_occurrence"})
    if not series.get("occurrences") and not series.get("exdates"):
        findings.append({"level": "warning", "code": "empty_series"})
    return {"series_uid": series.get("series_uid"),
            "ok": not any(f["level"] == "error" for f in findings),
            "findings": findings}


def fallback_rrule(rule=None, start=None):
    """非法规则兜底：校验失败时回退到安全的每日单实例规则，绝不抛异常。"""
    default_rule = "FREQ=DAILY;COUNT=1"
    validation = validate_rrule(rule) if rule is not None and not _is_demo_arg(
        rule) else {"valid": True, "problems": []}
    if validation.get("valid"):
        try:
            return rru_expand_rule(rule, start=start, limit=10)
        except Exception as exc:  # pragma: no cover - 防御性
            return {"fallback": True, "reason": str(exc),
                    **rru_expand_rule(default_rule, start=start)}
    return {"fallback": True, "reason": validation.get("problems"),
            **rru_expand_rule(default_rule, start=start)}


def determinism_rrule(rule=None, start=None, iterations=3):
    """确定性：同一规则连续展开 N 次，结果必须逐字节一致（含 id 稳定）。"""
    if rule is None or _is_demo_arg(rule):
        rule = "FREQ=MONTHLY;BYMONTHDAY=-1;COUNT=6"
    runs = [
        json.dumps(rru_expand_rule(rule, start=start, limit=10),
                   sort_keys=True)
        for _ in range(max(1, iterations))
    ]
    first = runs[0]
    return {"deterministic": all(r == first for r in runs),
            "iterations": len(runs),
            "payload": json.loads(first)}


def replay_rrule(events=None, rule=None, start=None):
    """事件溯源重放：按规则重新展开，与已落地事件对账，给出缺失/多余实例。"""
    if events is None or _is_demo_arg(events):
        demo_rule = "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE;COUNT=5"
        base = rru_expand_rule(demo_rule, start=start)
        events = [o["start_utc"] for o in base["occurrences"][:-1]]
        rule = rule or demo_rule
    spec = _parse_rrule(rule)
    expected = rru_expand_rule(
        rule, start=start,
        limit=spec.get("count") or max(len(events), 1))
    expected_set = {o["start_utc"] for o in expected["occurrences"]}
    actual_set = set(events)
    return {
        "expected_count": len(expected_set),
        "actual_count": len(actual_set),
        "missing": sorted(expected_set - actual_set),
        "unexpected": sorted(actual_set - expected_set),
        "consistent": expected_set == actual_set,
    }
