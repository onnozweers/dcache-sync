"""How much space there is in dCache, with answers like those of its REST API."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from ada.exceptions import AdaAPIError, AdaAuthenticationError, AdaForbiddenError, AdaNotFoundError
from ada.services.system import SystemService

from dcache_sync.remote import AdaRemote
from dcache_sync.status import Limit

TB = 10**12
UNIT = {"units": ["generic:disk@osm"], "links": ["write", "read"]}


def quota(replica=0, limit=None, custodial=0, custodial_limit=None):
    return [{"replica": replica, "replicaLimit": limit, "custodial": custodial,
             "custodialLimit": custodial_limit}]


def space(free, removable=0, total=100 * TB):
    return {"groupSpaceData": {"total": total, "free": free, "removable": removable}}


class API:
    def __init__(self, **answers):
        self.folder = {"fileType": "DIR", "mode": 0o755, "group": 7, "hsm": "osm",
                       "storageClass": "generic:disk", "retentionPolicy": "REPLICA"}
        self.answers = {
            "units/groups": [UNIT],
            "links": [{"name": "write", "preferences": {"write": 1}, "poolGroups": ["pools"]},
                      {"name": "read", "preferences": {"write": 0}, "poolGroups": ["cache"]}],
            "poolgroups/pools/space": space(20 * TB, 10 * TB),
            "poolgroups/cache/space": space(90 * TB)}

    def get(self, endpoint, params=None, **_):
        if endpoint.startswith("namespace/"):
            return self.folder
        answer = self.answers.get(endpoint, AdaNotFoundError("No such quota exists"))
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def api():
    return API()


def ask(api):
    system = SystemService(api)
    return AdaRemote(SimpleNamespace(
        _api=api, close=lambda: None, space=system.space,
        poolgroups_for_path=system.poolgroups_for_path), "/x").space()


def test_only_a_poolgroup(api):
    found = ask(api)
    assert found.limits == (Limit("poolgroup", 30 * TB, 100 * TB),) and not found.tape


@pytest.mark.parametrize("user, group, kind, available", [
    (2, 50, "user", 1), (50, 3, "group", 2), (50, 60, "poolgroup", 30), (0.5, 50, "user", 0)])
def test_the_tightest_limit(api, user, group, kind, available):
    api.answers["quota/user"] = quota(TB, int(user * TB))
    api.answers["quota/group"] = quota(TB, int(group * TB))
    found = ask(api)
    assert len(found.limits) == 3
    assert (found.tightest.kind, found.tightest.available) == (kind, available * TB)


def test_a_quota_without_a_limit(api):
    api.answers["quota/user"] = quota(TB, None, 0, 5)
    assert [limit.kind for limit in ask(api).limits] == ["poolgroup"]


def test_tape_has_its_own_limit(api):
    api.folder["retentionPolicy"] = "CUSTODIAL"
    api.answers["quota/user"] = quota(0, 9 * TB, TB, 3 * TB)
    found = ask(api)
    assert found.tape and found.tightest == Limit("user", 2 * TB, 3 * TB)


def test_new_files_get_the_group_of_the_folder(api):
    api.answers["quota/group"] = quota(0, TB)
    api.answers["quota/group/7"] = quota(0, 2 * TB)
    assert ask(api).tightest.available == TB
    api.folder["mode"] = 0o2775
    assert ask(api).tightest.available == 2 * TB


def test_more_poolgroups(api):
    api.answers["links"][1]["preferences"]["write"] = 5
    assert ask(api).limits == (Limit("poolgroups", 90 * TB, 100 * TB),)


def test_only_poolgroups_for_reading(api):
    api.answers["links"][0]["preferences"]["write"] = 0
    api.answers["quota/user"] = quota(0, TB)
    assert [limit.kind for limit in ask(api).limits] == ["user"]


def test_a_poolgroup_that_is_not_running(api):
    api.answers["poolgroups/pools/space"] = space(0, total=0)
    assert ask(api) is None


@pytest.mark.parametrize("error", [
    AdaForbiddenError("no"), AdaAuthenticationError("no"), AdaAPIError("no", 503)])
def test_not_everything_is_known(api, error):
    api.answers["quota/user"] = api.answers["quota/group"] = error
    assert [limit.kind for limit in ask(api).limits] == ["poolgroup"]
    api.answers["quota/user"], api.answers["links"] = quota(0, TB), error
    assert [limit.kind for limit in ask(api).limits] == ["user"]


def test_an_error_does_not_look_like_no_quota(api):
    api.answers["quota/user"] = AdaAPIError("busy", 500)
    with pytest.raises(AdaAPIError):
        ask(api)
