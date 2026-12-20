import os
import tempfile

import pytest
import pytest_asyncio

from harvey.permission_campaign import SETTING, permission_offer
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


@pytest.mark.asyncio
async def test_offer_is_off_until_the_campaign_is_enabled(state):
    assert await permission_offer(state, "Sam", company="Example Pay", funded=True) is None


@pytest.mark.asyncio
async def test_funding_line_only_for_validated_funding(state):
    await state.set_setting(SETTING, "1")
    funded = await permission_offer(state, "Sam", company="Example Pay", funded=True)
    plain = await permission_offer(state, "Sam", company="Example Pay")
    assert "Example Pay raised new funding" in funded["body"]
    assert "funding" not in plain["body"]
    for offer in (funded, plain):
        body = offer["body"]
        assert body.startswith("Hi Sam,") and body.rstrip().endswith("Alex")
        assert body.count("?") == 1 and len(body.split()) <= 90
        assert "$" not in body and "—" not in body


@pytest.mark.asyncio
async def test_a_first_name_is_required(state):
    await state.set_setting(SETTING, "1")
    with pytest.raises(ValueError):
        await permission_offer(state, "", company="Example Pay", funded=True)
