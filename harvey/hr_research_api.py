"""Authenticated native research actions; deliberately no sending agent imports."""

import asyncio
import json
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from harvey.campaign import enabled
from harvey.hr_research import (
    HrResearch,
    lead_review,
    enable_research_only,
    RESEARCH_REASON,
)


def _feature_on(request: Request):
    """Every action here is an optional feature; reading status is not."""
    if request.method == "GET":
        return
    feature = "funding_intake" if "/funding-research/" in request.url.path else "hr_research"
    if not enabled(feature):
        raise HTTPException(
            status_code=403,
            detail=f"Turn on features.{feature} in campaign.local.yaml first.",
        )


def create_hr_research_router(state_factory, config_loader, brain_factory):
    router = APIRouter(dependencies=[Depends(_feature_on)])
    tasks = set()
    running = False

    @router.get("/api/hr-research")
    async def status(company_id: str = ""):
        state = state_factory()
        await state.init_db()
        report = json.loads(
            await state.get_setting(
                "hr:last_run:" + company_id if company_id else "hr:last_run"
            )
            or "{}"
        )
        from harvey.hr_daily import daily_status
        from harvey.config import load_env

        return {
            "daily": await daily_status(state),
            "mode": "research_only"
            if await state.get_setting("research_only") == "1"
            else "inactive",
            "running": running,
            "last_run": report,
            "leads": await lead_review(state, config_loader()),
            "context_used": int(await state.get_setting("context:credits:total") or 0),
            "context_limit": load_env().context_dev_total_credits,
            "verifier_calls": int(
                await state.get_setting("context_setup:verifier_calls") or 0
            ),
            "verifier_limit": 50,
            "continuous_worker": False,
        }

    @router.post("/api/hr-research/{company_id}/collect")
    async def collect(company_id: str, request: Request):
        nonlocal running
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict) or set(body) - {"source_urls"}:
            return JSONResponse(
                {
                    "message": "Provide source URLs, or leave them empty for bounded free discovery."
                },
                status_code=400,
            )
        urls = body.get("source_urls") or []
        if not isinstance(urls, list) or len(urls) > 12:
            return JSONResponse(
                {"message": "Use at most twelve public source URLs."}, status_code=400
            )
        state = state_factory()
        await state.init_db()
        if not await state.get_company(company_id):
            return JSONResponse({"message": "Company not found"}, status_code=404)
        if running:
            return JSONResponse(
                {"message": "A bounded research run is already active."},
                status_code=409,
            )
        await enable_research_only(state)
        running = True

        async def work():
            nonlocal running
            try:
                await HrResearch(state, config_loader(), brain_factory(state)).collect(
                    company_id, urls
                )
            finally:
                running = False

        task = asyncio.create_task(work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"success": True, "mode": "research_only", "message": RESEARCH_REASON}

    @router.post("/api/hr-research/{company_id}/preview")
    async def preview(company_id: str, request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) - {
                "person_name",
                "person_title",
            }:
                raise ValueError(
                    "Use the named senior role from the verified HR event."
                )
            state = state_factory()
            await state.init_db()
            await enable_research_only(state)
            result = await HrResearch(
                state, config_loader(), brain_factory(state)
            ).preview(
                company_id,
                person_name=body.get("person_name", ""),
                person_title=body.get("person_title", ""),
            )
            return {"success": True, "preview": result}
        except ValueError as exc:
            return JSONResponse({"message": str(exc)}, status_code=409)

    @router.get("/api/funding-research")
    async def funding_status_api():
        from harvey.funding_intake import funding_status

        state = state_factory()
        await state.init_db()
        return await funding_status(state, config_loader())

    @router.post("/api/funding-research/{entry_id}/review")
    async def funding_review(entry_id: str, request: Request):
        from harvey.funding_intake import relationship_hold

        body = await request.json()
        if body != {"confirm_review": True}:
            return JSONResponse(
                {"message": "Confirm review only; this does not approve sending."},
                status_code=400,
            )
        state = state_factory()
        await state.init_db()
        key = "funding:entry:" + entry_id
        row = json.loads(await state.get_setting(key) or "null")
        if not row:
            return JSONResponse(
                {"message": "Funding research record not found"}, status_code=404
            )
        hold = await relationship_hold(
            state, row["payload"], config_loader(), origin=row.get("origin")
        )
        if hold:
            return JSONResponse({"message": hold}, status_code=409)
        row["user_reviewed"] = True
        row["user_approved"] = False
        row["send_ready"] = False
        await state.set_setting(key, json.dumps(row))
        return {
            "success": True,
            "scope": "Reviewed research only; no outreach approval",
        }

    @router.post("/api/hr-research/release-lock")
    async def release(request: Request):
        body = await request.json()
        if (
            not isinstance(body, dict)
            or body.get("confirm") != "release research-only delivery lock"
        ):
            return JSONResponse(
                {
                    "message": "Explicit sending authorization is required before releasing the research-only lock."
                },
                status_code=409,
            )
        state = state_factory()
        await state.init_db()
        from datetime import datetime, timezone
        from harvey.hr_research import RELEASED

        await state.delete_setting("research_only")
        await state.set_setting(RELEASED, datetime.now(timezone.utc).isoformat())
        # Deliberately remain paused. Resuming delivery is a separate explicit action.
        await state.set_setting(
            "sending_paused",
            "Research reviewed; delivery remains paused until explicitly resumed",
        )
        return {"success": True, "sending_paused": True}

    return router
