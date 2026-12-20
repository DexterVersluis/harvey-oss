"""Native review action changes no credits, people or sending state."""

import asyncio
import json
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import harvey.dashboard as dash
from harvey.models.company import Company
from harvey.models.prospect import Prospect
from harvey.state import StateManager
from tests.test_dashboard_live_status import (
    client as dashboard_client,  # noqa: F401
    env as dashboard_env,  # noqa: F401
)  # noqa: F401


@pytest.fixture(name="env")
def own_env(request):
    return request.getfixturevalue("dashboard_env")


@pytest.fixture(name="client")
def own_client(request):
    return request.getfixturevalue("dashboard_client")


@pytest.fixture
def company(env, monkeypatch):
    monkeypatch.setattr(
        dash,
        "_mailbox_config",
        lambda: SimpleNamespace(
            icp=SimpleNamespace(
                company_size="150-1500 employees", geography=["United Kingdom"]
            )
        ),
    )

    async def setup():
        s = StateManager(str(env["db"]))
        c = Company(
            name="Fictional Payments",
            domain="fresh.example.net",
            industry="Payments",
            source_url="https://fresh.example.net/careers",
        )
        await s.add_company(c)
        await s.set_setting(
            "context:relationship_holds",
            json.dumps(
                {
                    "reviewed": True,
                    "domains": ["held.example.net"],
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
        )
        return c

    return asyncio.run(setup())


def body():
    return {
        "domain": "fresh.example.net",
        "headcount": "201–500",
        "company_country": "UK",
        "source_urls": ["https://fresh.example.net/careers"],
        "confirm_review": True,
    }


def post(client, company, data=None):
    return client.post(
        "/api/companies/" + company.id + "/people-review",
        json=body() if data is None else data,
    )


def test_authenticated_review_is_idempotent_and_same_scout_gate(client, env, company):
    first = post(client, company)
    assert first.status_code == 200
    record = first.json()["review"]
    assert (
        record["headcount_evidence"] == "201–500" and record["company_country"] == "GB"
    )
    assert record["approved"] and record["relationships_screened"]
    assert post(client, company).json()["review"] == record

    async def check():
        s = StateManager(str(env["db"]))
        assert (
            json.loads(await s.get_setting("context:qualified:" + company.id)) == record
        )
        assert await s.get_setting("context:credits:total") == ""
        assert not await s.get_contacts_for_company(company.id)
        assert not await s.get_outbox()

    asyncio.run(check())
    assert (
        client.get("/api/companies/" + company.id + "/people-review").json()["review"]
        == record
    )
    with TestClient(dash.app, base_url="http://127.0.0.1:5555") as locked:
        assert (
            locked.post(
                "/api/companies/" + company.id + "/people-review", json=body()
            ).status_code
            == 401
        )


@pytest.mark.parametrize(
    "patch",
    [
        {"domain": "different.example.net"},
        {"headcount": "10–20"},
        {"headcount": True},
        {"headcount": "300–200"},
        {"headcount": "not known"},
        {"company_country": "ZZ"},
        {"confirm_review": False},
        {"source_urls": []},
        {"source_urls": ["https://external.example.org/article"]},
        {"source_urls": ["http://fresh.example.net/careers"]},
        {"source_urls": ["https://user:fictional-secret@fresh.example.net/careers"]},
        {"source_urls": ["https://127.0.0.1/evidence"]},
    ],
)
def test_invalid_review_never_sets_gate(client, env, company, patch):
    data = body()
    data.update(patch)
    r = post(client, company, data)
    assert r.status_code == 409 and "fictional-secret" not in r.text

    async def check():
        assert not await StateManager(str(env["db"])).get_setting(
            "context:qualified:" + company.id
        )

    asyncio.run(check())


@pytest.mark.parametrize(
    "kind", ["missing", "stale", "held", "subdomain", "optout", "replied"]
)
def test_relationship_and_reply_holds_cannot_be_overridden(client, env, company, kind):
    async def setup():
        s = StateManager(str(env["db"]))
        if kind == "missing":
            await s.delete_setting("context:relationship_holds")
        elif kind in ("stale", "held", "subdomain"):
            domains = [
                "fresh.example.net"
                if kind == "held"
                else "example.net"
                if kind == "subdomain"
                else "held.example.net"
            ]
            await s.set_setting(
                "context:relationship_holds",
                json.dumps(
                    {
                        "reviewed": True,
                        "domains": domains,
                        "observed_at": (
                            datetime.now(timezone.utc)
                            - timedelta(days=31 if kind == "stale" else 0)
                        ).isoformat(),
                    }
                ),
            )
        else:
            await s.add_prospect(
                Prospect(
                    first_name="Example",
                    last_name="Person",
                    title="Head of People",
                    email="person@fresh.example.net",
                    status="opted_out" if kind == "optout" else "replied",
                )
            )

    asyncio.run(setup())
    assert post(client, company).status_code == 409


def test_transparent_estimate_allowed_and_nonexistent_company_not_approved(
    client, company
):
    data = body()
    data["headcount"] = "243 (estimate)"
    assert (
        post(client, company, data).json()["review"]["headcount_evidence"]
        == "243 (estimate)"
    )
    assert (
        client.post("/api/companies/not-found/people-review", json=body()).status_code
        == 404
    )
