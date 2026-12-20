"""`harvey run --dry-run`: one cycle, and nothing leaves the machine."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from harvey import dry_run
from harvey.integrations.instantly import InstantlyClient
from harvey.integrations.mail_provider import MailProvider, SendResult


class Recorder(MailProvider):
    name = "recorder"

    def __init__(self):
        self.sent = []

    def is_configured(self):
        return True

    async def send_email(self, to_email, subject, body, thread_ref="", in_reply_to=""):
        self.sent.append(to_email)
        return SendResult(ok=True, message_id="<m@x>")

    async def get_replies(self, limit=50):
        return []

    async def test_connection(self):
        return True, "recorder"


@pytest.fixture
def dry(monkeypatch):
    monkeypatch.setenv(dry_run.ENV, "1")


@pytest.mark.asyncio
async def test_every_provider_refuses_to_send_in_a_dry_run(dry):
    p = Recorder()
    with pytest.raises(dry_run.DryRunBlocked):
        await p.send_email("person@example.com", "s", "b")
    assert p.sent == []


@pytest.mark.asyncio
async def test_providers_send_normally_outside_a_dry_run(monkeypatch):
    monkeypatch.delenv(dry_run.ENV, raising=False)
    p = Recorder()
    assert (await p.send_email("person@example.com", "s", "b")).ok
    assert p.sent == ["person@example.com"]


def test_the_real_providers_are_guarded():
    from harvey.integrations.gmail import GmailProvider
    from harvey.integrations.microsoft import MicrosoftProvider
    from harvey.integrations.smtp_mail import SmtpImapProvider

    for cls in (GmailProvider, MicrosoftProvider, SmtpImapProvider):
        assert getattr(cls.send_email, "_dry_run_guarded", False), cls


@pytest.mark.asyncio
async def test_sender_sees_a_hold_in_a_dry_run(dry, tmp_path):
    from harvey.agents.sender import Sender
    from harvey.config import EnvConfig
    from harvey.state import StateManager

    state = StateManager(str(tmp_path / "h.db"))
    await state.init_db()
    config = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
        enabled=True, provider="instantly", require_approval=True,
        max_daily_sends=50, send_to_risky=False)))
    sender = Sender(None, state, config, EnvConfig())
    assert await sender._sending_hold() == dry_run.REASON
    # The database kill switch is not touched.
    assert not await state.get_setting("sending_paused")


@pytest.mark.asyncio
async def test_instantly_writes_are_skipped_in_a_dry_run(dry, monkeypatch):
    client = InstantlyClient("fictional-key")

    def no_network(*a, **kw):
        raise AssertionError("network used in a dry run")

    monkeypatch.setattr("httpx.AsyncClient", no_network)
    assert await client.activate_campaign("c1") is None


@pytest.mark.asyncio
async def test_heartbeat_stops_where_it_would_sleep(dry):
    from harvey.main import _interruptible_sleep

    stop = asyncio.Event()
    assert await _interruptible_sleep(900, stop) is True
    assert stop.is_set()


def test_cli_flag_turns_the_dry_run_on(monkeypatch):
    from harvey import cli

    # setenv records the original state, so the flag can't leak to other tests.
    monkeypatch.setenv(dry_run.ENV, "")
    seen = {}
    monkeypatch.setattr("harvey.main.main",
                        lambda send_only_mode=False: seen.setdefault("on", dry_run.active()))
    monkeypatch.setattr(sys, "argv", ["harvey", "run", "--dry-run"])
    cli.main()
    assert seen["on"] is True
