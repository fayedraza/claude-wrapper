"""Mark runs interrupted by a backend restart (Story 3.1b follow-up).

Runs execute on in-process daemon threads, so a restart (or `--reload`)
kills them and their mirror records would stay `executing` forever, with
the run view polling forever. On startup, every run still `executing` is
settled: the run becomes `failed`, in-flight agents `failed`, unstarted
agents `cancelled`, terminal agents untouched. Nothing is re-run; resuming
from the last checkpoint (AD-6) is separate, later work.
"""

from __future__ import annotations

import json
import logging

import redis

from .mirror import Mirror, utc_now
from .models import TERMINAL_STATUSES
from .stop import overall_status
from .store import redis_call

logger = logging.getLogger(__name__)

INTERRUPTED_MESSAGE = "Interrupted by a backend restart"


def recover_interrupted_runs(client: redis.Redis) -> list[str]:
    """Settle every run whose mirror status is still `executing`. Returns
    the run ids it settled. Uses SCAN, never KEYS. Raises
    `StoreUnavailableError` if Redis can't be reached."""
    mirror = Mirror(client)
    settled: list[str] = []
    with redis_call():
        run_keys = list(client.scan_iter(match="run:*", count=200))
    for key in run_keys:
        with redis_call():
            if client.type(key) != "hash" or client.hget(key, "status") != "executing":
                continue
            raw_agents = client.hget(key, "agents")
        run_id = key.removeprefix("run:")
        try:
            agent_ids = [a["agent_id"] for a in json.loads(raw_agents or "[]")]
        except (ValueError, TypeError, KeyError):
            logger.warning("run %s has unreadable agents; marking only the run as interrupted", run_id)
            agent_ids = []
        mirror.keep_for_good(run_id, agent_ids)
        statuses = [mirror.read_node(run_id, agent_id).get("status") for agent_id in agent_ids]
        if statuses and all(status in TERMINAL_STATUSES for status in statuses):
            # Nothing was cut off: only the run's own final write was missing.
            mirror.write_run(run_id, status=overall_status(statuses), finished_at=utc_now())
            settled.append(run_id)
            continue
        for agent_id in agent_ids:
            mirror.settle_node(run_id, agent_id, INTERRUPTED_MESSAGE)
        mirror.write_run(run_id, status="failed", error=INTERRUPTED_MESSAGE, finished_at=utc_now())
        settled.append(run_id)
    return settled
