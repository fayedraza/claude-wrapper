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

# Story 4.3a: `run` is a server found in the MCP Registry, approved for one
# run only.
ServerScope = Literal["project", "local", "user", "managed", "run"]
# existing: the developer's own configuration. registry: found in the
# public MCP Registry, not installed (Story 4.3a).
ServerOrigin = Literal["existing", "registry"]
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


class SetupNeed(BaseModel):
    """A credential a found server requires (Story 4.3a): its name and the
    registry's description of it. Never a value."""

    name: str
    description: str = ""
    # Passed as an environment variable, or as an HTTP header.
    kind: Literal["env", "header"] = "env"


class FixedValue(BaseModel):
    """An env var or header value the registry declares for a server (a
    fixed value or a default), passed as declared (Story 4.3a)."""

    name: str
    value: str
    # Declared secret: scrubbed from what is shown, like a given key.
    secret: bool = False


class InstallSpec(BaseModel):
    """How a found server is run (Story 4.3a): its registry name and exact
    version, and either one package or one remote. Never a command: the
    command is rebuilt from fixed templates at run time
    (`registry.server_config`)."""

    registry_name: str
    version: str
    # npm, pypi or oci, with the package's identifier and exact version.
    package_type: Literal["npm", "pypi", "oci"] | None = None
    identifier: str | None = None
    package_version: str | None = None
    # An oci image's sha256 digest, when the registry gives one: the image
    # is then run by digest, not by tag.
    digest: str | None = None
    # Values the registry declares for env vars and headers.
    fixed_env: list[FixedValue] = Field(default_factory=list)
    fixed_headers: list[FixedValue] = Field(default_factory=list)
    # Or a hosted server: its URL and transport.
    remote_url: str | None = None
    remote_type: Literal["http", "sse"] | None = None

    @property
    def local(self) -> bool:
        return self.package_type is not None


class RepoTrust(BaseModel):
    """Story 4.3c: the public GitHub signals a found server passed the
    trust gate with (`trust.py`)."""

    # `owner/repo`, as GitHub names it.
    repo: str
    stars: int
    # When the repository was last pushed to (ISO 8601, from GitHub).
    pushed_at: str
    # Its licence: the SPDX id, or GitHub's name for it.
    license: str
    # The registry points into a subfolder of the repository (a monorepo):
    # the signals are the whole repository's.
    monorepo: bool = False


class ServerSummary(BaseModel):
    """What the plan stores about the server an MCP node uses: never its
    configuration."""

    name: str
    scope: ServerScope
    tools: list[ServerTool] = Field(default_factory=list)
    # The server had more tools than were listed (pagination cap).
    tools_truncated: bool = False
    uses_credentials: bool = False
    # Story 4.3a: where it comes from. A registry server has no tools
    # until it starts, an install spec, the credentials it requires, and
    # who publishes it; `capability` is the missing capability it was
    # found for, `description` what the registry says it does.
    origin: ServerOrigin = "existing"
    install: InstallSpec | None = None
    setup_needs: list[SetupNeed] = Field(default_factory=list)
    publisher: str | None = None
    repo_url: str | None = None
    website_url: str | None = None
    description: str | None = None
    capability: str | None = None
    # Story 4.3c: the GitHub signals it passed the trust gate with. A found
    # server without them is never offered.
    trust: RepoTrust | None = None
    # Story 4.3d: the domain an official server is hosted on (its registry
    # namespace is that domain, and its remote is on it). Offered without
    # the GitHub bar; it runs only from that remote.
    official: str | None = None
    # The planner's pick among the servers found for its capability, with
    # its one-sentence reason (cleaned server-side).
    recommended: bool = False
    recommendation: str | None = None
    # A found server listed in Pre-Flight: `tools` are the ones ticked
    # there, and only those are offered (Story 4.3a). False: every tool
    # it lists when it starts is offered.
    tools_chosen: bool = False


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
