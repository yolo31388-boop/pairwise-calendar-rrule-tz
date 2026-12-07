# pairwise-calendar-rrule-tz

## 领域

应用开发

## 主题

日历重复事件与时区

## 说明

重复按规则、时区按归一、例外按覆盖。

## 目录

- `web/__init__.py`
- `web/rrule.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_rrule.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
