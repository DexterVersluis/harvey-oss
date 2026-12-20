"""Funding is a distinct, source-checked growth trigger; isolated fake sources."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from harvey.config import EnvConfig, load_config
from harvey.funding_intake import (
    FundingResearch,
    canonical_role,
    funding_status,
    import_handoff,
    relationship_hold,
    role_evidence,
    validate_funding,
    validate_handoff,
)
from harvey.hr_research import source_document
from harvey.state import StateManager

DAY = date.today().isoformat()


def record():
    return {
        "crm_company_id": "fictional-crm",
        "name": "Fictional Payments",
        "domain": "fictional.example",
        "website": "https://fictional.example",
        "relationship": {
            "type": "prospect",
            "stage": "cold",
            "tags": "Got funding",
            "evidence": {
                "field_key": "lead_category",
                "option_id": "fictional-prospect",
                "label": "Prospect",
                "open_deal_count": 0,
                "activity_counts": {"all": 0},
                "company_last_activity_at": None,
                "observed_at": datetime.now(UTC).isoformat(),
            },
        },
        "funding_events": [
            {
                "crm_funding_event_id": "event-one",
                "source_url": "https://fictional.example/news",
                "announcement_date": DAY,
            }
        ],
        "firmographics": {
            "size": "201–500",
            "size_source_url": "https://fictional.example/about",
            "target_countries": ["UK"],
        },
        "public_senior_people": [
            {
                "name": "Jane Example",
                "title": "Chief People Officer",
                "role_source_url": "https://fictional.example/team",
            }
        ],
    }


def handoff(item=None):
    return {
        "schema_version": 1,
        "source": "example_crm_fundingwatch",
        "observed_at": datetime.now(UTC).isoformat(),
        "companies": [item or record()],
    }


def html(text):
    return f'<title>Fictional Payments</title><meta property="article:published_time" content="{DAY}"><article>{text}</article>'


QUOTE = "Fictional Payments raised $28 million in combined equity and debt financing."


@pytest_asyncio.fixture
async def fixture(tmp_path, monkeypatch):
    from harvey import config

    monkeypatch.setattr(config, "load_env", lambda: EnvConfig())
    state = StateManager(str(tmp_path / "funding.db"))
    await state.init_db()
    cfg = load_config(str(Path(__file__).parents[1] / "harvey.yaml"))
    cfg.icp.titles = ["Chief People Officer", "VP People"]
    cfg.icp.excluded_titles = ["Recruiter", "Manager", "Chief of Staff"]
    cfg.persona.company = "Example Co"
    cfg.persona.name = "Alex"
    await state.set_setting(
        "context:relationship_holds",
        json.dumps({"domains": ["fictional.example", "protected.example"]}),
    )
    return state, cfg


@pytest.mark.asyncio
async def test_import_only_all_crm_prospect_exception_dedup_no_network(fixture):
    s, cfg = fixture
    before = await s.get_setting("context:relationship_holds")
    a = await import_handoff(s, handoff(), cfg)
    b = await import_handoff(s, handoff(), cfg)
    assert a["context_credits"] == 0 and b["imported"] == 1
    assert await s.get_setting("context:relationship_holds") == before
    assert (await funding_status(s, cfg))["queued"] == 1
    assert not await s.get_setting("context:qualified:fictional-crm")


@pytest.mark.parametrize(
    "kind",
    ["customer", "partner", "closed", "unknown", "stale", "activity", "deal", "phase"],
)
@pytest.mark.asyncio
async def test_protected_relationships_never_get_blanket_override(fixture, kind):
    s, cfg = fixture
    r = record()
    if kind in ("customer", "partner", "closed", "unknown"):
        r["relationship"]["type"] = kind
    if kind == "stale":
        r["relationship"]["evidence"]["observed_at"] = (
            datetime.now(UTC) - timedelta(days=2)
        ).isoformat()
    if kind == "activity":
        r["relationship"]["evidence"]["activity_counts"]["all"] = 1
    if kind == "deal":
        r["relationship"]["evidence"]["open_deal_count"] = 1
    if kind == "phase":
        r["relationship"]["stage"] = "closed lost"
    assert await relationship_hold(s, r, cfg)


@pytest.mark.parametrize(
    "key",
    [
        "approved",
        "native_validated",
        "relationship_override",
        "trusted",
        "send_authorized",
    ],
)
def test_input_cannot_self_approve_or_assert_trust(key):
    d = handoff()
    d["companies"][0][key] = True
    with pytest.raises(ValueError):
        validate_handoff(d)


@pytest.mark.parametrize(
    "kind,quote",
    [
        ("mixed_equity_debt", QUOTE),
        ("debt_facility", "Fictional Payments secured a $50 million debt facility."),
        (
            "warehouse_facility",
            "Fictional Payments secured a $50 million warehouse facility.",
        ),
        (
            "credit_provider_financing",
            "Fictional Payments received growth financing from Credit Partners.",
        ),
    ],
)
def test_financing_is_typed_and_never_an_hr_need(kind, quote):
    c = {"quotes": [quote], "announcement_date": DAY, "funding_type": kind}
    e = validate_funding(
        record(), c, source_document(html(quote)), "https://fictional.example/news"
    )
    assert (
        e["strength"] == "growth_context"
        and e["funding_type"] == kind
        and not e["hr_change_inferred"]
        and e["buying_need"] == "UNKNOWN"
    )
    c["funding_type"] = "equity"
    if kind != "equity":
        assert (
            validate_funding(
                record(),
                c,
                source_document(html(quote)),
                "https://fictional.example/news",
            )["strength"]
            == "held"
        )


@pytest.mark.parametrize(
    "case", ["foreign_company", "wrong_issuer", "date", "undated", "future"]
)
def test_wrong_entity_date_and_publisher_stay_held(case):
    q = QUOTE
    url = "https://fictional.example/news"
    d = DAY
    if case == "foreign_company":
        q = q.replace("Fictional Payments", "Other Payments")
    if case == "wrong_issuer":
        url = "https://evilfictional.example/news"
    if case == "date":
        d = "2020-01-01"
    if case == "undated":
        d = None
    if case == "future":
        d = "2099-01-01"
    result = validate_funding(
        record(),
        {"quotes": [q], "announcement_date": d, "funding_type": "mixed_equity_debt"},
        source_document(
            html(q).replace(
                f'<meta property="article:published_time" content="{DAY}">', ""
            )
            if case == "undated"
            else html(q)
        ),
        url,
    )
    assert result is None or result["strength"] == "held"


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Chief of Staff", ""),
        ("Talent Acquisition Director", ""),
        ("Director of Strategic Projects", ""),
        ("Chief of Staff & VP People", "VP People"),
        ("Chief of Staff to VP People", ""),
        ("Chief People Officer", "Chief People Officer"),
    ],
)
def test_senior_people_only_and_real_dual_role(title, expected):
    assert canonical_role(title) == expected


def test_adjacent_other_person_role_cannot_be_borrowed():
    person = record()["public_senior_people"][0]
    doc = source_document(
        html(
            "Jane Example is Chief Product Officer. Other Name is Chief People Officer."
        )
    )
    assert role_evidence(person, doc, record()) is None


@pytest.mark.asyncio
async def test_full_native_funding_path_creates_one_pending_concept_and_is_idempotent(
    fixture,
):
    s, cfg = fixture
    await import_handoff(s, handoff(), cfg)
    seen = []

    async def fetch(url):
        seen.append(url)
        return (
            html(QUOTE + " London, United Kingdom.")
            if url.endswith("/news")
            else html("Company size201–500 employees. London.")
            if url.endswith("/about")
            else html("Jane Example Chief People Officer")
        )

    async def think(prompt, **kwargs):
        if kwargs["task"] == "Funding source facts":
            return {
                "quotes": [QUOTE],
                "announcement_date": DAY,
                "funding_type": "mixed_equity_debt",
                "amount_display": "$28 million",
            }
        return {
            "subject": "employee onboarding",
            "body": "Hi Jane,\n\nI saw the combined equity and debt financing. Example Co helps coordinate employee onboarding. Is that an area you are reviewing?\n\nAlex",
        }

    brain = SimpleNamespace(
        think_json=AsyncMock(side_effect=think),
        load_skills_for_agent=lambda a: (
            "Example Co supports employee onboarding journeys."
        ),
    )
    processor = FundingResearch(s, cfg, brain, fetcher=fetch)
    a = await processor.process(2, domains=["fictional.example"])
    assert a["processed"] == 1
    row = (await funding_status(s, cfg))["records"][0]
    assert (
        row["status"] == "pending_review"
        and row["concept"]["research_only"]
        and not row["concept"]["send_ready"]
        and row["fit_status"] == "user_review_pending"
    )
    assert row["events"][0]["funding_type"] == "mixed_equity_debt"
    count = len(seen)
    await import_handoff(s, handoff(), cfg)
    assert (await processor.process(2, domains=["fictional.example"]))[
        "processed"
    ] == 0 and len(seen) == count
    assert await s.count_outbox_sent() == 0 and not await s.get_setting(
        "context:credits:total"
    )
    assert not await s.get_setting("context:qualified:" + row["company_id"])


@pytest.mark.asyncio
async def test_shared_concept_ceiling_atomic_and_reservations_not_replayed(fixture):
    import asyncio

    from harvey.research_budget import reserve_concept

    s, _cfg = fixture
    results = await asyncio.gather(
        *(reserve_concept(s, "concept-" + str(i), 2) for i in range(5)),
        return_exceptions=True,
    )
    assert sum(not isinstance(r, Exception) for r in results) == 2
    with pytest.raises(ValueError):
        await reserve_concept(s, "concept-0", 2)


def test_personal_profile_requires_exact_current_target_employer():
    item = record()
    person = {
        **item["public_senior_people"][0],
        "role_source_url": "https://www.linkedin.com/in/jane-example",
    }
    for employer in ("OtherPay", "Fictional Payments Impostor Ltd"):
        assert (
            role_evidence(
                person,
                source_document(
                    html(
                        "Jane Example Chief People Officer at "
                        + employer
                        + ". Present."
                    )
                ),
                item,
            )
            is None
        )
    assert role_evidence(
        person,
        source_document(
            html("Jane Example Chief People Officer at Fictional Payments. Present.")
        ),
        item,
    )


def test_recent_page_cannot_refresh_old_financing():
    item = record()
    q = "Fictional Payments raised $20 million in equity funding in 2025."
    r = validate_funding(
        item,
        {"quotes": [q], "announcement_date": DAY, "funding_type": "equity"},
        source_document(html(q)),
        "https://fictional.example/news",
    )
    assert r["strength"] == "held"


def test_instrument_uses_target_financing_not_investor_biography():
    item = record()
    quotes = [
        "Fictional Payments secured a $50 million warehouse facility.",
        "Investor Capital is a private equity and debt investment firm.",
    ]
    result = validate_funding(
        item,
        {
            "quotes": quotes,
            "announcement_date": DAY,
            "funding_type": "warehouse_facility",
        },
        source_document(html(" ".join(quotes))),
        "https://fictional.example/news",
    )
    assert (
        result["strength"] == "growth_context"
        and result["funding_type"] == "warehouse_facility"
    )
    assert result["quotes"] == quotes[:1]


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "missing_origin",
        "foreign_issuer",
        "foreign_actor",
        "spoof_origin",
        "old_date",
    ],
)
def test_exact_wire_syndication_certificate(fault):
    from harvey.funding_intake import funding_document

    item = record()
    published = DAY if fault != "old_date" else "2025-01-01"
    quote = (
        QUOTE
        if fault != "foreign_actor"
        else "OtherPay raised $28 million in combined equity and debt financing."
    )
    issuer = "OtherPay" if fault == "foreign_issuer" else item["name"]
    origin = (
        "https://www.businesswire.com/news/home/"
        + published.replace("-", "")
        + "123456/en/"
    )
    if fault == "spoof_origin":
        origin = origin.replace("businesswire.com", "businesswire.com.evil.example")
    anchor = (
        ""
        if fault == "missing_origin"
        else '<a href="' + origin + '">Original release</a>'
    )
    document = f'<title>Financing</title><meta property="article:published_time" content="{published}"><article>By: {issuer} via Business Wire {quote}{anchor}</article>'
    result = validate_funding(
        item,
        {
            "quotes": [quote],
            "announcement_date": published,
            "funding_type": "mixed_equity_debt",
        },
        funding_document(document),
        "https://markets.financialcontent.com/stocks/article/bizwire-fictional",
    )
    if not fault:
        assert result["strength"] == "growth_context" and result["issuer_syndication"][
            "original_release_urls"
        ] == [origin]
    else:
        assert result is None or result["strength"] == "held"


def test_explicit_target_series_round_is_equity_financing():
    item = record()
    quote = (
        "Fictional Payments Raises $150 Million Series D at a $2.3 Billion Valuation"
    )
    result = validate_funding(
        item,
        {"quotes": [quote], "announcement_date": DAY, "funding_type": "equity"},
        source_document(html(quote)),
        "https://fictional.example/news",
    )
    assert result["strength"] == "growth_context" and result["funding_type"] == "equity"


def test_target_appositive_financing_is_not_investor_activity():
    item = record()
    quote = "Fictional Payments, Europe's leading Pay by Bank network, today announced a $27 million investment led by CDP Venture Capital"
    good = validate_funding(
        item,
        {
            "quotes": [quote],
            "announcement_date": DAY,
            "funding_type": "unknown_instrument",
        },
        source_document(html(quote)),
        "https://fictional.example/news",
    )
    assert (
        good["strength"] == "growth_context"
        and good["funding_type"] == "unknown_instrument"
    )
    foreign = (
        "Fictional Payments, a payments company, announced an investment in OtherPay."
    )
    assert (
        validate_funding(
            item,
            {"quotes": [foreign], "announcement_date": DAY},
            source_document(html(foreign)),
            "https://fictional.example/news",
        )
        is None
    )


def test_unique_source_publication_and_canonical_unknown_instrument():
    quote = "Fictional Payments announced a $27 million investment led by CDP Venture Capital."
    item = record()
    candidate = {"quotes": [quote], "announcement_date": None, "funding_type": "equity"}
    r = validate_funding(
        item, candidate, source_document(html(quote)), "https://fictional.example/news"
    )
    assert (
        r["strength"] == "growth_context" and r["funding_type"] == "unknown_instrument"
    )
    assert r["announcement_date"] == DAY and r["date_basis"] == "source_publication"
    assert (
        r["event_date"] is None
        and r["effective_date"] is None
        and r["ai_funding_type"] == "equity"
    )
    conflicting = source_document(html(quote))
    conflicting["published_dates"] = [DAY, "2020-01-01"]
    assert (
        validate_funding(
            item, candidate, conflicting, "https://fictional.example/news"
        )["strength"]
        == "held"
    )
    old = quote + " In 2025."
    assert (
        validate_funding(
            item,
            {**candidate, "quotes": [old]},
            source_document(html(old)),
            "https://fictional.example/news",
        )["strength"]
        == "held"
    )


@pytest.mark.parametrize(
    "fault",
    ["", "foreign_website", "body_mention_only", "foreign_name", "spoof_destination"],
)
def test_linkedin_official_website_identity_not_slug_or_body(fault):
    from urllib.parse import quote

    from harvey.funding_intake import size_source_identity

    item = record()
    destination = (
        "https://fictional.example/"
        if fault not in ("foreign_website", "spoof_destination")
        else "https://other.example/"
        if fault == "foreign_website"
        else "https://fictional.example.evil.invalid/"
    )
    title = "Other Company" if fault == "foreign_name" else item["name"]
    field = (
        '<div data-test-id="about-us__website"><dt>Website</dt><dd><a href="https://www.linkedin.com/redir/redirect?url='
        + quote(destination, safe="")
        + '">'
        + destination
        + "</a></dd></div>"
    )
    if fault == "body_mention_only":
        field = "<p>Customer website https://fictional.example</p>"
    html = "<title>" + title + " | LinkedIn</title>" + field
    result = size_source_identity(
        item, "https://www.linkedin.com/company/completely-different-legal-slug/", html
    )
    assert bool(result) == (not fault)


@pytest.mark.parametrize(
    "website,accepted",
    [
        ("http://fictional.example", True),
        ("http://fictional.example.evil.invalid", False),
        ("http://evil@fictional.example", False),
    ],
)
def test_http_website_is_identifier_only_without_userinfo(website, accepted):
    from harvey.funding_intake import size_source_identity

    document = (
        '<title>Fictional Payments | LinkedIn</title><div data-test-id="about-us__website"><dt>Website</dt><dd><a href="'
        + website
        + '">'
        + website
        + "</a></dd></div>"
    )
    assert (
        bool(
            size_source_identity(
                record(), "https://www.linkedin.com/company/legal-slug", document
            )
        )
        is accepted
    )


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "foreign_employer",
        "multiple_orgs",
        "product_role",
        "wrong_profile",
        "foreign_person",
        "past_people",
    ],
)
def test_current_primary_profile_role_stays_in_its_employment_block(fault):
    from harvey.funding_intake import profile_document

    item = record()
    person = {
        "name": "Jane Example",
        "title": "Chief of Staff & VP People",
        "role_source_url": "https://ro.linkedin.com/in/jane-example",
    }
    node = {
        "@type": "Person",
        "name": "Jane Example",
        "url": person["role_source_url"],
        "jobTitle": ["Chief of Staff", "VP of People"],
        "worksFor": [
            {
                "@type": "Organization",
                "name": item["name"],
                "member": {"@type": "OrganizationRole", "startDate": "2022-12"},
            }
        ],
    }
    if fault == "foreign_employer":
        node["worksFor"][0]["name"] = "OtherPay"
    if fault == "multiple_orgs":
        node["worksFor"].append({"@type": "Organization", "name": "OtherPay"})
    if fault == "product_role":
        node["jobTitle"] = ["Chief Product Officer"]
    if fault == "wrong_profile":
        node["url"] = "https://ro.linkedin.com/in/other-person"
    if fault == "foreign_person":
        node["name"] = "Other Person"
    marker = (
        "dec. 2022 - Prezent 3 ani"
        if fault != "past_people"
        else "dec. 2022 - dec. 2024 2 ani"
    )
    document = (
        '<title>Jane Example - Chief of Staff | LinkedIn</title><link rel="canonical" href="'
        + person["role_source_url"]
        + '"><script type="application/ld+json">'
        + json.dumps(node)
        + "</script><article>Jane Example\n### Chief of Staff\n#### Fictional Payments\nian. 2026 - Prezent\n### VP of People\n#### [Fictional Payments](https://www.linkedin.com/company/fictional)\n"
        + marker
        + "</article>"
    )
    result = role_evidence(person, profile_document(document), item)
    assert bool(result) == (not fault)
    if result:
        assert result["title"] == "VP People" and "Prezent" in result["source_quote"]
