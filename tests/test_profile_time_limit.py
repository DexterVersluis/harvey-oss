"""Reading websites rides along a sender cycle: it is bounded, and a batch
cut off by a time limit closes its run instead of staying "running"."""

import asyncio
import os
import tempfile

import pytest
import pytest_asyncio

import harvey.main as main
from harvey.collectors import profile as profile_mod
from harvey.models.company import Company
from harvey.signals import seed_signal_catalog
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmp:
        sm = StateManager(os.path.join(tmp, "t.db"))
        await sm.init_db()
        await seed_signal_catalog(sm)
        await sm.set_signal_status("HIRING_ROLE", "confirmed")
        yield sm


async def _runs(state):
    async with state._connect() as db:
        async with db.execute("SELECT stage, status, ended_at FROM runs") as cur:
            return [tuple(r) for r in await cur.fetchall()]


@pytest.mark.asyncio
async def test_a_cut_off_profile_batch_closes_its_run(state, monkeypatch):
    async def hang(self, companies, run_id=None):
        await asyncio.sleep(3600)
    monkeypatch.setattr(profile_mod.ProfileCollector, "run", hang)
    company_id = await state.add_company(Company(name="Example Pay", domain="pay.example"))
    company = await state.get_company(company_id)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(profile_mod.profile_companies(state, [company]), timeout=3)
    [(stage, status, ended_at)] = await _runs(state)
    assert (stage, status) == ("profile", "stopped") and ended_at


@pytest.mark.asyncio
async def test_profiling_in_a_cycle_stops_at_its_own_limit(state, monkeypatch):
    started = []

    async def slow(state, limit=25, config=None):
        started.append(limit)
        await asyncio.sleep(3600)
    monkeypatch.setattr(main, "run_profile_stage", slow)
    monkeypatch.setattr(main, "PROFILE_TIMEOUT_SECONDS", 0.2)
    assert main.PROFILE_TIMEOUT_SECONDS < main.CYCLE_TIMEOUT_SECONDS

    async def replies():
        return True
    # Profiling no longer takes the whole cycle (and the reply reading) down.
    outcomes = await main._run_agents([("read_replies", replies()),
                                       ("profile", main._bounded_profile(state, None))])
    assert outcomes == {"read_replies": True, "profile": None} and started == [25]


def test_the_profile_limit_leaves_room_in_the_cycle():
    assert main.PROFILE_TIMEOUT_SECONDS <= main.CYCLE_TIMEOUT_SECONDS / 2
