"""An out-of-office is no conversation and no stop.

It used to open a conversation and mark the person as replied, which ended
their sequence. Now Harvey reads the return date from the auto-reply and
plans the next follow-up two working days after they're back. Without a
date it tries again a month later.
"""

from datetime import date, datetime, timedelta

import pytest

from harvey import follow_ups
from tests.test_follow_ups import CONFIG, generic_hook, sent_first
from tests.test_outbox_native import (  # noqa: F401  (fixture)
    FakeProvider, InboundMessage, StubBrain, _now_iso, make_handler, state,
)

TODAY = datetime.utcnow().date()


def _next_monday(day: date) -> date:
    return day + timedelta(days=(7 - day.weekday()) or 7)


class OOOBrain(StubBrain):
    def __init__(self, back):
        super().__init__(intent="ooo")
        self.back = back

    async def think(self, prompt, session_id=None, agent="", task=""):
        if task == "ooo_return_date":
            return self.back
        return await super().think(prompt, session_id, agent, task)


async def _auto_reply(state, back, body="I'm out of the office, back soon."):
    provider = FakeProvider()
    provider.inbound = [InboundMessage(provider_id="in-1", from_email="sam@pay.test",
                                       subject="Automatic reply: keeping the culture", body=body)]
    handler = make_handler(state, provider, intent="ooo")
    handler.brain = OOOBrain(back)
    await handler._run_native()


async def _queued_follow_up(state, pid):
    return await state.add_outbox_item(
        prospect_id=pid, to_email="sam@pay.test", subject="Re: keeping the culture", body="b",
        send_at=_now_iso(), status="approved", step=2, kind="sequence")


async def _conversation(state, pid):
    async with state._connect() as db:
        async with db.execute("SELECT intent, status FROM conversations WHERE prospect_id=?", (pid,)) as cur:
            return await cur.fetchall()


@pytest.mark.asyncio
async def test_an_auto_reply_with_a_return_date_plans_the_follow_up_after_it(state):
    pid = await sent_first(state, sent_at=(TODAY - timedelta(days=10)).isoformat() + "T09:00:00")
    queued = await _queued_follow_up(state, pid)
    back = _next_monday(TODAY)
    await _auto_reply(state, back.isoformat())

    prospect = await state.get_prospect(pid)
    assert prospect.status == "contacted"                       # not "replied": the sequence goes on
    assert [tuple(r) for r in await _conversation(state, pid)] == [("ooo", "closed")]
    assert await state.get_setting(follow_ups.OOO_RETURN + pid) == back.isoformat()
    [row] = [r for r in await state.get_outbox() if r["id"] == queued]
    assert (row["status"], row["error"]) == ("cancelled", follow_ups.OOO_CANCELLED)

    # Not drafted while they're away, nor on their first two days back.
    follow = follow_ups.add_working_days(back, 2)
    early = await follow_ups.draft_due(state, CONFIG, today=follow - timedelta(days=1), hook=generic_hook())
    assert early["drafted"] == 0 and early["not_due"] == 1
    # Two working days after they're back, step 2 is drafted again for review,
    # despite the step 2 cancelled for the absence.
    due = await follow_ups.draft_due(state, CONFIG, today=follow, hook=generic_hook())
    assert due["drafted"] == 1
    [draft] = await state.get_outbox(status="pending_review")
    assert draft["step"] == 2


@pytest.mark.asyncio
async def test_an_auto_reply_without_a_date_tries_again_in_a_month(state):
    pid = await sent_first(state, sent_at=(TODAY - timedelta(days=10)).isoformat() + "T09:00:00")
    queued = await _queued_follow_up(state, pid)
    await _auto_reply(state, "NONE", body="I'm on leave with limited access to email.")

    assert (await state.get_prospect(pid)).status == "contacted"
    assert [tuple(r) for r in await _conversation(state, pid)] == [("ooo", "closed")]
    assert not await state.get_setting(follow_ups.OOO_RETURN + pid)
    month = follow_ups.one_month_later(TODAY)
    assert await state.get_setting(follow_ups.OOO_NEXT + pid) == month.isoformat()
    [row] = [r for r in await state.get_outbox() if r["id"] == queued]
    assert (row["status"], row["error"]) == ("cancelled", follow_ups.OOO_CANCELLED)

    early = await follow_ups.draft_due(state, CONFIG, today=month - timedelta(days=1), hook=generic_hook())
    assert early["drafted"] == 0
    due = await follow_ups.draft_due(state, CONFIG, today=month, hook=generic_hook())
    assert due["drafted"] == 1


@pytest.mark.asyncio
async def test_an_auto_reply_without_a_thread_reference_is_not_a_conversation(state):
    """Auto-replies often come without In-Reply-To or from another address
    path; that route used to mark them replied and hand them to the operator."""
    pid = await sent_first(state, sent_at=(TODAY - timedelta(days=10)).isoformat() + "T09:00:00")
    queued = await _queued_follow_up(state, pid)
    handler = make_handler(state, FakeProvider(), intent="ooo")
    handler.brain = OOOBrain(_next_monday(TODAY).isoformat())
    msg = InboundMessage(provider_id="in-3", from_email="sam@pay.test",
                         subject="Automatic reply", body="Out of office until next week.")
    await handler._unmatched_mailbox_reply(msg, "k-in-3")

    assert (await state.get_prospect(pid)).status == "contacted"
    assert [tuple(r) for r in await _conversation(state, pid)] == [("ooo", "closed")]
    assert await state.get_conversations_by_status("needs_human") == []
    [row] = [r for r in await state.get_outbox() if r["id"] == queued]
    assert row["error"] == follow_ups.OOO_CANCELLED
    follow = follow_ups.add_working_days(_next_monday(TODAY), 2)
    assert await state.get_setting(follow_ups.OOO_NEXT + pid) == follow.isoformat()


@pytest.mark.parametrize("day, expected", [
    (date(2026, 1, 31), date(2026, 3, 2)),      # Feb 28 2026 is a Saturday
    (date(2026, 11, 26), date(2026, 12, 28)),   # Dec 26 is a Saturday
    (date(2026, 12, 15), date(2027, 1, 15)),
])
def test_one_month_later(day, expected):
    assert follow_ups.one_month_later(day) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["2020-01-06", (TODAY + timedelta(days=400)).isoformat(), "soon"])
async def test_a_misread_return_date_is_ignored(state, answer):
    pid = await sent_first(state, sent_at=(TODAY - timedelta(days=10)).isoformat() + "T09:00:00")
    await _auto_reply(state, answer)
    assert not await state.get_setting(follow_ups.OOO_RETURN + pid)


@pytest.mark.asyncio
async def test_a_real_reply_still_stops_the_sequence(state):
    pid = await sent_first(state, sent_at=(TODAY - timedelta(days=10)).isoformat() + "T09:00:00")
    queued = await _queued_follow_up(state, pid)
    provider = FakeProvider()
    provider.inbound = [InboundMessage(provider_id="in-2", from_email="sam@pay.test",
                                       subject="Re: keeping the culture", body="Who are you exactly?")]
    await make_handler(state, provider, intent="question")._run_native()
    assert (await state.get_prospect(pid)).status == "replied"
    [row] = [r for r in await state.get_outbox() if r["id"] == queued]
    assert row["status"] == "cancelled"
    assert [tuple(r) for r in await _conversation(state, pid)] == [("question", "open")]
