"""Explicit offline upgrade to mailbox-aware state with a legacy-path guard."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import hashlib
import uuid
from contextlib import closing

from harvey.private_files import write_private_json, read_private_json

ACTIVE_NAME = "harvey-mailboxes-v1.db"
LEGACY_NAME = "harvey.db"
GUARD = b"Harvey mailbox state moved. Use the current Harvey version; do not remove this guard.\n"


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _durable_json(path, value):
    write_private_json(path, value)
    _sync_directory(path.parent)


def _file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _logical_digest(connection):
    check = connection.execute("PRAGMA integrity_check").fetchall()
    if check != [("ok",)]:
        raise RuntimeError("SQLite snapshot integrity check failed")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    digest = hashlib.sha256(str(version).encode("ascii"))
    for line in connection.iterdump():
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _inspect_database(path):
    # A complete, nonempty SQLite file is required. SQLite would otherwise
    # accept an empty file as a valid new database during integrity_check.
    with open(path, "rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise RuntimeError("Snapshot is not a completed SQLite database")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA query_only=ON")
        logical = _logical_digest(connection)
    return {
        "sha256": _file_digest(path),
        "logical_sha256": logical,
        "bytes": path.stat().st_size,
    }


def _validated_snapshot(backup, ready_path, migration_id):
    try:
        ready = read_private_json(ready_path)
        if ready.get("version") != 1 or ready.get("migration_id") != migration_id:
            return None
        actual = _inspect_database(backup)
        if any(actual[key] != ready.get(key) for key in actual):
            return None
        if actual["logical_sha256"] != ready.get("source_logical_sha256"):
            return None
        return ready
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        return None


def _publish_snapshot(legacy, backup, ready_path, migration_id, source_kind):
    # The final archive name is never a work-in-progress SQLite destination.
    # Missing readiness evidence requires rebuilding from the intact original.
    stage = backup.with_name(
        ".snapshot-" + migration_id + "-" + uuid.uuid4().hex + ".partial.db"
    )
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    if source_kind == "legacy":
        with (
            closing(sqlite3.connect(legacy)) as source,
            closing(sqlite3.connect(stage)) as destination,
        ):
            source.execute("PRAGMA query_only=ON")
            before = _logical_digest(source)
            source.backup(destination)
            destination.commit()
            if _logical_digest(source) != before:
                raise RuntimeError(
                    "Original state changed during backup; stop all writers and retry"
                )
        actual = _inspect_database(stage)
        if actual["logical_sha256"] != before:
            raise RuntimeError("Snapshot does not contain the complete original state")
    else:
        with closing(sqlite3.connect(stage)) as destination:
            destination.execute("PRAGMA user_version=0")
            destination.commit()
        actual = _inspect_database(stage)
        before = actual["logical_sha256"]
    with open(stage, "rb") as stream:
        os.fsync(stream.fileno())
    os.replace(stage, backup)
    _sync_directory(backup.parent)
    ready = {
        "version": 1,
        "migration_id": migration_id,
        "source_kind": source_kind,
        "source_logical_sha256": before,
        **actual,
    }
    _durable_json(ready_path, ready)
    return ready


def require_migrated_default(data_dir):
    data_dir = Path(data_dir)
    pending = data_dir / "mailbox-migration.pending"
    legacy = data_dir / LEGACY_NAME
    if pending.exists():
        raise RuntimeError(
            "Mailbox migration is incomplete. Run harvey mailboxes migrate with Harvey stopped."
        )
    if legacy.exists():
        with open(legacy, "rb") as f:
            header = f.read(128)
        if header[:16] == b"SQLite format 3\x00":
            raise RuntimeError(
                "Offline mailbox upgrade required. Stop Harvey, then run harvey mailboxes migrate."
            )
        if header != GUARD:
            raise RuntimeError(
                "Legacy state is not a recognized database or guard; preserve it and reconcile before starting."
            )
    else:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(legacy, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return require_migrated_default(data_dir)
        with os.fdopen(fd, "wb") as f:
            f.write(GUARD)
            f.flush()
            os.fsync(f.fileno())


async def migrate_local_state(data_dir, config=None, env=None):
    """Caller must stop writers. Never discovers or sends mail."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    active = data_dir / ACTIVE_NAME
    legacy = data_dir / LEGACY_NAME
    pending = data_dir / "mailbox-migration.pending"
    receipt = data_dir / "mailbox-migration.json"
    if legacy.exists():
        with open(legacy, "rb") as f:
            header = f.read(128)
        if header[:16] != b"SQLite format 3\x00" and header != GUARD:
            raise RuntimeError(
                "Unrecognized legacy state; preserve it and reconcile before upgrading."
            )
    if (
        receipt.exists()
        and active.exists()
        and legacy.exists()
        and legacy.read_bytes() == GUARD
        and not pending.exists()
    ):
        return json.loads(receipt.read_text(encoding="utf-8"))
    import fcntl

    fd = os.open(data_dir / "mailbox-migration.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        archive = data_dir / "mailbox-migration-backup"
        fresh = (
            not pending.exists()
            and not active.exists()
            and not archive.exists()
            and (not legacy.exists() or legacy.read_bytes() == GUARD)
        )
        archive.mkdir(exist_ok=True, mode=0o700)
        backup = archive / LEGACY_NAME
        ready_path = archive / "snapshot-ready.json"
        target_proof = archive / "active-ready.json"
        stage = data_dir / ".mailbox-migration-stage.db"
        if not pending.exists():
            if active.exists():
                raise RuntimeError(
                    "Active mailbox database already exists without a migration receipt; reconcile before upgrade."
                )
            progress = {
                "version": 2,
                "migration_id": uuid.uuid4().hex,
                "source_kind": "fresh" if fresh else "legacy",
                "active": ACTIVE_NAME,
                "backup": "mailbox-migration-backup/" + LEGACY_NAME,
            }
            _durable_json(pending, progress)
        else:
            progress = read_private_json(pending)
            if not progress.get("migration_id"):
                # Upgrade an interrupted older attempt only while its original
                # remains available. Its archive existence proves nothing.
                if (
                    not legacy.exists()
                    or legacy.read_bytes()[:16] != b"SQLite format 3\x00"
                ):
                    raise RuntimeError(
                        "No validated snapshot or intact original; preserve state for recovery"
                    )
                progress.update(
                    version=2, migration_id=uuid.uuid4().hex, source_kind="legacy"
                )
                _durable_json(pending, progress)
        migration_id = progress["migration_id"]
        source_kind = progress.get("source_kind")
        if source_kind not in ("legacy", "fresh"):
            raise RuntimeError(
                "Migration source identity is incomplete; preserve state for recovery"
            )
        ready = _validated_snapshot(backup, ready_path, migration_id)
        if ready is not None and ready.get("source_kind") != source_kind:
            ready = None
        original_available = (
            legacy.exists() and legacy.read_bytes()[:16] == b"SQLite format 3\x00"
        )
        if source_kind == "fresh" and original_available:
            raise RuntimeError(
                "Original state appeared during fresh initialization; preserve it for recovery"
            )
        if ready is None:
            if source_kind == "legacy" and not original_available:
                raise RuntimeError(
                    "No validated snapshot or intact original; preserve state for recovery"
                )
            if active.exists():
                raise RuntimeError(
                    "An unverified active candidate exists; preserve it and reconcile before retry"
                )
            ready = _publish_snapshot(
                legacy, backup, ready_path, migration_id, source_kind
            )
        if source_kind == "legacy" and original_available:
            if (
                _inspect_database(legacy)["logical_sha256"]
                != ready["source_logical_sha256"]
            ):
                raise RuntimeError(
                    "Original state changed after backup; preserve state and reconcile before retry"
                )
        if active.exists():
            try:
                proof = read_private_json(target_proof)
                actual = _inspect_database(active)
            except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
                raise RuntimeError(
                    "Active migration candidate is not validated; preserve state for recovery"
                ) from exc
            if (
                proof.get("migration_id") != migration_id
                or proof.get("snapshot_sha256") != ready["sha256"]
                or any(actual[key] != proof.get(key) for key in actual)
            ):
                raise RuntimeError(
                    "Active migration candidate changed; preserve state for recovery"
                )
        if not active.exists():
            for owned in (stage, Path(str(stage) + "-wal"), Path(str(stage) + "-shm")):
                if owned.is_symlink():
                    raise RuntimeError("Migration stage must not be a symbolic link")
                owned.unlink(missing_ok=True)
            fd_stage = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd_stage)
            shutil.copyfile(backup, stage)
            stage.chmod(0o600)
            from harvey.state import StateManager

            state = StateManager(str(stage))
            await state.init_db()
            migrated = 0
            if (
                config is not None
                and env is not None
                and config.channels.email.provider in ("gmail", "microsoft")
                and config.persona.email
            ):
                from harvey.mailboxes import MailboxService

                service = MailboxService(state, config, env)
                m = await service.create(
                    label="Imported mailbox",
                    provider=config.channels.email.provider,
                    email=config.persona.email,
                    display_name=config.persona.name,
                    enabled=True,
                    max_daily_sends=config.channels.email.max_daily_sends,
                    warmup=config.channels.email.warmup.model_dump(),
                )
                old_token = data_dir / (
                    "gmail_token.json"
                    if m["provider"] == "gmail"
                    else "m365_token.json"
                )
                if old_token.is_file() and not old_token.is_symlink():
                    token = service.token_path(m["id"])
                    token.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    shutil.copyfile(old_token, token)
                    token.chmod(0o600)
                async with state._connect() as db:
                    await db.execute("BEGIN IMMEDIATE")
                    # Keep the original approval/provenance evidence before
                    # ambiguous pending mail is returned to review.
                    await db.execute(
                        "INSERT OR IGNORE INTO settings(key,value) SELECT 'legacy_sender_review:'||id,json_object('provider',provider,'status',status,'approved_by',approved_by,'conversation_id',conversation_id) FROM outbox WHERE provider!=? OR provider=''",
                        (m["provider"],),
                    )
                    cur = await db.execute(
                        "UPDATE outbox SET mailbox_id=?,from_email=?,sender_name=? WHERE provider=?",
                        (m["id"], m["email"], m["display_name"], m["provider"]),
                    )
                    migrated = cur.rowcount
                    await db.execute(
                        "UPDATE outbox SET status='pending_review',approved_by='',error='legacy sender identity needs review' WHERE mailbox_id='' AND status IN ('approved','pending_review')"
                    )
                    # A conversation is bound only by positive, consistent
                    # delivery provenance. An email channel is not a sender.
                    anchor = "(o.conversation_id=conversations.id OR (o.conversation_id='' AND o.prospect_id=conversations.prospect_id AND (conversations.campaign_id='' OR o.campaign_id=conversations.campaign_id)))"
                    await db.execute(
                        "UPDATE conversations SET mailbox_id=? WHERE channel='email' AND EXISTS(SELECT 1 FROM outbox o WHERE "
                        + anchor
                        + " AND o.mailbox_id=?) AND NOT EXISTS(SELECT 1 FROM outbox o WHERE "
                        + anchor
                        + " AND (o.mailbox_id!=? OR o.provider!=?))",
                        (m["id"], m["id"], m["id"], m["provider"]),
                    )
                    async with db.execute(
                        "SELECT DISTINCT provider FROM outbox"
                    ) as cursor:
                        historical_providers = {
                            row[0] for row in await cursor.fetchall()
                        }
                    if historical_providers == {m["provider"]}:
                        await db.execute(
                            "INSERT OR IGNORE INTO processed_replies(reply_id) SELECT ? || reply_id FROM processed_replies",
                            (m["provider"] + ":" + m["id"] + ":",),
                        )
                    else:
                        await db.execute(
                            "INSERT OR REPLACE INTO settings(key,value) VALUES('legacy_reply_namespace_review','Legacy reply provider provenance is ambiguous; original raw IDs retained')"
                        )
                    await db.commit()
            await state.set_setting(
                "sending_paused", "paused for mailbox upgrade and account verification"
            )
            # Finish every write and checkpoint before publishing its identity.
            with closing(sqlite3.connect(stage)) as db:
                checkpoint = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if checkpoint[0]:
                    raise RuntimeError("Migration candidate could not be checkpointed")
            proof = {
                "version": 1,
                "migration_id": migration_id,
                "snapshot_sha256": ready["sha256"],
                **_inspect_database(stage),
            }
            _durable_json(target_proof, proof)
            with open(stage, "rb") as stream:
                os.fsync(stream.fileno())
            os.replace(stage, active)
            active.chmod(0o600)
            _sync_directory(data_dir)
        else:
            migrated = 0
        if _validated_snapshot(backup, ready_path, migration_id) is None:
            raise RuntimeError(
                "Snapshot readiness was lost; original state is preserved"
            )
        if (
            source_kind == "legacy"
            and original_available
            and _inspect_database(legacy)["logical_sha256"]
            != ready["source_logical_sha256"]
        ):
            raise RuntimeError(
                "Original state changed before guard publication; original is preserved"
            )
        # Old code has no version-awareness: a non-SQLite old path makes its
        # normal init_db fail, rather than opening a second live database.
        temp = data_dir / ".legacy-mailbox-guard"
        with open(temp, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(GUARD)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, legacy)
        _sync_directory(data_dir)
        result = {
            "active_database": ACTIVE_NAME,
            "legacy_guard": LEGACY_NAME,
            "backup": str(backup.name) if backup.exists() else None,
            "bound_outbox_rows": migrated,
            "sending": "paused",
            "provider_acceptance": "not verified",
        }
        _durable_json(receipt, result)
        pending.unlink(missing_ok=True)
        _sync_directory(data_dir)
        return result
    finally:
        os.close(fd)
