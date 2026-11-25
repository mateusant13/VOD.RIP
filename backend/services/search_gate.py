"""Bounded, single-flight offload for expensive archive reads.

Measured on the quiet archive at 40 virtual users: a burst of identical
``/api/archive/search`` calls put every request into ``asyncio.to_thread`` on
the loop's default pool. Twenty concurrent FTS passes took 30 s each and left
``/api/plugins`` at 4.7 s p95 and ``/api/info`` at 2.2 s p95. ``wait_for``
stops the waiter, not the worker, so a timed-out search kept its thread (and
its read on the 19 GB archive) until the query itself gave up.

One worker per distinct key, at most ``workers`` keys at once, on a private
pool: a repeated query costs one pass, and an abandoned query occupies a slot
in this pool only -- never the default pool the cheap routes use.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable


class WorkGate:
    def __init__(self, workers: int, name: str) -> None:
        self._workers = workers
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        # An asyncio lock belongs to the loop that first waits on it; tests run
        # several asyncio.run() loops in one process.
        self._semaphores: dict[Any, asyncio.Semaphore] = {}
        self._inflight: dict[Any, asyncio.Future] = {}

    async def run(self, key: Any, fn: Callable, *args, **kwargs) -> Any:
        """Run *fn* once for equal *key*, sharing its result with all callers."""
        loop = asyncio.get_running_loop()
        shared = self._inflight.get(key)
        if shared is not None:
            return await asyncio.shield(shared)

        slots = self._semaphores.get(loop)
        if slots is None:
            slots = self._semaphores[loop] = asyncio.Semaphore(self._workers)
        shared = loop.create_future()
        self._inflight[key] = shared
        submitted = False
        try:
            await slots.acquire()
            self._pool.submit(self._work, key, shared, fn, args, kwargs, loop, slots)
            submitted = True
        except BaseException:
            if not submitted:
                if self._inflight.get(key) is shared:
                    del self._inflight[key]
                shared.cancel()
            raise
        # shield: one caller's timeout/cancel must not cancel the shared pass.
        return await asyncio.shield(shared)

    def _work(self, key, shared, fn, args, kwargs, loop, slots) -> None:
        try:
            result = fn(*args, **kwargs)
            error = None
        except BaseException as exc:  # the waiter must see every failure
            result = None
            error = exc

        def finish() -> None:
            if self._inflight.get(key) is shared:
                del self._inflight[key]
            slots.release()
            if not shared.done():
                if error is not None:
                    shared.set_exception(error)
                else:
                    shared.set_result(result)

        try:
            loop.call_soon_threadsafe(finish)
        except RuntimeError:  # loop closed: still hand the slot back
            slots.release()
