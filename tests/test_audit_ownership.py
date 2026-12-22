import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from audit_ownership import audit_decisions, audit_timeline  # noqa: E402


def d(service, controller, step=1, applied=False, **k):
    return json.dumps({"type": "decision", "mode": "live", "ts": float(step), "step": step, "service": service, "controller": controller, "applied": applied, **k})


def test_mixed_ownership_is_not_a_conflict():
    r = audit_decisions([d("a", "flexascale", applied=True), d("b", "hpa")])
    assert r["mixed_steps"] == 1 and not r["conflicts"] and not r["applied_without_ownership"]


def test_two_owners_for_one_service_are_found():
    assert audit_decisions([d("a", "flexascale"), d("a", "hpa")])["conflicts"]
    assert audit_decisions([d("a", "hpa", applied=True)])["applied_without_ownership"]
    assert audit_decisions([d("a", "flexascale", applied=True, auto={"owner": "hpa"})])["applied_without_ownership"]


def test_a_stale_token_that_returns_is_found():
    row = lambda t, token: json.dumps([t, {"h": [token is not None, token, 1, 5]}])
    assert not audit_timeline([row(1, "x:1"), row(2, None), row(3, "x:2")])["returned_tokens"]
    assert audit_timeline([row(1, "x:1"), row(2, None), row(3, "x:1")])["returned_tokens"]
