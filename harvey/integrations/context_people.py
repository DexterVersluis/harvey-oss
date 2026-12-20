"""Context FAST people search with durable, conservative credit reservations.

No enrichment, retries, email claims or implicit company qualification. A first
200-credit lifetime allowance cannot be reset by restarting a run or process.
Unknown outcomes retain their reservation, are never replayed and stop the
rest of that run. A later run continues with other requests; three unknown
outcomes on one day hold every charged request until reviewed.

A definite failure (HTTP 400 or 5xx that reports 0 credits) is a known
outcome, not an unknown one: it is recorded as ``rejected`` with the error body, never
sent again, does not stop the run and does not count toward the hold. The
caller decides what to do with that exact request (discovery drops the cursor).
"""

import hashlib
import json
import time
from datetime import datetime, timezone

import httpx

INITIAL_CREDIT_CAP = 200
PAGE_CREDITS = 10
CACHE_SECONDS = 86400
UNKNOWN_HOLD = 3
STALE_PENDING_SECONDS = 3600
ERROR_BODY_CHARS = 2000
ENDPOINT = "https://api.context.dev/v1/people/search"


async def _upsert(db, key, value):
    await db.execute(
        "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


async def _count_unknown(db, day):
    key = "context:unknown:day:" + day
    async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
        row = await cur.fetchone()
    count = int(row[0]) + 1 if row else 1
    await _upsert(db, key, str(count))
    return count


class ContextPeopleError(RuntimeError):
    pass


class ContextSourceIncomplete(ContextPeopleError):
    """A charged page came back incomplete or oversized. The charge is known
    and the request is recorded, so it never retries, but it is a problem of
    that one page and does not hold every other Context request."""


class ContextRequestSettled(ContextPeopleError):
    """This exact request already has a recorded outcome and is never sent
    again. It says nothing about any other request, so a caller moves on to
    a different request instead of stopping."""


class ContextRequestUnresolved(ContextRequestSettled):
    """An earlier attempt at this exact request ended without a known outcome.
    Its reservation stays spent; the request is never replayed."""


class ContextRequestRejected(ContextRequestSettled):
    """Context refused or failed this exact request (HTTP 400 or 5xx, 0
    credits). Known outcome:
    the request is never sent again, but the run and other requests go on."""


def _definite_failure(status_code):
    """400 (the request itself is wrong) or 5xx (Context failed it): with 0
    credits reported, nothing was charged and the outcome is known. A 429
    or other 4xx keeps the ordinary handling (the run stops)."""
    return status_code == 400 or 500 <= status_code <= 599


def _definite_status(error):
    import re

    match = re.search(r"\(HTTP (\d{3})\)", str(error or ""))
    return bool(match) and _definite_failure(int(match.group(1)))


def _rejected(record):
    """A definite 0-credit HTTP 400 or 5xx. Records written before the
    ``rejected`` status existed have the same shape as an error with 0
    credits consumed."""
    if record.get("status") == "rejected":
        return True
    return (
        record.get("status") == "error"
        and record.get("credits_consumed") == 0
        and not record.get("reserved")
        and _definite_status(record.get("error"))
    )


def _error_body(response, payload):
    """The bounded error body for diagnosis, without credit metadata."""
    if isinstance(payload, dict):
        body = json.dumps(
            {k: v for k, v in payload.items() if k != "key_metadata"}, sort_keys=True
        )
    else:
        body = response.text
    return body[:ERROR_BODY_CHARS]


def _non_200_body(response):
    if response is None or response.status_code == 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return _error_body(response, payload)


class ContextPeople:
    def __init__(self, state, env, run_id, *, transport=None):
        self.state, self.env, self.run_id = state, env, run_id
        self.transport = transport

    async def _claim(self, key, credits=PAGE_CREDITS, operation=""):
        day = datetime.now(timezone.utc).date().isoformat()
        limits = {
            "context:credits:total": self.env.context_dev_total_credits,
            "context:credits:day:" + day: self.env.context_dev_daily_credits,
            "context:credits:run:" + self.run_id: self.env.context_dev_run_credits,
        }
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")

            async def read(name):
                async with db.execute(
                    "SELECT value FROM settings WHERE key=?", (name,)
                ) as cur:
                    row = await cur.fetchone()
                    return row[0] if row else ""

            # A dated, explicit policy-cutover grant adds new allowance without
            # rewriting historical day or lifetime spending. Future days have0.
            limits["context:credits:day:" + day] += int(
                await read("context:daily_policy_baseline:" + day) or 0
            )
            cached = await read(key)
            if cached:
                record = json.loads(cached)
                if _rejected(record):
                    # Known failure: no request is made and nothing is reserved.
                    raise ContextRequestRejected(
                        "Context failed this request earlier (0 credits); not sent again"
                    )
                if (
                    record["status"] == "pending"
                    and time.time() - record.get("at", 0) < STALE_PENDING_SECONDS
                ):
                    # Still in flight in another process: not settled yet.
                    raise ContextPeopleError(
                        "Context has an unresolved request; review before any further search"
                    )
                if record["status"] != "complete":
                    raise ContextRequestUnresolved(
                        "Context request has an unresolved outcome; review before retrying"
                    )
                if time.time() - record["at"] < CACHE_SECONDS:
                    return record["response"], []
            if await read("context:hold"):
                raise ContextPeopleError(
                    "Context usage is on hold; review the previous request"
                )
            if await read("context:stop:run:" + self.run_id):
                raise ContextPeopleError(
                    "Context stopped for this run after an unresolved request"
                )
            # A task cancellation or process death can bypass _finish. A fresh
            # pending claim blocks every new charged request: only one request
            # is in flight. One older than an hour belongs to a dead process;
            # it keeps its reservation, is never replayed, and counts as an
            # unknown outcome.
            async with db.execute(
                "SELECT key,value FROM settings WHERE key LIKE 'context:request:%'"
            ) as cursor:
                pending_records = await cursor.fetchall()
            for pending_key, raw in pending_records:
                record = json.loads(raw)
                if record.get("status") != "pending":
                    continue
                if time.time() - record.get("at", 0) < STALE_PENDING_SECONDS:
                    raise ContextPeopleError(
                        "Context has an unresolved request; review before any further search"
                    )
                record.update(status="error", error="Process ended before the outcome was known")
                await db.execute(
                    "UPDATE settings SET value=? WHERE key=?", (json.dumps(record), pending_key)
                )
                await _count_unknown(db, day)
            source_count_key = None
            if operation in ("source_search", "markdown_scrape"):
                from harvey.campaign import operator_zone

                local_day = (
                    datetime.now(operator_zone()).date().isoformat()
                )
                source_day_key = "context:source:credits:day:" + local_day
                source_count_key = (
                    "context:source:requests:" + operation + ":" + local_day
                )
                # Adopt already charged legacy source requests, without resetting
                # the existing lifetime total or treating people pages as sources.
                if not await read(source_day_key):
                    totals = {"source_search": 0, "markdown_scrape": 0}
                    spent = 0
                    async with db.execute(
                        "SELECT value FROM settings WHERE key LIKE 'context:request:%'"
                    ) as cursor:
                        records = await cursor.fetchall()
                    for (value,) in records:
                        record = json.loads(value)
                        if (
                            datetime.fromtimestamp(
                                record.get("at", 0), operator_zone()
                            )
                            .date()
                            .isoformat()
                            != local_day
                        ):
                            continue
                        payload = record.get("response") or {}
                        kind = record.get("operation") or (
                            "markdown_scrape"
                            if "markdown" in payload
                            else "source_search"
                            if "results" in payload and "next_cursor" not in payload
                            else ""
                        )
                        if kind in totals:
                            totals[kind] += 1
                            spent += (
                                record.get("credits_consumed")
                                or record.get("reserved")
                                or 0
                            )
                    await db.execute(
                        "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                        (source_day_key, str(spent)),
                    )
                    for kind, count in totals.items():
                        await db.execute(
                            "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
                            (
                                "context:source:requests:" + kind + ":" + local_day,
                                str(count),
                            ),
                        )
                limits[source_day_key] = self.env.context_dev_source_daily_credits
                if int(await read(source_count_key) or 0) >= (
                    self.env.context_dev_source_searches
                    if operation == "source_search"
                    else self.env.context_dev_source_scrapes
                ):
                    raise ContextPeopleError(
                        "Daily source request ceiling reached; no request made"
                    )
            for name, limit in limits.items():
                value = int(await read(name) or 0)
                if value + credits > limit:
                    raise ContextPeopleError(
                        "Context credit ceiling reached; no request made"
                    )
            for name in limits:
                await db.execute(
                    "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (name, str(int(await read(name) or 0) + credits)),
                )
            if source_count_key:
                await db.execute(
                    "INSERT INTO settings(key,value) VALUES (?,1) ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1",
                    (source_count_key,),
                )
            await db.execute(
                "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    key,
                    json.dumps(
                        {
                            "status": "pending",
                            "at": time.time(),
                            "reserved": credits,
                            "operation": operation,
                            "run_id": self.run_id,
                        }
                    ),
                ),
            )
            await db.commit()
            return None, list(limits)

    async def _finish(
        self, key, counters, payload, usage, *, error="", reservation=PAGE_CREDITS,
        hold=True, error_body=None, rejected=False,
    ):
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if usage is not None:
                for name in counters:
                    await db.execute(
                        "UPDATE settings SET value=CAST(value AS INTEGER)-? WHERE key=?",
                        (reservation - usage, name),
                    )
            async with db.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ) as cursor:
                claim = await cursor.fetchone()
            operation = json.loads(claim[0]).get("operation", "") if claim else ""
            # Only a 0-credit outcome can be a rejection; anything else keeps
            # the ordinary error handling.
            rejected = rejected and bool(error) and usage == 0
            record = {
                "operation": operation,
                "run_id": self.run_id,
                "status": "rejected" if rejected else "error" if error else "complete",
                "at": time.time(),
                "reserved": reservation if usage is None else 0,
                "credits_consumed": usage,
            }
            if error:
                record["error"] = error
            if error and error_body is not None:
                record["error_body"] = error_body
            if rejected:
                pass  # known failure: no run stop, no unknown count, no hold
            elif error and hold:
                # The failed request itself stays recorded and is not replayed.
                # Stop the rest of this run; hold everything only on repeats.
                await _upsert(db, "context:stop:run:" + self.run_id, error)
                if usage is None:
                    day = datetime.now(timezone.utc).date().isoformat()
                    if await _count_unknown(db, day) >= UNKNOWN_HOLD:
                        await _upsert(db, "context:hold", error)
            else:
                record["response"] = payload
            await db.execute(
                "UPDATE settings SET value=? WHERE key=?", (json.dumps(record), key)
            )
            await db.commit()

    async def search(self, query, *, cursor=""):
        if not self.env.context_dev_api_key:
            raise ContextPeopleError("CONTEXT_DEV_API_KEY is missing")
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ContextPeopleError("Context FAST query must contain 1–500 characters")
        body = {"query": query, "mode": "fast"}
        if cursor:
            body["cursor"] = cursor
        key = (
            "context:request:"
            + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        )
        cached, counters = await self._claim(key)
        if cached is not None:
            return cached
        usage = None
        response = None
        try:
            async with httpx.AsyncClient(
                timeout=40, transport=self.transport, follow_redirects=False
            ) as client:
                response = await client.post(
                    ENDPOINT,
                    headers={"Authorization": "Bearer " + self.env.context_dev_api_key},
                    json=body,
                )
            payload = response.json()
            metadata = (
                payload.get("key_metadata", {}) if isinstance(payload, dict) else {}
            )
            charged, remaining = (
                metadata.get("credits_consumed"),
                metadata.get("credits_remaining"),
            )
            if (
                type(charged) is int
                and charged in (0, PAGE_CREDITS)
                and type(remaining) is int
                and remaining >= 0
            ):
                usage = charged
            if usage is None:
                raise ContextPeopleError(
                    "Context credit usage is unknown; further requests held"
                )
            header = response.headers.get("X-Credits-Used")
            if header is not None and header != str(usage):
                usage = None
                raise ContextPeopleError(
                    "Context credit usage disagrees; further requests held"
                )
            if response.status_code != 200:
                message = (
                    "Context request stopped (HTTP "
                    + str(response.status_code)
                    + "); no automatic retry"
                )
                if _definite_failure(response.status_code) and usage == 0:
                    raise ContextRequestRejected(message)
                raise ContextPeopleError(message)
            if (
                not isinstance(payload.get("results"), list)
                or len(payload["results"]) > 10
            ):
                raise ContextPeopleError("Context returned an invalid people page")
            if payload.get("next_cursor") is not None and not isinstance(
                payload["next_cursor"], str
            ):
                raise ContextPeopleError("Context returned an invalid cursor")
            # Only fields needed for person identity and current employer. Email
            # fields, if added upstream, never bypass Harvey verification.
            safe = {
                "results": [
                    {k: p.get(k) for k in ("name", "profiles", "location", "role")}
                    for p in payload["results"]
                    if isinstance(p, dict)
                ],
                "next_cursor": payload.get("next_cursor"),
                "request_id": str(payload.get("request_id") or "")[:200],
                "credits_consumed": usage,
                "credits_remaining": remaining,
            }
            await self._finish(key, counters, safe, usage)
            return safe
        except Exception as exc:
            message = (
                str(exc)
                if isinstance(exc, ContextPeopleError)
                else "Context request failed; outcome held for review"
            )
            rejected = isinstance(exc, ContextRequestRejected)
            await self._finish(
                key, counters, None, usage, error=message,
                error_body=_non_200_body(response), rejected=rejected,
            )
            raise (ContextRequestRejected if rejected else ContextPeopleError)(
                message
            ) from None


