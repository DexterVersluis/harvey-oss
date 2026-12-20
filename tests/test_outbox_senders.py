import os
import tempfile
from types import SimpleNamespace

import pytest
import pytest_asyncio

from harvey import outbox_handoff
from harvey.inbox_matching import HostMatch
from harvey.integrations.email_finder import EmailResult
from harvey.outbox_senders import assign_senders
from harvey.state import StateManager

CONFIG = SimpleNamespace(
    channels=SimpleNamespace(email=SimpleNamespace(provider="smtp", max_daily_sends=20)),
    persona=SimpleNamespace(name="Alex Example"),
)
BODY = "Hi Sam,\n\nWant me to send it over?\n\nAlex"


class Matcher:
    def __init__(self, providers):
        self.providers = providers

    async def resolve(self, email):
        provider = self.providers.get(email.rpartition("@")[2], "unknown")
        return HostMatch(provider, "known" if provider != "unknown" else "unknown", "test")


def mailbox(i, provider, cap=5):
    return {
        "id": f"m{i}", "provider": provider, "email": f"sender{i}@example.test",
        "label": f"Box {i}", "display_name": "Alex Example",
        "signature": "Alex Example\nExample Co", "verified": True, "enabled": True,
        "paused": False, "connection_status": "connected", "max_daily_sends": cap,
        "warmup": {},
    }


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


async def concept(state, email):
    return await state.add_outbox_item(
        prospect_id="p-" + email, to_email=email, subject="keeping the culture",
        body=BODY, send_at="2026-11-03T00:00:00", status="pending_review",
    )


@pytest.mark.asyncio
async def test_concept_gets_a_matching_sender_and_its_signature(state):
    await state.save_mailbox(mailbox(1, "gmail"))
    await state.save_mailbox(mailbox(2, "microsoft"))
    await concept(state, "sam@pay.test")
    report = await assign_senders(state, CONFIG, matcher=Matcher({"pay.test": "microsoft"}))
    [item] = await state.get_outbox(status="pending_review")
    assert report == {"assigned": 1, "waiting": 0, "reasons": {}}
    # Cross-provider: a Microsoft-hosted recipient gets the Gmail sender.
    assert (item["mailbox_id"], item["from_email"], item["sender_name"]) == (
        "m1", "sender1@example.test", "Alex Example")
    assert item["body"].endswith("Want me to send it over?\n\nAlex Example\nExample Co")


@pytest.mark.asyncio
async def test_no_daily_cap_and_the_shortest_queue_wins(state):
    # The send caps hold delivery; assignment itself is not capped.
    await state.save_mailbox(mailbox(1, "gmail", cap=2))
    await state.save_mailbox(mailbox(2, "gmail", cap=2))
    for i in range(5):
        await concept(state, f"p{i}@pay.test")
    report = await assign_senders(state, CONFIG, matcher=Matcher({}))
    items = await state.get_outbox(status="pending_review")
    assert report == {"assigned": 5, "waiting": 0, "reasons": {}}
    assert sorted(i["mailbox_id"] for i in items) == ["m1", "m1", "m1", "m2", "m2"]
    assert (await assign_senders(state, CONFIG, matcher=Matcher({})))["assigned"] == 0


@pytest.mark.asyncio
async def test_no_matching_mailbox_keeps_the_item_waiting(state):
    await state.save_mailbox(mailbox(1, "gmail"))
    await concept(state, "sam@pay.test")
    # A Google-hosted recipient needs a Microsoft sender; there is none.
    report = await assign_senders(state, CONFIG, matcher=Matcher({"pay.test": "gmail"}))
    assert report["reasons"] == {"no matching sender mailbox": 1}


@pytest.mark.asyncio
async def test_staging_assigns_the_sender_right_away(state, monkeypatch):
    await state.save_mailbox(mailbox(1, "gmail"))

    async def find(first, last, domain, env, state, founder=False):
        return EmailResult(email="sam.lee@example.com", status="verified")

    async def assign(state, config, outbox_id=""):
        return await assign_senders(state, config, outbox_id=outbox_id, matcher=Matcher({}))

    monkeypatch.setattr(outbox_handoff, "_pattern_first", find)
    monkeypatch.setattr(outbox_handoff, "assign_senders", assign)
    await outbox_handoff.stage_concept(
        state, CONFIG, None, company_id="", domain="example.com", company_name="Example Pay",
        person_name="Sam Lee", person_title="Chief People Officer",
        concept={"subject": "s", "body": BODY},
    )
    [item] = await state.get_outbox(status="pending_review")
    assert item["mailbox_id"] == "m1"


@pytest.mark.asyncio
async def test_an_autopilot_approved_concept_gets_a_sender_too(state):
    # On autopilot concepts are staged as approved; they still need a sender.
    await state.save_mailbox(mailbox(1, "gmail"))
    oid = await concept(state, "sam@pay.test")
    await state.update_outbox_item(oid, status="approved")
    report = await assign_senders(state, CONFIG, matcher=Matcher({"pay.test": "microsoft"}))
    assert report["assigned"] == 1
    assert (await state.get_outbox_item(oid))["mailbox_id"] == "m1"
