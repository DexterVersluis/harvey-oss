"""A "verified" address on a catch-all domain counts as risky.

A catch-all domain accepts mail for any name, so a verifier's "valid" there
can't tell a real mailbox from a guessed first.last. Those guesses bounced far
more often than guesses on domains that reject unknown names, so the grade is
taken down to "risky" and channels.email.send_to_risky decides it: at staging,
at the address re-check and at the send gate. An address that already took an
email from Harvey has proven itself and keeps its grade.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from harvey import address_retry, outbox_handoff
from harvey.collectors.people import strip_name_credentials
from harvey.gate import grade_on_domain, pre_send_check
from harvey.integrations.email_finder import EmailResult
from tests.test_outbox_handoff import CONCEPT
from tests.test_outbox_native import (  # noqa: F401  (state is a fixture)
    FakeProvider, make_sender, seed_prospect, state,
)

BODY = "A short, plain note. Question?"


def _now_iso():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _config(send_to_risky=False):
    return SimpleNamespace(channels=SimpleNamespace(
        email=SimpleNamespace(provider="smtp", send_to_risky=send_to_risky)))


# ── The grade ──

@pytest.mark.parametrize("status, catch_all, expected", [
    ("verified", True, "risky"),
    ("verified", False, "verified"),
    ("risky", True, "risky"),
    ("invalid", True, "invalid"),
    (None, True, "guess"),
])
def test_grade_on_domain(status, catch_all, expected):
    assert grade_on_domain(status, catch_all) == expected


def _gate(catch_all, allow_risky=False, kind="sequence"):
    prospect = SimpleNamespace(email="sam@acme.example", email_status="verified")
    return pre_send_check("sam@acme.example", "hello there", BODY, prospect=prospect,
                          allow_risky=allow_risky, kind=kind, catch_all_domain=catch_all)


def test_gate_holds_verified_cold_email_on_a_catch_all_domain():
    result = _gate(catch_all=True)
    assert not result
    assert any("catch-all" in r for r in result.reasons)


def test_gate_sends_it_when_send_to_risky_is_on():
    assert _gate(catch_all=True, allow_risky=True)


def test_gate_is_unchanged_for_other_domains_and_replies():
    assert _gate(catch_all=False)
    assert _gate(catch_all=True, kind="reply")


# ── What the state knows ──

@pytest.mark.asyncio
async def test_state_reports_catch_all_domains_and_past_sends(state):
    await state.save_email_pattern("acme.example", mx_type="google", is_catch_all=1)
    await state.save_email_pattern("other.example", mx_type="google", is_catch_all=0)
    assert await state.is_catch_all_domain("sam@acme.example")
    assert not await state.is_catch_all_domain("sam@other.example")
    assert not await state.is_catch_all_domain("sam@unknown.example")

    pid = await seed_prospect(state, email="sam@acme.example")
    assert not await state.has_sent_to("sam@acme.example")
    await state.add_outbox_item(prospect_id=pid, to_email="sam@acme.example", subject="s",
                                body=BODY, send_at=_now_iso(), status="sent")
    assert await state.has_sent_to("Sam@Acme.example")


# ── Send time, end to end ──

async def _queue(state, email, step=1):
    pid = await seed_prospect(state, email=email)
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email=email, subject="hello there", body=BODY,
        send_at=_now_iso(), status="approved", campaign_id="c1", step=step,
    )
    return pid, item_id


@pytest.mark.asyncio
async def test_a_first_email_to_a_catch_all_domain_is_not_sent(state):
    await state.save_email_pattern("acme.example", mx_type="google", is_catch_all=1)
    _, item_id = await _queue(state, "sam@acme.example")
    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "failed" and "catch-all" in item["error"]


@pytest.mark.asyncio
async def test_a_first_email_to_a_normal_domain_still_sends(state):
    await state.save_email_pattern("other.example", mx_type="google", is_catch_all=0)
    await _queue(state, "sam@other.example")
    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert len(provider.sent) == 1


@pytest.mark.asyncio
async def test_an_address_that_already_took_an_email_keeps_its_grade(state):
    await state.save_email_pattern("acme.example", mx_type="google", is_catch_all=1)
    pid, _ = await _queue(state, "sam@acme.example")
    await state.add_outbox_item(prospect_id=pid, to_email="sam@acme.example", subject="s",
                                body=BODY, send_at=_now_iso(), status="sent")
    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert [m["to"] for m in provider.sent] == ["sam@acme.example"]


# ── Staging and re-check ──

async def _stage(state, person_name="Sam Lee", config=None):
    return await outbox_handoff.stage_concept(
        state, config or _config(), None, company_id="", domain="acme.example",
        company_name="Acme Pay", person_name=person_name,
        person_title="Chief People Officer", concept=CONCEPT,
    )


def _finder(calls, email="sam.lee@acme.example"):
    async def find(first, last, domain, env, state, founder=False):
        calls.append((first, last))
        return EmailResult(email=email, status="verified", mx_type="google")
    return find


@pytest.mark.asyncio
async def test_staging_parks_a_verified_guess_on_a_catch_all_domain(state, monkeypatch):
    await state.save_email_pattern("acme.example", mx_type="google", is_catch_all=1)
    monkeypatch.setattr(outbox_handoff, "_pattern_first", _finder([]))
    outcome = await _stage(state)
    assert outcome["status"] == "unverified" and outcome["email_status"] == "risky"
    assert await state.get_outbox(status="pending_review") == []


@pytest.mark.asyncio
async def test_staging_still_stages_it_when_send_to_risky_is_on(state, monkeypatch):
    await state.save_email_pattern("acme.example", mx_type="google", is_catch_all=1)
    monkeypatch.setattr(outbox_handoff, "_pattern_first", _finder([]))
    outcome = await _stage(state, config=_config(send_to_risky=True))
    assert outcome["status"] == "staged"


@pytest.mark.asyncio
async def test_recheck_keeps_a_catch_all_address_waiting(state):
    await state.save_email_pattern("acme.example", mx_type="google", is_catch_all=1)
    pid = await seed_prospect(state, email="sam@acme.example", estatus="guess")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="sam@acme.example", subject="s", body=BODY,
        send_at=_now_iso(), status="approved",
    )

    async def verify(email, mx_type, env):
        return "verified", False

    async def mx(domain):
        return "aspmx.l.google.com"

    import harvey.integrations.email_finder as ef
    original = ef.get_mx_host
    ef.get_mx_host = mx
    try:
        report = await address_retry.recheck_outbox(state, None, verify=verify, config=_config())
    finally:
        ef.get_mx_host = original
    assert report["waiting"] == 1 and report["restored"] == 0
    assert (await state.get_outbox_item(item_id))["status"] == "failed"


# ── Names ──

@pytest.mark.parametrize("name, expected", [
    ("Ana Example FCIPD", "Ana Example"),
    ("Ana Example, SHRM-SCP", "Ana Example"),
    ("Ana Example Assoc CIPD", "Ana Example"),
    ("Ana Example, MBA, PhD", "Ana Example"),
    ("Bo Example (CIPD)", "Bo Example"),
    ("Jack Ma", "Jack Ma"),
    ("Ana MA", "Ana MA"),
    ("Ana Do", "Ana Do"),
])
def test_qualifications_are_not_family_names(name, expected):
    assert strip_name_credentials(name) == expected


@pytest.mark.asyncio
async def test_staging_builds_the_address_from_the_real_family_name(state, monkeypatch):
    calls = []
    monkeypatch.setattr(outbox_handoff, "_pattern_first", _finder(calls))
    await _stage(state, person_name="Sam Lee FCIPD")
    assert calls == [("Sam", "Lee")]
