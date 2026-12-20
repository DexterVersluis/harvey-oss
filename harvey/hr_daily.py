"""One bounded daily research batch. Scheduling belongs to the Claude scheduled task, never this module.

No delivery agents are imported. A day is claimed atomically, interrupted slots
are held rather than replayed, and missed calendar days are never backfilled.
"""

import asyncio
import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from harvey.hr_research import HrResearch, enable_research_only, events

# The operator's own day (campaign pack operator.timezone).
from harvey.campaign import operator_zone, require

ZONE = operator_zone()
LEASE_SECONDS = 900


def now_utc():
    return datetime.now(timezone.utc)


def due_at(now):
    return now.astimezone(ZONE).replace(hour=9, minute=0, second=0, microsecond=0)


def short_name(name):
    """'Liberis. Embedded Finance. Built Together' -> 'Liberis'."""
    return re.split(r"\s[|/\-–—:]\s|\.\s", name.strip())[0].strip() or name


def fingerprint(records):
    # A different model excerpt of unchanged source text is not a new event.
    facts = [
        {
            k: r.get(k)
            for k in (
                "independent_event_key",
                "publication_date",
                "event_date",
                "effective_date",
                "strength",
            )
        }
        | {"source_content": r.get("source_text_sha256") or r.get("quote")}
        for r in records
    ]
    return hashlib.sha256(
        json.dumps(
            sorted(facts, key=lambda r: r["independent_event_key"]), sort_keys=True
        ).encode()
    ).hexdigest()


async def source_usage(state, now=None, env=None):
    """Include pre-upgrade source spending, without changing any ledger."""
    from harvey.config import load_env

    env = env or load_env()
    now = now or now_utc()
    day = now.astimezone(ZONE).date().isoformat()
    spent = await state.get_setting("context:source:credits:day:" + day)
    counts = {
        kind: int(
            await state.get_setting("context:source:requests:" + kind + ":" + day) or 0
        )
        for kind in ("source_search", "markdown_scrape")
    }
    if spent != "":
        return {
            "credits": int(spent),
            **counts,
            "limit": env.context_dev_source_daily_credits,
        }
    spent = 0
    async with state._connect() as db:
        async with db.execute(
            "SELECT value FROM settings WHERE key LIKE 'context:request:%'"
        ) as cur:
            rows = await cur.fetchall()
    for (value,) in rows:
        record = json.loads(value)
        if datetime.fromtimestamp(record.get("at", 0), ZONE).date().isoformat() != day:
            continue
        payload = record.get("response") or {}
        kind = record.get("operation") or (
            "markdown_scrape"
            if "markdown" in payload
            else "source_search"
            if "results" in payload and "next_cursor" not in payload
            else ""
        )
        if kind in counts:
            counts[kind] += 1
            spent += record.get("credits_consumed") or record.get("reserved") or 0
    return {"credits": spent, **counts, "limit": env.context_dev_source_daily_credits}


async def daily_status(state, now=None, env=None):
    from harvey.config import load_env

    env = env or load_env()
    now = now or now_utc()
    local = now.astimezone(ZONE)
    day = local.date().isoformat()
    latest = json.loads(await state.get_setting("hr:daily:last") or "{}")
    today = json.loads(await state.get_setting("hr:daily:run:" + day) or "{}")
    next_due = due_at(now)
    if today.get("status") in ("completed", "completed_with_holds", "budget_held"):
        next_due += timedelta(days=1)
    schedule = json.loads(await state.get_setting("hr:daily:schedule") or "{}")
    async with state._connect() as db:
        async with db.execute(
            "SELECT count(*) FROM settings WHERE key LIKE 'hr:preview_candidate:%'"
        ) as cur:
            queued = (await cur.fetchone())[0]
    trial = json.loads(await state.get_setting("hr:trial:last") or "{}")
    if trial.get("trial_id"):
        trial["run_credits_used"] = int(
            await state.get_setting(
                "context:credits:run:hr-trial-source:" + trial["trial_id"]
            )
            or 0
        )
    return {
        "timezone": str(ZONE),
        "local_time": "09:00",
        "next_due": next_due.isoformat(),
        "schedule_registered": bool(schedule.get("automation_id")),
        "automation_id": schedule.get("automation_id", ""),
        "schedule_status": schedule.get("status", "not_configured"),
        "last_attempt": latest.get("started_at"),
        "last_success": await state.get_setting("hr:daily:last_success") or None,
        "last_report": latest,
        "today_status": today.get("status", "not_run"),
        "source_budget": await source_usage(state, now, env),
        "context_lifetime_used": int(
            await state.get_setting("context:credits:total") or 0
        ),
        "context_lifetime_limit": env.context_dev_total_credits,
        "daily_companies": env.hr_research_daily_companies,
        "daily_concepts": env.hr_research_daily_concepts,
        "last_trial": trial,
        "people_lookup": "context_fallback",
        "verifier_calls": int(
            await state.get_setting("context_setup:verifier_calls") or 0
        ),
        "queued_reviews": queued,
        "wake_requirement": "Computer on and the Claude desktop app open; no guaranteed wake or missed-day replay",
    }


