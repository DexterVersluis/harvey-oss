import os
import tempfile
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from harvey import hr_people
from harvey.hr_daily import short_name
from harvey.state import StateManager

COMPANY = SimpleNamespace(id="c1", name="Example Pay", domain="example.com")
PAGE = "<html><body><h2>Leadership</h2><p>Sam Lee, Chief People Officer, leads our people team.</p></body></html>"


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


class Brain:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    async def think_json(self, prompt, **kwargs):
        self.calls += 1
        return self.answer


def record(reasons, days_ago=400, title="Chief People Officer"):
    return {"strength": "held", "held_reasons": reasons, "event_subject": "Sam Lee",
            "person_title": title, "event_date": (date.today() - timedelta(days=days_ago)).isoformat(),
            "source_url": "https://news.example/sam"}


def test_old_evidence_counts_but_unbound_or_ancient_does_not():
    assert hr_people._from_evidence([record(["Outside the 180-day research window"])])["name"] == "Sam Lee"
    assert hr_people._from_evidence([record(["Changed employer is not bound to this company's event evidence"])]) is None
    assert hr_people._from_evidence([record(["Outside the 180-day research window"], days_ago=4 * 365)]) is None
    assert hr_people._from_evidence([record([], title="Payroll Specialist")]) is None


@pytest.mark.asyncio
async def test_leader_from_company_page_needs_the_quote_on_the_page(state):
    async def fetch(url):
        return PAGE if url.endswith("/team") else ""
    good = Brain({"name": "Sam Lee", "title": "Chief People Officer", "quote": "Sam Lee, Chief People Officer, leads our people team"})
    leader = await hr_people.find_hr_leader(state, good, COMPANY, fetch=fetch)
    assert leader == {"name": "Sam Lee", "title": "Chief People Officer",
                      "source_url": "https://example.com/team", "basis": "company_page"}
    # Cached: a second lookup makes no brain call.
    assert await hr_people.find_hr_leader(state, good, COMPANY, fetch=fetch) == leader and good.calls == 1


@pytest.mark.asyncio
async def test_invented_quote_is_rejected(state):
    async def fetch(url):
        return PAGE
    made_up = Brain({"name": "Alex Kim", "title": "Head of People", "quote": "Alex Kim, Head of People"})
    assert await hr_people.find_hr_leader(state, made_up, COMPANY, fetch=fetch) is None


def test_short_company_name():
    assert short_name("Liberis. Embedded Finance. Built Together") == "Liberis"
    assert short_name("MCO / MyComplianceOffice") == "MCO"
    assert short_name("Love, Bonito") == "Love, Bonito"


class People:
    def __init__(self, results=None, error=None):
        self.results, self.error, self.calls = results or [], error, 0

    async def search(self, query):
        self.calls += 1
        if self.error:
            raise self.error
        return {"results": self.results, "request_id": "r1"}


def person(domain="example.com", title="Chief People Officer", name="Kim Example"):
    return {"name": name, "profiles": ["https://www.linkedin.com/in/kim-example"],
            "role": {"title": title, "company": {"domain": domain}}}


@pytest.mark.asyncio
async def test_context_fallback_only_when_pages_name_nobody(state):
    async def empty(url):
        return ""
    people = People([person(domain="other.com"), person(title="Software Engineer"),
                     person(name="Audrey A.", title="Chief People Officer"),
                     person(name="Lee Sample", title="VP, People"), person()])
    leader = await hr_people.find_hr_leader(state, Brain({"name": ""}), COMPANY, fetch=empty, people=people)
    assert leader["name"] == "Kim Example" and leader["basis"] == "context_people"
    assert leader["source_url"] == "https://www.linkedin.com/in/kim-example"
    # Cached: no second paid search.
    await hr_people.find_hr_leader(state, Brain({"name": ""}), COMPANY, fetch=empty, people=people)
    assert people.calls == 1


@pytest.mark.asyncio
async def test_context_retries_earlier_free_miss_but_not_after_budget_stop(state):
    from harvey.integrations.context_people import ContextPeopleError

    async def empty(url):
        return ""
    assert await hr_people.find_hr_leader(state, Brain({"name": ""}), COMPANY, fetch=empty) is None
    stopped = People(error=ContextPeopleError("Context credit ceiling reached; no request made"))
    brain = Brain({"name": ""})
    assert await hr_people.find_hr_leader(state, brain, COMPANY, fetch=empty, people=stopped) is None
    assert brain.calls == 0  # the cached free miss is not re-read
    people = People([])
    assert await hr_people.find_hr_leader(state, brain, COMPANY, fetch=empty, people=people) is None
    assert await hr_people.find_hr_leader(state, brain, COMPANY, fetch=empty, people=people) is None
    assert stopped.calls == 1 and people.calls == 1


def test_clean_name_drops_credentials_and_pronouns():
    from harvey.hr_people import clean_name
    assert clean_name("Erin Example, SPHR, SHRM-SCP") == "Erin Example"
    assert clean_name("Ann (she/her) Lee") == "Ann Lee"
