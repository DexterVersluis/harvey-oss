"""Local callback configuration uses fake listeners/browser/token exchange only."""

import io
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from unittest.mock import Mock

import httpx
import pytest

from harvey.config import EnvConfig
from harvey.integrations import microsoft
from harvey.mailboxes import MailboxService


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, 8766),
        ("", 8766),
        ("  ", 8766),
        (8766, 8766),
        (" 8769 ", 8769),
        (1024, 1024),
        (65535, 65535),
    ],
)
def test_valid_port(value, expected):
    assert microsoft.validate_loopback_port(value) == expected
    assert EnvConfig(m365_loopback_port=value).m365_loopback_port == expected


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        0,
        -1,
        1023,
        65536,
        8769.5,
        "nope",
        "http://localhost:8769",
        "8769/path",
        "１２３４",
        "8769.0",
    ],
)
def test_invalid_port_never_starts_oauth(value, monkeypatch):
    browser = Mock()
    monkeypatch.setattr(microsoft.webbrowser, "open", browser)
    with pytest.raises(ValueError, match="M365_LOOPBACK_PORT must be an integer"):
        microsoft.run_auth_flow("fictional-client", loopback_port=value)
    browser.assert_not_called()
    with pytest.raises(ValueError):
        EnvConfig(m365_loopback_port=value)


@pytest.mark.parametrize("port", [None, 8769])
def test_listener_authorization_and_token_redirect_are_identical(
    port, monkeypatch, tmp_path, capsys
):
    listeners = []
    captured = {}

    class Server:
        def __init__(self, address, handler):
            self.address, self.handler = address, handler
            self.shutdown = Mock()
            self.server_close = Mock()
            self.serve_forever = Mock()
            listeners.append(self)

    monkeypatch.setattr(microsoft, "_LoopbackServer", Server)
    monkeypatch.setattr(microsoft, "_LoopbackServerV6", Server)

    def browser(url):
        captured["authorization"] = parse_qs(urlparse(url).query)
        query = captured["authorization"]
        assert query["code_challenge_method"] == ["S256"]
        assert "offline_access" in query["scope"][0]
        handler = listeners[0].handler.__new__(listeners[0].handler)
        handler.send_response, handler.end_headers, handler.send_header = (
            Mock(),
            Mock(),
            Mock(),
        )
        handler.wfile = io.BytesIO()
        handler.path = "/?state=wrong&code=not-accepted"
        handler.do_GET()
        handler.send_response.assert_called_with(400)
        handler.path = "/?state=" + query["state"][0] + "&code=fictional-code"
        handler.do_GET()

    monkeypatch.setattr(microsoft.webbrowser, "open", browser)

    def post(url, *, data, timeout):
        captured["token"] = data
        assert url == microsoft._token_url("fictional-tenant")
        return httpx.Response(200, json={"refresh_token": "fictional-refresh"})

    monkeypatch.setattr(microsoft.httpx, "post", post)
    saved = []
    monkeypatch.setattr(
        microsoft, "_save_token", lambda data, path: saved.append((data, path))
    )
    kwargs = {} if port is None else {"loopback_port": port}
    assert microsoft.run_auth_flow(
        "fictional-client",
        "fictional-tenant",
        token_file=tmp_path / "token.json",
        quiet=True,
        **kwargs,
    )
    expected = 8766 if port is None else port
    assert [s.address for s in listeners] == [
        ("127.0.0.1", expected),
        ("::1", expected),
    ]
    assert captured["authorization"]["redirect_uri"] == [f"http://localhost:{expected}"]
    assert captured["token"]["redirect_uri"] == f"http://localhost:{expected}"
    assert captured["token"]["code"] == "fictional-code"
    assert (
        "code_verifier" in captured["token"]
        and "client_secret" not in captured["token"]
    )
    assert all(s.shutdown.called and s.server_close.called for s in listeners)
    assert saved[0][1] == tmp_path / "token.json"
    output = capsys.readouterr().out
    assert "fictional-refresh" not in output and "fictional-code" not in output
    assert "authorize?" not in output


