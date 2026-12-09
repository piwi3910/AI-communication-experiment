"""LLM evolver agents keep one event loop across rounds."""

import asyncio

import httpx2

from ace.agents.evolvers import _Loop


def test_rounds_share_one_event_loop_so_pooled_connections_survive() -> None:
    loop = _Loop()

    async def current() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    assert loop.run(current()) is loop.run(current())
    loop.close()


def test_a_pooled_async_client_works_across_rounds() -> None:
    """The failure seen on kw: a client used in round 1 broke round 2 when each round
    ran under its own asyncio.run."""
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json={"ok": True}))
    )
    loop = _Loop()

    async def call() -> int:
        return (await client.get("http://gateway.test/v1/models")).status_code

    assert [loop.run(call()) for _ in range(3)] == [200, 200, 200]
    loop.run(client.aclose())
    loop.close()
