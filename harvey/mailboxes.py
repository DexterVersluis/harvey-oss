"""One account registry shared by the dashboard, CLI and mail coordinator."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import uuid

from harvey.config import WarmupConfig


class MailboxError(ValueError):
    pass


class MailboxService:
    def __init__(self, state, config, env):
        self.state, self.config, self.env = state, config, env
        self.root = Path(state.db_path).parent / "mailboxes"
        self.providers = {}

    def token_path(self, mailbox_id):
        if not re.fullmatch(r"[a-f0-9]{32}", mailbox_id):
            raise MailboxError("invalid mailbox identifier")
        return self.root / mailbox_id / "token.json"

    async def _get(self, mailbox_id):
        self.token_path(mailbox_id)
        m = await self.state.get_mailbox(mailbox_id)
        if not m:
            raise KeyError("mailbox not found")
        return m

    def _env(self, m):
        env = self.env.model_copy(deep=True)
        if m.get("auth_profile"):
            prefix = m["auth_profile"] + "_"
            for name in (
                "gmail_client_id",
                "gmail_client_secret",
                "m365_client_id",
                "m365_tenant_id",
            ):
                setattr(env, name, os.environ.get(prefix + name.upper(), ""))
            from harvey.integrations.microsoft import validate_loopback_port

            # Blank or absent profile overrides inherit the shared setting.
            port = os.environ.get(prefix + "M365_LOOPBACK_PORT", "").strip()
            if port:
                env.m365_loopback_port = validate_loopback_port(port)
        return env

    async def list(self):
        rows = await self.state.list_mailboxes()
        day = datetime.now(timezone.utc).date().isoformat()
        result = []
        for m in rows:
            m = dict(m)
            m["sent_today"] = await self.state.mailbox_sent_today(m["id"], day)
            env = self._env(m)
            m["credential_configured"] = (
                bool(env.gmail_client_id and env.gmail_client_secret)
                if m["provider"] == "gmail"
                else bool(env.m365_client_id)
            )
            m["cold_daily_cap"] = WarmupConfig(**m.get("warmup", {})).daily_cap(
                m["max_daily_sends"]
            )
            result.append(m)
        return result

    async def create(self, **fields):
        allowed = {
            "label",
            "provider",
            "email",
            "display_name",
            "signature",
            "auth_profile",
            "enabled",
            "paused",
            "max_daily_sends",
            "warmup",
        }
        if set(fields) - allowed:
            raise MailboxError("unsupported mailbox fields")
        provider = fields.get("provider", "")
        if provider not in ("gmail", "microsoft"):
            raise MailboxError("choose gmail or microsoft")
        email = str(fields.get("email", "")).strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
            raise MailboxError("a valid intended mailbox address is required")
        m = {
            "id": uuid.uuid4().hex,
            "provider": provider,
            "email": email,
            "label": email,
            "display_name": "",
            "signature": "",
            "auth_profile": "",
            "enabled": True,
            "paused": False,
            "max_daily_sends": 50,
            "warmup": {},
            "verified": False,
            "provider_subject": "",
            "last_read_at": "",
            "last_read_error": "",
            "connection_status": "disconnected",
        }
        m.update(fields)
        m["email"] = email
        self._validate(m)
        try:
            await self.state.save_mailbox(m)
        except sqlite3.IntegrityError as e:
            raise MailboxError("this mailbox is already registered") from e
        return m

    @staticmethod
    def _validate(m):
        if (
            not isinstance(m["max_daily_sends"], int)
            or isinstance(m["max_daily_sends"], bool)
            or not 0 <= m["max_daily_sends"] <= 10000
        ):
            raise MailboxError("daily limit must be between 0 and 10000")
        for field in ("enabled", "paused"):
            if not isinstance(m[field], bool):
                raise MailboxError(field + " must be true or false")
        if not isinstance(m.get("auth_profile", ""), str) or not re.fullmatch(
            r"[A-Z][A-Z0-9_]{0,31}|", m.get("auth_profile", "")
        ):
            raise MailboxError(
                "auth profile must be an uppercase local environment prefix"
            )
        for field in ("label", "display_name", "signature"):
            if not isinstance(m.get(field, ""), str) or len(m.get(field, "")) > 4000:
                raise MailboxError("invalid " + field)
        if any(ch in m.get("display_name", "") for ch in "\r\n"):
            raise MailboxError("display name cannot contain line breaks")
        m["warmup"] = WarmupConfig(**m.get("warmup", {})).model_dump()

    async def update(self, mailbox_id, **fields):
        allowed = {
            "label",
            "display_name",
            "signature",
            "enabled",
            "paused",
            "max_daily_sends",
            "warmup",
        }
        if set(fields) - allowed:
            raise MailboxError(
                "mailbox identity and auth profile cannot be changed; reconnect the same account"
            )
        prior = await self._get(mailbox_id)
        m = {**prior, **fields}
        self._validate(m)
        identity_edit = any(
            k in fields and fields[k] != prior.get(k)
            for k in ("label", "display_name", "signature")
        )
        if identity_edit and await self.state.mailbox_sending(mailbox_id):
            raise MailboxError(
                "wait for the current send to finish before editing sender details"
            )
        if "warmup" in fields:
            fields["warmup"] = m["warmup"]
        result = await self.state.patch_mailbox(mailbox_id, fields)
        if identity_edit:
            await self.state.reset_mailbox_drafts(mailbox_id, prior, result)
        return result

    def _provider(self, m, token_file=None):
        config = self.config.model_copy(deep=True)
        config.persona.email = m["email"]
        config.persona.name = m.get("display_name") or m["label"]
        config.channels.email.provider = m["provider"]
        env = self._env(m)
        path = token_file or self.token_path(m["id"])
        if m["provider"] == "gmail":
            from harvey.integrations.gmail import GmailProvider

            return GmailProvider(config, env, token_file=path)
        from harvey.integrations.microsoft import MicrosoftProvider

        return MicrosoftProvider(config, env, token_file=path)

    async def provider(self, mailbox_id):
        m = await self._get(mailbox_id)
        if mailbox_id not in self.providers:
            self.providers[mailbox_id] = self._provider(m)
        p = self.providers[mailbox_id]
        p.config.persona.name = m.get("display_name") or m["label"]
        return p

    async def identity(self, mailbox_id, provider=None):
        m = await self._get(mailbox_id)
        p = provider or await self.provider(mailbox_id)
        if m["provider"] == "gmail":
            data = await p._request("GET", "/profile")
            address = (data or {}).get("emailAddress", "").lower()
            # Gmail's current modify scope exposes the address, not an OIDC sub.
            # Address changes require a new verified registry identity.
            subject = address
        else:
            data = await p._request(
                "GET", "/me", params={"$select": "id,mail,userPrincipalName"}
            )
            address = (data.get("mail") or data.get("userPrincipalName") or "").lower()
            subject = data.get("id") or address
        if (
            not address
            or address != m["email"]
            or (m.get("provider_subject") and subject != m["provider_subject"])
        ):
            raise MailboxError("sign-in identity does not match this mailbox")
        return {"email": address, "subject": subject}

    async def test(self, mailbox_id):
        m = await self._get(mailbox_id)
        try:
            identity = await self.identity(mailbox_id)
            m = await self.state.patch_mailbox(
                mailbox_id,
                {
                    "verified": True,
                    "provider_subject": identity["subject"],
                    "connection_status": "connected",
                },
            )
            return {"ok": True, "detail": "Mailbox identity verified", "mailbox": m}
        except Exception:
            await self.state.patch_mailbox(mailbox_id, {"connection_status": "error"})
            return {
                "ok": False,
                "detail": "Mailbox connection or identity check failed",
                "mailbox": await self._get(mailbox_id),
            }

    async def auth(self, mailbox_id):
        m = await self._get(mailbox_id)
        # Process lock spans the entire browser callback so fixed loopback ports
        # cannot connect the wrong pending mailbox across dashboard/CLI processes.
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        import fcntl

        fd = os.open(self.root / "oauth.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise MailboxError(
                    "another mailbox sign-in is already in progress"
                ) from e
            env = self._env(m)
            staging = self.token_path(mailbox_id).with_name(
                "pending-" + uuid.uuid4().hex + ".json"
            )
            try:
                if m["provider"] == "gmail":
                    from harvey.integrations.gmail import run_auth_flow

                    ok = await asyncio.to_thread(
                        run_auth_flow,
                        env.gmail_client_id,
                        env.gmail_client_secret,
                        token_file=staging,
                        quiet=True,
                    )
                else:
                    from harvey.integrations.microsoft import run_auth_flow

                    ok = await asyncio.to_thread(
                        run_auth_flow,
                        env.m365_client_id,
                        env.m365_tenant_id,
                        loopback_port=env.m365_loopback_port,
                        token_file=staging,
                        quiet=True,
                    )
                if not ok:
                    raise MailboxError(
                        "sign-in did not complete; check local OAuth registration"
                    )
                identity = await self.identity(mailbox_id, self._provider(m, staging))
                # Reserve uniqueness first, but a row becomes connected only
                # after private credential publication succeeds.
                await self.state.patch_mailbox(
                    mailbox_id,
                    {
                        "provider_subject": identity["subject"],
                        "connection_status": "connecting",
                    },
                )
                try:
                    os.replace(staging, self.token_path(mailbox_id))
                except Exception:
                    await self.state.patch_mailbox(
                        mailbox_id,
                        {
                            "provider_subject": m["provider_subject"],
                            "verified": m["verified"],
                            "connection_status": "error",
                        },
                    )
                    raise
                await self.state.patch_mailbox(
                    mailbox_id, {"verified": True, "connection_status": "connected"}
                )
                self.providers.pop(mailbox_id, None)
                return {"ok": True, "mailbox": await self._get(mailbox_id)}
            finally:
                staging.unlink(missing_ok=True)
        finally:
            os.close(fd)

    async def disconnect(self, mailbox_id, disposition="hold"):
        m = await self._get(mailbox_id)
        if disposition not in ("hold", "cancel"):
            raise MailboxError("choose hold or cancel for pending messages")
        if m["last_read_error"] or (m["verified"] and not m["last_read_at"]):
            raise MailboxError(
                "reconnect and complete a successful inbox read before disconnecting"
            )
        if await self.state.mailbox_sending(mailbox_id):
            raise MailboxError(
                "wait for the current send to finish before disconnecting"
            )
        if await self.state.mailbox_pending(mailbox_id):
            if disposition == "cancel":
                await self.state.cancel_mailbox_pending(mailbox_id)
            else:
                await self.state.patch_mailbox(mailbox_id, {"paused": True})
                raise MailboxError(
                    "pending messages held; cancel them before disconnecting"
                )
        self.token_path(mailbox_id).unlink(missing_ok=True)
        self.providers.pop(mailbox_id, None)
        return await self.state.patch_mailbox(
            mailbox_id,
            {"enabled": False, "paused": True, "connection_status": "disconnected"},
        )
