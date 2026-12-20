"""Fake Context transport only: hard budgets, unknown outcomes, and identity gates."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from harvey.config import EnvConfig, load_config
from harvey.integrations.context_people import ContextPeople, ContextPeopleError
from harvey.state import StateManager
from harvey.models.company import Company
from harvey.agents.scout import Scout


@pytest_asyncio.fixture
async def state(tmp_path):
    s = StateManager(str(tmp_path / "test.db"))
    await s.init_db()
    return s


def response(results=None, usage=10, remaining=990):
    return {
        "results": [] if results is None else results,
        "next_cursor": None,
        "request_id": "fictional-request",
        "key_metadata": {"credits_consumed": usage, "credits_remaining": remaining},
    }


def client(state, handler, **limits):
    return ContextPeople(
        state,
        EnvConfig(context_dev_api_key="fictional-secret", **limits),
        "run-one",
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_fast_auth_schema_cache_and_exact_usage(state):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url == "https://api.context.dev/v1/people/search"
        assert request.headers["Authorization"] == "Bearer fictional-secret"
        assert json.loads(request.content) == {
            "query": "People leaders at Fictional",
            "mode": "fast",
        }
        return httpx.Response(
            200,
            json=response(
                [
                    {
                        "name": "Alex Example",
                        "role": {
                            "title": "Head of People",
                            "company": {"domain": "example.net"},
                        },
                        "email": "not-trusted@example.net",
                    }
                ]
            ),
            headers={"X-Credits-Used": "10"},
        )

    c = client(state, handler)
    first = await c.search("People leaders at Fictional")
    assert await c.search("People leaders at Fictional") == first
    assert len(calls) == 1 and await state.get_setting("context:credits:total") == "10"
    assert "email" not in first["results"][0]


@pytest.mark.asyncio
async def test_parallel_calls_never_exceed_initial_total(state):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=response())

    # Nineteen completed pages plus eleven competing requests: only one
    # remaining page can reserve the final ten credits.
    for i in range(19):
        await client(state, handler).search("query " + str(i))
    results = await asyncio.gather(
        *(client(state, handler).search("query " + str(i)) for i in range(19, 30)),
        return_exceptions=True,
    )
    assert len(calls) == 20
    assert sum(isinstance(x, ContextPeopleError) for x in results) == 10
    assert await state.get_setting("context:credits:total") == "200"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limits", [{"context_dev_run_credits": 10}, {"context_dev_daily_credits": 10}]
)
async def test_configured_lower_run_daily_guards(state, limits):
    c = client(state, lambda r: httpx.Response(200, json=response()), **limits)
    await c.search("first")
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await c.search("second")


@pytest.mark.asyncio
async def test_concurrent_duplicate_claim_makes_at_most_one_request(state):
    calls = []

    async def handler(request):
        calls.append(request)
        await asyncio.sleep(0.03)
        return httpx.Response(200, json=response())

    values = await asyncio.gather(
        *(client(state, handler).search("same query") for _ in range(5)),
        return_exceptions=True,
    )
    assert len(calls) == 1
    assert any(isinstance(x, dict) for x in values)
    assert await state.get_setting("context:credits:total") == "10"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["timeout", "missing", "mismatch", "rate", "malformed"]
)
async def test_failure_no_retry_no_secret_echo_and_persistent_hold(state, kind):
    calls = []

    def handler(request):
        calls.append(request)
        if kind == "timeout":
            raise httpx.ReadTimeout(
                "fictional-secret token in transport", request=request
            )
        if kind == "missing":
            return httpx.Response(200, json={"results": []})
        if kind == "mismatch":
            return httpx.Response(
                200, json=response(), headers={"X-Credits-Used": "50"}
            )
        if kind == "rate":
            return httpx.Response(
                429,
                json={
                    "key_metadata": {"credits_consumed": 0, "credits_remaining": 990}
                },
                headers={"Retry-After": "1"},
            )
        return httpx.Response(
            200,
            json={
                "results": {},
                "key_metadata": {"credits_consumed": 10, "credits_remaining": 990},
            },
        )

    c = client(state, handler)
    with pytest.raises(ContextPeopleError) as exc:
        await c.search("first")
    assert "fictional-secret" not in str(exc.value)
    with pytest.raises(ContextPeopleError):
        await client(state, handler).search("another")
    assert len(calls) == 1 and await state.get_setting("context:stop:run:run-one")
    # One failure stops only its own run; a later run continues.
    assert not await state.get_setting("context:hold")
    assert await state.get_setting("context:credits:total") == (
        "0" if kind == "rate" else "10"
    )


@pytest.mark.asyncio
async def test_empty_page_refunds_and_cursor_is_part_of_cache_key(state):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=response(usage=0))

    c = client(state, handler)
    await c.search("first")
    await c.search("first", cursor="next")
    assert len(calls) == 2 and calls[1]["cursor"] == "next"
    assert await state.get_setting("context:credits:total") == "0"


@pytest.mark.asyncio
async def test_scout_requires_explicit_qualified_company_exact_employer_and_title(
    state, monkeypatch
):
    import harvey.integrations.context_people as module

    c = Company(name="Fictional Payments", domain="example.net", industry="Payments")
    await state.add_company(c)
    config = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    config.icp.titles = ["Head of People"]
    scout = Scout(
        SimpleNamespace(),
        state,
        config,
        EnvConfig(context_dev_api_key="fictional-secret"),
    )
    search = AsyncMock(
        return_value={
            "results": [
                {
                    "name": "Alex Example",
                    "profiles": ["https://www.linkedin.com/in/example-a/"],
                    "role": {
                        "title": "Head of People",
                        "company": {"domain": "example.net"},
                    },
                    "location": {"country_code": "US"},
                },
                {
                    "name": "Casey Other",
                    "role": {
                        "title": "Head of People",
                        "company": {"domain": "other.net"},
                    },
                },
                {
                    "name": "Robin Example",
                    "role": {
                        "title": "Software Engineer",
                        "company": {"domain": "example.net"},
                    },
                },
            ],
            "request_id": "fictional-request",
        }
    )
    monkeypatch.setattr(module.ContextPeople, "search", search)
    scout._resolve_email = AsyncMock(return_value=("alex@example.net", "guess"))
    assert await scout._prospect_via_context() == 0
    search.assert_not_called()
    await state.set_setting(
        "context:qualified:" + c.id,
        json.dumps(
            {
                "approved": True,
                "relationships_screened": True,
                "domain": "example.net",
                "source_urls": ["https://example.net/about"],
                "company_country": "GB",
                "headcount": 400,
            }
        ),
    )
    assert await scout._prospect_via_context() == 1
    rows = await state.get_prospects_by_status("new")
    assert (
        len(rows) == 1
        and rows[0].email_status == "guess"
        and not rows[0].email_verified
    )
    provenance = json.loads(await state.get_setting("context:provenance:" + rows[0].id))
    assert provenance["person_residence"]["country_code"] == "US"
    assert provenance["qualification"]["company_country"] == "GB"
    assert provenance["email_source"] == "harvey_email_finder"
    assert await scout._prospect_via_context() == 0
    scout._resolve_email.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_request_blocks_new_query_after_fresh_client_restart(state):
    started = asyncio.Event()

    async def interrupted(request):
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(client(state, interrupted).search("first"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await state.get_setting("context:credits:total") == "10"
    calls = []

    def forbidden(request):
        calls.append(request)
        return httpx.Response(200, json=response())

    restarted = ContextPeople(
        state,
        EnvConfig(context_dev_api_key="fictional-secret"),
        "new-run",
        transport=httpx.MockTransport(forbidden),
    )
    with pytest.raises(ContextPeopleError, match="unresolved"):
        await restarted.search("different query")
    assert not calls
    assert await state.get_setting("context:credits:total") == "10"


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Chief People Officer", True),
        ("Chief Human Resources Officer", True),
        ("CHRO", True),
        ("Head of People Services", True),
        ("Head of People and Talent", True),
        ("Human Resources Director", True),
        ("VP of People", True),
        ("Talent Acquisition Manager", False),
        ("Head of Talent Acquisition", False),
        ("Recruitment Director", False),
        ("HR Business Partner", False),
        ("HRBP", False),
        ("People Operations Manager", False),
        ("Learning and Development Manager", False),
        ("Head of Learning and Development", False),
        ("Chief of Staff - Chief People Officer", False),
        ("CPO", False),
        ("Chief Product Officer", False),
        ("Head of Product", False),
    ],
)
def test_senior_people_hr_allowlist_excludes_operational_buyers(title, expected):
    config = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    config.icp.titles = [
        "Chief People Officer",
        "Chief Human Resources Officer",
        "CHRO",
        "Head of People",
        "Head of HR",
        "Human Resources Director",
        "VP of People",
    ]
    config.icp.excluded_titles = [
        "Recruiter",
        "Recruitment",
        "Talent Acquisition",
        "Manager",
        "Business Partner",
        "Coordinator",
        "Assistant",
        "Chief of Staff",
    ]
    assert Scout(None, None, config, EnvConfig())._title_matches_icp(title) is expected


@pytest.mark.asyncio
async def test_context_query_uses_only_configured_roles_and_no_empty_fallback(
    state, monkeypatch
):
    import harvey.integrations.context_people as module

    c = Company(name="Fictional Payments", domain="example.net")
    await state.add_company(c)
    await state.set_setting(
        "context:qualified:" + c.id,
        json.dumps(
            {
                "approved": True,
                "domain": "example.net",
                "relationships_screened": True,
                "source_urls": ["https://example.net"],
            }
        ),
    )
    config = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    config.icp.titles = [
        "Chief People Officer",
        "Head of People",
        "Chief People Officer",
    ]
    search = AsyncMock(return_value={"results": [], "request_id": "fictional"})
    monkeypatch.setattr(module.ContextPeople, "search", search)
    scout = Scout(None, state, config, EnvConfig(context_dev_api_key="fictional"))
    await scout._prospect_via_context()
    query = search.call_args.args[0]
    assert query.count("Chief People Officer") == 1 and "Head of People" in query
    assert "Talent Acquisition" not in query and "Learning" not in query
    search.reset_mock()
    config.icp.titles = []
    assert await scout._prospect_via_context() == 0
    search.assert_not_called()


@pytest.mark.asyncio
async def test_free_backfill_cannot_reintroduce_recruiters(state, monkeypatch):
    from harvey.models.prospect import Prospect

    c = Company(name="Fictional Payments", domain="example.net")
    await state.add_company(c)
    config = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    config.icp.titles = ["Head of People", "Chief People Officer"]
    config.icp.excluded_titles = [
        "Recruiter",
        "Manager",
        "Talent Acquisition",
        "Chief of Staff",
    ]
    scout = Scout(None, state, config, EnvConfig())
    monkeypatch.setattr(
        scout,
        "_contacts_from_company",
        AsyncMock(
            return_value=[
                Prospect(
                    first_name="Wrong",
                    last_name="Example",
                    title="Talent Acquisition Manager",
                    company_id=c.id,
                ),
                Prospect(
                    first_name="Right",
                    last_name="Example",
                    title="Head of People",
                    company_id=c.id,
                ),
            ]
        ),
    )
    assert await scout._prospect_via_known_companies() == 1
    rows = await state.get_prospects_by_status("new")
    assert len(rows) == 1 and rows[0].title == "Head of People"


@pytest.mark.asyncio
async def test_scrape_and_people_share_existing_budget_without_reset(state):
    from harvey.integrations.context_people import ContextSource

    await state.set_setting("context:credits:total", "110")
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/scrape"):
            body = json.loads(request.content)
            assert body["formats"] == {"markdown": True} and body["sharedParams"] == {
                "mainContentOnly": True
            }
            return httpx.Response(
                200,
                json={
                    "markdown": {"success": True, "data": "# source"},
                    "metadata": {"title": "Source"},
                    "key_metadata": {"credits_consumed": 1, "credits_remaining": 999},
                    "request_id": "source-id",
                },
                headers={"X-Credits-Used": "1"},
            )
        return httpx.Response(200, json=response())

    env = EnvConfig(context_dev_api_key="fictional-secret")
    source = ContextSource(state, env, "mixed", transport=httpx.MockTransport(handle))
    await source.scrape("https://example.net/article")
    await ContextPeople(
        state, env, "mixed", transport=httpx.MockTransport(handle)
    ).search("people")
    assert await state.get_setting("context:credits:total") == "121"
    await source.scrape("https://example.net/article")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_interrupted_source_request_blocks_people_after_restart(state):
    from harvey.integrations.context_people import ContextSource

    started = asyncio.Event()

    async def interrupted(request):
        started.set()
        await asyncio.Event().wait()

    env = EnvConfig(context_dev_api_key="fictional-secret")
    task = asyncio.create_task(
        ContextSource(
            state, env, "one", transport=httpx.MockTransport(interrupted)
        ).scrape("https://example.net/article")
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await state.get_setting("context:credits:total") == "1"
    calls = []
    with pytest.raises(ContextPeopleError, match="unresolved"):
        await ContextPeople(
            state, env, "new", transport=httpx.MockTransport(lambda r: calls.append(r))
        ).search("different operation")
    assert not calls


@pytest.mark.asyncio
async def test_web_search_shared_one_credit_cache_and_no_extras(state):
    from harvey.integrations.context_people import ContextWeb

    await state.set_setting("context:credits:total", "112")
    seen = []

    def handle(req):
        seen.append(req)
        assert req.url.path == "/v1/web/search"
        body = json.loads(req.content)
        assert body["numResults"] == 10
        assert body["markdownOptions"] == {"enabled": False}
        assert body["highlightsOptions"] == {"enabled": False}
        return httpx.Response(
            200,
            json={
                **response(usage=1),
                "results": [{"url": "https://example.net/news", "title": "HR news"}],
            },
            headers={"X-Credits-Used": "1"},
        )

    client = ContextWeb(
        state,
        EnvConfig(context_dev_api_key="fictional"),
        "research",
        transport=httpx.MockTransport(handle),
    )
    first = await client.search("Fictional Payments HR appointment")
    cached = await client.search("Fictional Payments HR appointment")
    assert (
        cached["results"] == first["results"]
        and cached["request_id"] == first["request_id"]
    )
    assert first["credits_consumed_this_call"] == 1 and not first["cache_hit"]
    assert cached["credits_consumed_this_call"] == 0 and cached["cache_hit"]
    assert len(seen) == 1 and await state.get_setting("context:credits:total") == "113"


@pytest.mark.asyncio
async def test_web_search_crash_blocks_all_later_operations(state):
    from harvey.integrations.context_people import ContextWeb, ContextSource

    started = asyncio.Event()

    async def hung(req):
        started.set()
        await asyncio.Event().wait()

    env = EnvConfig(context_dev_api_key="fictional")
    task = asyncio.create_task(
        ContextWeb(state, env, "old", transport=httpx.MockTransport(hung)).search(
            "HR appointment"
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    seen = []
    with pytest.raises(ContextPeopleError, match="unresolved"):
        await ContextSource(
            state,
            env,
            "restart",
            transport=httpx.MockTransport(lambda r: seen.append(r)),
        ).scrape("https://example.net/news")
    assert not seen and await state.get_setting("context:credits:total") == "1"


@pytest.mark.asyncio
async def test_mixed_source_run_has_separate_six_credit_ceiling(state):
    from harvey.integrations.context_people import ContextWeb, ContextSource

    calls = []

    def handle(req):
        calls.append(req)
        payload = response(usage=1)
        if req.url.path.endswith("/scrape"):
            payload.update(markdown={"success": True, "data": "# source"}, metadata={})
        return httpx.Response(200, json=payload)

    env = EnvConfig(context_dev_api_key="fictional", context_dev_run_credits=6)
    client = ContextWeb(
        state, env, "source-only", transport=httpx.MockTransport(handle)
    )
    for n in range(3):
        await client.search("source " + str(n))
    source = ContextSource(
        state, env, "source-only", transport=httpx.MockTransport(handle)
    )
    for n in range(3):
        await source.scrape("https://example.net/source-" + str(n))
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await client.search("seventh")
    assert len(calls) == 6
    await ContextPeople(
        state,
        EnvConfig(context_dev_api_key="fictional"),
        "people-after-fit",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=response())),
    ).search("People")
    assert await state.get_setting("context:credits:total") == "16"


@pytest.mark.asyncio
async def test_source_daily_cap_is_shared_across_different_run_ids(state):
    from harvey.integrations.context_people import ContextWeb, ContextSource

    seen = []

    def handle(req):
        seen.append(req)
        payload = response(usage=1)
        if req.url.path.endswith("/scrape"):
            payload.update(markdown={"success": True, "data": "# source"}, metadata={})
        return httpx.Response(200, json=payload)

    env = EnvConfig(context_dev_api_key="fictional")
    for n in range(3):
        await ContextWeb(
            state, env, "company-" + str(n), transport=httpx.MockTransport(handle)
        ).search("source " + str(n))
        await ContextSource(
            state, env, "company-" + str(n), transport=httpx.MockTransport(handle)
        ).scrape("https://example.net/" + str(n))
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await ContextSource(
            state, env, "restart-new-id", transport=httpx.MockTransport(handle)
        ).scrape("https://example.net/extra")
    assert len(seen) == 6 and await state.get_setting("context:credits:total") == "6"


@pytest.mark.asyncio
async def test_authorized_upgrade_preserves_historical_spend_and_dated_grant(state):
    from datetime import datetime, timezone, timedelta
    from harvey.integrations.context_people import ContextSource

    day = datetime.now(timezone.utc).date().isoformat()
    await state.set_setting("context:credits:total", "215")
    await state.set_setting("context:credits:day:" + day, "215")
    await state.set_setting("context:daily_policy_baseline:" + day, "116")
    env = EnvConfig(
        context_dev_api_key="fake",
        context_dev_total_credits=5000,
        context_dev_daily_credits=100,
        context_dev_source_daily_credits=100,
        context_dev_source_scrapes=40,
    )
    seen = []

    def handle(req):
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "markdown": {"success": True, "data": "source"},
                "metadata": {},
                "key_metadata": {"credits_consumed": 1, "credits_remaining": 9999},
            },
        )

    c = ContextSource(state, env, "upgrade", transport=httpx.MockTransport(handle))
    await c.scrape("https://example.net/a")
    assert await state.get_setting("context:credits:total") == "216"
    assert await state.get_setting("context:credits:day:" + day) == "216"
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await c.scrape("https://example.net/b")
    assert len(seen) == 1
    # An old dated grant does not add allowance on a different current date.
    await state.delete_setting("context:daily_policy_baseline:" + day)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    await state.set_setting("context:daily_policy_baseline:" + yesterday, "116")
    await state.set_setting("context:credits:day:" + day, "100")
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await c.scrape("https://example.net/c")
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_expanded_lifetime_and_fixed_trial_ceiling_survive_new_client(state):
    from harvey.integrations.context_people import ContextSource

    env = EnvConfig(
        context_dev_api_key="fake",
        context_dev_total_credits=5000,
        context_dev_daily_credits=100,
        context_dev_run_credits=100,
        context_dev_source_daily_credits=100,
        context_dev_source_scrapes=40,
    )
    await state.set_setting("context:credits:total", "4999")
    seen = []

    def handle(req):
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "markdown": {"success": True, "data": "source"},
                "metadata": {},
                "key_metadata": {"credits_consumed": 1, "credits_remaining": 9999},
            },
        )

    c = ContextSource(state, env, "stable-trial", transport=httpx.MockTransport(handle))
    await c.scrape("https://example.net/a")
    assert await state.get_setting("context:credits:total") == "5000"
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await c.scrape("https://example.net/b")
    await state.set_setting("context:credits:total", "116")
    await state.set_setting("context:credits:run:stable-trial", "100")
    with pytest.raises(ContextPeopleError, match="ceiling"):
        await ContextSource(
            state, env, "stable-trial", transport=httpx.MockTransport(handle)
        ).scrape("https://example.net/c")
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_incomplete_page_with_known_charge_does_not_hold_people(state):
    from harvey.integrations.context_people import ContextSource

    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/scrape"):
            return httpx.Response(
                200,
                json={
                    "markdown": {"success": False},
                    "key_metadata": {"credits_consumed": 1, "credits_remaining": 999},
                },
                headers={"X-Credits-Used": "1"},
            )
        return httpx.Response(200, json=response())

    env = EnvConfig(context_dev_api_key="fictional-secret")
    source = ContextSource(state, env, "mixed", transport=httpx.MockTransport(handle))
    with pytest.raises(ContextPeopleError):
        await source.scrape("https://example.net/article")
    assert not await state.get_setting("context:hold")
    # The page itself is recorded and never retried.
    with pytest.raises(ContextPeopleError, match="unresolved outcome"):
        await source.scrape("https://example.net/article")
    await ContextPeople(state, env, "mixed", transport=httpx.MockTransport(handle)).search("people")
    assert len(calls) == 2 and await state.get_setting("context:credits:total") == "11"


def run_client(state, handler, run_id):
    return ContextPeople(
        state, EnvConfig(context_dev_api_key="fictional-secret"), run_id,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_unknown_outcome_never_replays_and_three_a_day_hold(state):
    calls = []

    def timeout(request):
        calls.append(request)
        raise httpx.ReadTimeout("x", request=request)

    def ok(request):
        calls.append(request)
        return httpx.Response(200, json=response())

    with pytest.raises(ContextPeopleError):
        await run_client(state, timeout, "run-a").search("first")
    # The unresolved request is never sent again, in any run.
    with pytest.raises(ContextPeopleError):
        await run_client(state, ok, "run-b").search("first")
    assert len(calls) == 1
    # Another request in a new run goes through.
    assert (await run_client(state, ok, "run-b").search("second"))["results"] is not None
    for i in range(2):
        with pytest.raises(ContextPeopleError):
            await run_client(state, timeout, f"run-t{i}").search(f"q{i}")
    assert await state.get_setting("context:hold")
    with pytest.raises(ContextPeopleError):
        await run_client(state, ok, "run-c").search("third")


@pytest.mark.asyncio
async def test_stale_pending_claim_is_released_as_unknown(state):
    import time as _time
    await state.set_setting("context:request:dead", json.dumps(
        {"status": "pending", "at": _time.time() - 7200, "reserved": 10, "operation": "", "run_id": "old"}))

    def ok(request):
        return httpx.Response(200, json=response())

    assert await run_client(state, ok, "run-new").search("fresh")
    dead = json.loads(await state.get_setting("context:request:dead"))
    assert dead["status"] == "error" and dead["reserved"] == 10


# --- Definite rejections (HTTP 400 at 0 credits) -------------------------------

import hashlib as _hashlib

from datetime import datetime, timezone

from harvey.integrations.context_people import UNKNOWN_HOLD, ContextRequestRejected


def _request_key(query, cursor=""):
    body = {"query": query, "mode": "fast"}
    if cursor:
        body["cursor"] = cursor
    return "context:request:" + _hashlib.sha256(
        json.dumps(body, sort_keys=True).encode()
    ).hexdigest()


def rejected_400(usage=0):
    return httpx.Response(
        400,
        json={
            "error": "invalid cursor",
            "key_metadata": {"credits_consumed": usage, "credits_remaining": 990},
        },
    )


@pytest.mark.asyncio
async def test_400_with_zero_credits_is_a_known_rejection_with_stored_body(state):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if calls[-1].get("cursor") == "stale":
            return rejected_400()
        return httpx.Response(200, json=response())

    c = client(state, handler)
    with pytest.raises(ContextRequestRejected):
        await c.search("first", cursor="stale")
    record = json.loads(await state.get_setting(_request_key("first", "stale")))
    assert record["status"] == "rejected" and record["credits_consumed"] == 0
    assert record["reserved"] == 0
    assert json.loads(record["error_body"]) == {"error": "invalid cursor"}
    assert "fictional-secret" not in json.dumps(record)
    # Known outcome: no run stop, no unknown count, no hold, nothing charged.
    assert not await state.get_setting("context:stop:run:run-one")
    assert not await state.get_setting("context:hold")
    day = datetime.now(timezone.utc).date().isoformat()
    assert not await state.get_setting("context:unknown:day:" + day)
    assert await state.get_setting("context:credits:total") == "0"
    # The same request is never sent again, in this run or a later one.
    with pytest.raises(ContextRequestRejected):
        await c.search("first", cursor="stale")
    with pytest.raises(ContextRequestRejected):
        await run_client(state, handler, "run-later").search("first", cursor="stale")
    assert len(calls) == 1
    # The run itself goes on with other requests.
    assert (await c.search("first"))["results"] == []
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_rejections_never_trigger_the_three_a_day_hold(state):
    def handler(request):
        return rejected_400()

    for i in range(UNKNOWN_HOLD + 1):
        with pytest.raises(ContextRequestRejected):
            await run_client(state, handler, "run-r").search(f"q{i}", cursor="old")
    assert not await state.get_setting("context:hold")
    assert not await state.get_setting("context:stop:run:run-r")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,usage", [(400, 10), (500, 10), (429, 0), (404, 0)])
async def test_other_failures_keep_ordinary_error_handling(state, status, usage):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            status,
            json={"error": "x", "key_metadata": {"credits_consumed": usage, "credits_remaining": 990}},
        )

    with pytest.raises(ContextPeopleError) as exc:
        await client(state, handler).search("first")
    assert not isinstance(exc.value, ContextRequestRejected)
    record = json.loads(await state.get_setting(_request_key("first")))
    assert record["status"] == "error"
    assert json.loads(record["error_body"]) == {"error": "x"}
    assert await state.get_setting("context:stop:run:run-one")
    # Still never replayed.
    with pytest.raises(ContextPeopleError):
        await run_client(state, handler, "run-two").search("first")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_non_json_error_body_is_stored_as_text_and_held_as_unknown(state):
    def handler(request):
        return httpx.Response(400, text="<html>bad gateway text</html>")

    with pytest.raises(ContextPeopleError) as exc:
        await client(state, handler).search("first")
    assert not isinstance(exc.value, ContextRequestRejected)
    record = json.loads(await state.get_setting(_request_key("first")))
    # Usage unknown: an unclear outcome keeps its reservation and is not a rejection.
    assert record["status"] == "error" and record["reserved"] == 10
    assert record["error_body"] == "<html>bad gateway text</html>"


@pytest.mark.asyncio
async def test_legacy_400_error_record_is_treated_as_rejected_not_unresolved(state):
    import time as _time

    key = _request_key("first", "stale")
    await state.set_setting(key, json.dumps({
        "operation": "", "run_id": "lead-discovery:old", "status": "error",
        "at": _time.time() - 3 * 86400, "reserved": 0, "credits_consumed": 0,
        "error": "Context request stopped (HTTP 400); no automatic retry",
    }))
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=response())

    c = run_client(state, handler, "run-new")
    with pytest.raises(ContextRequestRejected):
        await c.search("first", cursor="stale")
    assert calls == []
    # A real unresolved record (reservation kept) is still refused as unresolved.
    unresolved = _request_key("other")
    await state.set_setting(unresolved, json.dumps({
        "operation": "", "run_id": "x", "status": "error", "at": _time.time(),
        "reserved": 10, "credits_consumed": None,
        "error": "Context request failed; outcome held for review",
    }))
    with pytest.raises(ContextPeopleError) as exc:
        await c.search("other")
    assert not isinstance(exc.value, ContextRequestRejected)
    # The run is not stopped: the next query goes through.
    assert (await c.search("first"))["results"] == []
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_discovery_drops_a_rejected_cursor_and_moves_to_the_next_query(state, monkeypatch):
    from harvey import lead_discovery

    monkeypatch.setattr(lead_discovery, "PRIORITY", ())
    first, second = lead_discovery.QUERIES[0], lead_discovery.QUERIES[1]
    await state.set_setting(lead_discovery._qkey(first), json.dumps({"cursor": "stale", "exhausted": False}))
    await state.set_setting(lead_discovery._qkey(second), json.dumps({"cursor": "", "exhausted": False}))
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if body.get("cursor") == "stale":
            return rejected_400()
        page = response(usage=0)
        page["next_cursor"] = "c2"
        return httpx.Response(200, json=page)

    people = run_client(state, handler, "lead-discovery:day1")
    report = await lead_discovery.discover(state, None, None, "lead-discovery:day1", target=5, people=people)
    assert report["rejected"] == 1 and report["pages"] >= 1 and not report["stopped"].startswith("Context rejected")
    assert calls[0] == {"query": first, "mode": "fast", "cursor": "stale"}
    assert calls[1]["query"] == second
    dropped = json.loads(await state.get_setting(lead_discovery._qkey(first)))
    assert dropped["cursor"] == "" and dropped["exhausted"] is False and dropped["settled_cursor"] is True and dropped["settled"] == "rejected"
    assert json.loads(await state.get_setting(lead_discovery._qkey(second)))["cursor"] == "c2"
    assert not await state.get_setting("context:stop:run:lead-discovery:day1")

    # A later round starts the first query afresh (a different request) and
    # never replays the rejected cursor.
    calls.clear()
    await state.set_setting(lead_discovery.NEXT, "0")
    await lead_discovery.discover(state, None, None, "lead-discovery:day2", target=1,
                                  people=run_client(state, handler, "lead-discovery:day2"))
    assert calls[0] == {"query": first, "mode": "fast"}
    assert all(c.get("cursor") != "stale" for c in calls)


@pytest.mark.asyncio
async def test_discovery_retires_a_query_whose_first_page_is_rejected(state, monkeypatch):
    from harvey import lead_discovery

    monkeypatch.setattr(lead_discovery, "PRIORITY", ())
    first = lead_discovery.QUERIES[0]
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if body["query"] == first:
            return rejected_400()
        return httpx.Response(200, json=response(usage=0))

    report = await lead_discovery.discover(state, None, None, "run-x", target=1,
                                           people=run_client(state, handler, "run-x"))
    assert report["rejected"] == 1
    retired = json.loads(await state.get_setting(lead_discovery._qkey(first)))
    assert retired["exhausted"] is True and retired["settled_cursor"] is False and retired["settled"] == "rejected"
    calls.clear()
    await state.set_setting(lead_discovery.NEXT, "0")
    await lead_discovery.discover(state, None, None, "run-y", target=1,
                                  people=run_client(state, handler, "run-y"))
    assert all(c["query"] != first for c in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_5xx_with_zero_credits_is_a_known_failure_not_unresolved(state, status):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={
            "error_code": "INTERNAL_ERROR",
            "key_metadata": {"credits_consumed": 0, "credits_remaining": 990}})

    c = client(state, handler)
    with pytest.raises(ContextRequestRejected):
        await c.search("first", cursor="c1")
    record = json.loads(await state.get_setting(_request_key("first", "c1")))
    assert record["status"] == "rejected" and record["credits_consumed"] == 0
    assert json.loads(record["error_body"]) == {"error_code": "INTERNAL_ERROR"}
    assert not await state.get_setting("context:stop:run:run-one")
    # Never sent again.
    with pytest.raises(ContextRequestRejected):
        await run_client(state, handler, "run-later").search("first", cursor="c1")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_legacy_0_credit_500_record_no_longer_blocks_discovery(state, monkeypatch):
    import time as _time
    from harvey import lead_discovery

    monkeypatch.setattr(lead_discovery, "PRIORITY", ())
    first, second = lead_discovery.QUERIES[0], lead_discovery.QUERIES[1]
    await state.set_setting(lead_discovery._qkey(first), json.dumps({"cursor": "old", "exhausted": False}))
    await state.set_setting(_request_key(first, "old"), json.dumps({
        "operation": "", "run_id": "lead-discovery:old", "status": "error",
        "at": _time.time() - 6 * 86400, "reserved": 0, "credits_consumed": 0,
        "error": "Context request stopped (HTTP 500); no automatic retry",
    }))
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=response(usage=0))

    report = await lead_discovery.discover(state, None, None, "lead-discovery:new", target=1,
                                           people=run_client(state, handler, "lead-discovery:new"))
    assert report["rejected"] == 1 and not report["stopped"]
    assert all(c.get("cursor") != "old" for c in calls) and calls[0]["query"] == second
    assert json.loads(await state.get_setting(lead_discovery._qkey(first)))["cursor"] == ""
