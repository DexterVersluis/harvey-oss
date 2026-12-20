import json
import os
import tempfile

import pytest
import pytest_asyncio

from harvey import lead_discovery
from harvey.integrations.context_people import ContextPeopleError
from harvey.permission_campaign import SETTING
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        await sm.set_setting(SETTING, "1")
        await sm.set_setting("context:relationship_holds", json.dumps({"domains": ["held.com"]}))
        yield sm


def person(name, title, domain, country="GB"):
    return {"name": name, "profiles": ["https://linkedin.com/in/x"], "location": {"country_code": country},
            "role": {"title": title, "company": {"name": domain.split(".")[0].title(), "domain": domain}}}


class People:
    def __init__(self, pages):
        self.pages, self.queries = pages, []

    async def search(self, query, cursor=""):
        self.queries.append((query, cursor))
        if not self.pages:
            raise ContextPeopleError("Context credit ceiling reached; no request made")
        return self.pages.pop(0)


@pytest.mark.asyncio
async def test_filters_stages_and_resumes_rotation(state, monkeypatch):
    staged = []

    async def fake_stage(state, config, env, **kw):
        staged.append(kw)
        await state.set_setting("outbox_handoff:" + kw["domain"] + ":" + kw["person_name"].casefold(), "{}")
        return {"status": "staged", "to_email": "a@" + kw["domain"], "email_status": "verified"}

    monkeypatch.setattr(lead_discovery, "stage_concept", fake_stage)
    monkeypatch.setattr(lead_discovery, "PRIORITY", ())
    page = {"results": [
        person("Ann Lee", "Chief People Officer", "pay.example"),
        person("Bo Held", "CHRO", "held.com"),
        person("Cy A.", "Head of People", "init.com"),
        person("Di Dev", "Software Engineer", "dev.com"),
        person("Ed Far", "Head of People", "far.com", country="DE"),
        person("Fi Two", "VP People", "pay.example"),
        person("Gu Ok", "HR Director", "bank.example"),
    ], "next_cursor": "c2"}
    people = People([page])
    report = await lead_discovery.discover(state, None, None, "run", target=20, people=people)
    assert [s["person_name"] for s in staged] == ["Ann Lee", "Gu Ok"]
    assert report["stopped"] and len(report["staged"]) == 2
    assert await state.get_company_by_domain("bank.example") is not None
    # Next round: the first query resumes at its cursor, the rotation moved on.
    people2 = People([])
    await lead_discovery.discover(state, None, None, "run2", people=people2)
    assert people2.queries[0][0] == lead_discovery.QUERIES[1]
    assert json.loads(await state.get_setting(lead_discovery._qkey(lead_discovery.QUERIES[0])))["cursor"] == "c2"


@pytest.mark.asyncio
async def test_stops_at_target(state, monkeypatch):
    async def fake_stage(state, config, env, **kw):
        return {"status": "staged", "to_email": "a@" + kw["domain"], "email_status": "verified"}

    monkeypatch.setattr(lead_discovery, "stage_concept", fake_stage)
    page = {"results": [person(f"Ann Lee{i}", "Head of People", f"c{i}.com") for i in range(5)], "next_cursor": None}
    report = await lead_discovery.discover(state, None, None, "run", target=3, people=People([page]))
    assert len(report["staged"]) == 3


def test_priority_country_queries_run_first():
    # The test pack puts the United Kingdom first, of three countries.
    assert lead_discovery.PRIORITY == ("United Kingdom",)
    order = lead_discovery._order(0)
    first = [i for i in order if "United Kingdom" in lead_discovery.QUERIES[i]]
    assert order[:len(first)] == first
    assert len(first) == len(lead_discovery.QUERIES) // len(lead_discovery.COUNTRIES)