def test_profile_override_and_inheritance(tmp_path, monkeypatch):
    service = MailboxService(
        SimpleNamespace(db_path=tmp_path / "test.db"),
        SimpleNamespace(),
        EnvConfig(m365_loopback_port=8769),
    )
    mailbox = {"provider": "microsoft", "auth_profile": "OUTLOOK_B"}
    monkeypatch.delenv("OUTLOOK_B_M365_LOOPBACK_PORT", raising=False)
    assert service._env(mailbox).m365_loopback_port == 8769
    monkeypatch.setenv("OUTLOOK_B_M365_LOOPBACK_PORT", "")
    assert service._env(mailbox).m365_loopback_port == 8769
    monkeypatch.setenv("OUTLOOK_B_M365_LOOPBACK_PORT", "8770")
    assert service._env(mailbox).m365_loopback_port == 8770
    assert service.env.m365_loopback_port == 8769
    monkeypatch.setenv("OUTLOOK_B_M365_LOOPBACK_PORT", "fictional-secret-invalid")
    with pytest.raises(ValueError) as exc:
        service._env(mailbox)
    assert "fictional-secret-invalid" not in str(exc.value)


def test_load_env_and_legacy_cli_pass_port(monkeypatch):
    from harvey import config, cli

    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("M365_LOOPBACK_PORT", "8769")
    assert config.load_env().m365_loopback_port == 8769
    monkeypatch.setenv("M365_LOOPBACK_PORT", "")
    assert config.load_env().m365_loopback_port == 8766
    monkeypatch.setattr(config, "load_env", lambda: EnvConfig(m365_loopback_port=8769))
    auth = Mock(return_value=True)
    monkeypatch.setattr(microsoft, "run_auth_flow", auth)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_microsoft(SimpleNamespace(microsoft_action="auth"))
    assert exc.value.code == 0
    auth.assert_called_once_with("", "", loopback_port=8769)


@pytest.mark.asyncio
async def test_shared_service_passes_profile_port(tmp_path, monkeypatch):
    from harvey.state import StateManager

    state = StateManager(str(tmp_path / "isolated.db"))
    await state.init_db()
    service = MailboxService(state, SimpleNamespace(), EnvConfig())
    mailbox = await service.create(
        provider="microsoft", email="owner@example.net", auth_profile="OUTLOOK_B"
    )
    monkeypatch.setenv("OUTLOOK_B_M365_LOOPBACK_PORT", "8769")
    auth = Mock(return_value=False)
    monkeypatch.setattr(microsoft, "run_auth_flow", auth)
    with pytest.raises(ValueError, match="sign-in did not complete"):
        await service.auth(mailbox["id"])
    assert auth.call_args.kwargs["loopback_port"] == 8769
    assert auth.call_args.kwargs["quiet"] is True


@pytest.mark.parametrize(
    "value",
    [
        "fictional-secret-invalid",
        "https://user:fictional-secret@remote.invalid/callback",
    ],
)
def test_shared_config_startup_errors_never_echo_inputs(value, monkeypatch, capsys):
    from harvey import config, cli

    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("M365_LOOPBACK_PORT", value)
    browser = Mock()
    monkeypatch.setattr(microsoft.webbrowser, "open", browser)
    for construct in (
        lambda: EnvConfig(m365_loopback_port=value),
        config.load_env,
        lambda: cli.cmd_microsoft(SimpleNamespace(microsoft_action="auth")),
    ):
        with pytest.raises(ValueError) as exc:
            construct()
        for rendered in (str(exc.value), repr(exc.value)):
            assert value not in rendered
            assert "fictional-secret" not in rendered
            assert "m365_loopback_port" in rendered
            assert "integer from 1024 to 65535" in rendered
    browser.assert_not_called()
    assert "fictional-secret" not in capsys.readouterr().out
