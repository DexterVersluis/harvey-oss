"""Mailbox persistence and atomic sender reservations."""

import json
from datetime import datetime, timezone

import aiosqlite

MAILBOX_MIGRATION = """
CREATE TABLE mailboxes (id TEXT PRIMARY KEY, provider TEXT NOT NULL, email TEXT NOT NULL,
    provider_subject TEXT NOT NULL DEFAULT '', data_json TEXT NOT NULL,
    UNIQUE(provider,email));
CREATE UNIQUE INDEX uq_mailbox_subject ON mailboxes(provider,provider_subject)
    WHERE provider_subject != '';
CREATE TABLE recipient_assignments (email TEXT PRIMARY KEY, prospect_id TEXT NOT NULL,
    campaign_id TEXT NOT NULL, mailbox_id TEXT NOT NULL, match_json TEXT NOT NULL,
    created_at TEXT NOT NULL);
CREATE TABLE mailbox_send_reservations (outbox_id TEXT PRIMARY KEY, mailbox_id TEXT NOT NULL,
    day TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'reserved');
CREATE TABLE mailbox_inbox_checkpoints (mailbox_id TEXT PRIMARY KEY, data_json TEXT NOT NULL);
ALTER TABLE outbox ADD COLUMN mailbox_id TEXT NOT NULL DEFAULT '';
ALTER TABLE outbox ADD COLUMN from_email TEXT NOT NULL DEFAULT '';
ALTER TABLE outbox ADD COLUMN sender_name TEXT NOT NULL DEFAULT '';
ALTER TABLE outbox ADD COLUMN match_status TEXT NOT NULL DEFAULT '';
ALTER TABLE outbox ADD COLUMN match_provider TEXT NOT NULL DEFAULT '';
ALTER TABLE outbox ADD COLUMN match_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE outbox ADD COLUMN source_inbound_id TEXT NOT NULL DEFAULT '';
CREATE UNIQUE INDEX uq_outbox_inbound ON outbox(source_inbound_id) WHERE source_inbound_id != '';
ALTER TABLE conversations ADD COLUMN mailbox_id TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_outbox_mailbox ON outbox(mailbox_id,status);
"""


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