@pytest.mark.asyncio
async def test_employer_outside_the_sector_is_skipped(state, monkeypatch):
    pages = {"https://optics.example": "<h1>Lenses and eyewear</h1><p>" + "Vision care for everyone. " * 40 + "</p>",
             "https://pay.example": "<h1>Payments for merchants</h1><p>Card acquiring and FX</p>"}

    async def fetch(url):
        return pages.get(url, "")

    import harvey.signal_hooks as hooks
    monkeypatch.setattr(hooks, "_fetch_page", fetch)
    staged = []

    async def fake_stage(state, config, env, **kw):
        staged.append(kw["domain"])
        return {"status": "staged", "to_email": "a@" + kw["domain"], "email_status": "verified"}

    monkeypatch.setattr(lead_discovery, "stage_concept", fake_stage)
    page = {"results": [person("Ann Lee", "Chief People Officer", "optics.example"),
                        person("Bo Lee", "Chief People Officer", "pay.example")], "next_cursor": ""}
    report = await lead_discovery.discover(state, None, None, "run", target=5, people=People([page]))
    assert staged == ["pay.example"] and report["not_in_sector"] == 1


class Paged:
    """Fake Context: each query has a chain of pages linked by cursors."""

    def __init__(self, pages_per_query, people_per_page=None, fail_after=None):
        self.pages_per_query, self.calls = pages_per_query, []
        self.people_per_page = people_per_page or {}
        self.fail_after = fail_after

    async def search(self, query, cursor=""):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise ContextPeopleError("Context credit ceiling reached; no request made")
        self.calls.append((query, cursor))
        n = int(cursor or 0) + 1
        more = n < self.pages_per_query.get(query, 1)
        return {"results": self.people_per_page.get((query, n), []),
                "next_cursor": str(n) if more else None}


@pytest.mark.asyncio
async def test_follows_a_query_cursor_in_the_same_run_up_to_the_page_cap(state, monkeypatch):
    monkeypatch.setattr(lead_discovery, "PRIORITY", ())
    q0, q1 = lead_discovery.QUERIES[0], lead_discovery.QUERIES[1]
    people = Paged({q0: 99, q1: 2}, fail_after=lead_discovery.PAGES_PER_QUERY + 2)
    report = await lead_discovery.discover(state, None, None, "run", target=50, people=people)
    cap = lead_discovery.PAGES_PER_QUERY
    # Query 0: pages 1..cap, each with the cursor the previous page returned.
    assert people.calls[:cap] == [(q0, "")] + [(q0, str(n)) for n in range(1, cap)]
    # Then query 1 to its end (2 pages), then the ceiling stops the run.
    assert people.calls[cap:] == [(q1, ""), (q1, "1")]
    assert report["pages"] == cap + 2 and report["stopped"]
    s0 = json.loads(await state.get_setting(lead_discovery._qkey(q0)))
    assert s0["cursor"] == str(cap) and s0["exhausted"] is False
    assert json.loads(await state.get_setting(lead_discovery._qkey(q1)))["exhausted"] is True
    # The stop came on query 2's first request, so the next round starts there.
    assert await state.get_setting(lead_discovery.NEXT) == "2"


@pytest.mark.asyncio
async def test_stops_following_pages_once_the_target_is_reached(state, monkeypatch):
    async def fake_stage(state, config, env, **kw):
        return {"status": "staged", "to_email": "a@" + kw["domain"], "email_status": "verified"}

    monkeypatch.setattr(lead_discovery, "stage_concept", fake_stage)
    monkeypatch.setattr(lead_discovery, "PRIORITY", ())
    q0 = lead_discovery.QUERIES[0]
    pages = {(q0, n): [person(f"Ann Lee{n}{i}", "Head of People", f"c{n}{i}.com") for i in range(2)]
             for n in range(1, 4)}
    people = Paged({q0: 3}, people_per_page=pages)
    report = await lead_discovery.discover(state, None, None, "run", target=3, people=people)
    assert len(report["staged"]) == 3
    assert people.calls == [(q0, ""), (q0, "1")]
    assert json.loads(await state.get_setting(lead_discovery._qkey(q0)))["cursor"] == "2"


