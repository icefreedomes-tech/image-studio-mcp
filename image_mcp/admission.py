"""Bound reference loading and provider execution, including disconnected callers."""
from __future__ import annotations

import asyncio


class Admission:
    def __init__(self, limit=2, max_pending=16):
        self.gate = asyncio.Semaphore(limit)
        self.max_pending = max_pending
        self.pending = 0
        self.active = set()

    def _finished(self, task):
        self.active.discard(task)
        if not task.cancelled():
            task.exception()  # a disconnected caller may no longer await the result

    async def run(self, work):
        if self.pending >= self.max_pending:
            raise ValueError("image service busy; retry later without replaying a paid request")
        self.pending += 1
        try:
            await self.gate.acquire()
        except BaseException:
            self.pending -= 1
            raise
        abandoned = asyncio.Event()

        async def leased():
            try:
                return await work(abandoned)
            finally:
                self.pending -= 1
                self.gate.release()

        try:
            task = asyncio.create_task(leased())
        except BaseException:
            self.pending -= 1
            self.gate.release()
            raise
        self.active.add(task)
        task.add_done_callback(self._finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Keep the lease through outstanding worker I/O. Work checks this
            # flag before reserving; once paid it finishes and saves exactly once.
            abandoned.set()
            raise
