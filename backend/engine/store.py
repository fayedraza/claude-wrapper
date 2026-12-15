"""Redis access helpers shared by the plan store and the mirror.

Every Redis call goes through `redis_call` so a connection failure surfaces
as one readable `StoreUnavailableError` instead of a raw redis exception.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import redis

from .errors import StoreUnavailableError

STORE_UNAVAILABLE_MESSAGE = (
    "Run storage (Redis) is not reachable. Start it with `docker compose up -d redis` "
    "(or set REDIS_URL), then try again."
)


@contextmanager
def redis_call() -> Iterator[None]:
    try:
        yield
    except redis.exceptions.RedisError as exc:
        raise StoreUnavailableError(f"{STORE_UNAVAILABLE_MESSAGE} ({exc})") from exc
