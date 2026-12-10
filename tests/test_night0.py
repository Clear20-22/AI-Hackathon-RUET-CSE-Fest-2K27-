import asyncio

import httpx

from app.main import app
from tests.conftest import NIGHT0
from tools.replay import run


def test_night0_replay(stub_translator):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await run(str(NIGHT0), "http://t", False, client=c)
    assert asyncio.run(go()) == 0
