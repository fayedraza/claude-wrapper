"""Live run updates as Server-Sent Events (Story 3.2).

The mirror announces every write on the run's Redis channel. A stream
subscribes first, then sends the current snapshot, then re-reads the mirror
on each announcement. Every message is a full `RunView`, so a missed or
repeated announcement can't leave the browser wrong; a periodic re-read
covers announcements that never arrived. The stream ends once the run has a
terminal status.

Events: `run` (a `RunView`) and `error` (the standard error envelope, sent
before closing). Idle streams send comments so a dead connection is noticed.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable

import anyio
import redis

from .errors import RunCorruptError, RunNotFoundError, StoreUnavailableError
from .mirror import Mirror, run_channel
from .models import TERMINAL_STATUSES, RunView
from .store import redis_call

logger = logging.getLogger(__name__)

# How long one wait blocks its worker thread, and so how long a closed
# browser tab can keep its stream alive.
WAIT_SECONDS = 1.0
# Re-read this often without an announcement. The age is only checked after a
# wait, so a lost announcement is corrected within the sum of the two: 5 s.
REFRESH_SECONDS = 4.0

# Streams wait on their own threads, so open tabs never use up the ones that
# serve ordinary requests.
_stream_threads = anyio.CapacityLimiter(100)

ERROR_CODES: dict[type[Exception], str] = {
    StoreUnavailableError: "runs.store_unavailable",
    RunNotFoundError: "runs.not_found",
    RunCorruptError: "runs.corrupt",
}


class RunSubscription:
    """One browser's view of one run: its Redis subscription and the last
    snapshot sent. Blocking; `stream_run` calls it from worker threads."""

    def __init__(self, client: redis.Redis, run_id: str) -> None:
        self.run_id = run_id
        self._mirror = Mirror(client)
        self._pubsub = client.pubsub(ignore_subscribe_messages=True)
        try:
            with redis_call():
                self._pubsub.subscribe(run_channel(run_id))
                # Wait for the confirmation, so nothing written after the
                # first snapshot can be missed.
                self._pubsub.get_message(timeout=WAIT_SECONDS)
            self.first = self._mirror.read_run(run_id)
        except BaseException:
            self.close()
            raise

    def wait(self) -> bool:
        """Block up to `WAIT_SECONDS`; True when the run was written to."""
        with redis_call():
            if self._pubsub.get_message(timeout=WAIT_SECONDS) is None:
                return False
            # One re-read covers everything announced so far.
            while self._pubsub.get_message(timeout=0) is not None:
                pass
        return True

    def read(self) -> RunView:
        return self._mirror.read_run(self.run_id)

    def close(self) -> None:
        try:
            self._pubsub.close()
        except redis.exceptions.RedisError:
            pass


def _event(name: str, data: str) -> str:
    return f"event: {name}\ndata: {data}\n\n"


async def stream_run(subscription: RunSubscription) -> AsyncIterator[str]:
    """SSE text for one run, until it finishes or the browser leaves."""

    async def in_thread[T](call: Callable[[], T]) -> T:
        return await anyio.to_thread.run_sync(call, limiter=_stream_threads)

    try:
        run = subscription.first
        yield _event("run", run.model_dump_json())
        last_read = time.monotonic()
        while run.status not in TERMINAL_STATUSES:
            announced = await in_thread(subscription.wait)
            if not announced and time.monotonic() - last_read < REFRESH_SECONDS:
                continue
            latest = await in_thread(subscription.read)
            last_read = time.monotonic()
            if not latest.same_as(run):
                run = latest
                yield _event("run", run.model_dump_json())
            else:
                yield ": keep-alive\n\n"
    except tuple(ERROR_CODES) as exc:
        logger.warning("live updates for run %s stopped: %s", subscription.run_id, exc)
        yield _event("error", json.dumps({"error_code": ERROR_CODES[type(exc)], "message": str(exc), "node_id": None}))
    finally:
        subscription.close()
