import os
import tempfile

import pytest
import pytest_asyncio

from harvey import address_retry
from harvey.models.prospect import Prospect
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


async def item(state, email, status="pending_review", error=""):
    pid = await state.add_prospect(Prospect(first_name="Sam", last_name="Lee", email=email,
                                            email_status="guess", company="Pay"))
    oid = await state.add_outbox_item(prospect_id=pid, to_email=email, subject="s", body="b",
                                      send_at="2026-11-03T00:00:00", status=status)
    if error:
        await state.update_outbox_item(oid, status="failed", error=error)
    return oid


def verifier(verdict):
    async def verify(email, mx_type, env):
        return verdict, False
    return verify


@pytest.fixture(autouse=True)
def mx(monkeypatch):
    async def get_mx_host(domain):
        return "mx.pay.test"
    monkeypatch.setattr(address_retry.ef, "get_mx_host", get_mx_host)


@pytest.mark.asyncio
async def test_unverifiable_items_leave_review_and_come_back_where_they_were(state):
    pending = await item(state, "a@pay.test")
    approved = await item(state, "b@pay.test", error="gate: email_status 'guess' is not deliverable")
    report = await address_retry.recheck_outbox(state, None, verify=verifier(None))
    assert report["waiting"] == 2
    assert (await state.get_outbox_item(pending))["status"] == "failed"
    report = await address_retry.recheck_outbox(state, None, verify=verifier("verified"))
    assert report["restored"] == 2
    assert (await state.get_outbox_item(pending))["status"] == "pending_review"
    assert (await state.get_outbox_item(approved))["status"] == "approved"


@pytest.mark.asyncio
async def test_invalid_address_cancels(state):
    oid = await item(state, "c@pay.test")
    await address_retry.recheck_outbox(state, None, verify=verifier("invalid"))
    assert (await state.get_outbox_item(oid))["status"] == "cancelled"


from types import SimpleNamespace


def _cfg(send_to_risky):
    return SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(send_to_risky=send_to_risky)))


async def risky_item(state, email, status="pending_review", error=""):
    pid = await state.add_prospect(Prospect(first_name="Sam", last_name="Lee", email=email,
                                            email_status="risky", company="Pay"))
    oid = await state.add_outbox_item(prospect_id=pid, to_email=email, subject="s", body="b",
                                      send_at="2026-11-03T00:00:00", status=status)
    if error:
        await state.update_outbox_item(oid, status="failed", error=error)
    return oid


@pytest.mark.asyncio
async def test_risky_items_wait_while_send_to_risky_is_off(state):
    pending = await risky_item(state, "a@pay.test")
    gated = await risky_item(state, "b@pay.test", status="approved",
                             error="gate: email_status 'risky' is not deliverable")
    # Still risky: they leave review and wait, the approved one remembered.
    report = await address_retry.recheck_outbox(state, None, verify=verifier("risky"), config=_cfg(False))
    assert report["waiting"] == 2
    assert (await state.get_outbox_item(pending))["status"] == "failed"
    assert (await state.get_outbox_item(gated))["error"].endswith("(approved)")
    # Verified later: back where they were.
    report = await address_retry.recheck_outbox(state, None, verify=verifier("verified"), config=_cfg(False))
    assert report["restored"] == 2
    assert (await state.get_outbox_item(pending))["status"] == "pending_review"
    assert (await state.get_outbox_item(gated))["status"] == "approved"


@pytest.mark.asyncio
async def test_risky_items_are_left_alone_when_send_to_risky_is_on(state):
    pending = await risky_item(state, "a@pay.test")
    report = await address_retry.recheck_outbox(state, None, verify=verifier(None), config=_cfg(True))
    assert report == {"restored": 0, "waiting": 0, "cancelled": 0}
    assert (await state.get_outbox_item(pending))["status"] == "pending_review"