class ContextSource:
    """One-credit Markdown fallback sharing the PEOPLE ledger and unknown hold."""

    def __init__(self, state, env, run_id, *, transport=None):
        self.budget = ContextPeople(state, env, run_id, transport=transport)
        self.env, self.transport = env, transport

    async def scrape(self, url):
        from urllib.parse import urlsplit
        import ipaddress

        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (
            parsed.scheme not in ("https", "http")
            or parsed.username
            or parsed.password
            or "." not in host
            or host.endswith((".local", ".localhost", ".internal"))
        ):
            raise ContextPeopleError("Use a public source URL")
        try:
            if not ipaddress.ip_address(host).is_global:
                raise ContextPeopleError("Use a public source URL")
        except ValueError:
            pass
        if not self.env.context_dev_api_key:
            raise ContextPeopleError("CONTEXT_DEV_API_KEY is missing")
        body = {
            "url": url,
            "formats": {"markdown": True},
            "sharedParams": {"mainContentOnly": True},
        }
        key = (
            "context:request:"
            + hashlib.sha256(
                json.dumps(
                    {"operation": "markdown_scrape", "body": body}, sort_keys=True
                ).encode()
            ).hexdigest()
        )
        cached, counters = await self.budget._claim(
            key, credits=1, operation="markdown_scrape"
        )
        if cached is not None:
            return {**cached, "cache_hit": True, "credits_consumed_this_call": 0}
        usage = None
        response = None
        try:
            async with httpx.AsyncClient(
                timeout=45, transport=self.transport, follow_redirects=False
            ) as client:
                response = await client.post(
                    "https://api.context.dev/v1/web/scrape",
                    headers={"Authorization": "Bearer " + self.env.context_dev_api_key},
                    json=body,
                )
            payload = response.json()
            meta = payload.get("key_metadata", {}) if isinstance(payload, dict) else {}
            charged, remaining = (
                meta.get("credits_consumed"),
                meta.get("credits_remaining"),
            )
            if (
                type(charged) is int
                and charged in (0, 1)
                and type(remaining) is int
                and remaining >= 0
            ):
                usage = charged
            if response.headers.get("X-Credits-Used", str(usage)) != str(usage):
                usage = None
            if usage is None:
                raise ContextPeopleError(
                    "Context source usage is unknown; further requests held"
                )
            if response.status_code != 200:
                raise ContextPeopleError(
                    "Context source stopped (HTTP "
                    + str(response.status_code)
                    + "); no automatic retry"
                )
            markdown = payload.get("markdown", {})
            if (
                markdown.get("success") is not True
                or not isinstance(markdown.get("data"), str)
                or payload.get("isPartial")
            ):
                raise ContextSourceIncomplete(
                    "Context did not return a complete Markdown source"
                )
            if len(markdown["data"]) > 2000000:
                raise ContextSourceIncomplete("Context source exceeds the bounded page size")
            result = {
                "markdown": markdown["data"],
                "metadata": payload.get("metadata") or {},
                "request_id": str(payload.get("request_id") or "")[:200],
                "credits_consumed": usage,
                "credits_remaining": remaining,
                "cache_hit": False,
                "credits_consumed_this_call": usage,
            }
            await self.budget._finish(key, counters, result, usage, reservation=1)
            return result
        except Exception as exc:
            message = (
                str(exc)
                if isinstance(exc, ContextPeopleError)
                else "Context source failed; unknown outcome held"
            )
            await self.budget._finish(
                key, counters, None, usage, error=message, reservation=1,
                hold=not (isinstance(exc, ContextSourceIncomplete) and usage is not None),
                error_body=_non_200_body(response),
            )
            raise ContextPeopleError(message) from None


