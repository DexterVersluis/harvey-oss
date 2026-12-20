import os
import tempfile
from datetime import date

import pytest
import pytest_asyncio

from harvey.daily_report import build
from harvey.models.prospect import Prospect
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


@pytest.mark.asyncio
async def test_counts_one_local_day(state):
    pid = await state.add_prospect(Prospect(first_name="Sam", last_name="Lee", email="s@p.test"))
    a = await state.add_outbox_item(prospect_id=pid, to_email="s@p.test", subject="s", body="b",
                                    send_at="2026-11-04T01:00:00", status="pending_review")
    # 2026-11-04 01:00 UTC is 09:00 in Singapore: inside 4 Nov.
    await state.update_outbox_item(a, status="sent", sent_at="2026-11-04T01:00:00", from_email="d@c.test")
    report = await build(state, None, date(2026, 11, 4))
    assert report["sent"] == 1 and report["sent_by_mailbox"] == {"d@c.test": 1}
    assert (await build(state, None, date(2026, 11, 3)))["sent"] == 0


@pytest.mark.asyncio
async def test_period_adds_up_the_days(state):
    from harvey.daily_report import period
    pid = await state.add_prospect(Prospect(first_name="Sam", last_name="Lee", email="s@p.test"))
    for at in ("2026-11-03T02:00:00", "2026-11-04T02:00:00"):
        oid = await state.add_outbox_item(prospect_id=pid, to_email="s@p.test", subject=at, body="b",
                                          send_at=at, status="pending_review", step=1 if "03" in at else 2)
        await state.update_outbox_item(oid, status="sent", sent_at=at, from_email="d@c.test")
    report = await period(state, date(2026, 11, 3), date(2026, 11, 4))
    assert report["totals"]["sent"] == 2 and report["totals"]["sent_followups"] == 1
    assert [d["sent"] for d in report["days"]] == [1, 1]
