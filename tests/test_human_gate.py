import pytest

from flow_engine import human


@pytest.mark.no_human
def test_not_granted_by_default_and_require_refuses():
    assert human.granted() is False
    with pytest.raises(human.HumanRequired, match="not confirmed"):
        human.require("x")


def test_autouse_fixture_grants():
    assert human.granted() is True
    human.require("x")


@pytest.mark.no_human
def test_grant_scope_resets():
    with human.grant():
        assert human.granted() is True
    assert human.granted() is False
