import json
import os
import tempfile
from datetime import date, timedelta

import pytest
import pytest_asyncio

from harvey import signal_hooks
from harvey.permission_campaign import SETTING, permission_offer
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        await sm.set_setting(SETTING, "1")
        yield sm


async def board(state, roles, domain="pay.test"):
    await state.set_setting("hook:board:" + domain, json.dumps({
        "checked": date.today().isoformat(),
        "postings": [{"title": t, "department": d, "location": l, "url": ""} for t, d, l in roles],
    }))


async def offer(state, **kw):
    return await permission_offer(state, "Sam", company="Pay", company_id="c1", domain="pay.test",
                                  person_name="Sam Lee", person_title="Head of People", **kw)


@pytest.mark.asyncio
async def test_three_compliance_roles_offer_the_compliance_checklist(state):
    await board(state, [("Compliance Analyst", "Compliance", "London"),
                        ("KYC Specialist", "Operations", "London"),
                        ("AML Lead", "Risk", "London"),
                        ("Backend Engineer", "Engineering", "London")])
    o = await offer(state)
    assert o["hook"] == "team:compliance" and o["offer"] == "a compliance starter checklist"
    assert "I saw Pay is hiring 3 people in compliance right now." in o["body"]
    # Logged for the copywriters only once a concept is staged.
    assert not await state.get_setting(signal_hooks.REQUESTS)
    await signal_hooks.log_offer(state, o["offer"], "Pay")
    requests = json.loads(await state.get_setting(signal_hooks.REQUESTS))
    assert requests["a compliance starter checklist"]["companies"] == ["Pay"]


@pytest.mark.asyncio
async def test_two_roles_are_not_a_signal(state):
    await board(state, [("Compliance Analyst", "Compliance", ""), ("AML Lead", "Risk", "")])
    o = await offer(state)
    assert o["hook"] == "generic" and o["offer"] == signal_hooks.PLAN
    assert "hiring" not in o["body"].split("\n\n")[1].split(".")[0]


@pytest.mark.asyncio
async def test_funding_only_when_recent(state):
    async def entry(days):
        when = (date.today() - timedelta(days=days)).isoformat()
        await state.set_setting("funding:entry:x", json.dumps(
            {"company_id": "c1", "events": [{"announcement_date": when}]}))
    await entry(200)
    assert (await offer(state, funded=True))["hook"] == "generic"
    await entry(20)
    o = await offer(state, funded=True)
    assert o["hook"] == "hire:funding" and "Pay raised new funding." in o["body"] and "$" not in o["body"]


@pytest.mark.asyncio
async def test_roles_abroad_need_a_known_home_country(state):
    await board(state, [(f"Analyst {i}", "Finance", "Singapore") for i in range(3)])
    assert (await offer(state))["hook"] == "generic"
    o = await offer(state, home="GB")
    assert o["hook"] == "abroad" and "hiring 3 people in Singapore" in o["body"]


@pytest.mark.asyncio
async def test_new_hr_leader_is_congratulated(state, monkeypatch):
    async def events(state):
        return {"c1": [{"strength": "strong", "signal_code": "HR_LEADERSHIP_CHANGE",
                        "event_subject": "Sam Lee", "person_title": "Chief People Officer"}]}
    import harvey.hr_research as hr
    monkeypatch.setattr(hr, "events", events)
    o = await offer(state)
    assert o["hook"] == "new_leader" and o["body"].count("Congrats on the new role at Pay.") == 1


@pytest.mark.asyncio
async def test_general_variants_differ_between_companies(state):
    bodies = set()
    for i in range(12):
        o = await permission_offer(state, "Sam", company=f"Co{i}", domain=f"co{i}.test")
        assert o["body"].count("?") == 1 and len(o["body"].split()) <= 90 and "—" not in o["body"]
        bodies.add(o["body"].split("\n\n", 1)[1])
    assert len(bodies) >= 4


@pytest.mark.asyncio
async def test_recent_funding_or_ten_roles_get_the_hire_mail(state):
    await state.set_setting("funding:entry:x", json.dumps(
        {"company_id": "c1", "events": [{"announcement_date": date.today().isoformat()}]}))
    await board(state, [("Engineer", "Engineering", "")] * 4)
    o = await offer(state)
    assert o["hook"] == "hire:funding" and o["offer"] == signal_hooks.HIRE_OFFER_RAISE
    assert "Pay raised new funding and has 4 open roles right now." in o["body"]
    assert signal_hooks.HIRE_PRODUCT in o["body"] and len(o["body"].split()) <= 100 and "—" not in o["body"]


@pytest.mark.asyncio
async def test_ten_open_roles_without_funding_get_the_hire_mail(state):
    await board(state, [(f"Role {i}", "Finance", "") for i in range(10)])
    o = await offer(state)
    assert o["hook"] == "hire:roles" and "Pay has 10 open roles right now." in o["body"]
    assert o["offer"] == signal_hooks.HIRE_OFFER_PACE


def test_talent_acquisition_leads_count_as_senior():
    from harvey.hr_people import senior_hr_title
    assert senior_hr_title("Head of Talent Acquisition")
    assert senior_hr_title("Director, Talent Acquisition")
    assert senior_hr_title("Talent Acquisition Lead")
    assert not senior_hr_title("Talent Acquisition Coordinator")
