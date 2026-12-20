"""Token-protected dashboard routes; mounted inside the dashboard guard."""

import asyncio
import inspect
from fastapi import APIRouter, HTTPException, Request
from harvey.mailboxes import MailboxService, MailboxError


def create_mailbox_router(state_factory, config_loader, env_loader):
    router = APIRouter()
    background = set()

    async def service():
        state = state_factory()
        if inspect.isawaitable(state):
            state = await state
        await state.init_db()
        return MailboxService(state, config_loader(), env_loader())

    def error(e):
        if isinstance(e, KeyError):
            return HTTPException(404, "Mailbox not found")
        if isinstance(e, (MailboxError, ValueError, TypeError)):
            return HTTPException(400, str(e))
        return HTTPException(503, "Mailbox operation unavailable")

    async def body(request):
        try:
            data = await request.json()
        except Exception:
            raise HTTPException(400, "JSON object required")
        if not isinstance(data, dict):
            raise HTTPException(400, "JSON object required")
        return data

    @router.get("/api/mailboxes")
    async def list_mailboxes():
        try:
            s = await service()
            return {
                "mailboxes": await s.list(),
                "routing": {"mode": "all_campaigns", "inbox_matching": True},
                "global_daily_limit": s.config.channels.email.max_daily_sends,
            }
        except Exception as e:
            raise error(e)

    @router.post("/api/mailboxes", status_code=201)
    async def create_mailbox(request: Request):
        try:
            return await (await service()).create(**await body(request))
        except HTTPException:
            raise
        except Exception as e:
            raise error(e)

    @router.patch("/api/mailboxes/{mailbox_id}")
    async def update_mailbox(mailbox_id: str, request: Request):
        try:
            return await (await service()).update(mailbox_id, **await body(request))
        except HTTPException:
            raise
        except Exception as e:
            raise error(e)

    @router.post("/api/mailboxes/{mailbox_id}/test")
    async def test_mailbox(mailbox_id: str):
        try:
            return await (await service()).test(mailbox_id)
        except Exception as e:
            raise error(e)

    @router.post("/api/mailboxes/{mailbox_id}/auth", status_code=202)
    async def auth_mailbox(mailbox_id: str):
        try:
            s = await service()
            m = await s._get(mailbox_id)
            if m["connection_status"] == "connecting":
                raise HTTPException(409, "This mailbox sign-in is already in progress")
            await s.state.patch_mailbox(mailbox_id, {"connection_status": "connecting"})

            async def connect():
                try:
                    await s.auth(mailbox_id)
                except Exception:
                    await s.state.patch_mailbox(
                        mailbox_id, {"connection_status": "error"}
                    )

            task = asyncio.create_task(connect())
            background.add(task)
            task.add_done_callback(background.discard)
            return {
                "status": "connecting",
                "detail": "Complete sign-in in your browser",
            }
        except HTTPException:
            raise
        except Exception as e:
            raise error(e)

    @router.post("/api/mailboxes/{mailbox_id}/disconnect")
    async def disconnect_mailbox(mailbox_id: str, request: Request):
        try:
            data = await body(request)
            if set(data) - {"pending_action"}:
                raise MailboxError("unsupported disconnect fields")
            return await (await service()).disconnect(
                mailbox_id, data.get("pending_action", "hold")
            )
        except MailboxError as e:
            raise HTTPException(409, str(e))
        except HTTPException:
            raise
        except Exception as e:
            raise error(e)

    return router