def test_added_queries_keep_the_original_rotation():
    # Appended: the stored rotation index and every saved cursor stay valid.
    ld = lead_discovery
    original = [f"{t} at a {s} (50-500 employees) in {c}" for c in ld.COUNTRIES
                for s in ld.SECTORS for t in ld.TITLES]
    n, c = len(original), len(ld.COUNTRIES)
    assert n == 3 * 2 * 3
    assert ld.QUERIES[:n] == original
    assert len(ld.QUERIES) == n + len(ld.MORE_TITLES) * len(ld.SECTORS) * c \
        + len(ld.MORE_SECTORS) * len(ld.TITLES) * c
    assert len(set(ld.QUERIES)) == len(ld.QUERIES)
    assert not any("Germany" in q or "Ireland" in q for q in ld.QUERIES)


@pytest.mark.parametrize("title, expected", [
    # The test pack's more_title_pattern adds operations leaders to senior HR.
    ("Director of Operations", True), ("COO", True), ("Chief Operating Officer", True),
    ("VP of Operations", True), ("Head of HR", True), ("Chief Human Resources Officer", True),
    ("HR Business Partner", False), ("Talent Acquisition Partner", False),
    ("Operations Manager", False), ("Recruiter", False), ("Head of Product", False),
])
def test_discovery_title_covers_the_added_roles(title, expected):
    assert lead_discovery.discovery_title(title) is expected


@pytest.mark.asyncio
async def test_a_person_with_an_added_title_is_staged(state, monkeypatch):
    staged = []

    async def fake_stage(state, config, env, **kw):
        staged.append(kw["person_title"])
        return {"status": "staged", "to_email": "a@" + kw["domain"], "email_status": "verified"}

    monkeypatch.setattr(lead_discovery, "stage_concept", fake_stage)
    page = {"results": [person("Ann Lee", "Director of Operations", "pay.example"),
                        person("Bo Kim", "HR Business Partner", "bank.example")], "next_cursor": None}
    await lead_discovery.discover(state, None, None, "run", target=5, people=People([page]))
    assert staged == ["Director of Operations"]


# --- A request whose outcome is settled never stalls the round -------------
# Discovery stalled on one Context request three times (HTTP 400 cursor,
# HTTP 5xx, then an unknown outcome on a timed-out call): every later round
# recomputed the same query and cursor, hit the recorded outcome and stopped.
# Every settled record shape is covered here against the real client.

import hashlib as _hashlib

import httpx

from harvey.config import EnvConfig
from harvey.integrations.context_people import ContextPeople

SETTLED_RECORDS = {
    "unknown_outcome": {"status": "error", "reserved": 10, "credits_consumed": None,
                        "error": "Context request failed; outcome held for review"},
    "stale_pending_marked": {"status": "error", "reserved": 10,
                             "error": "Process ended before the outcome was known"},
    "rejected_400": {"status": "rejected", "reserved": 0, "credits_consumed": 0,
                     "error": "Context request stopped (HTTP 400); no automatic retry"},
    "legacy_5xx": {"status": "error", "reserved": 0, "credits_consumed": 0,
                   "error": "Context request stopped (HTTP 500); no automatic retry"},
    "known_error_charged": {"status": "error", "reserved": 0, "credits_consumed": 10,
                            "error": "Context returned an invalid people page"},
}


def _key(query, cursor=""):
    body = {"query": query, "mode": "fast"}
    if cursor:
        body["cursor"] = cursor
    return "context:request:" + _hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(SETTLED_RECORDS))
