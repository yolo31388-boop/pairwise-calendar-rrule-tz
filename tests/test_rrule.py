import pytest
import web.rrule as mod

CASES = [
    ("rru_expand_rule", (1,)),
    ("rru_single_reminder", (1,)),
    ("rru_utc_normalize", (1,)),
    ("rru_exception_override", (1,)),
    ("rru_month_end_clamp", (1,)),
    ("rru_scope_apply", (1,)),
    ("load_rrule", (1,)),
    ("build_rrule", (1,)),
    ("render_rrule", (1,)),
    ("validate_rrule", (1,)),
    ("metrics_rrule", (1,)),
    ("audit_rrule", (1,)),
    ("fallback_rrule", (1,)),
    ("determinism_rrule", (1,)),
    ("replay_rrule", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
