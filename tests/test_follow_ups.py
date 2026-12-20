import os
import tempfile
from datetime import date
from types import SimpleNamespace

import pytest
import pytest_asyncio

from harvey import follow_ups
from harvey.models.prospect import Prospect
from harvey.state import StateManager

CONFIG = SimpleNamespace(persona=SimpleNamespace(name="Alex Example"))
FIRST = ("Hi Sam,\n\nIn our experience, holding on to the culture is the hard part when a fintech "
         "team grows fast. We wrote a 90-day onboarding plan.\n\nWant a copy?\n\nAlex")


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


def generic_hook(kind="generic", opener="I saw Pay has 12 open roles right now. Hire helps."):
    async def hook(state, **kw):
        return {"kind": kind, "opener": opener, "offer": "x", "subject": "s"}
    return hook


async def sent_first(state, sent_at="2026-11-02T09:00:00", status="contacted"):
    pid = await state.add_prospect(Prospect(first_name="Sam", last_name="Lee", email="sam@pay.test",
                                            email_status="verified", company="Pay", status=status))
    oid = await state.add_outbox_item(prospect_id=pid, to_email="sam@pay.test", subject="keeping the culture",
                                      body=FIRST, send_at=sent_at, status="pending_review")
    await state.update_outbox_item(oid, status="sent", sent_at=sent_at, message_id="<m1>", thread_ref="t1")
    return pid


def test_working_days_skip_weekends():
    assert follow_ups.add_working_days(date(2026, 11, 6), 1) == date(2026, 11, 9)   # Fri -> Mon
    assert follow_ups.add_working_days(date(2026, 11, 2), 4) == date(2026, 11, 6)


@pytest.mark.asyncio
async def test_step_two_is_drafted_when_due_in_the_same_thread(state):
    pid = await sent_first(state)
    early = await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 5), hook=generic_hook())
    assert early["not_due"] == 1 and early["drafted"] == 0
    report = await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 6), hook=generic_hook())
    assert report["drafted"] == 1
    [item] = await state.get_outbox(status="pending_review")
    assert item["step"] == 2 and item["subject"] == "Re: keeping the culture"
    assert item["in_reply_to"] == "<m1>" and item["thread_ref"] == "t1"
    assert "Bumping this" in item["body"] and "starter plan" in item["body"]
    # Drafted once: the next run finds a step 2 waiting.
    again = await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 6), hook=generic_hook())
    assert again["drafted"] == 0


@pytest.mark.asyncio
async def test_a_new_signal_leads_the_follow_up(state):
    await sent_first(state)
    report = await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 6),
                                        hook=generic_hook("hire:roles"))
    [item] = await state.get_outbox(status="pending_review")
    assert report["new_signal"] == 1 and "12 open roles" in item["body"]


@pytest.mark.asyncio
async def test_no_follow_up_after_a_reply(state):
    await sent_first(state, status="replied")
    report = await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 20), hook=generic_hook())
    assert report["stopped"] == 1 and report["drafted"] == 0


@pytest.mark.asyncio
async def test_step_three_offers_the_other_product_and_step_four_closes(state):
    pid = await sent_first(state)
    await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 6), hook=generic_hook())
    [two] = await state.get_outbox(status="pending_review")
    await state.update_outbox_item(two["id"], status="sent", sent_at="2026-11-06T09:00:00", message_id="<m2>")
    await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 17), hook=generic_hook())
    [three] = await state.get_outbox(status="pending_review")
    assert three["step"] == 3 and "Example Product" in three["body"] and three["in_reply_to"] == "<m2>"
    await state.update_outbox_item(three["id"], status="sent", sent_at="2026-11-17T09:00:00", message_id="<m3>")
    await follow_ups.draft_due(state, CONFIG, today=date(2026, 11, 20), hook=generic_hook())
    [four] = await state.get_outbox(status="pending_review")
    assert four["step"] == 4 and "I'll leave it here" in four["body"]
    assert (await follow_ups.draft_due(state, CONFIG, today=date(2026, 12, 20), hook=generic_hook()))["drafted"] == 0


AUTOPILOT = SimpleNamespace(persona=SimpleNamespace(name="Alex Example"),
                            channels=SimpleNamespace(email=SimpleNamespace(require_approval=False)))


@pytest.mark.asyncio
async def test_on_autopilot_a_follow_up_is_approved_by_autopilot(state):
    await sent_first(state)
    report = await follow_ups.draft_due(state, AUTOPILOT, today=date(2026, 11, 6), hook=generic_hook())
    assert report["drafted"] == 1
    assert await state.get_outbox(status="pending_review") == []
    [item] = await state.get_outbox(status="approved")
    assert item["step"] == 2 and item["approved_by"] == "autopilot"
    # Turning autopilot off brings it back to review.
    assert await state.requeue_autopilot_approved() == 1
    assert len(await state.get_outbox(status="pending_review")) == 1
