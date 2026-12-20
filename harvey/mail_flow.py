"""Account-aware coordination shared by native mail agents."""

import json
from datetime import datetime, timezone


INBOX_HOLD = "mailbox_inbox_hold"
SAME_PROVIDER_HOLD = "same provider as recipient; held by cross-provider rule"


def utc_day():
    return datetime.now(timezone.utc).date().isoformat()


class MailboxSender:
    async def _assign_mailbox(self, prospect, campaign):
        match = (await self.inbox_matcher.resolve(prospect.email)).as_dict()
        assigned, reason = await self.state.assign_recipient_mailbox(
            email=prospect.email,
            prospect_id=prospect.id,
            campaign_id=campaign.id,
            match=match,
            day=utc_day(),
            global_limit=self.config.channels.email.max_daily_sends,
        )
        if not assigned:
            await self.state.hold_unassigned_sequence(campaign.id, prospect.id, reason)
            await self.state.set_setting(
                "mailbox_routing_hold:" + campaign.id + ":" + prospect.id, reason
            )
            return None, match
        mailbox = await self.state.get_mailbox(assigned["mailbox_id"])
        await self.state.delete_setting(
            "mailbox_routing_hold:" + campaign.id + ":" + prospect.id
        )
        return mailbox, json.loads(assigned["match_json"])

    def _sender_body(self, text, mailbox):
        name = mailbox.get("display_name") or mailbox["label"]
        text = text.replace("{{sender_name}}", name).replace(
            "{{sender_email}}", mailbox["email"]
        )
        old = self.config.persona.name
        if old and name != old:
            text = "\n".join(
                name
                if line.strip() == old
                else line.replace("I'm " + old, "I'm " + name).replace(
                    "I am " + old, "I am " + name
                )
                for line in text.split("\n")
            )
        signature = mailbox.get("signature", "").strip()
        if signature and not text.rstrip().endswith(signature):
            text = text.rstrip()
            if text == name or text.endswith("\n" + name):
                text = text[: -len(name)].rstrip()
            text = text + "\n\n" + signature
        return text

    async def _mailbox_for_send(self, item):
        mailbox_id = item.get("mailbox_id", "")
        if not mailbox_id:
            return None, None, "sender assignment required before approval"
        m = await self.state.get_mailbox(mailbox_id)
        if (
            not m
            or not m["verified"]
            or not m["enabled"]
            or m["paused"]
            or m["connection_status"] != "connected"
        ):
            return None, None, "original mailbox unavailable; message held"
        if item.get("from_email") != m["email"] or item.get("sender_name") != (
            m.get("display_name") or m["label"]
        ):
            return None, None, "sender identity changed; review required"
        # Cross-provider rule: never send from a
        # mailbox on the recipient's own provider; that lands in spam.
        from harvey.inbox_matching import mailbox_fits

        if not mailbox_fits(m["provider"], item.get("match_provider") or "unknown"):
            return None, None, SAME_PROVIDER_HOLD
        p = await self.mailboxes.provider(mailbox_id)
        if not p.is_configured():
            return None, None, "original mailbox sign-in unavailable; message held"
        return m, p, ""


class MailboxHandler:
    async def _run_mailboxes(self):
        complete = True
        problems = []
        original = self.provider
        original_config = self.config
        for m in await self.state.list_mailboxes():
            # Pausing/disabling sending never disables a tracked inbox.
            if not m["verified"] or m["connection_status"] == "disconnected":
                continue
            self._mailbox_id = m["id"]
            try:
                self.provider = await self.mailboxes.provider(m["id"])
                self._mailbox_context = dict(m)
                self.config = original_config.model_copy(deep=True)
                self.config.persona.email = m["email"]
                self.config.persona.name = m.get("display_name") or m["label"]
                self.config.channels.email.provider = m["provider"]
                if not self.provider.is_configured():
                    raise RuntimeError("mailbox sign-in unavailable")
                saved = await self.state.mailbox_checkpoint(m["id"])
                if saved and hasattr(self.provider, "_history_id"):
                    self.provider._history_id = saved.get("history_id")
                    self.provider._last_full_read = saved.get("last_full_read", 0)
                    self.provider._verify_week = saved.get("verify_week", False)
                ok = await self._run_native()
                if not ok:
                    raise RuntimeError("inbox could not be completely read and handled")
                if hasattr(self.provider, "_history_id"):
                    await self.state.mailbox_checkpoint(
                        m["id"],
                        {
                            "history_id": self.provider._history_id,
                            "last_full_read": self.provider._last_full_read,
                            "verify_week": self.provider._verify_week,
                        },
                    )
                await self.state.patch_mailbox(
                    m["id"],
                    {
                        "last_read_at": datetime.now(timezone.utc).isoformat(),
                        "last_read_error": "",
                        "connection_status": "connected",
                    },
                )
            except Exception:
                complete = False
                problems.append(m["id"])
                await self.state.patch_mailbox(
                    m["id"],
                    {"last_read_error": "inbox unavailable or handling incomplete"},
                )
            finally:
                self.provider = original
                self.config = original_config
                self._mailbox_id = ""
                self._mailbox_context = None
        if problems:
            self.last_read_problem = "One or more tracked mailboxes could not be read"
            await self.state.set_setting(INBOX_HOLD, json.dumps(problems))
        else:
            await self.state.delete_setting(INBOX_HOLD)
        return complete
