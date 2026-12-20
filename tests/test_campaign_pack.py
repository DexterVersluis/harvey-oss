"""The campaign pack: operator copy and audience live in config, and every
optional feature is off unless the operator's own pack turns it on."""

from pathlib import Path

import pytest

from harvey import campaign
from harvey.paths import PROJECT_ROOT

EXAMPLE = campaign.EXAMPLE_PATH


@pytest.fixture
def example_pack(monkeypatch):
    monkeypatch.setenv(campaign.ENV_VAR, str(EXAMPLE))
    yield campaign.load_pack()


def test_example_pack_parses_and_keeps_every_feature_off(example_pack):
    assert not any(example_pack.features.model_dump().values())
    assert example_pack.operator.timezone == "UTC"


def test_without_a_local_pack_the_example_is_used(monkeypatch, tmp_path):
    monkeypatch.delenv(campaign.ENV_VAR, raising=False)
    monkeypatch.setattr(campaign, "PROJECT_ROOT", tmp_path)
    assert campaign.pack_path() == campaign.EXAMPLE_PATH
    (tmp_path / campaign.LOCAL_FILE).write_text("x")
    assert campaign.pack_path() == tmp_path / campaign.LOCAL_FILE


def test_local_pack_is_git_ignored_and_example_is_not():
    ignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert campaign.LOCAL_FILE in ignore
    assert EXAMPLE.exists()


def test_require_names_the_switch(example_pack):
    with pytest.raises(campaign.FeatureDisabled, match="features.lead_discovery"):
        campaign.require("lead_discovery")


def test_unknown_keys_are_refused(tmp_path, monkeypatch):
    bad = tmp_path / "pack.yaml"
    bad.write_text(EXAMPLE.read_text(encoding="utf-8") + "\nsurprise: true\n", encoding="utf-8")
    monkeypatch.setenv(campaign.ENV_VAR, str(bad))
    with pytest.raises(Exception, match="surprise"):
        campaign.load_pack()


@pytest.mark.asyncio
async def test_permission_offer_is_off_with_the_example_pack(example_pack, tmp_path):
    from harvey.permission_campaign import SETTING, permission_offer
    from harvey.state import StateManager

    state = StateManager(str(tmp_path / "h.db"))
    await state.init_db()
    await state.set_setting(SETTING, "1")
    assert await permission_offer(state, "Sam", company="Acme") is None


@pytest.mark.asyncio
async def test_follow_ups_are_off_with_the_example_pack(example_pack, tmp_path):
    from harvey.follow_ups import draft_due
    from harvey.state import StateManager

    state = StateManager(str(tmp_path / "h.db"))
    await state.init_db()
    report = await draft_due(state, None)
    assert report["disabled"] is True and report["drafted"] == 0


@pytest.mark.asyncio
async def test_optional_entry_points_refuse_with_the_example_pack(example_pack, tmp_path):
    from harvey.crm_contacts import stage_crm_contacts
    from harvey.funding_intake import import_handoff
    from harvey.lead_discovery import discover
    from harvey.state import StateManager

    state = StateManager(str(tmp_path / "h.db"))
    await state.init_db()
    for call in (
        discover(state, None, None, "run"),
        stage_crm_contacts(state, None, None, []),
        import_handoff(state, {}, None),
    ):
        with pytest.raises(campaign.FeatureDisabled):
            await call
    # Nothing was switched to research-only on the way.
    assert not await state.get_setting("research_only")


def test_signature_falls_back_to_the_persona_first_name(monkeypatch, tmp_path, example_pack):
    from types import SimpleNamespace

    cfg = SimpleNamespace(persona=SimpleNamespace(name="Robin Example"))
    assert campaign.signature(cfg) == "Robin"


def test_test_suite_runs_on_its_own_pack():
    assert Path(campaign.pack_path()).name == "campaign.test.yaml"