class DailyHrResearch:
    def __init__(
        self,
        state,
        config,
        brain,
        *,
        clock=now_utc,
        collector=None,
        env=None,
        active_mode=False,
        stop_event=None,
        progress=None,
    ):
        self.state, self.config, self.brain = state, config, brain
        from harvey.config import load_env

        self.env = env or load_env()
        self.clock = clock
        self.collector = collector or HrResearch(state, config, brain)
        self.active_mode, self.stop_event, self.progress = (
            active_mode,
            stop_event,
            progress,
        )

    async def configure(self, automation_id, status="paused"):
        if (
            not isinstance(automation_id, str)
            or not automation_id.strip()
            or len(automation_id) > 200
        ):
            raise ValueError("Use the scheduled task ID from Claude")
        if status not in ("paused", "active"):
            raise ValueError("Use paused or active schedule metadata")
        await self.state.set_setting(
            "hr:daily:schedule",
            json.dumps(
                {
                    "automation_id": automation_id.strip(),
                    "timezone": str(ZONE),
                    "local_time": "09:00",
                    "configured_at": self.clock().isoformat(),
                    "scheduler": "Claude scheduled task",
                    "status": status,
                }
            ),
        )
        return await daily_status(self.state, self.clock(), self.env)

    async def _claim(self, trial_id=None):
        now = self.clock()
        local = now.astimezone(ZONE)
        day = local.date().isoformat()
        if not trial_id and local < due_at(now):
            return None, {"status": "not_due", "day": day, "attention_needed": False}
        if trial_id:
            import re

            if not isinstance(trial_id, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,80}", trial_id
            ):
                raise ValueError(
                    "Use a stable trial ID with letters, digits, hyphen or underscore"
                )
        key = "hr:trial:run:" + trial_id if trial_id else "hr:daily:run:" + day
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")

            async def read(name):
                async with db.execute(
                    "SELECT value FROM settings WHERE key=?", (name,)
                ) as cur:
                    row = await cur.fetchone()
                    return row[0] if row else ""

            old = json.loads(await read(key) or "{}")
            if old and old.get("status") in (
                "completed",
                "completed_with_holds",
                "budget_held",
            ):
                return None, {**old, "status": "already_ran", "attention_needed": False}
            if old and datetime.fromisoformat(old["lease_until"]) > now:
                return None, {
                    "status": "already_running",
                    "day": day,
                    "attention_needed": False,
                }
            global_lease = json.loads(await read("hr:research:lease") or "{}")
            if (
                global_lease
                and datetime.fromisoformat(global_lease["lease_until"]) > now
            ):
                return None, {
                    "status": "already_running",
                    "day": day,
                    "attention_needed": False,
                }
            if old:
                record = old
                for slot in record["companies"]:
                    if slot["status"] == "started":
                        slot.update(
                            status="interrupted_held",
                            reason="Previous outcome is uncertain; this company is not replayed today",
                        )
            else:
                from harvey.relationship_holds import KEY, is_current

                snapshot = json.loads(await read(KEY) or "{}")
                if not is_current(snapshot, now):
                    return None, {
                        "status": "relationship_review_needed",
                        "day": day,
                        "attention_needed": True,
                    }
                holds = [
                    d.lower().removeprefix("www.").rstrip(".")
                    for d in snapshot["domains"]
                ]
                from harvey.config import live_do_not_contact

                dnc = [x for x in live_do_not_contact(self.config) if "@" not in x]
                async with db.execute(
                    "SELECT id,name,domain FROM companies ORDER BY created_at,id"
                ) as cur:
                    companies = await cur.fetchall()
                pool = []
                for cid, name, domain in companies:
                    domain = (domain or "").lower().removeprefix("www.")
                    if not domain or any(
                        domain == d
                        or domain.endswith("." + d)
                        or d.endswith("." + domain)
                        for d in holds + dnc
                    ):
                        continue
                    async with db.execute(
                        "SELECT 1 FROM prospects p WHERE (p.company_id=? OR lower(p.email) LIKE ?) AND (p.status IN ('opted_out','replied','meeting','closed','lost') OR EXISTS (SELECT 1 FROM settings s WHERE s.key='company_stop:'||p.id)) LIMIT 1",
                        (cid, "%@" + domain),
                    ) as cur:
                        if await cur.fetchone():
                            continue
                    last = await read("hr:daily:company:" + cid)
                    if not last:
                        last = json.loads(await read("hr:last_run:" + cid) or "{}").get(
                            "finished_at", ""
                        )
                    pool.append((last, cid, name))
                pool.sort()
                record = {
                    "day": day,
                    "run_id": "hr-trial:" + trial_id if trial_id else "hr-daily:" + day,
                    "kind": "trial" if trial_id else "daily",
                    "trial_id": trial_id,
                    "journal_key": key,
                    "credit_ceiling": 100
                    if trial_id
                    else self.env.context_dev_source_daily_credits,
                    "max_previews": self.env.hr_research_daily_concepts,
                    "started_at": now.isoformat(),
                    "eligible_pool": len(pool),
                    "companies": [
                        {"id": cid, "name": name, "status": "pending"}
                        for _, cid, name in pool[: self.env.hr_research_daily_companies]
                    ],
                    "new_event_ids": [],
                    "preview_ids": [],
                    "source_references": [],
                    "attention_needed": False,
                }
            record.update(
                status="running",
                owner=uuid.uuid4().hex,
                lease_until=(now + timedelta(seconds=LEASE_SECONDS)).isoformat(),
            )
            await db.execute(
                "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(record)),
            )
            await db.execute(
                "INSERT INTO settings(key,value) VALUES ('hr:research:lease',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    json.dumps(
                        {
                            "owner": record["owner"],
                            "lease_until": record["lease_until"],
                            "journal_key": key,
                        }
                    ),
                ),
            )
            await db.commit()
            return record, None

    def _people_run_id(self):
        return self.collector.source_run_id + ":people"

    def _people(self):
        """Paid Context people fallback for the HR-leader lookup, under the
        shared daily/lifetime ceilings. It has its own run ledger: an unclear
        source page stops the rest of the source run, not every people
        lookup that day, and people pages don't use up the source budget."""
        if not self.env.context_dev_api_key:
            return None
        from harvey.integrations.context_people import ContextPeople

        return ContextPeople(self.state, self.env, self._people_run_id())

    async def _leader_concept(self, slot, record):
        """One culture concept for the company's senior HR person, staged
        in the Outbox. A failure keeps the research slot as it is."""
        from harvey.hr_people import find_hr_leader, funding_validated
        from harvey.permission_campaign import permission_offer
        from harvey.research_budget import reserve_concept

        try:
            company = await self.state.get_company(slot["id"])
            leader = await asyncio.wait_for(
                find_hr_leader(self.state, self.brain, company, people=self._people()), 180
            )
            if not leader:
                return {"status": "no_hr_leader"}
            preview_id = (
                "hr:preview_candidate:" + slot["id"] + ":leader:"
                + hashlib.sha256(leader["name"].casefold().encode()).hexdigest()[:16]
            )
            if await self.state.get_setting(preview_id):
                return {"status": "already_drafted", "name": leader["name"]}
            offer = await permission_offer(
                self.state, leader["name"].split()[0],
                company=short_name(company.name),
                funded=await funding_validated(self.state, company.id),
                company_id=company.id, domain=company.domain or "",
                person_name=leader["name"], person_title=leader["title"],
                home=company.location or "",
            )
            if not offer:
                return {"status": "campaign_off"}
            await reserve_concept(
                self.state, preview_id,
                record.get("max_previews", self.env.hr_research_daily_concepts),
            )
            preview = {
                **offer,
                "id": preview_id,
                "company_fit": "pending_review",
                "research_only": True,
                "send_ready": False,
                "recipient_name": leader["name"],
                "recipient_title": leader["title"],
                "source_url": leader["source_url"],
                "basis": leader["basis"],
                "review_status": "pending_user_review",
                "agent_edited": False,
                "editorial_reviewed": False,
                "user_reviewed": False,
                "user_approved": False,
            }
            preview["outbox"] = await self._stage(
                slot["id"],
                {
                    "event_subject": leader["name"],
                    "person_title": leader["title"],
                    "source_urls": [leader["source_url"]],
                },
                preview,
            )
            await self.state.set_setting(preview_id, json.dumps(preview))
            record["preview_ids"].append(preview_id)
            return {
                "status": "concept",
                "name": leader["name"],
                "outbox": preview["outbox"]["status"],
            }
        except Exception as exc:
            return {"status": "error", "reason": type(exc).__name__}

    async def _stage(self, company_id, event, preview):
        """Put the concept in the Outbox for review; a failed lookup keeps
        the concept and never fails the research slot."""
        from harvey.outbox_handoff import stage_concept

        try:
            company = await self.state.get_company(company_id)
            return await stage_concept(
                self.state, self.config, self.env,
                company_id=company_id, domain=company.domain,
                company_name=company.name, person_name=event["event_subject"],
                person_title=event["person_title"], concept=preview,
                source_url=(event.get("source_urls") or [""])[0],
            )
        except Exception as exc:
            return {"status": "error", "reason": type(exc).__name__}

    async def _save(self, record):
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            key = record.get("journal_key") or "hr:daily:run:" + record["day"]
            async with db.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ) as cur:
                current = json.loads((await cur.fetchone())[0])
            async with db.execute(
                "SELECT value FROM settings WHERE key='hr:research:lease'"
            ) as cursor:
                lease_row = await cursor.fetchone()
            global_lease = json.loads(lease_row[0]) if lease_row else {}
            if (
                current["owner"] != record["owner"]
                or global_lease.get("owner") != record["owner"]
            ):
                raise RuntimeError("Daily lease ownership changed; stopping this run")
            record["lease_until"] = (
                self.clock() + timedelta(seconds=LEASE_SECONDS)
                if record["status"] == "running"
                else self.clock()
            ).isoformat()
            await db.execute(
                "UPDATE settings SET value=? WHERE key='hr:research:lease'",
                (
                    json.dumps(
                        {
                            "owner": record["owner"],
                            "lease_until": record["lease_until"],
                            "journal_key": key,
                        }
                    ),
                ),
            )
            raw = json.dumps(record)
            for name in (
                key,
                "hr:trial:last" if record.get("kind") == "trial" else "hr:daily:last",
            ):
                await db.execute(
                    "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (name, raw),
                )
            await db.commit()
        if self.progress:
            await self.progress(record)

    async def run(self, trial_id=None):
        require("hr_research")
        await enable_research_only(self.state)
        record, stop = await self._claim(trial_id)
        if stop:
            if stop["status"] == "relationship_review_needed":
                stop["started_at"] = self.clock().isoformat()
                await self.state.set_setting("hr:daily:last", json.dumps(stop))
            return stop
        self.collector.source_run_id = (
            "hr-trial-source:" + record["trial_id"]
            if record.get("kind") == "trial"
            else "hr-daily-source:" + record["day"]
        )
        self.collector.env_override = self.env
        self.collector.cover_query_lanes = self.env.hr_research_cover_query_lanes
        self.collector.source_run_credit_limit = record.get(
            "credit_ceiling", self.env.context_dev_source_daily_credits
        )
        async with self.state._connect() as db:
            async with db.execute(
                "SELECT 1 FROM settings WHERE key LIKE 'funding:entry:%' LIMIT 1"
            ) as cur:
                has_funding = bool(await cur.fetchone())
        if (
            (not trial_id or self.active_mode)
            and has_funding
            and (
                "funding_phase" not in record
                or record["funding_phase"].get("status") == "paused"
            )
        ):
            # Reserve funding-first slots within the existing daily company ceiling before any work.
            prior_funding = record.get("funding_intake") or {
                "processed": 0,
                "records": [],
                "context_calls": [],
            }
            record["funding_phase"] = {
                "status": "started",
                "reserved_slots": min(10, self.env.hr_research_daily_companies),
            }
            record["companies"] = record["companies"][
                : max(
                    0,
                    self.env.hr_research_daily_companies
                    - record["funding_phase"]["reserved_slots"],
                )
            ]
            await self._save(record)
            from harvey.funding_intake import FundingResearch

            record["funding_intake"] = await FundingResearch(
                self.state,
                self.config,
                self.brain,
                progress=self.progress,
                stop_event=self.stop_event,
                runtime_env=self.env if self.active_mode else None,
                runtime_run_id=self.collector.source_run_id
                if self.active_mode
                else None,
            ).process(
                limit=max(
                    1,
                    record["funding_phase"]["reserved_slots"]
                    - int(prior_funding.get("processed") or 0),
                ),
                lease_owner=record["owner"],
            )
            if prior_funding.get("processed"):
                record["funding_intake"]["processed"] += prior_funding["processed"]
                record["funding_intake"]["records"] = (
                    prior_funding["records"] + record["funding_intake"]["records"]
                )
            funding_ids = {
                row.get("company_id")
                for row in record["funding_intake"].get("records", [])
            }
            record["companies"] = [
                slot for slot in record["companies"] if slot["id"] not in funding_ids
            ]
            record["funding_phase"]["status"] = (
                "paused"
                if self.stop_event
                and self.stop_event.is_set()
                and record["funding_intake"]["processed"]
                < record["funding_phase"]["reserved_slots"]
                else "completed"
            )
            await self._save(record)
        if self.stop_event and self.stop_event.is_set():
            record["status"] = "paused"
            await self._save(record)
            return record
        before = await events(self.state)
        try:
            for slot in record["companies"]:
                if self.stop_event and self.stop_event.is_set():
                    record["status"] = "paused"
                    await self._save(record)
                    return record
                if slot["status"] != "pending":
                    continue
                budget = await source_usage(self.state, self.clock(), self.env)
                run_spent = int(
                    await self.state.get_setting(
                        "context:credits:run:" + self.collector.source_run_id
                    )
                    or 0
                )
                if (
                    budget["credits"] >= self.env.context_dev_source_daily_credits
                    or run_spent
                    >= record.get(
                        "credit_ceiling", self.env.context_dev_source_daily_credits
                    )
                ):
                    slot.update(
                        status="budget_held",
                        reason="Daily source or trial run credit ceiling reached",
                    )
                    # The HR-leader lookup reads free public pages, so it
                    # still runs when the paid source budget is spent.
                    if len(record["preview_ids"]) < record.get(
                        "max_previews", self.env.hr_research_daily_concepts
                    ):
                        slot["leader_concept"] = await self._leader_concept(
                            slot, record
                        )
                        await self._save(record)
                    continue
                slot["status"] = "started"
                await self._save(record)
                await self.state.set_setting(
                    "hr:daily:company:" + slot["id"], self.clock().isoformat()
                )
                # Each selected company gets one paid search and one paid
                # retrieval chance; unused chances are not spent elsewhere.
                self.collector.search_attempts = 0
                self.collector.scrape_attempts = 0
                self.collector.max_search_attempts = (
                    self.env.hr_research_company_searches
                )
                self.collector.max_scrape_attempts = (
                    self.env.hr_research_company_scrapes
                )
                try:
                    async with asyncio.timeout(240):
                        urls = await self.collector.discover(slot["id"])
                        report = (
                            await self.collector.collect(slot["id"], urls[:4])
                            if urls
                            else {
                                "fetched": 0,
                                "inserted": 0,
                                "rejected": [
                                    {"reason": "No usable public HR source discovered"}
                                ],
                            }
                        )
                        slot.update(
                            status="completed",
                            fetched=report["fetched"],
                            inserted=report["inserted"],
                            sources=report.get("sources", []),
                            observations=report.get("observations", []),
                            discovery=json.loads(
                                await self.state.get_setting(
                                    "hr:discovery:" + slot["id"]
                                )
                                or "{}"
                            ),
                            source_errors=report.get("rejected", []),
                        )
                        after = (await events(self.state)).get(slot["id"], [])
                        old = before.get(slot["id"], [])
                        strong = [r for r in after if r["strength"] == "strong"]
                        oldstrong = [r for r in old if r["strength"] == "strong"]
                        if strong and fingerprint(strong) != fingerprint(oldstrong):
                            keys = [r["independent_event_key"] for r in strong]
                            record["new_event_ids"].extend(
                                k for k in keys if k not in record["new_event_ids"]
                            )
                            record["source_references"].extend(
                                u
                                for r in strong
                                for u in r["source_urls"]
                                if u not in record["source_references"]
                            )
                            event = next(
                                (r for r in strong if r.get("person_title")), None
                            )
                            if event and len(record["preview_ids"]) < record.get(
                                "max_previews", self.env.hr_research_daily_concepts
                            ):
                                preview_id = (
                                    "hr:preview_candidate:"
                                    + slot["id"]
                                    + ":"
                                    + fingerprint(strong)
                                )
                                preview = await self.collector.preview(
                                    slot["id"],
                                    person_name=event["event_subject"],
                                    person_title=event["person_title"],
                                    store_key=preview_id,
                                    product_grounded=self.env.hr_research_product_grounded_concepts,
                                )
                                preview.update(
                                    id=preview_id,
                                    review_status="pending_user_review",
                                    agent_edited=False,
                                    editorial_reviewed=False,
                                    user_reviewed=False,
                                    user_approved=False,
                                )
                                preview["outbox"] = await self._stage(
                                    slot["id"], event, preview
                                )
                                await self.state.set_setting(
                                    preview_id, json.dumps(preview)
                                )
                                record["preview_ids"].append(preview_id)
                            else:
                                slot["senior_contact_needed"] = True
                except Exception as exc:
                    slot.update(
                        status="error",
                        reason=type(exc).__name__
                        + ": research unavailable; no automatic retry",
                    )
                # No fresh HR news: write to the company's evidenced senior
                # HR person instead.
                if (
                    slot["status"] == "completed"
                    and not any(
                        p.startswith("hr:preview_candidate:" + slot["id"] + ":")
                        for p in record["preview_ids"]
                    )
                    and len(record["preview_ids"])
                    < record.get("max_previews", self.env.hr_research_daily_concepts)
                ):
                    slot["leader_concept"] = await self._leader_concept(slot, record)
                await self._save(record)
            record.update(
                status="budget_held"
                if record["companies"]
                and all(s["status"] == "budget_held" for s in record["companies"])
                else "completed_with_holds"
                if any(
                    s["status"] != "completed" or s.get("source_errors")
                    for s in record["companies"]
                )
                else "completed",
                finished_at=self.clock().isoformat(),
                source_budget=await source_usage(self.state, self.clock(), self.env),
                context_lifetime_used=int(
                    await self.state.get_setting("context:credits:total") or 0
                ),
                source_run_id=self.collector.source_run_id,
                run_credits_used=int(
                    await self.state.get_setting(
                        "context:credits:run:" + self.collector.source_run_id
                    )
                    or 0
                )
                + int(
                    await self.state.get_setting(
                        "context:credits:run:" + self._people_run_id()
                    )
                    or 0
                ),
                people_run_id=self._people_run_id(),
                people_lookup="context_fallback",
                verifier_calls=int(
                    await self.state.get_setting("context_setup:verifier_calls") or 0
                ),
            )
            problems = [
                {
                    "status": slot["status"],
                    "reason": slot.get("reason"),
                    "source_errors": slot.get("source_errors", []),
                }
                for slot in record["companies"]
                if slot["status"] != "completed" or slot.get("source_errors")
            ]
            issue = (
                hashlib.sha256(
                    json.dumps(problems, sort_keys=True).encode()
                ).hexdigest()
                if problems
                else ""
            )
            changed_issue = bool(
                issue and issue != await self.state.get_setting("hr:daily:last_issue")
            )
            record["attention_needed"] = bool(
                record["new_event_ids"] or record["preview_ids"] or changed_issue
            )
            if issue:
                await self.state.set_setting("hr:daily:last_issue", issue)
            await self._save(record)
            if any(
                s["status"] == "completed" and s.get("fetched", 0) > 0
                for s in record["companies"]
            ):
                await self.state.set_setting(
                    "hr:daily:last_success", record["finished_at"]
                )
            return record
        except BaseException:
            record.update(status="interrupted", lease_until=self.clock().isoformat())
            # A killed process leaves durable started slots; recovery holds them.
            await self._save(record)
            raise