@pytest.mark.parametrize("cursor", ["", "stale-cursor"])
async def test_a_settled_request_is_skipped_and_the_round_goes_on(state, monkeypatch, shape, cursor):
    import time as _time

    async def fake_stage(state, config, env, **kw):
        return {"status": "staged", "to_email": "a@" + kw["domain"], "email_status": "verified"}

    async def is_fintech(state, domain):
        return True

    monkeypatch.setattr(lead_discovery, "stage_concept", fake_stage)
    monkeypatch.setattr(lead_discovery, "looks_in_sector", is_fintech)
    first = lead_discovery.QUERIES[lead_discovery._order(0)[0]]
    if cursor:
        await state.set_setting(lead_discovery._qkey(first), json.dumps({"cursor": cursor}))
    record = dict(SETTLED_RECORDS[shape], at=_time.time() - 7 * 86400, run_id="lead-discovery:old")
    await state.set_setting(_key(first, cursor), json.dumps(record))

    sent = []

    def handler(request):
        body = json.loads(request.content)
        assert (body["query"], body.get("cursor", "")) != (first, cursor), "settled request was sent again"
        sent.append(body)
        return httpx.Response(200, json={
            "results": [person("Ann Lee", "Head of People", "fintech-pay.example")], "next_cursor": None,
            "request_id": "fictional", "key_metadata": {"credits_consumed": 10, "credits_remaining": 900}})

    people = ContextPeople(state, EnvConfig(context_dev_api_key="fictional-secret"), "lead-discovery:new",
                           transport=httpx.MockTransport(handler))
    report = await lead_discovery.discover(state, None, None, "lead-discovery:new", target=1, people=people)

    assert sent, "the round stopped instead of moving on to the next request"
    assert not report["stopped"]
    assert [s["domain"] for s in report["staged"]] == ["fintech-pay.example"]
    saved = json.loads(await state.get_setting(lead_discovery._qkey(first)))
    assert saved["cursor"] == ""
    # A settled first page can never be asked again, so the query retires.
    assert saved["exhausted"] is (not cursor)
    # The settled record keeps its reservation; nothing is replayed or refunded.
    assert json.loads(await state.get_setting(_key(first, cursor))) == record
    # Exactly one new page was charged; the skip itself costs nothing.
    assert int(await state.get_setting("context:credits:run:lead-discovery:new")) == 10


@pytest.mark.asyncio
async def test_a_run_wide_stop_still_ends_the_round(state, monkeypatch):
    """Only per-request outcomes are skipped; a hold still stops everything."""
    await state.set_setting("context:hold", "three unknown outcomes today")

    def handler(request):
        raise AssertionError("no request may be sent while Context is on hold")

    people = ContextPeople(state, EnvConfig(context_dev_api_key="fictional-secret"), "lead-discovery:new",
                           transport=httpx.MockTransport(handler))
    report = await lead_discovery.discover(state, None, None, "lead-discovery:new", target=1, people=people)
    assert "hold" in report["stopped"]


@pytest.mark.asyncio
async def test_a_request_still_in_flight_is_not_treated_as_settled(state, monkeypatch):
    """Another run is waiting on this exact request: stop, don't retire the query."""
    import time as _time

    first = lead_discovery.QUERIES[lead_discovery._order(0)[0]]
    await state.set_setting(_key(first), json.dumps(
        {"status": "pending", "at": _time.time(), "reserved": 10, "run_id": "lead-discovery:other"}))

    def handler(request):
        raise AssertionError("nothing may be sent while a request is in flight")

    people = ContextPeople(state, EnvConfig(context_dev_api_key="fictional-secret"), "lead-discovery:new",
                           transport=httpx.MockTransport(handler))
    report = await lead_discovery.discover(state, None, None, "lead-discovery:new", target=1, people=people)
    assert "unresolved request" in report["stopped"]
    assert not report.get("unresolved")
    assert not await state.get_setting(lead_discovery._qkey(first))


@pytest.mark.asyncio
async def test_a_hold_still_stops_the_round_after_a_skipped_request(state, monkeypatch):
    import time as _time

    first = lead_discovery.QUERIES[lead_discovery._order(0)[0]]
    await state.set_setting(_key(first), json.dumps(dict(
        SETTLED_RECORDS["unknown_outcome"], at=_time.time() - 86400, run_id="lead-discovery:old")))
    await state.set_setting("context:hold", "three unknown outcomes today")

    def handler(request):
        raise AssertionError("no request may be sent while Context is on hold")

    people = ContextPeople(state, EnvConfig(context_dev_api_key="fictional-secret"), "lead-discovery:new",
                           transport=httpx.MockTransport(handler))
    report = await lead_discovery.discover(state, None, None, "lead-discovery:new", target=1, people=people)
    assert report["unresolved"] == 1 and "hold" in report["stopped"]
