import pytest
import web.waterfall as mod

CASES = [
    ("wfl_placeholder_height", (1,)),
    ("wfl_anchor_keep", (1,)),
    ("wfl_resource_dedup", (1,)),
    ("wfl_loading_lock", (1,)),
    ("wfl_position_restore", (1,)),
    ("wfl_size_preknow", (1,)),
    ("load_waterfall", (1,)),
    ("build_waterfall", (1,)),
    ("render_waterfall", (1,)),
    ("validate_waterfall", (1,)),
    ("metrics_waterfall", (1,)),
    ("audit_waterfall", (1,)),
    ("fallback_waterfall", (1,)),
    ("determinism_waterfall", (1,)),
    ("replay_waterfall", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
