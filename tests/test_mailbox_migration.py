"""Offline upgrades exercise the actual unchanged baseline in a temp directory."""

import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from harvey.mail_migration import (
    migrate_local_state,
    require_migrated_default,
    ACTIVE_NAME,
    GUARD,
)
from harvey.state import StateManager

BASE = "4237f07f5873e270c362b43aec76e60fc4faa9cf"


def baseline_module(tmp_path):
    repo = Path(__file__).parent.parent
    found = subprocess.run(
        ["git", "show", BASE + ":harvey/state.py"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if found.returncode != 0:
        # A shallow clone or a download without history: the pre-mailbox
        # state.py these upgrade tests start from isn't there. CI fetches
        # full history (fetch-depth: 0), so it always runs them.
        pytest.skip("needs git history back to upstream " + BASE[:7])
    source = found.stdout
    path = tmp_path / "baseline_state.py"
    path.write_text(source)
    return path


def run_baseline(module, db_path):
    code = (
        "import runpy,asyncio; m=runpy.run_path("
        + repr(str(module))
        + '); asyncio.run(m["StateManager"]('
        + repr(str(db_path))
        + ").init_db())"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)}
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )


@pytest.mark.asyncio
async def test_offline_upgrade_preserves_data_and_old_binary_fails_closed(tmp_path):
    baseline = baseline_module(tmp_path)
    legacy = tmp_path / "harvey.db"
    first = run_baseline(baseline, legacy)
    assert first.returncode == 0, first.stderr
    with sqlite3.connect(legacy) as db:
        db.execute(
            "INSERT INTO prospects(id,email,status) VALUES('p','person@example.net','opted_out')"
        )
        db.execute("INSERT INTO processed_replies(reply_id) VALUES('original-id')")
        db.commit()
    with pytest.raises(RuntimeError, match="Offline"):
        require_migrated_default(tmp_path)
    result = await migrate_local_state(tmp_path)
    assert result["sending"] == "paused"
    assert legacy.read_bytes() == GUARD
    state = StateManager(str(tmp_path / ACTIVE_NAME))
    await state.init_db()
    assert (await state.get_prospect("p")).status == "opted_out"
    assert await state.is_reply_processed("original-id")
    assert await state.get_setting("sending_paused")
    assert not (await state.list_mailboxes())
    before = (tmp_path / ACTIVE_NAME).read_bytes()
    again = await migrate_local_state(tmp_path)
    assert again == result
    assert (tmp_path / ACTIVE_NAME).read_bytes() == before
    old = run_baseline(baseline, legacy)
    assert old.returncode != 0 and "not a database" in old.stderr


@pytest.mark.asyncio
async def test_interrupted_guard_publication_recovers_without_losing_state(
    tmp_path, monkeypatch
):
    import harvey.mail_migration as migration

    baseline = baseline_module(tmp_path)
    assert run_baseline(baseline, tmp_path / "harvey.db").returncode == 0
    replace = migration.os.replace
    failed = [False]

    def interrupt(src, dst):
        if Path(dst) == tmp_path / "harvey.db" and not failed[0]:
            failed[0] = True
            raise OSError("simulated interruption before guard publication")
        return replace(src, dst)

    monkeypatch.setattr(migration.os, "replace", interrupt)
    with pytest.raises(OSError):
        await migrate_local_state(tmp_path)
    assert (tmp_path / "mailbox-migration.pending").exists()
    with pytest.raises(RuntimeError, match="incomplete"):
        require_migrated_default(tmp_path)
    monkeypatch.setattr(migration.os, "replace", replace)
    await migrate_local_state(tmp_path)
    require_migrated_default(tmp_path)
    assert not (tmp_path / "mailbox-migration.pending").exists()
    assert run_baseline(baseline, tmp_path / "harvey.db").returncode != 0


@pytest.mark.asyncio
async def test_unrecognized_legacy_file_is_never_replaced(tmp_path):
    path = tmp_path / "harvey.db"
    path.write_bytes(b"Unrecognized state which must be preserved")
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="Unrecognized"):
        await migrate_local_state(tmp_path)
    assert path.read_bytes() == original


def test_new_default_install_also_blocks_legacy_binary(tmp_path):
    baseline = baseline_module(tmp_path)
    require_migrated_default(tmp_path)
    assert (tmp_path / "harvey.db").read_bytes() == GUARD
    assert run_baseline(baseline, tmp_path / "harvey.db").returncode != 0