class MailboxState:
    async def list_mailboxes(self):
        async with self._connect() as db:
            async with db.execute(
                "SELECT data_json FROM mailboxes ORDER BY rowid"
            ) as cur:
                return [json.loads(r[0]) for r in await cur.fetchall()]

    async def get_mailbox(self, mailbox_id):
        async with self._connect() as db:
            async with db.execute(
                "SELECT data_json FROM mailboxes WHERE id=?", (mailbox_id,)
            ) as cur:
                row = await cur.fetchone()
                return json.loads(row[0]) if row else None

    async def save_mailbox(self, mailbox):
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO mailboxes(id,provider,email,provider_subject,data_json) "
                "VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET provider=excluded.provider,"
                "email=excluded.email,provider_subject=excluded.provider_subject,data_json=excluded.data_json",
                (
                    mailbox["id"],
                    mailbox["provider"],
                    mailbox["email"],
                    mailbox.get("provider_subject", ""),
                    json.dumps(mailbox),
                ),
            )
            await db.commit()
        return mailbox

    async def patch_mailbox(self, mailbox_id, fields):
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT data_json FROM mailboxes WHERE id=?", (mailbox_id,)
            ) as cur:
                row = await cur.fetchone()
            if not row:
                raise KeyError("mailbox not found")
            m = json.loads(row[0])
            m.update(fields)
            await db.execute(
                "UPDATE mailboxes SET provider_subject=?,data_json=? WHERE id=?",
                (m.get("provider_subject", ""), json.dumps(m), mailbox_id),
            )
            await db.commit()
            return m

    async def mailbox_checkpoint(self, mailbox_id, value=None):
        async with self._connect() as db:
            if value is not None:
                await db.execute(
                    "INSERT INTO mailbox_inbox_checkpoints VALUES(?,?) "
                    "ON CONFLICT(mailbox_id) DO UPDATE SET data_json=excluded.data_json",
                    (mailbox_id, json.dumps(value)),
                )
                await db.commit()
                return value
            async with db.execute(
                "SELECT data_json FROM mailbox_inbox_checkpoints WHERE mailbox_id=?",
                (mailbox_id,),
            ) as cur:
                row = await cur.fetchone()
                return json.loads(row[0]) if row else None

    async def assign_recipient_mailbox(
        self, *, email, prospect_id, campaign_id, match, day, global_limit
    ):
        """Choose once under SQLite's write lock; DNS has already completed."""
        email = email.strip().lower()
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM recipient_assignments WHERE email=?", (email,)
            ) as cur:
                existing = await cur.fetchone()
            if existing:
                await db.commit()
                if existing["campaign_id"] != campaign_id:
                    return None, "recipient already belongs to another sequence"
                return dict(existing), ""
            if match["status"] not in ("known", "unknown"):
                await db.commit()
                return None, match["reason"]
            async with db.execute("SELECT data_json FROM mailboxes") as cur:
                accounts = [json.loads(r[0]) for r in await cur.fetchall()]
            candidates = []
            for m in accounts:
                if not (
                    m["verified"]
                    and m["enabled"]
                    and not m["paused"]
                    and m["connection_status"] == "connected"
                ):
                    continue
                from harvey.inbox_matching import mailbox_fits

                if not mailbox_fits(m["provider"], match["provider"]):
                    continue
                from harvey.config import WarmupConfig
                from datetime import date

                cap = WarmupConfig(**m.get("warmup", {})).daily_cap(
                    m["max_daily_sends"], date.fromisoformat(day)
                )
                async with db.execute(
                    "SELECT COUNT(*) FROM recipient_assignments WHERE mailbox_id=? AND created_at>=?",
                    (m["id"], day),
                ) as cur:
                    assignments = (await cur.fetchone())[0]
                async with db.execute(
                    "SELECT COUNT(*) FROM mailbox_send_reservations WHERE mailbox_id=? AND day=?",
                    (m["id"], day),
                ) as cur:
                    used = (await cur.fetchone())[0]
                if cap <= max(assignments, used):
                    continue
                candidates.append((assignments, used, m["id"]))
            async with db.execute(
                "SELECT COUNT(*) FROM recipient_assignments WHERE created_at>=?", (day,)
            ) as cur:
                assigned = (await cur.fetchone())[0]
            if not candidates or assigned >= global_limit:
                await db.commit()
                return None, "matching sender capacity unavailable" if match[
                    "provider"
                ] != "unknown" else "sender capacity unavailable"
            mailbox_id = min(candidates)[2]
            at = utcnow()
            await db.execute(
                "INSERT INTO recipient_assignments VALUES(?,?,?,?,?,?)",
                (email, prospect_id, campaign_id, mailbox_id, json.dumps(match), at),
            )
            await db.commit()
            return {
                "mailbox_id": mailbox_id,
                "match_json": json.dumps(match),
                "campaign_id": campaign_id,
            }, ""

    async def reserve_mailbox_send(
        self, item_id, mailbox_id, *, day, account_limit, global_limit
    ):
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT 1 FROM mailbox_send_reservations WHERE outbox_id=?", (item_id,)
            ) as cur:
                if await cur.fetchone():
                    await db.commit()
                    return False
            async with db.execute(
                "SELECT COUNT(*),SUM(CASE WHEN mailbox_id=? THEN 1 ELSE 0 END) "
                "FROM mailbox_send_reservations WHERE day=?",
                (mailbox_id, day),
            ) as cur:
                total, account = await cur.fetchone()
            # Existing legacy sends count too; they predate reservations.
            async with db.execute(
                "SELECT COUNT(*),SUM(CASE WHEN mailbox_id=? THEN 1 ELSE 0 END) FROM outbox WHERE sent_at>=? AND status='sent' AND id NOT IN (SELECT outbox_id FROM mailbox_send_reservations WHERE day=?)",
                (mailbox_id, day, day),
            ) as cur:
                legacy_total, legacy_account = await cur.fetchone()
            total += legacy_total
            account = (account or 0) + (legacy_account or 0)
            if total >= global_limit or account >= account_limit:
                await db.commit()
                return False
            await db.execute(
                "INSERT INTO mailbox_send_reservations VALUES(?,?,?,?)",
                (item_id, mailbox_id, day, "reserved"),
            )
            await db.commit()
            return True

    async def finish_mailbox_send(self, item_id, status):
        async with self._connect() as db:
            if status == "not_sent":
                await db.execute(
                    "DELETE FROM mailbox_send_reservations WHERE outbox_id=?",
                    (item_id,),
                )
            else:
                await db.execute(
                    "UPDATE mailbox_send_reservations SET status=? WHERE outbox_id=?",
                    (status, item_id),
                )
            await db.commit()

    async def mailbox_sent_today(self, mailbox_id, day):
        async with self._connect() as db:
            async with db.execute(
                "SELECT COUNT(*) FROM mailbox_send_reservations WHERE mailbox_id=? AND day=? AND status=?",
                (mailbox_id, day, "sent"),
            ) as cur:
                return (await cur.fetchone())[0]

    async def mailbox_pending(self, mailbox_id):
        async with self._connect() as db:
            async with db.execute(
                "SELECT COUNT(*) FROM outbox WHERE mailbox_id=? AND status IN ('approved','pending_review','sending')",
                (mailbox_id,),
            ) as cur:
                return (await cur.fetchone())[0]

    async def cancel_mailbox_pending(self, mailbox_id):
        async with self._connect() as db:
            await db.execute(
                "UPDATE outbox SET status='cancelled',error='mailbox disconnected' WHERE mailbox_id=? AND status IN ('approved','pending_review')",
                (mailbox_id,),
            )
            await db.commit()

    async def find_mailbox_thread(self, mailbox_id, thread_ref="", message_id=""):
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM outbox WHERE mailbox_id=? AND status='sent' AND "
                "((?!='' AND thread_ref=?) OR (?!='' AND message_id=?)) ORDER BY sent_at DESC",
                (mailbox_id, thread_ref, thread_ref, message_id, message_id),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            if not rows or len({r["prospect_id"] for r in rows}) != 1:
                return None
            return rows[0]

    async def find_sent_to(self, mailbox_id, emails):
        """The latest sent email to one of these addresses, when exactly one
        person matches. For bounces that carry no usable In-Reply-To."""
        emails = sorted({e.strip().lower() for e in emails if e})
        if not emails:
            return None
        where = "status='sent' AND lower(to_email) IN (%s)" % ",".join("?" * len(emails))
        args = list(emails)
        if mailbox_id:
            where += " AND mailbox_id=?"
            args.append(mailbox_id)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT * FROM outbox WHERE {where} ORDER BY sent_at DESC", args
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
        if not rows or len({r["prospect_id"] for r in rows}) != 1:
            return None
        return rows[0]

    async def bind_sequence_mailbox(
        self, campaign_id, prospect_id, mailbox, match, render_body=None
    ):
        """Publish first sender binding and its reviewed body in one transaction.

        The synchronous renderer receives the latest body under the write lock;
        no stale draft read or network operation crosses this transaction.
        """
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT id,body FROM outbox WHERE campaign_id=? AND prospect_id=? AND mailbox_id='' AND status IN ('approved','pending_review')",
                (campaign_id, prospect_id),
            ) as cursor:
                rows = await cursor.fetchall()
            for item_id, body in rows:
                rendered = render_body(body) if render_body is not None else body
                await db.execute(
                    "UPDATE outbox SET mailbox_id=?,from_email=?,sender_name=?,provider=?,match_status=?,match_provider=?,match_reason=?,body=?,status='pending_review',approved_by='' WHERE id=? AND mailbox_id='' AND status IN ('approved','pending_review')",
                    (
                        mailbox["id"],
                        mailbox["email"],
                        mailbox.get("display_name") or mailbox["label"],
                        mailbox["provider"],
                        match["status"],
                        match["provider"],
                        match["reason"],
                        rendered,
                        item_id,
                    ),
                )
            await db.commit()

    async def hold_unassigned_sequence(self, campaign_id, prospect_id, reason):
        async with self._connect() as db:
            await db.execute(
                "UPDATE outbox SET status='pending_review',approved_by='',error=? WHERE campaign_id=? AND prospect_id=? AND mailbox_id='' AND status IN ('approved','pending_review')",
                (reason, campaign_id, prospect_id),
            )
            await db.commit()

    async def mailbox_sending(self, mailbox_id):
        async with self._connect() as db:
            async with db.execute(
                "SELECT COUNT(*) FROM outbox WHERE mailbox_id=? AND status='sending'",
                (mailbox_id,),
            ) as cur:
                return (await cur.fetchone())[0]

    async def reset_mailbox_drafts(self, mailbox_id, prior, current):
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT id,body FROM outbox WHERE mailbox_id=? AND status IN ('approved','pending_review')",
                (mailbox_id,),
            ) as cur:
                rows = await cur.fetchall()
            old_signature = prior.get("signature", "").strip()
            new_signature = current.get("signature", "").strip()
            for row in rows:
                body = row["body"]
                if old_signature and body.rstrip().endswith(old_signature):
                    body = body.rstrip()[: -len(old_signature)].rstrip()
                if new_signature and not body.rstrip().endswith(new_signature):
                    body = body.rstrip() + "\n\n" + new_signature
                await db.execute(
                    "UPDATE outbox SET sender_name=?,body=?,status='pending_review',approved_by='',error='sender details changed; review required' WHERE id=?",
                    (current.get("display_name") or current["label"], body, row["id"]),
                )
            await db.commit()

    async def find_conversation_for_inbound(self, source_id):
        if not source_id:
            return None
        async with self._connect() as db:
            async with db.execute(
                "SELECT c.id FROM conversations c, json_each(CASE WHEN json_valid(c.thread_json) THEN c.thread_json ELSE '[]' END) item WHERE json_extract(item.value,'$.source_id')=? LIMIT 1",
                (source_id,),
            ) as cur:
                row = await cur.fetchone()
        return await self.get_conversation(row[0]) if row else None
