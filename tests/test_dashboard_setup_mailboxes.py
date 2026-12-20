"""Setup reflects verified shared accounts, with legacy fallback and no false completion."""

import asyncio
from pathlib import Path

import pytest

from tests.test_dashboard_live_status import (
    client as dashboard_client,  # noqa: F401
    env as dashboard_env,  # noqa: F401
)


@pytest.fixture(name="env")
def isolated_env(request):
    return request.getfixturevalue("dashboard_env")


@pytest.fixture(name="client")
def isolated_client(request):
    return request.getfixturevalue("dashboard_client")


from harvey.mailboxes import MailboxService
from harvey.state import StateManager


def _provider(client):
    return next(
        c
        for c in client.get("/api/setup-status").json()["checks"]
        if c["id"] == "email_provider"
    )


def _account(env, number, *, verified=True, connected=True, token=True):
    async def add():
        state = StateManager(str(env["db"]))
        service = MailboxService(state, None, None)
        m = await service.create(
            provider="gmail" if number % 2 else "microsoft",
            email=f"sender{number}@example.net",
        )
        await state.patch_mailbox(
            m["id"],
            {
                "verified": verified,
                "connection_status": "connected" if connected else "disconnected",
            },
        )
        if token:
            path = service.token_path(m["id"])
            path.parent.mkdir(parents=True)
            path.write_text("{}", encoding="utf-8")

    asyncio.run(add())


def test_verified_shared_pool_replaces_legacy_default(client, env, monkeypatch):
    import harvey.dashboard as dash

    monkeypatch.setattr(dash, "_current_provider", lambda: "gmail")
    assert not _provider(client)["done"]
    for n in range(4):
        _account(env, n)
    step = _provider(client)
    assert step["done"] and step["label"] == "Shared mailboxes (4/4 connected)"
    assert not (Path(env["db"]).parent / "gmail_token.json").exists()


@pytest.mark.parametrize(
    "kwargs", [{"verified": False}, {"connected": False}, {"token": False}]
)
def test_unverified_disconnected_missing_token_never_complete(client, env, kwargs):
    _account(env, 0)
    _account(env, 1, **kwargs)
    step = _provider(client)
    assert not step["done"] and step["label"] == "Shared mailboxes (1/2 connected)"


def test_registry_failure_is_visible_not_legacy_success(client, monkeypatch):
    async def unavailable(self):
        raise RuntimeError("fictional database unavailable")

    monkeypatch.setattr(StateManager, "list_mailboxes", unavailable)
    step = _provider(client)
    assert not step["done"] and "unavailable" in step["label"]


@pytest.mark.parametrize("empty", ["", "''", '""', "'  '"])
def test_quoted_empty_verifier_is_still_required(client, monkeypatch, empty):
    import harvey.dashboard as dash

    keys = ("REOON_API_KEY", "ZEROBOUNCE_API_KEY", "HUNTER_API_KEY")
    dash.ENV_FILE.write_text(
        "\n".join(f"{key}={empty}" for key in keys), encoding="utf-8"
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    step = next(
        c
        for c in client.get("/api/setup-status").json()["checks"]
        if c["id"] == "verifier"
    )
    assert step["required"] and not step["done"]
