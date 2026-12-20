"""App-local, persistent research-only lifecycle. Never starts outreach agents."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from harvey.campaign import enabled, operator_zone, require
from harvey.config import load_env
from harvey.hr_daily import DailyHrResearch
from harvey.hr_research import enable_research_only

ZONE = operator_zone()


class ResearchRuntime:
    def __init__(
        self,
        state_factory,
        config_loader,
        brain_factory,
        *,
        env_loader=load_env,
        batch_factory=DailyHrResearch,
        interval=60,
        shutdown_grace=2,
    ):
        self.state_factory = state_factory
        self.config_loader = config_loader
        self.brain_factory = brain_factory
        self.env_loader = env_loader
        self.batch_factory = batch_factory
        self.interval = interval
        self.shutdown_grace = shutdown_grace
        self.task = None
        self.stop_event = asyncio.Event()
        self.lock = asyncio.Lock()

    async def state(self):
        state = self.state_factory()
        await state.init_db()
        return state

    async def budget(self, state):
        env = self.env_loader()
        now = datetime.now(UTC)
        day = now.date().isoformat()
        local = now.astimezone(ZONE).date().isoformat()
        used = int(await state.get_setting("context:credits:day:" + day) or 0)
        baseline = int(
            await state.get_setting("context:daily_policy_baseline:" + day) or 0
        )
        concepts = int(await state.get_setting("research:concepts:day:" + local) or 0)
        total = int(await state.get_setting("context:credits:total") or 0)
        hold = bool(await state.get_setting("context:hold"))
        async with (
            state._connect() as db,
            db.execute(
                "SELECT value FROM settings WHERE key LIKE 'context:request:%'"
            ) as cursor,
        ):
            pending = any(
                json.loads(raw).get("status") == "pending"
                for (raw,) in await cursor.fetchall()
            )
        return {
            "context_used": used,
            "context_daily_limit": env.context_dev_daily_credits + baseline,
            "context_total": total,
            "context_total_limit": env.context_dev_total_credits,
            "concepts_today": concepts,
            "concept_daily_limit": env.hr_research_daily_concepts,
            "unknown_outcome_hold": hold or pending,
        }

    async def save(self, **values):
        state = await self.state()
        old = json.loads(await state.get_setting("research:runtime:status") or "{}")
        old.update(values, owner_pid=os.getpid())
        await state.set_setting("research:runtime:status", json.dumps(old))
        return old

    async def status(self):
        state = await self.state()
        data = json.loads(await state.get_setting("research:runtime:status") or "{}")
        desired = await state.get_setting("research:runtime:desired") == "1"
        active = bool(self.task and not self.task.done())
        budget = await self.budget(state)
        if (
            desired
            and active
            and (
                budget["unknown_outcome_hold"]
                or budget["context_used"] >= budget["context_daily_limit"]
                or budget["context_total"] >= budget["context_total_limit"]
                or budget["concepts_today"] >= budget["concept_daily_limit"]
            )
        ):
            data["status"] = "waiting_budget"
            data["phase"] = "Waiting for shared budget or request-outcome review"
        return {
            "desired_on": desired,
            "status": ("stopping" if not desired else data.get("status", "running"))
            if active
            else ("error" if data.get("status") == "error" else "recovering")
            if desired
            else "stopped",
            "task_running": active,
            "phase": str(data.get("phase") or ""),
            "company": str(data.get("company") or ""),
            "processed": int(data.get("processed") or 0),
            "total": int(data.get("total") or 0),
            "last_active_at": data.get("last_active_at"),
            "last_result": str(data.get("last_result") or ""),
            "next_check_at": data.get("next_check_at"),
            "budget": budget,
            "mode": "research_only",
            "sending_paused": bool(await state.get_setting("sending_paused")),
            "full_outreach_worker_started": False,
        }

    async def start(self):
        require("hr_research")
        async with self.lock:
            state = await self.state()
            await enable_research_only(state)
            await state.set_setting("research:runtime:desired", "1")
            if not await state.get_setting("research:runtime:bootstrap_day"):
                await state.set_setting(
                    "research:runtime:bootstrap_day",
                    datetime.now(ZONE).date().isoformat(),
                )
            if self.task and not self.task.done():
                self.stop_event.clear()
            if not self.task or self.task.done():
                self.stop_event = asyncio.Event()
                await self.save(
                    status="running",
                    phase="Starting research",
                    company="",
                    last_result="Research-only queue enabled; outreach remains paused.",
                )
                self.task = asyncio.create_task(
                    self.loop(), name="harvey-research-only"
                )
        return await self.status()

    async def restore(self):
        state = await self.state()
        if enabled("hr_research") and await state.get_setting("research:runtime:desired") == "1":
            await self.start()

    async def stop(self):
        state = await self.state()
        await state.set_setting("research:runtime:desired", "0")
        self.stop_event.set()
        await self.save(
            status="stopping" if self.task and not self.task.done() else "stopped",
            phase="Stopping after the current company",
            last_result="No further companies will start. Outreach remains paused.",
        )
        return await self.status()

    async def shutdown(self):
        self.stop_event.set()
        if self.task and not self.task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(self.task), timeout=self.shutdown_grace
                )
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        self.task = None

    async def progress(self, record):
        if record.get("phase") == "funding":
            await self.save(
                status="stopping" if self.stop_event.is_set() else "running",
                phase="Funding-source and senior HR research",
                company=str(record.get("company") or ""),
                processed=record.get("processed", 0),
                total=record.get("total", 10),
                last_active_at=datetime.now(UTC).isoformat(),
            )
        else:
            funding = record.get("funding_intake") or {}
            slots = record.get("companies") or []
            done = sum(
                slot.get("status") in {"completed", "error", "interrupted_held"}
                for slot in slots
            ) + int(funding.get("processed") or 0)
            current = next(
                (
                    slot.get("name", "")
                    for slot in slots
                    if slot.get("status") == "started"
                ),
                "",
            )
            await self.save(
                status="stopping" if self.stop_event.is_set() else "running",
                phase="Research queue",
                company=current,
                processed=done,
                total=len(slots)
                + int((record.get("funding_phase") or {}).get("reserved_slots") or 0),
                last_active_at=datetime.now(UTC).isoformat(),
            )

    async def loop(self):
        state = await self.state()
        try:
            while (
                not self.stop_event.is_set()
                and await state.get_setting("research:runtime:desired") == "1"
            ):
                day = datetime.now(ZONE).date().isoformat()
                budget = await self.budget(state)
                finished = await state.get_setting("research:runtime:finished_day")
                blocked = (
                    budget["unknown_outcome_hold"]
                    or budget["context_used"] >= budget["context_daily_limit"]
                    or budget["context_total"] >= budget["context_total_limit"]
                    or budget["concepts_today"] >= budget["concept_daily_limit"]
                )
                if blocked:
                    await self.save(
                        status="waiting_budget",
                        phase="Waiting for budget or outcome review",
                        company="",
                        last_result="Research is on; the shared daily budget, concept ceiling or an uncertain request prevents another charged operation.",
                    )
                elif finished == day:
                    await self.save(
                        status="waiting_evidence",
                        phase="Today’s bounded research round is complete",
                        company="",
                        last_result="Research remains on. Held contacts/sources are not retried repeatedly; the next day can research the queue again.",
                    )
                else:
                    runner = self.batch_factory(
                        state,
                        self.config_loader(),
                        self.brain_factory(state),
                        env=self.env_loader(),
                        active_mode=True,
                        stop_event=self.stop_event,
                        progress=self.progress,
                    )
                    await self.save(
                        status="running",
                        phase="Researching queued companies",
                        last_active_at=datetime.now(UTC).isoformat(),
                    )
                    bootstrap = await state.get_setting(
                        "research:runtime:bootstrap_day"
                    )
                    result = await runner.run(
                        "active_" + day if day == bootstrap else None
                    )
                    if result.get("status") == "not_due":
                        await self.save(
                            status="waiting_evidence",
                            phase="Waiting for the shared 09:00 research window",
                            last_result="The same daily claim is shared with the existing scheduler; no second daily batch.",
                        )
                    elif result.get("status") == "already_running":
                        await self.save(
                            status="waiting_lease",
                            phase="Another authorised research run owns the queue",
                            last_result="Waiting for the existing research lease; no duplicate provider calls.",
                        )
                    elif result.get("status") != "paused":
                        await state.set_setting("research:runtime:finished_day", day)
                        funding = result.get("funding_intake") or {}
                        count = int(funding.get("processed") or 0) + sum(
                            slot.get("status")
                            in {"completed", "error", "interrupted_held"}
                            for slot in result.get("companies", [])
                        )
                        await self.save(
                            status="waiting_evidence",
                            phase="Bounded research round finished",
                            company="",
                            processed=count,
                            last_result=f"Reviewed {count} queued companies; {len(result.get('preview_ids', []))} HR preview updates. Source and contact holds remain visible.",
                        )
                await self.save(
                    next_check_at=(
                        datetime.now(UTC) + timedelta(seconds=self.interval)
                    ).isoformat()
                )
                try:
                    await asyncio.wait_for(
                        self.stop_event.wait(), timeout=self.interval
                    )
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            await self.save(
                status="recovering",
                phase="Interrupted research is held for safe recovery",
                company="",
                last_result="Any uncertain provider request remains reserved; started work is not blindly replayed.",
            )
            raise
        except Exception as exc:  # noqa: BLE001 — lifecycle boundary stops safely and exposes only the error type
            await self.save(
                status="error",
                phase="Research needs attention",
                company="",
                last_result=type(exc).__name__
                + ": queue stopped safely; no outreach was started.",
            )
        finally:
            if await state.get_setting("research:runtime:desired") != "1":
                await self.save(status="stopped", phase="Research stopped", company="")


def create_research_runtime_router(runtime_factory):
    router = APIRouter()

    async def confirmed(request, expected):
        try:
            return await request.json() == expected
        except ValueError:
            return False

    @router.get("/api/research-runtime")
    async def status():
        return await runtime_factory().status()

    @router.post("/api/research-runtime/start")
    async def start(request: Request):
        if not enabled("hr_research"):
            return JSONResponse(
                {"error": "HR research is off. Turn on features.hr_research in campaign.local.yaml."},
                status_code=403,
            )
        if not await confirmed(request, {"confirm_research_only": True}):
            return JSONResponse(
                {"error": "Confirm research-only activation."}, status_code=400
            )
        return {"success": True, **(await runtime_factory().start())}

    @router.post("/api/research-runtime/stop")
    async def stop(request: Request):
        if not await confirmed(request, {"confirm_stop": True}):
            return JSONResponse({"error": "Confirm research stop."}, status_code=400)
        return {"success": True, **(await runtime_factory().stop())}

    return router
