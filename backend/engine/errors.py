"""Engine error types, mapped to the error envelope by the Gateway."""


class StoreUnavailableError(RuntimeError):
    """Redis (plan store, mirror, or checkpointer) could not be reached."""


class PlanNotFoundError(LookupError):
    """No stored plan for this `plan_id` (never existed or expired)."""


class RunNotFoundError(LookupError):
    """No run mirror for this `run_id`."""


class RunCorruptError(RuntimeError):
    """The run's mirror records exist but can't be read (malformed data)."""


class RunNotResumableError(RuntimeError):
    """The run is still active, complete, already continued, or its plan is
    no longer stored."""


class RunNotSaveableError(RuntimeError):
    """The run is still active, or its stored data is incomplete."""


class SaveFailedError(RuntimeError):
    """The saved run's files could not be written."""


class AgentNotInTroubleError(RuntimeError):
    """A push or cancel for an agent that isn't (any more) in trouble."""


class AgentNotWaitingError(RuntimeError):
    """An answer for an agent that isn't (any more) waiting on a question."""