class ContextWeb(ContextSource):
    """One-credit source discovery; same crash-safe ledger as people/scrape."""

    async def search(self, query):
        if not self.env.context_dev_api_key:
            raise ContextPeopleError("CONTEXT_DEV_API_KEY is missing")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
            raise ContextPeopleError("Use a bounded source query")
        body = {
            "query": query.strip(),
            "numResults": 10,
            "markdownOptions": {"enabled": False},
            "highlightsOptions": {"enabled": False},
        }
        key = (
            "context:request:"
            + hashlib.sha256(
                json.dumps(
                    {"operation": "source_search", "body": body}, sort_keys=True
                ).encode()
            ).hexdigest()
        )
        cached, counters = await self.budget._claim(
            key, credits=1, operation="source_search"
        )
        if cached is not None:
            return {**cached, "cache_hit": True, "credits_consumed_this_call": 0}
        usage = None
        response = None
        try:
            async with httpx.AsyncClient(
                timeout=40, transport=self.transport, follow_redirects=False
            ) as client:
                response = await client.post(
                    "https://api.context.dev/v1/web/search",
                    headers={"Authorization": "Bearer " + self.env.context_dev_api_key},
                    json=body,
                )
            payload = response.json()
            meta = payload.get("key_metadata", {}) if isinstance(payload, dict) else {}
            charged, remaining = (
                meta.get("credits_consumed"),
                meta.get("credits_remaining"),
            )
            if (
                type(charged) is int
                and charged in (0, 1)
                and type(remaining) is int
                and remaining >= 0
            ):
                usage = charged
            if response.headers.get("X-Credits-Used", str(usage)) != str(usage):
                usage = None
            if usage is None:
                raise ContextPeopleError(
                    "Context source-search usage is unknown; further requests held"
                )
            if response.status_code != 200:
                raise ContextPeopleError(
                    "Context source search stopped (HTTP "
                    + str(response.status_code)
                    + "); no automatic retry"
                )
            rows = payload.get("results")
            if not isinstance(rows, list) or len(rows) > 10 or payload.get("partial"):
                raise ContextPeopleError(
                    "Context returned an incomplete source-search page"
                )
            if any(
                not isinstance(r, dict) or not isinstance(r.get("url"), str)
                for r in rows
            ):
                raise ContextPeopleError("Context returned invalid source URLs")
            result = {
                "results": [
                    {k: r.get(k) for k in ("url", "title", "description")} for r in rows
                ],
                "request_id": str(payload.get("request_id") or "")[:200],
                "credits_consumed": usage,
                "credits_remaining": remaining,
                "cache_hit": False,
                "credits_consumed_this_call": usage,
            }
            await self.budget._finish(key, counters, result, usage, reservation=1)
            return result
        except Exception as exc:
            message = (
                str(exc)
                if isinstance(exc, ContextPeopleError)
                else "Context source search failed; unknown outcome held"
            )
            await self.budget._finish(
                key, counters, None, usage, error=message, reservation=1,
                error_body=_non_200_body(response),
            )
            raise ContextPeopleError(message) from None
