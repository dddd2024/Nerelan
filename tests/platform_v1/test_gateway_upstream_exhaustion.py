"""A Magpie gateway binding whose own upstream account is used up is excluded (#1533)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.quota_guard import CONFIRMED_EXHAUSTION_REASONS
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

GATEWAY = {"base_url": "http://127.0.0.1:3425/v1"}
LATER = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
EARLIER = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()


def host(readings, *, groups=None, accounts=None):
    accounts = accounts if accounts is not None else {r["provider"]: [ref] for ref, r in readings.items()}
    return SimpleNamespace(_routing_groups=lambda: groups or {}, _subscription_quotas=lambda: {},
                           _magpie_account_readings=readings, _magpie_provider_accounts=accounts)


NOW_ISO = datetime.now(timezone.utc).isoformat()


def reading(provider, *windows, state="FRESH", observed_at=None):
    return {"provider": provider, "state": state, "observed_at": observed_at or NOW_ISO, "windows": [
        {"name": name, "used_percent": used, "resets_at": resets, "unlimited": False} for name, used, resets in windows]}


def exhausted(h, model, connection=GATEWAY):
    return CombinedTrustedHost._gateway_upstream_exhausted(h, {"model_id": model}, connection)


def test_used_up_credits_exclude_the_binding_as_confirmed_exhaustion():
    h = host({"t1": reading("trae-cn", ("Credits", 100, None))})
    verdict = exhausted(h, "trae-cn/doubao-seed-code")
    assert verdict["decision"] == "switch" and verdict["reason"] in CONFIRMED_EXHAUSTION_REASONS
    assert verdict["window"] == "Credits" and verdict["until"] is None


def test_a_model_named_window_decides_for_that_model_only():
    h = host({"z1": reading("zcode", ("GLM-5.4", 100, LATER), ("GLM-5.3-Flash", 39, LATER))})
    assert exhausted(h, "zcode/GLM-5.4")["until"].endswith("Z")
    assert exhausted(h, "zcode/GLM-5.3-Flash") is None


@pytest.mark.parametrize("case", ["headroom", "stale", "reset_passed", "ambiguous", "no_windows", "native"])
def test_anything_less_certain_is_not_exhaustion(case):
    windows = [("Credits", 100, LATER)]
    state, accounts, connection = "FRESH", None, GATEWAY
    if case == "headroom":
        windows = [("Daily pool", 69, LATER), ("Credits", 100, LATER)]
    elif case == "stale":
        state = "STALE"
    elif case == "reset_passed":
        windows = [("Credits", 100, EARLIER)]
    elif case == "ambiguous":
        accounts = {"trae-cn": ["t1", "t2"]}
    elif case == "no_windows":
        windows = []
    elif case == "native":
        connection = {"base_url": "https://api.example.com/v1"}
    h = host({"t1": reading("trae-cn", *windows, state=state)}, accounts=accounts)
    assert exhausted(h, "trae-cn/glm-5.3", connection) is None


def test_a_group_is_exhausted_only_when_every_member_is():
    readings = {"t1": reading("trae-cn", ("Credits", 100, None)),
                "w1": reading("workbuddy", ("Credits", 40, LATER))}
    both = {"group/nerelan-glm-5-3": {"members": ["trae-cn/glm-5.3", "workbuddy/glm-5.3"]}}
    only = {"group/nerelan-glm-5-3": {"members": ["trae-cn/glm-5.3"]}}
    assert exhausted(host(readings, groups=both), "group/nerelan-glm-5-3") is None
    assert exhausted(host(readings, groups=only), "group/nerelan-glm-5-3")["reason"] == "observed_exhausted"
    assert exhausted(host(readings, groups={}), "group/undeclared") is None


def test_a_magpie_prefixed_group_id_resolves_its_members():
    readings = {"t1": reading("trae-cn", ("Credits", 100, None))}
    groups = {"group/nerelan-glm-5-3": {"members": ["trae-cn/glm-5.3"]}}
    assert exhausted(host(readings, groups=groups), "magpie/group/nerelan-glm-5-3")["reason"] == "observed_exhausted"


def test_an_unlimited_or_promotional_window_is_never_exhaustion():
    unlimited = reading("trae-cn", ("Credits", 100, None))
    unlimited["windows"].append({"name": "Extra", "used_percent": 100, "resets_at": None, "unlimited": True})
    assert exhausted(host({"t1": unlimited}), "trae-cn/glm-5.3") is None
    promo = reading("zcode", ("GLM-5.4", 100, None))
    promo["windows"][0]["free_until"] = LATER
    assert exhausted(host({"z1": promo}), "zcode/GLM-5.4") is None


def test_a_mixed_case_provider_key_still_matches():
    readings = {"t1": reading("Trae-CN", ("Credits", 100, None))}
    assert exhausted(host(readings, accounts={"Trae-CN": ["t1"]}), "trae-cn/glm-5.3")["provider"] == "trae-cn"


@pytest.mark.parametrize("observed_at", [
    (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),   # retained after failed fetches
    (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),   # clock skew into the future
    "",                                                              # no timestamp at all
])
def test_a_retained_or_undated_reading_never_excludes(observed_at):
    r = reading("trae-cn", ("Credits", 100, None))
    r["observed_at"] = observed_at
    assert exhausted(host({"t1": r}), "trae-cn/glm-5.3") is None