@pytest.mark.asyncio
async def test_actual_mid_backup_interruption_recovers_complete_original(
    tmp_path, monkeypatch
):
    import json
    import harvey.mail_migration as migration

    baseline = baseline_module(tmp_path)
    legacy = tmp_path / "harvey.db"
    assert run_baseline(baseline, legacy).returncode == 0
    original_connect = sqlite3.connect
    with original_connect(legacy) as db:
        db.execute(
            "INSERT INTO prospects(id,email,status) VALUES('retained','person@example.test','opted_out')"
        )
        db.execute("INSERT INTO processed_replies(reply_id) VALUES('retained-reply')")
        db.execute(
            "INSERT INTO conversations(id,prospect_id,thread_json,status) VALUES('history','retained','[]','closed')"
        )
        db.commit()
    progress = []

    class InterruptedBackup(sqlite3.Connection):
        def backup(self, target, **kwargs):
            def interrupt(status, remaining, total):
                progress.append((remaining, total))
                if remaining:
                    raise OSError("interrupted actual SQLite backup before completion")

            return super().backup(target, pages=1, progress=interrupt)

    def connect(path, *args, **kwargs):
        if Path(path) == legacy:
            kwargs["factory"] = InterruptedBackup
        return original_connect(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(migration.sqlite3, "connect", connect)
        with pytest.raises(OSError):
            await migrate_local_state(tmp_path)
    assert progress and progress[0][0] > 0
    assert (tmp_path / "mailbox-migration.pending").exists()
    archive = tmp_path / "mailbox-migration-backup"
    assert list(archive.glob(".snapshot-*.partial.db"))
    assert not (archive / "snapshot-ready.json").exists()
    assert not (archive / "harvey.db").exists()
    with original_connect(legacy) as db:
        assert (
            db.execute("SELECT status FROM prospects WHERE id='retained'").fetchone()[0]
            == "opted_out"
        )
    await migrate_local_state(tmp_path)
    with original_connect(tmp_path / ACTIVE_NAME) as db:
        assert (
            db.execute("SELECT status FROM prospects WHERE id='retained'").fetchone()[0]
            == "opted_out"
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM processed_replies WHERE reply_id='retained-reply'"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM conversations WHERE id='history'"
            ).fetchone()[0]
            == 1
        )
    ready = json.loads((archive / "snapshot-ready.json").read_text())
    assert (
        ready["logical_sha256"] == ready["source_logical_sha256"] and ready["bytes"] > 0
    )
    assert legacy.read_bytes() == GUARD


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_snapshot", [b"", b"SQLite format 3\x00" + b"not a complete snapshot"]
)
async def test_unready_archive_is_rebuilt_from_original_before_guard(
    tmp_path, bad_snapshot
):
    baseline = baseline_module(tmp_path)
    legacy = tmp_path / "harvey.db"
    assert run_baseline(baseline, legacy).returncode == 0
    with sqlite3.connect(legacy) as db:
        db.execute(
            "INSERT INTO prospects(id,email,status) VALUES('retained','person@example.test','opted_out')"
        )
        db.commit()
    archive = tmp_path / "mailbox-migration-backup"
    archive.mkdir()
    (archive / "harvey.db").write_bytes(bad_snapshot)
    await migrate_local_state(tmp_path)
    with sqlite3.connect(tmp_path / ACTIVE_NAME) as db:
        assert (
            db.execute("SELECT status FROM prospects WHERE id='retained'").fetchone()[0]
            == "opted_out"
        )


@pytest.mark.asyncio
async def test_no_guard_replacement_without_validated_snapshot_or_original(tmp_path):
    from harvey.private_files import write_private_json

    legacy = tmp_path / "harvey.db"
    legacy.write_bytes(GUARD)
    archive = tmp_path / "mailbox-migration-backup"
    archive.mkdir()
    (archive / "harvey.db").write_bytes(b"")
    write_private_json(
        tmp_path / "mailbox-migration.pending",
        {"version": 2, "migration_id": "incomplete", "source_kind": "legacy"},
    )
    with pytest.raises(RuntimeError, match="No validated snapshot"):
        await migrate_local_state(tmp_path)
    assert not (tmp_path / ACTIVE_NAME).exists()
    assert (tmp_path / "mailbox-migration.pending").exists()


@pytest.mark.asyncio
async def test_mixed_provider_sender_binding_retains_review_evidence(tmp_path):
    from harvey.config import load_config, EnvConfig
    import json

    legacy = tmp_path / "harvey.db"
    baseline = baseline_module(tmp_path)
    assert run_baseline(baseline, legacy).returncode == 0
    with sqlite3.connect(legacy) as db:
        for suffix, provider in [("gmail", "gmail"), ("smtp", "smtp"), ("unknown", "")]:
            db.execute(
                "INSERT INTO prospects(id,email,status) VALUES(?,?,'queued')",
                (suffix, suffix + "@example.test"),
            )
            db.execute(
                "INSERT INTO conversations(id,prospect_id,campaign_id,channel,thread_json,status) VALUES(?,?,?,'email','[]','open')",
                ("convo-" + suffix, suffix, "campaign"),
            )
            db.execute(
                "INSERT INTO outbox(id,campaign_id,prospect_id,conversation_id,step,kind,to_email,subject,body,status,provider,approved_by) VALUES(?,?,?,?,1,'sequence',?,'Example','Example','approved',?,'human')",
                (
                    "row-" + suffix,
                    "campaign",
                    suffix,
                    "convo-" + suffix,
                    suffix + "@example.test",
                    provider,
                ),
            )
        db.commit()
    config = load_config(str(Path(__file__).parent.parent / "harvey.yaml"))
    config.persona.email = "legacy@example.test"
    config.channels.email.provider = "gmail"
    await migrate_local_state(tmp_path, config, EnvConfig())
    with sqlite3.connect(tmp_path / ACTIVE_NAME) as db:
        mailbox_id = db.execute("SELECT id FROM mailboxes").fetchone()[0]
        assert db.execute(
            "SELECT mailbox_id,status,approved_by FROM outbox WHERE id='row-gmail'"
        ).fetchone() == (mailbox_id, "approved", "human")
        for suffix in ("smtp", "unknown"):
            assert db.execute(
                "SELECT mailbox_id,status,approved_by FROM outbox WHERE id=?",
                ("row-" + suffix,),
            ).fetchone() == ("", "pending_review", "")
            assert db.execute(
                "SELECT mailbox_id FROM conversations WHERE id=?", ("convo-" + suffix,)
            ).fetchone() == ("",)
            evidence = json.loads(
                db.execute(
                    "SELECT value FROM settings WHERE key=?",
                    ("legacy_sender_review:row-" + suffix,),
                ).fetchone()[0]
            )
            assert (
                evidence["status"] == "approved" and evidence["approved_by"] == "human"
            )
        assert db.execute(
            "SELECT mailbox_id FROM conversations WHERE id='convo-gmail'"
        ).fetchone() == (mailbox_id,)
