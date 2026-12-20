"""Isolated dashboard dependencies shared by mailbox API and browser tests.

The real router, SQLite state and dashboard guard run unchanged. Only external
OAuth/provider identity and network transports are replaced. No test accesses
the operator's config, database, token files, login or running dashboard.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import socket

import httpx
import pytest
import yaml

import harvey.config as config_module
import harvey.dashboard as dash
from harvey.config import EnvConfig, load_config
from harvey.mailboxes import MailboxService
from harvey.state import StateManager


@pytest.fixture
def isolated_dashboard(tmp_path, monkeypatch):
    root = tmp_path / "mailbox-dashboard"
    root.mkdir(mode=0o700)
    (root / "data").mkdir(mode=0o700)
    template = Path(__file__).resolve().parents[1] / "harvey.yaml"
    config_file = root / "harvey.yaml"
    data = yaml.safe_load(template.read_text())
    data["persona"]["email"] = "sender@example.test"
    data["persona"]["company"] = "Example Company"
    data["channels"]["email"]["provider"] = "gmail"
    data["channels"]["email"]["enabled"] = False
    config_file.write_text(yaml.safe_dump(data))
    (root / ".env").write_text("")
    db = root / "data" / "fixture.db"
    monkeypatch.setattr(dash, "PROJECT_ROOT", root)
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "CONFIG_FILE", config_file)
    monkeypatch.setattr(dash, "ENV_FILE", root / ".env")
    monkeypatch.setattr(dash, "PID_FILE", root / "data" / "harvey.pid")
    monkeypatch.setattr(dash, "LOG_FILE", root / "data" / "harvey.log")
    monkeypatch.setattr(dash, "_resolve_config_file", lambda: config_file)
    monkeypatch.setattr(dash, "_check_harvey_pid", lambda: None)
    monkeypatch.setattr(dash, "_quota_client_for", lambda *a, **kw: None)
    monkeypatch.setattr(config_module, "_find_config_file", lambda: str(config_file))
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    env = EnvConfig(gmail_client_id="fake-client", gmail_client_secret="fixture-only-secret",
                    m365_client_id="fake-client", m365_tenant_id="fake-tenant")
    monkeypatch.setattr(config_module, "load_env", lambda: env)
    monkeypatch.setattr(dash, "_mailbox_env", lambda: env)
    for name in list(__import__("os").environ):
        if name.startswith(("GMAIL_", "M365_", "SMTP_", "IMAP_", "LINKEDIN_",
                            "CLOUDFLARE_", "INSTANTLY_", "HUNTER_", "SERPER_")):
            monkeypatch.delenv(name)
    dash.token_store.configure(root / "data" / "dashboard-token")
    token = dash.token_store.get()
    state = StateManager(str(db))
    asyncio.run(state.init_db())
    asyncio.run(state.set_setting("sending_paused", "isolated browser acceptance"))

    # Only fake external identity responses: no OAuth credentials are minted.
    wrong_once = set()

    class FakeProvider:
        def __init__(self, mailbox):
            self.mailbox = mailbox
            self.config = SimpleNamespace(persona=SimpleNamespace(name=""))

        async def _request(self, method, path, **kwargs):
            m = self.mailbox
            address = m["email"]
            if address == "gmail-two@example.test" and address not in wrong_once:
                wrong_once.add(address)
                address = "wrong-identity@example.test"
            return {"emailAddress": address, "mail": address, "id": "subject:" + address}

        async def send_email(self, *args, **kwargs):
            raise AssertionError("Browser tests must never submit email")

    monkeypatch.setattr(MailboxService, "_provider", lambda self, m, token_file=None: FakeProvider(m))

    async def fake_auth(self, mailbox_id):
        identity = await self.identity(mailbox_id)
        m = await self.state.patch_mailbox(mailbox_id, {
            "verified": True, "provider_subject": identity["subject"],
            "connection_status": "connected",
        })
        return {"ok": True, "mailbox": m}

    monkeypatch.setattr(MailboxService, "auth", fake_auth)

    # Server-side HTTP cannot reach providers, models or paid services.
    original_send = httpx.AsyncClient.send

    async def local_send(self, request, *args, **kwargs):
        if request.url.host not in ("127.0.0.1", "localhost", "::1"):
            raise AssertionError("External HTTP transport denied in mailbox acceptance")
        return await original_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_send)
    original_connect = socket.socket.connect
    original_sendto = socket.socket.sendto

    def local_address(address):
        return not isinstance(address, tuple) or address[0] in ("127.0.0.1", "localhost", "::1")

    def local_connect(sock, address):
        if not local_address(address):
            raise AssertionError("External socket transport denied in mailbox acceptance")
        return original_connect(sock, address)

    def local_sendto(sock, payload, *args):
        if args and not local_address(args[-1]):
            raise AssertionError("External UDP/DNS denied in mailbox acceptance")
        return original_sendto(sock, payload, *args)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket.socket, "sendto", local_sendto)
    return {"root": root, "db": db, "token": token, "state": state,
            "config": load_config(str(config_file)), "env": env}


def run_fixture_async(coroutine):
    """Playwright sync owns its loop; run fixture DB work on a separate thread."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coroutine).result()


def confirm_fake_inbox_read(state, mailbox_id):
    """Explicit fake-provider precondition for safe disconnect, not live proof."""
    run_fixture_async(state.patch_mailbox(mailbox_id, {
        "last_read_at": datetime.now(timezone.utc).isoformat(), "last_read_error": "",
    }))
