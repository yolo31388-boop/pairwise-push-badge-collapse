import pytest
import mobile.pushbadge as mod

CASES = [
    ("pbc_unread_sum", (1,)),
    ("pbc_read_decrease", (1,)),
    ("pbc_session_group", (1,)),
    ("pbc_payload_route", (1,)),
    ("pbc_local_calibrate", (1,)),
    ("pbc_permission_state", (1,)),
    ("load_pushbadge", (1,)),
    ("build_pushbadge", (1,)),
    ("render_pushbadge", (1,)),
    ("validate_pushbadge", (1,)),
    ("metrics_pushbadge", (1,)),
    ("audit_pushbadge", (1,)),
    ("fallback_pushbadge", (1,)),
    ("determinism_pushbadge", (1,)),
    ("replay_pushbadge", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
