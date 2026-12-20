"""MM-01/09/11: real local account API persistence and inherited guard."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

import harvey.dashboard as dash
from tests.mailbox_dashboard_fixture import isolated_dashboard  # noqa: F401


@pytest.fixture
def mailbox_client(isolated_dashboard):
    with TestClient(dash.app, base_url="http://127.0.0.1:5555", headers={
        "Authorization": "Bearer " + isolated_dashboard["token"],
    }) as client:
        yield client


def test_four_mailboxes_persist_and_shared_pool_is_explicit(mailbox_client, isolated_dashboard):
    addresses = ["gmail-one@example.test", "gmail-two@example.test", "outlook-one@example.test", "outlook-two@example.test"]
    ids = []
    for i, address in enumerate(addresses):
        response = mailbox_client.post("/api/mailboxes", json={
            "provider": "gmail" if i < 2 else "microsoft", "email": address,
            "label": "Sender " + str(i + 1), "max_daily_sends": 10,
        })
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])
    data = mailbox_client.get("/api/mailboxes").json()
    assert len(set(ids)) == 4
    assert [m["email"] for m in data["mailboxes"]] == addresses
    assert data["routing"] == {"mode": "all_campaigns", "inbox_matching": True}
    assert data["global_daily_limit"] == 50
    assert "fixture-only-secret" not in str(data)
    assert len(asyncio.run(isolated_dashboard["state"].list_mailboxes())) == 4
    changed = mailbox_client.patch("/api/mailboxes/" + ids[0], json={"paused": True})
    assert changed.status_code == 200 and changed.json()["paused"] is True
    rows = mailbox_client.get("/api/mailboxes").json()["mailboxes"]
    assert rows[0]["paused"] is True and all(not m["paused"] for m in rows[1:])


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/mailboxes"), ("POST", "/api/mailboxes"),
    ("PATCH", "/api/mailboxes/" + "a" * 32),
    ("POST", "/api/mailboxes/" + "a" * 32 + "/test"),
    ("POST", "/api/mailboxes/" + "a" * 32 + "/auth"),
    ("POST", "/api/mailboxes/" + "a" * 32 + "/disconnect"),
])
def test_mailbox_routes_inherit_dashboard_authorization(isolated_dashboard, method, path):
    with TestClient(dash.app, base_url="http://127.0.0.1:5555") as client:
        assert client.request(method, path, json={}).status_code == 401
        r = client.request(method, path, json={}, headers={
            "Authorization": "Bearer " + isolated_dashboard["token"],
            "Origin": "https://attacker.example", "Sec-Fetch-Site": "cross-site",
        })
        assert r.status_code == 403
    assert not asyncio.run(isolated_dashboard["state"].list_mailboxes())


def test_unsafe_account_fields_are_rejected(mailbox_client):
    base = {"provider": "gmail", "email": "sender@example.test"}
    for field in ("token_file", "verified", "provider_subject", "client_secret"):
        response = mailbox_client.post("/api/mailboxes", json={**base, field: "forbidden"})
        assert response.status_code == 400
    m = mailbox_client.post("/api/mailboxes", json=base).json()
    response = mailbox_client.patch("/api/mailboxes/" + m["id"], json={"email": "other@example.test"})
    assert response.status_code == 400


def test_disconnected_or_unverified_paused_mailboxes_never_claim_monitoring():
    """Regression for the browser-discovered lifecycle label priority bug."""
    if not shutil.which("node"):
        pytest.skip("Node is required for the focused static UI regression")
    script = r"""
const fs = require('fs'), vm = require('vm');
const host = {innerHTML:''};
const context = vm.createContext({document:{getElementById:()=>host},
  escHtml:s=>String(s ?? ''), jsq:s=>JSON.stringify(s), formatDate:s=>s});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'), context);
const cases = JSON.parse(fs.readFileSync(0,'utf8'));
const results = cases.map(m => {
  context.fixture = m;
  vm.runInContext('_mailboxCatalog=[fixture];renderMailboxes()',context);
  return host.innerHTML;
});
process.stdout.write(JSON.stringify(results));
"""
    base = {"id": "a" * 32, "label": "Example", "email": "sender@example.test",
            "provider": "gmail", "max_daily_sends": 10, "last_read_error": ""}
    cases = [
        {**base, "enabled": False, "paused": True, "verified": True, "connection_status": "disconnected"},
        {**base, "enabled": True, "paused": True, "verified": False, "connection_status": "connecting"},
        {**base, "enabled": True, "paused": True, "verified": True, "connection_status": "connected"},
    ]
    result = subprocess.run(["node", "-e", script,
        str(Path(__file__).resolve().parents[1] / "harvey/web/mailboxes.js")],
        input=json.dumps(cases), capture_output=True, text=True, check=True)
    disconnected, unverified, paused = json.loads(result.stdout)
    assert "Not in sender pool" in disconnected
    assert "replies monitored" not in disconnected and "replies monitored" not in unverified
    assert "Connect to verify this sender" in unverified
    assert "Sending paused · replies monitored" in paused
