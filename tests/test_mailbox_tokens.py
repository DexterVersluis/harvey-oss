"""Private token paths and rotating refresh credentials never cross accounts."""

import asyncio
from pathlib import Path
import stat

import pytest
from harvey.private_files import (
    write_private_json,
    read_private_json,
    token_refresh_lock,
)
from harvey.integrations.gmail import _load_token as gmail_token
from harvey.integrations.microsoft import _load_token as microsoft_token


def test_private_atomic_token_files_and_wrong_permissions(tmp_path):
    a, b = tmp_path / "a/token.json", tmp_path / "b/token.json"
    write_private_json(a, {"refresh_token": "fictional-a"})
    write_private_json(b, {"refresh_token": "fictional-b"})
    assert gmail_token(a)["refresh_token"] == "fictional-a"
    assert microsoft_token(b)["refresh_token"] == "fictional-b"
    write_private_json(a, {"refresh_token": "fictional-rotated-a"})
    assert read_private_json(b)["refresh_token"] == "fictional-b"
    assert stat.S_IMODE(a.stat().st_mode) == 0o600
    a.chmod(0o644)
    assert gmail_token(a) is None
    a.chmod(0o600)
    link = tmp_path / "linked.json"
    link.symlink_to(a)
    assert gmail_token(link) is None
    with pytest.raises(ValueError):
        write_private_json(link, {"refresh_token": "no"})


@pytest.mark.asyncio
async def test_refresh_serializes_same_account_without_blocking_other_accounts(
    tmp_path,
):
    active = set()
    events = []

    async def refresh(name, account):
        async with token_refresh_lock(tmp_path / account / "token.json"):
            assert account not in active
            active.add(account)
            events.append((name, "start"))
            await asyncio.sleep(0.02)
            active.remove(account)
            events.append((name, "end"))

    await asyncio.gather(
        refresh("first", "a"), refresh("second", "a"), refresh("third", "b")
    )
    assert events.index(("first", "end")) < events.index(("second", "start"))
    assert events.index(("third", "start")) < events.index(("second", "start"))


@pytest.mark.asyncio
async def test_rotating_refresh_tokens_are_serialized_between_provider_instances(
    tmp_path,
):
    import httpx
    from harvey.config import load_config, EnvConfig
    from harvey.integrations.microsoft import MicrosoftProvider

    config = load_config(str(Path(__file__).parent.parent / "harvey.yaml"))
    token = tmp_path / "account/token.json"
    write_private_json(token, {"refresh_token": "fictional-original"})
    observed = []

    def respond(request):
        from urllib.parse import parse_qs

        refresh = parse_qs(request.content.decode())["refresh_token"][0]
        observed.append(refresh)
        return httpx.Response(
            200,
            json={
                "access_token": "fictional-access",
                "refresh_token": "fictional-rotated-" + str(len(observed)),
                "expires_in": 3600,
            },
        )

    transport = httpx.MockTransport(respond)
    env = EnvConfig(m365_client_id="fictional-client")
    a = MicrosoftProvider(config, env, transport, token_file=token)
    b = MicrosoftProvider(config, env, transport, token_file=token)
    await asyncio.gather(a._token(), b._token())
    assert observed == ["fictional-original", "fictional-rotated-1"]
    assert read_private_json(token)["refresh_token"] == "fictional-rotated-2"
