"""Records for the developer's configured MCP servers (Story 4.1a).

`ConfiguredServer` and `ServerTool` are what the planner, the plan and the
API see: names, scope, status and tools only. The configuration itself --
command, args, env, url, headers -- lives only in `ServerConfig`, a plain
dataclass that is never serialized, logged or sent anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

ServerScope = Literal["project", "local", "user", "managed"]
ServerTransport = Literal["local", "remote"]
# available: started and its tools listed. not_approved: a project server
# Claude Code hasn't approved. blocked: denied by the organisation's
# managed policy. missing_env: uses an unset `${VAR}` with no default.
# invalid_config: a value of the wrong type. unsupported: a server type
# this app can't use yet. failed: couldn't start or connect. not_checked:
# allowed, but its tools haven't been listed recently (Pre-Flight only
# reads what planning found; it never starts a server). Only `available`
# and `failed` come from starting the server; the rest never start it.
ServerStatus = Literal[
    "available",
    "not_approved",
    "blocked",
    "missing_env",
    "invalid_config",
    "unsupported",
    "failed",
    "not_checked",
]


class ServerTool(BaseModel):
    name: str
    description: str = ""
    # True unless the tool declares `annotations.readOnlyHint: true`.
    can_make_changes: bool = True


class ServerSummary(BaseModel):
    """What the plan stores about the server an MCP node uses: never its
    configuration."""

    name: str
    scope: ServerScope
    tools: list[ServerTool] = Field(default_factory=list)
    # The server had more tools than were listed (pagination cap).
    tools_truncated: bool = False
    uses_credentials: bool = False


class ConfiguredServer(BaseModel):
    """One configured server as the app reports it."""

    name: str
    scope: ServerScope
    transport: ServerTransport
    status: ServerStatus
    # Why it isn't available, in plain words, scrubbed of credentials.
    reason: str | None = None
    tools: list[ServerTool] = Field(default_factory=list)
    tools_truncated: bool = False
    # The configuration has `env` or `headers`.
    uses_credentials: bool = False

    def summary(self) -> ServerSummary:
        return ServerSummary(
            name=self.name,
            scope=self.scope,
            tools=self.tools,
            tools_truncated=self.tools_truncated,
            uses_credentials=self.uses_credentials,
        )


@dataclass(frozen=True, repr=False)
class ServerConfig:
    """A server's merged, env-expanded configuration. Internal only: holds
    credentials, so it has no serializer and a repr that hides them."""

    name: str
    scope: ServerScope
    # "stdio", "http", "sse", or the unsupported type as written.
    kind: str
    command: str = ""
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    url: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    # False for a project server Claude Code hasn't approved.
    approved: bool = True
    # Denied by the organisation's managed allow/deny lists.
    blocked: bool = False
    # A reason it can't be started without even trying, e.g. "Missing
    # environment variable TOKEN" or "invalid config".
    problem: str | None = None
    problem_status: ServerStatus | None = None
    uses_credentials: bool = False
    cwd: str | None = None
    # Seconds one tool call may take, from the entry's `timeout` (in
    # milliseconds, as Claude Code's MCP timeouts are); None for the default.
    tool_timeout: float | None = None
    # Every value (and part of one) that could carry a credential.
    secrets: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return f"ServerConfig(name={self.name!r}, scope={self.scope!r}, kind={self.kind!r})"

    __str__ = __repr__

    @property
    def transport(self) -> ServerTransport:
        return "local" if self.kind == "stdio" else "remote"

    @property
    def startable(self) -> bool:
        return self.approved and not self.blocked and self.problem is None and self.kind in ("stdio", "http", "sse")

    def secret_values(self) -> list[str]:
        return list(self.secrets)
