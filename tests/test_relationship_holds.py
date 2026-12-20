"""The relationship-hold review command: one step, traceable, and accepted by
the daily HR round. Fictional domains only."""

import json
from datetime import timedelta

import pytest

from harvey import relationship_holds as rh
from harvey.hr_daily import DailyHrResearch

from tests.test_hr_daily import NOW, FakeCollector, daily  # noqa: F401  (fixture)


async def _expire(state, days=31):
    old = json.loads(await state.get_setting(rh.KEY))
    old["observed_at"] = (NOW - timedelta(days=days)).isoformat()
    await state.set_setting(rh.KEY, json.dumps(old))


@pytest.mark.asyncio
async def test_expired_review_blocks_and_a_recorded_review_unblocks_the_round(daily):
    state, cfg, _ = daily
    await _expire(state)
    run = DailyHrResearch(state, cfg, None, clock=lambda: NOW, collector=FakeCollector())
    assert (await run.run())["status"] == "relationship_review_needed"
    assert not (await rh.status(state, now=NOW))["current"]

    change = await rh.review(state, source="CRM review (fictional)", add=["New-Talk.example"], now=NOW)
    assert change["added"] == ["new-talk.example"]
    assert (await rh.status(state, now=NOW))["current"]
    assert (await run.run())["status"].startswith("completed")


@pytest.mark.asyncio
async def test_review_keeps_the_list_records_reasons_and_history(daily):
    state, _, _ = daily
    await rh.review(state, source="first", add=["a.example", "www.b.example"], now=NOW)
    later = NOW + timedelta(days=1)
    change = await rh.review(state, source="second", add=["a.example"],
                             remove={"b.example": "CRM shows the deal closed as lost"}, now=later)
    snapshot = json.loads(await state.get_setting(rh.KEY))
    assert snapshot["domains"] == ["crm-held.example", "a.example"]
    assert snapshot["reviewed"] is True and snapshot["source"] == "second"
    assert change == {"added": [], "removed": {"b.example": "CRM shows the deal closed as lost"},
                      "domains": 2, "observed_at": snapshot["observed_at"]}
    history = json.loads(await state.get_setting(rh.HISTORY))
    assert len(history) == 2
    # Every earlier snapshot is kept whole, so a review can be undone.
    assert "b.example" in history[1]["previous"]["domains"]
    assert history[1]["removed"] == {"b.example": "CRM shows the deal closed as lost"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, message", [
    ({"source": ""}, "source"),
    ({"source": "x", "add": ["not a domain"]}, "Not a domain"),
    ({"source": "x", "remove": {"crm-held.example": " "}}, "needs a reason"),
    ({"source": "x", "remove": {"never-held.example": "gone"}}, "not on the hold list"),
    ({"source": "x", "remove": {"crm-held.example": "gone"}}, "empty"),
    ({"source": "x", "customer_coverage": "fine"}, "coverage"),
])
async def test_bad_reviews_write_nothing(daily, kwargs, message):
    state, _, _ = daily
    before = await state.get_setting(rh.KEY)
    with pytest.raises(rh.HoldReviewError, match=message):
        await rh.review(state, now=NOW, **kwargs)
    assert await state.get_setting(rh.KEY) == before
    assert not await state.get_setting(rh.HISTORY)


@pytest.mark.parametrize("snapshot, current", [
    ({"reviewed": True, "observed_at": NOW.isoformat(), "domains": ["a.example"]}, True),
    ({"reviewed": True, "observed_at": "2026-10-30T02:00:00Z", "domains": ["a.example"]}, True),
    ({"reviewed": False, "observed_at": NOW.isoformat(), "domains": ["a.example"]}, False),
    ({"reviewed": True, "observed_at": NOW.isoformat(), "domains": []}, False),
    ({"reviewed": True, "observed_at": "2026-10-30T02:00:00", "domains": ["a.example"]}, False),
    ({"reviewed": True, "observed_at": (NOW - timedelta(days=30, seconds=1)).isoformat(),
      "domains": ["a.example"]}, False),
    ({"reviewed": True, "observed_at": (NOW + timedelta(minutes=1)).isoformat(),
      "domains": ["a.example"]}, False),
    ({}, False),
])
def test_is_current_matches_the_thirty_day_rule(snapshot, current):
    assert rh.is_current(snapshot, NOW) is current


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["[]", "null", "not json"])
async def test_a_damaged_snapshot_reads_as_review_needed(daily, raw):
    state, _, _ = daily
    await state.set_setting(rh.KEY, raw)
    assert (await rh.status(state, now=NOW))["current"] is False
    change = await rh.review(state, source="fresh review", add=["a.example"], now=NOW)
    assert change["domains"] == 1 and (await rh.status(state, now=NOW))["current"]
