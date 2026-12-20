"""Small shared, durable reservation for background research concepts."""

import json
from datetime import UTC, datetime, timedelta
from harvey.campaign import operator_zone


async def reserve_concept(state, identity, limit):
    local = datetime.now(operator_zone())
    day = local.date().isoformat()
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    key = "research:concept_claim:" + identity
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
            if await cur.fetchone():
                raise ValueError(
                    "This concept already has a completed or uncertain generation; no automatic replay"
                )
        counter = "research:concepts:day:" + day
        async with db.execute(
            "SELECT value FROM settings WHERE key=?", (counter,)
        ) as cur:
            row = await cur.fetchone()
        if row:
            used = int(row[0])
        else:
            async with db.execute(
                "SELECT count(*) FROM usage_events WHERE agent='writer' AND task IN ('Research-only HR preview','Funding growth concept') AND is_error=0 AND created_at>=? AND created_at<?",
                (
                    start.strftime("%Y-%m-%d %H:%M:%S"),
                    (start + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
                ),
            ) as cur:
                used = (await cur.fetchone())[0]
        if used >= limit:
            raise ValueError("Daily research concept ceiling reached")
        await db.execute(
            "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (counter, str(used + 1)),
        )
        await db.execute(
            "INSERT INTO settings(key,value) VALUES (?,?)",
            (key, json.dumps({"day": day, "status": "reserved", "identity": identity})),
        )
        await db.commit()
