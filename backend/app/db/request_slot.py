"""Admit request-scoped database work without holding a thread while waiting.

A sync FastAPI dependency borrows its pooled connection on a threadpool thread,
and the sync route that uses the connection then needs a thread of its own.
Under a burst every thread can end up inside a borrow, waiting for a connection
that only a route without a thread could return: the process stalls until the
pool timeout fails all of them. Raising the thread count only moves the burst
size at which it happens.

The slot is taken first, on the event loop, so a waiting request holds no
thread. At most `min(DB_POOL_MAX_SIZE, HTTP_THREADPOOL_TOKENS)` requests per
process hold a slot; each can always get a thread, so the ones holding
connections always finish and return them. A request waits for a slot no
longer than the pool timeout, then gets the same 503 a pool timeout gives.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from weakref import WeakKeyDictionary

from fastapi import HTTPException, Request

BUSY_DETAIL = "database is busy; retry shortly"


def _gate(state, size: int) -> asyncio.Semaphore:
    # A semaphore belongs to one event loop; tests and load drivers start new ones.
    gates = getattr(state, "database_slots", None)
    if gates is None:
        gates = state.database_slots = WeakKeyDictionary()
    loop = asyncio.get_running_loop()
    gate = gates.get(loop)
    if gate is None:
        gate = gates[loop] = asyncio.Semaphore(size)
    return gate


async def request_database_slot(request: Request) -> AsyncIterator[None]:
    """Hold one of the process's database slots for the rest of the request."""
    state = request.app.state
    if getattr(state, "override_conn", None) is not None:
        yield  # a test connection is shared, not borrowed
        return
    settings = state.settings
    size = min(settings.db_pool_max_size, settings.http_threadpool_tokens)
    if size <= 0:
        yield  # unpooled connections never wait on each other
        return
    gate = _gate(state, size)
    try:
        await asyncio.wait_for(gate.acquire(), settings.db_pool_timeout_seconds)
    except TimeoutError:
        raise HTTPException(503, BUSY_DETAIL, headers={"Retry-After": "1"}) from None
    try:
        yield
    finally:
        gate.release()
