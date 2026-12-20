import os
import tempfile
from types import SimpleNamespace

import pytest
import pytest_asyncio

from harvey import outbox_handoff
from harvey.integrations.email_finder import EmailResult
from harvey.state import StateManager

CONFIG = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(provider="smtp")))
CONCEPT = {"subject": "keeping the culture", "body": "Hi Sam,\n\nWant me to send it over?\n\nAlex"}


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


def finder(status, calls):
    async def find(first, last, domain, env, state, founder=False):
        calls.append((first, last, domain))
        return EmailResult(email="" if status == "invalid" else "sam.lee@example.com", status=status)
    return find


async def stage(state, config=CONFIG):
    return await outbox_handoff.stage_concept(
        state, config, None, company_id="", domain="example.com", company_name="Example Pay",
        person_name="Sam Lee", person_title="Chief People Officer", concept=CONCEPT,
    )


@pytest.mark.asyncio
async def test_concept_lands_in_the_outbox_for_review_once(state, monkeypatch):
    calls = []
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("verified", calls))
    first = await stage(state)
    again = await stage(state)
    items = await state.get_outbox(status="pending_review")
    assert first["status"] == "staged" and first["email_status"] == "verified"
    assert again["status"] == "already_staged" and len(calls) == 1
    assert [(i["to_email"], i["subject"]) for i in items] == [("sam.lee@example.com", "keeping the culture")]


@pytest.mark.asyncio
async def test_no_address_stages_nothing(state, monkeypatch):
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("invalid", []))
    assert (await stage(state))["status"] == "no_address"
    assert await state.get_outbox(status="pending_review") == []


@pytest.mark.asyncio
async def test_verified_pattern_wins_before_any_hunter_search(monkeypatch):
    async def mx(domain): return "mx.example.com"
    async def verify(email, mx_type, env):
        return ("verified" if email == "sam@example.com" else "invalid"), False
    async def hunter(*a, **k): raise AssertionError("Hunter must not be used")
    monkeypatch.setattr(outbox_handoff.ef, "get_mx_host", mx)
    monkeypatch.setattr(outbox_handoff.ef, "_verify_candidate", verify)
    monkeypatch.setattr(outbox_handoff.ef, "generate_patterns", lambda f, l, d: ["sam.lee@example.com", "sam@example.com", "slee@example.com"])
    monkeypatch.setattr(outbox_handoff, "find_email", hunter)
    result = await outbox_handoff._pattern_first("Sam", "Lee", "example.com", None, None)
    assert (result.email, result.status) == ("sam@example.com", "verified")


@pytest.mark.asyncio
async def test_founder_tries_first_name_address_first(monkeypatch):
    tried = []

    async def mx(domain):
        return "aspmx.l.google.com"

    async def verify(candidate, mx_type, env):
        tried.append(candidate)
        return ("verified" if candidate == "sam@example.com" else "invalid"), False

    monkeypatch.setattr(outbox_handoff.ef, "get_mx_host", mx)
    monkeypatch.setattr(outbox_handoff.ef, "_verify_candidate", verify)
    result = await outbox_handoff._pattern_first("Sam", "Lee", "example.com", None, None, founder=True)
    assert result.email == "sam@example.com" and tried == ["sam@example.com"]


@pytest.mark.asyncio
async def test_a_guess_is_parked_then_staged_once_verified(state, monkeypatch):
    from harvey.address_retry import retry_parked
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("guess", []))
    parked = await stage(state)
    assert parked["status"] == "unverified" and await state.get_outbox(status="pending_review") == []
    # The verifier answers again: the parked concept is staged as it was.
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("verified", []))
    assert (await retry_parked(state, CONFIG, None))["staged"] == 1
    [item] = await state.get_outbox(status="pending_review")
    assert item["subject"] == "keeping the culture"
    assert (await retry_parked(state, CONFIG, None))["staged"] == 0


RISKY_OK = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(provider="smtp", send_to_risky=True)))


@pytest.mark.asyncio
async def test_risky_address_is_parked_while_send_to_risky_is_off(state, monkeypatch):
    # The send gate refuses risky (catch-all) addresses unless send_to_risky
    # is on, so they must not reach review where an approval would only fail.
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("risky", []))
    outcome = await stage(state)
    assert outcome["status"] == "unverified" and outcome["email_status"] == "risky"
    assert outcome["args"]["person_name"] == "Sam Lee"   # kept for a later re-check
    assert await state.get_outbox(status="pending_review") == []


@pytest.mark.asyncio
async def test_risky_address_is_staged_when_send_to_risky_is_on(state, monkeypatch):
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("risky", []))
    outcome = await stage(state, RISKY_OK)
    assert outcome["status"] == "staged" and outcome["email_status"] == "risky"
    assert len(await state.get_outbox(status="pending_review")) == 1


AUTOPILOT = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
    provider="smtp", require_approval=False)))


@pytest.mark.asyncio
async def test_on_autopilot_a_verified_concept_is_approved_by_autopilot(state, monkeypatch):
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("verified", []))
    assert (await stage(state, AUTOPILOT))["status"] == "staged"
    assert await state.get_outbox(status="pending_review") == []
    [item] = await state.get_outbox(status="approved")
    assert item["approved_by"] == "autopilot"


@pytest.mark.asyncio
async def test_on_autopilot_a_risky_concept_is_still_parked(state, monkeypatch):
    monkeypatch.setattr(outbox_handoff, "_pattern_first", finder("risky", []))
    assert (await stage(state, AUTOPILOT))["status"] == "unverified"
    assert await state.get_outbox(status="approved") == []
