import json
import os
import tempfile

import pytest
import pytest_asyncio

from harvey import crm_contacts
from harvey.permission_campaign import SETTING, permission_offer
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        await sm.set_setting(SETTING, "1")
        await sm.set_setting("context:relationship_holds", json.dumps({"domains": ["held.com"]}))
        yield sm


def contact(first, last, title, domain, source="MANUAL", email=""):
    return {"id": first, "firstName": first, "lastName": last, "title": title, "email": email,
            "source": source, "company": {"name": domain.split(".")[0].title(), "domain": domain}}


@pytest.mark.asyncio
async def test_hr_first_founder_fallback_one_per_company(state, monkeypatch):
    calls = []

    async def fake_stage(state, config, env, **kw):
        calls.append(kw)
        if kw["person_name"] == "Ann Hr":
            return {"status": "no_address", "email_status": "invalid"}
        return {"status": "staged", "outbox_id": "x", "to_email": "a@b", "email_status": "verified"}

    monkeypatch.setattr(crm_contacts, "stage_concept", fake_stage)
    rows = await crm_contacts.stage_crm_contacts(state, None, None, [
        contact("Bob", "Ceo", "Co-Founder & CEO", "pay.example"),
        contact("Ann", "Hr", "Head of People", "pay.example"),
        contact("Cat", "Lee", "Chief People Officer", "bank.example"),
        contact("Dan", "Ceo", "Founder and CEO", "bank.example"),
        contact("Eve", "Held", "CHRO", "held.com"),
        contact("Fay", "Mail", "CHRO", "mailed.com", source="EMAIL"),
        contact("Gus", "Fin", "Financial Director", "fin.com"),
        contact("Hal", "A.", "HR Director", "init.com"),
    ])
    assert [c["person_name"] for c in calls] == ["Cat Lee", "Ann Hr", "Bob Ceo"]
    from harvey.signal_hooks import FOUNDER
    assert FOUNDER in calls[2]["concept"]["body"]
    assert "founders" not in calls[0]["concept"]["body"]
    assert {"domain": "held.com", "status": "skipped"} in rows


@pytest.mark.asyncio
async def test_founder_opener_never_replaces_validated_funding(state):
    offer = await permission_offer(state, "Bob", company="Pay", funded=True, founder=True)
    assert "Pay raised new funding" in offer["body"]
