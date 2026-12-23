"""Signing in to a company's own hosted MCP server during a run (Story 4.3f).

Servers from the built-in list (Story 4.3e) say how you get in (`auth`):

- "oauth": the server lets apps register themselves (dynamic client
  registration), so you only sign in, in the browser;
- "oauth-client": you create an app of your own with the company, add this
  app's redirect URI to it, and give its client ID (and secret, if it has
  one); then you sign in as for "oauth";
- "token": you paste a personal token, sent as `Authorization: Bearer`.

A registry-only official server that asked for a sign-in when it was listed
in Pre-Flight is approved as "oauth".

Nothing is contacted before the run starts. When an agent first needs such
a server, it pauses (`engine.dispatch`) and a sign-in *flow* starts here, in
a thread of its own: the `mcp` SDK's `OAuthClientProvider` connects to the
server, which answers 401; the SDK discovers its authorization server,
registers (or uses your client ID), and calls `redirect_handler` with the
company's sign-in URL. That URL is checked (https, on the authorization
server the SDK discovered), kept in memory, and the agent's pause is given
this app's own link to it (`/api/oauth/sign-in/<flow id>`), which sends the
browser on. The URL itself carries the sign-in's `state`, so it is never put
in Redis or the mirror. When you approve, the company sends the browser to
`/api/oauth/callback?code=&state=`, which resolves the flow's future for a
known, pending state only; the SDK exchanges the code for tokens, and every
agent waiting on that server (in the run) is woken.

Everything is in this process's memory, per (run, server, scope): tokens,
the client's details, the discovered metadata and the flows. Tokens, client
secrets, codes and states are registered with scrubbing as they appear, and
never reach Redis, the mirror, logs, API responses, saved runs, Claude or
`.mcp.json`. A flow ends after `SIGN_IN_TIMEOUT_SECONDS` without a sign-in,
on "continue without it", on Stop, and when the run ends; the run's tokens,
client details and futures are dropped then.

During the agent's calls, its server is connected with a provider that
reads the same in-memory tokens (and refreshes them, with the SDK, when they
expire), but never starts a sign-in: if the server asks for one again, the
start fails (`SignInNeeded`) and the agent asks you again. Lost during a
tool call, the call ends at once and the agent is told the sign-in expired.

Review hardening: the sign-in link is single use and sets a per-flow nonce
cookie the callback must bring back (login CSRF); every request the SDK
makes for the sign-in (metadata, registration, token, refresh) must be
https, to a public address, and the ones carrying a code or a secret go
only to hosts of the validated authorization server metadata (its issuer
on the host it was fetched from, RFC 8414 section 3.3). Nothing is stored for
a sign-in that is no longer tracked (its run ended).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

import httpx
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.exceptions import OAuthFlowError, OAuthRegistrationError, OAuthTokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from mcp.shared.auth_utils import calculate_token_expiry

from . import credentials, discovery, registry, scrub
from .config import current_policy
from .models import ServerConfig, ServerSummary, SetupNeed

logger = logging.getLogger(__name__)

Kind = Literal["oauth", "oauth-client", "token"]
KINDS: tuple[str, ...] = ("oauth", "oauth-client", "token")
ServerKey = tuple[str, str]

# How long a sign-in may take before the agent goes on without the server
# (tests make it shorter).
SIGN_IN_TIMEOUT_SECONDS = 600.0
# The backend's port, for the redirect URI (never from a request).
PORT_ENV = "CLAUDE_WRAPPER_BACKEND_PORT"
DEFAULT_PORT = 8000
CALLBACK_PATH = "/api/oauth/callback"
SIGN_IN_PATH = "/api/oauth/sign-in"
CLIENT_NAME = "Claude Wrapper"
MAX_STATE_CHARS = 512

TOKEN_NEED = SetupNeed(name="token", description="Your personal access token", kind="header")
CLIENT_ID_NEED = SetupNeed(name="client_id", description="Your app's client ID")
CLIENT_SECRET_NEED = SetupNeed(
    name="client_secret", description="Its client secret, if it has one (leave empty if not)", optional=True
)

OFF_HOST = "its sign-in page wasn't on the sign-in server it named, so it wasn't opened"
TOKEN_REJECTED = "That token was rejected"


class SignInNeeded(Exception):
    """A server asked for a sign-in where none can be started (during an
    agent's call): the agent asks you again."""


class _SignInEnded(Exception):
    """The flow ended on this app's side (timeout, refused URL, an error
    from the company's page, a stop)."""


def backend_port() -> int:
    """The port this backend serves on, from configuration (default 8000)."""
    raw = os.environ.get(PORT_ENV, "")
    if raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    return DEFAULT_PORT


def redirect_uri() -> str:
    """Where the company sends the browser after you approve. Always
    localhost, on the configured port; never built from a request."""
    return f"http://localhost:{backend_port()}{CALLBACK_PATH}"


def sign_in_link(flow_id: str) -> str:
    """This app's link that sends the browser on to a flow's sign-in page."""
    return f"http://localhost:{backend_port()}{SIGN_IN_PATH}/{flow_id}"


def kind_of(summary: ServerSummary) -> Kind | None:
    """How a found server signs you in during the run, or None (it needs
    nothing, or the 4.3a credentials it declares)."""
    if summary.origin != "registry" or summary.official is None or summary.auth not in KINDS:
        return None
    if summary.install is None or summary.install.local:
        return None
    return summary.auth  # type: ignore[return-value]


def title_of(summary: ServerSummary) -> str:
    return summary.service_title or summary.official or summary.name


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def _duration(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        minutes = int(seconds // 60)
        return "1 minute" if minutes == 1 else f"{minutes} minutes"
    return discovery._seconds(seconds)


def timed_out_message() -> str:
    return f"you didn't finish signing in within {_duration(SIGN_IN_TIMEOUT_SECONDS)}"


# ---- state ---------------------------------------------------------------


@dataclass(eq=False)
class _SignIn:
    """One server's sign-in in one run: memory only."""

    run_id: str
    key: ServerKey
    title: str
    url: str
    transport: str
    tokens: OAuthToken | None = None
    expiry: float | None = None
    client: OAuthClientInformationFull | None = None
    metadata: Any = None
    resource: Any = None
    auth_server_url: str | None = None
    # Signed in (or it needed no sign-in after all).
    connected: bool = False
    flow: _Flow | None = None
    # Why the last sign-in failed, shown with the next pause.
    error: str | None = None
    # One refresh at a time across the run's agents.
    refresh_lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(eq=False)
class _Flow:
    id: str
    sign_in: _SignIn
    kind: Kind
    # The client details given for it ("oauth-client"), to forget them if
    # the sign-in is refused.
    client_values: dict[str, str] | None = None
    state: str | None = None
    authorization_url: str | None = None
    answer: concurrent.futures.Future = field(default_factory=concurrent.futures.Future)
    loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Task | None = None
    after_redirect: bool = False
    # (what, message): "timeout", "off_host", "failed" (couldn't start),
    # "rejected" (refused after the sign-in page), "client_refused" (the
    # client ID or secret was refused), "cancelled".
    failure: tuple[str, str] | None = None
    ended: bool = False
    # The sign-in link was opened (it is single use), and the nonce its
    # cookie carries, which the callback must bring back.
    opened: bool = False
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    # The token endpoint refused the client itself (invalid_client).
    client_refused: bool = False


_lock = threading.RLock()
_sign_ins: dict[tuple[str, ServerKey], _SignIn] = {}
_by_state: dict[str, _Flow] = {}
_by_id: dict[str, _Flow] = {}
_listeners: dict[tuple[str, ServerKey], list[Callable[[], object]]] = {}
# Every token, secret, code and state seen per run, for scrubbing.
_secrets: dict[str, set[str]] = {}


def _owner(run_id: str) -> str:
    return f"oauth:{run_id}"


def _remember(run_id: str, *values: str | None) -> None:
    """Hide these values from every log record and tool result (`_lock`)."""
    seen = _secrets.setdefault(run_id, set())
    new = {v for v in values if v}
    if new - seen:
        seen.update(new)
        scrub.register(_owner(run_id), scrub.secret_parts(env=sorted(seen)))


def _tracked(s: _SignIn) -> bool:
    """Whether `s` is still its run's sign-in for the server (`_lock`)."""
    return _sign_ins.get((s.run_id, s.key)) is s


class UnsafeEndpoint(Exception):
    """A sign-in request would go somewhere it mustn't: never sent."""


def endpoint_problem(url: str) -> str | None:
    """Why a sign-in request mustn't go to `url`, or None: https (tests
    only: http on 127.0.0.1), no credentials in it, a public address."""
    try:
        split = urlsplit(url)
        split.port  # noqa: B018 -- a bad port raises
    except ValueError:
        return "isn't a valid address"
    host = (split.hostname or "").lower()
    if not host or split.username is not None or split.password is not None:
        return "isn't a valid address"
    local = registry.local_urls_allowed() and split.scheme == "http" and host == "127.0.0.1"
    if split.scheme != "https" and not local:
        return "isn't https"
    if registry.resolves_to_private(url):
        return "is on a private network"
    return None


class _Storage:
    """The SDK's `TokenStorage`, in memory, for one sign-in."""

    def __init__(self, sign_in: _SignIn) -> None:
        self._s = sign_in

    async def get_tokens(self) -> OAuthToken | None:
        with _lock:
            return self._s.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        with _lock:
            if not _tracked(self._s):
                return  # its run ended: nothing is kept
            _remember(self._s.run_id, tokens.access_token, tokens.refresh_token)
            if tokens.refresh_token is None and self._s.tokens is not None and self._s.tokens.refresh_token:
                # A refresh that sends no new refresh token keeps the old one.
                tokens = tokens.model_copy(update={"refresh_token": self._s.tokens.refresh_token})
            self._s.tokens = tokens
            self._s.expiry = calculate_token_expiry(tokens.expires_in)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        with _lock:
            return self._s.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        with _lock:
            if not _tracked(self._s):
                return
            _remember(self._s.run_id, client_info.client_secret)
            self._s.client = client_info


def _client_metadata() -> OAuthClientMetadata:
    return OAuthClientMetadata(
        redirect_uris=[redirect_uri()],  # type: ignore[list-item]
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        client_name=CLIENT_NAME,
    )


class _Provider(OAuthClientProvider):
    """The SDK's provider, reading and writing one sign-in's shared,
    in-memory state on every request (so tokens refreshed for one agent
    serve the others), and reporting any failure of its flow."""

    def __init__(
        self,
        sign_in: _SignIn,
        redirect_handler: Callable[[str], Any],
        callback_handler: Callable[[], Any],
        on_error: Callable[[BaseException], None] | None = None,
        flow: _Flow | None = None,
    ) -> None:
        super().__init__(
            server_url=sign_in.url,
            client_metadata=_client_metadata(),
            storage=_Storage(sign_in),
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
            timeout=SIGN_IN_TIMEOUT_SECONDS,
        )
        self._sign_in = sign_in
        self._on_error = on_error
        self._flow = flow

    async def _initialize(self) -> None:
        with _lock:
            s = self._sign_in
            self.context.current_tokens = s.tokens
            self.context.token_expiry_time = s.expiry
            self.context.client_info = s.client
            if s.metadata is not None:
                self.context.oauth_metadata = s.metadata
            if s.resource is not None:
                self.context.protected_resource_metadata = s.resource
            if s.auth_server_url:
                self.context.auth_server_url = s.auth_server_url
        self._initialized = True

    def capture(self) -> None:
        """Keep what the SDK discovered, for later connections."""
        with _lock:
            s, ctx = self._sign_in, self.context
            s.metadata = ctx.oauth_metadata or s.metadata
            s.resource = ctx.protected_resource_metadata or s.resource
            s.auth_server_url = ctx.auth_server_url or s.auth_server_url

    def _needs_refresh(self) -> bool:
        with _lock:
            s = self._sign_in
            return bool(s.tokens and s.tokens.refresh_token and s.expiry and time.time() > s.expiry)

    async def _check(self, outgoing: httpx.Request, original: httpx.Request) -> None:
        """Every request but the MCP one itself: https, public, and (with a
        code or a secret in it) only to the validated authorization server."""
        if outgoing is original:
            return
        with _lock:
            if not _tracked(self._sign_in):
                raise SignInNeeded("its run ended")
        url = str(outgoing.url)
        problem = await asyncio.to_thread(endpoint_problem, url)
        if problem is None and outgoing.method != "GET" and _host(url) not in _allowed_hosts(self):
            problem = "isn't on its validated authorization server"
        if problem is not None:
            raise UnsafeEndpoint(f"its sign-in server {problem}")

    async def _look_at(self, outgoing: httpx.Request, response: httpx.Response) -> None:
        """A token request the server refused because of the client itself."""
        if self._flow is None or outgoing.method != "POST" or response.status_code == 200:
            return
        form = dict(parse_qsl(outgoing.content.decode("utf-8", "replace")))
        if form.get("grant_type") not in ("authorization_code", "refresh_token"):
            return
        try:
            await response.aread()
            error = response.json().get("error")
        except Exception:  # noqa: BLE001 -- not JSON: not a client refusal
            error = None
        if error in ("invalid_client", "unauthorized_client") or response.status_code == 401:
            self._flow.client_refused = True

    async def async_auth_flow(self, request: httpx.Request):  # type: ignore[override]
        # Reload the shared tokens before every request.
        self._initialized = False
        lock = self._sign_in.refresh_lock
        locked = False
        if self._needs_refresh():
            # One agent refreshes; the others then find the new tokens.
            waiting = asyncio.ensure_future(asyncio.to_thread(lock.acquire, True, 60))
            try:
                locked = await asyncio.shield(waiting)
            except asyncio.CancelledError:
                waiting.add_done_callback(lambda f: f.cancelled() or (f.result() and lock.release()))
                raise
        try:
            flow = super().async_auth_flow(request)
            try:
                outgoing = await flow.__anext__()
                while True:
                    await self._check(outgoing, request)
                    response = yield outgoing
                    await self._look_at(outgoing, response)
                    outgoing = await flow.asend(response)
            except StopAsyncIteration:
                return
            except Exception as exc:
                if self._on_error is not None:
                    self._on_error(exc)
                raise
        finally:
            if locked:
                lock.release()


def _host(url: Any) -> str | None:
    try:
        return (urlsplit(str(url)).hostname or "").lower() or None
    except ValueError:
        return None


def _allowed_hosts(provider: _Provider) -> set[str]:
    """The authorization server the SDK discovered: the host its metadata
    was fetched from (the protected resource metadata's authorization
    server, else the MCP server's own), plus the hosts of that metadata's
    endpoints, only when its `issuer` is on the host it was fetched from
    (RFC 8414 section 3.3). A self-declared issuer elsewhere is ignored."""
    ctx = provider.context
    base = _host(ctx.auth_server_url) if ctx.auth_server_url else _host(ctx.server_url)
    hosts = {base} if base else set()
    metadata = ctx.oauth_metadata
    if metadata is not None and base and _host(metadata.issuer) == base:
        for endpoint in (metadata.authorization_endpoint, metadata.token_endpoint, metadata.registration_endpoint):
            host = _host(endpoint) if endpoint is not None else None
            if host:
                hosts.add(host)
    return hosts


def sign_in_url_problem(url: str, allowed: set[str]) -> str | None:
    """Why a sign-in page mustn't be opened, or None: https (tests only:
    plain http on 127.0.0.1, with the test switch on), no credentials in
    it, a public address, on an allowed host."""
    problem = endpoint_problem(url)
    if problem is not None:
        return problem
    if _host(url) not in allowed:
        return "isn't on its authorization server"
    return None


def sign_in_url_ok(url: str, allowed: set[str]) -> bool:
    return sign_in_url_problem(url, allowed) is None


def _reason(exc: BaseException, after_redirect: bool) -> tuple[str, str]:
    """What a failed flow means, in plain words (never a value)."""
    leaves = discovery._leaves(exc)
    for leaf in leaves:
        if isinstance(leaf, UnsafeEndpoint):
            return "failed", str(leaf)
    if any(isinstance(leaf, OAuthRegistrationError) for leaf in leaves):
        return "failed", "it didn't let this app register for a sign-in"
    if any(isinstance(leaf, OAuthTokenError) for leaf in leaves):
        return "rejected", "the sign-in couldn't be completed (the token request was refused)"
    if after_redirect:
        for leaf in leaves:
            if isinstance(leaf, httpx.HTTPStatusError) and leaf.response.status_code in (401, 403):
                return "rejected", "it still refused access after the sign-in"
        return "rejected", "the sign-in couldn't be completed"
    if any(isinstance(leaf, OAuthFlowError) for leaf in leaves):
        return "failed", "its sign-in couldn't be started"
    config = ServerConfig(name="", scope="run", kind="http")
    return "failed", f"its sign-in couldn't be started: {discovery.failure_reason(exc, config, discovery.START_TIMEOUT_SECONDS)}"


def _fail(flow: _Flow, what: str, message: str) -> None:
    with _lock:
        if flow.failure is None:
            flow.failure = (what, message)


async def _flow_main(flow: _Flow) -> None:
    flow.loop = asyncio.get_running_loop()
    flow.task = asyncio.current_task()
    if flow.failure is not None:
        return
    s = flow.sign_in
    provider: _Provider

    async def redirect(url: str) -> None:
        provider.capture()
        if flow.after_redirect:
            # A second sign-in in one flow (asking for more access).
            _fail(flow, "failed", f"{s.title} asked for more access during the sign-in than this app can ask for")
            raise _SignInEnded("second sign-in")
        problem = await asyncio.to_thread(sign_in_url_problem, url, _allowed_hosts(provider))
        if problem is not None:
            logger.warning("Refused the sign-in page of %s: it %s", s.key[0], problem)
            _fail(flow, "off_host", OFF_HOST)
            raise _SignInEnded(OFF_HOST)
        _choose_auth_method(provider)
        state = dict(parse_qsl(urlsplit(url).query)).get("state") or ""
        if not state or len(state) > MAX_STATE_CHARS:
            _fail(flow, "failed", "its sign-in couldn't be started")
            raise _SignInEnded("no state")
        with _lock:
            _remember(s.run_id, state)
            if flow.failure is not None:
                raise _SignInEnded("ended")
            flow.state = state
            flow.authorization_url = url
            flow.after_redirect = True
            _by_state[state] = flow
        _notify(s)

    async def callback() -> tuple[str, str | None]:
        try:
            code, state, error = await asyncio.wait_for(asyncio.wrap_future(flow.answer), SIGN_IN_TIMEOUT_SECONDS)
        except TimeoutError:
            _fail(flow, "timeout", timed_out_message())
            raise _SignInEnded("timeout") from None
        if error or not code:
            detail = error if isinstance(error, str) and error.replace("_", "").isalnum() else "no code was sent back"
            if detail in ("invalid_client", "unauthorized_client"):
                _fail(flow, "client_refused", f"{s.title} didn't accept that client ID ({detail}): check it and give it again")
            else:
                _fail(flow, "rejected", f"{s.title} didn't complete the sign-in ({detail[:60]}): sign in again")
            raise _SignInEnded("refused")
        return code, state

    def on_error(exc: BaseException) -> None:
        if flow.client_refused:
            _fail(flow, "client_refused", f"{s.title} didn't accept that client ID or secret: check them and give them again")
        elif not isinstance(exc, _SignInEnded):
            what, message = _reason(exc, flow.after_redirect)
            _fail(flow, what, message)

    provider = _Provider(s, redirect, callback, on_error, flow)
    config = ServerConfig(
        name=s.key[0], scope="run", kind=s.transport, url=s.url, auth=provider, uses_credentials=True
    )
    limit = SIGN_IN_TIMEOUT_SECONDS + discovery.START_TIMEOUT_SECONDS
    try:
        async with discovery.open_session(config, limit, limit):
            pass
    except asyncio.CancelledError:
        _fail(flow, "cancelled", "the sign-in was cancelled")
    except Exception as exc:  # noqa: BLE001 -- told to the agent as a plain reason
        on_error(exc)
        what, message = _reason(exc, flow.after_redirect)
        _fail(flow, what, message)
    provider.capture()


def _choose_auth_method(provider: _Provider) -> None:
    """How your app's secret goes to the token endpoint, from what its
    metadata lists: client_secret_post if listed (or nothing is listed),
    else client_secret_basic if listed; none without a secret."""
    with _lock:
        s = provider._sign_in
        client = s.client
        if client is None or not _tracked(s):
            return
        if not client.client_secret:
            method = "none"
        else:
            metadata = s.metadata
            listed = (metadata.token_endpoint_auth_methods_supported if metadata is not None else None) or []
            basic = "client_secret_basic" in listed and "client_secret_post" not in listed
            method = "client_secret_basic" if basic else "client_secret_post"
        if client.token_endpoint_auth_method != method:
            s.client = client.model_copy(update={"token_endpoint_auth_method": method})
        provider.context.client_info = s.client


def _run(flow: _Flow) -> None:
    try:
        asyncio.run(_flow_main(flow))
    except BaseException:  # noqa: BLE001 -- the flow's outcome is reported below
        _fail(flow, "failed", "its sign-in couldn't be started")
    finally:
        _finish(flow)


def _finish(flow: _Flow) -> None:
    s = flow.sign_in
    with _lock:
        if flow.state is not None:
            _by_state.pop(flow.state, None)
        _by_id.pop(flow.id, None)
        if not flow.answer.done():
            flow.answer.cancel()
        failure = flow.failure
        current = s.flow is flow and _sign_ins.get((s.run_id, s.key)) is s
        if failure is None and current:
            s.connected = True
            s.error = None
    if failure is not None and current:
        what, message = failure
        try:
            if what in ("timeout", "off_host", "failed"):
                credentials.skip(s.run_id, s.key, message)
            elif what in ("rejected", "client_refused"):
                # Only a refused client forgets the client ID (and, for a
                # registered one, the registration); otherwise sign in again.
                refused = what == "client_refused"
                if refused:
                    with _lock:
                        s.client = None
                count = credentials.reject(s.run_id, s.key, flow.client_values if refused else None)
                if count >= credentials.MAX_REJECTIONS:
                    credentials.skip(s.run_id, s.key, f"its sign-in failed {count} times ({message})")
                else:
                    with _lock:
                        s.error = message[:1].upper() + message[1:]
        except credentials.RunNotOpenError:
            pass
    with _lock:
        # Only now: a waiting agent that sees it ended sees what it meant.
        flow.ended = True
    _notify(s)


def _notify(s: _SignIn) -> None:
    with _lock:
        listeners = list(_listeners.get((s.run_id, s.key), ()))
    for listener in listeners:
        try:
            listener()
        except Exception:  # noqa: BLE001 -- one waiting agent must not stop the others
            logger.exception("waking an agent waiting on a sign-in failed")


# ---- what agents use -------------------------------------------------------

Phase = Literal["token", "client", "sign_in"]


def phase(run_id: str, summary: ServerSummary) -> Phase | None:
    """What a sign-in server still needs in this run, or None when it is
    ready (or isn't one)."""
    kind = kind_of(summary)
    if kind is None:
        return None
    key = (summary.name, summary.scope)
    given = credentials.get(run_id, key) or {}
    if kind == "token":
        return None if given.get("token") else "token"
    with _lock:
        s = _sign_ins.get((run_id, key))
        if s is not None and s.connected:
            return None
    if kind == "oauth-client" and not given.get("client_id"):
        return "client"
    return "sign_in"


def last_error(run_id: str, key: ServerKey) -> str | None:
    with _lock:
        s = _sign_ins.get((run_id, key))
        return s.error if s is not None else None


@dataclass(frozen=True)
class SignInStatus:
    # signed_in: go on. skipped: going on without it. needs_client: ask for
    # the client ID again. pending: waiting on the sign-in (`sign_in_url`
    # once the company's page is known).
    state: Literal["signed_in", "skipped", "needs_client", "pending"]
    sign_in_url: str | None = None
    error: str | None = None


def _sign_in_of(run_id: str, summary: ServerSummary) -> _SignIn:
    key = (summary.name, summary.scope)
    s = _sign_ins.get((run_id, key))
    if s is None:
        install = summary.install
        assert install is not None
        s = _SignIn(
            run_id=run_id,
            key=key,
            title=title_of(summary),
            url=install.remote_url or "",
            transport=install.remote_type or "http",
        )
        _sign_ins[(run_id, key)] = s
    return s


def ensure(run_id: str, summary: ServerSummary) -> SignInStatus:
    """The sign-in's state for a waiting agent, starting a flow if none is
    running (one flow per run and server, whichever agent asks first)."""
    kind = kind_of(summary)
    key = (summary.name, summary.scope)
    if kind not in ("oauth", "oauth-client") or credentials.skipped(run_id, key) or not credentials.is_open(run_id):
        return SignInStatus("skipped")
    problem = _cant_contact(summary)
    if problem is not None:
        try:
            credentials.skip(run_id, key, problem)
        except credentials.RunNotOpenError:
            pass
        return SignInStatus("skipped")
    given = credentials.get(run_id, key) or {}
    with _lock:
        s = _sign_in_of(run_id, summary)
        if s.connected:
            return SignInStatus("signed_in")
        if kind == "oauth-client" and not given.get("client_id"):
            return SignInStatus("needs_client", error=s.error)
        flow = s.flow
        if flow is None or flow.ended:
            # (One that failed but hasn't ended yet wakes the agent again
            # once it has, with what it means.)
            flow = _start(s, kind, given if kind == "oauth-client" else None)
        url = sign_in_link(flow.id) if flow.authorization_url and flow.failure is None else None
        return SignInStatus("pending", sign_in_url=url, error=s.error)


def _cant_contact(summary: ServerSummary) -> str | None:
    """Why a sign-in server can't be contacted at all (its install spec
    fails the patterns, or the organisation's policy denies it), else
    None: the same checks as starting it."""
    try:
        config = registry.server_config(summary, None, Path.cwd(), current_policy().blocks)
    except registry.InvalidInstallSpec as exc:
        return f"its install details aren't valid ({exc})"
    if config.blocked:
        return "Blocked by your organisation's policy"
    return None


def _start(s: _SignIn, kind: Kind, client: dict[str, str] | None) -> _Flow:
    """A new flow for `s` (`_lock` held)."""
    if client is not None:
        secret = client.get("client_secret") or None
        _remember(s.run_id, secret)
        s.client = OAuthClientInformationFull(
            client_id=client["client_id"],
            client_secret=secret,
            redirect_uris=[redirect_uri()],  # type: ignore[list-item]
            token_endpoint_auth_method="client_secret_post" if secret else "none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            client_name=CLIENT_NAME,
        )
    flow = _Flow(id=secrets.token_urlsafe(24), sign_in=s, kind=kind, client_values=dict(client) if client else None)
    s.flow = flow
    _by_id[flow.id] = flow
    thread = threading.Thread(target=_run, args=(flow,), name=f"sign-in {s.key[0]}", daemon=True)
    thread.start()
    return flow


def listen(run_id: str, key: ServerKey, listener: Callable[[], object]) -> Callable[[], None]:
    """Call `listener` whenever the sign-in changes; returns the undo."""
    with _lock:
        _listeners.setdefault((run_id, key), []).append(listener)

    def undo() -> None:
        with _lock:
            found = _listeners.get((run_id, key), [])
            if listener in found:
                found.remove(listener)
            if not found:
                _listeners.pop((run_id, key), None)

    return undo


def provider_for(
    run_id: str | None, summary: ServerSummary, on_lost: Callable[[], None] | None = None
) -> httpx.Auth | None:
    """The auth an agent's call connects with: the run's tokens, refreshed
    when they expire, never a new sign-in. None if not signed in. If the
    server asks for a sign-in again, the sign-in is forgotten and `on_lost`
    is called (so a tool call waiting on it ends at once)."""
    if run_id is None:
        return None
    key = (summary.name, summary.scope)
    with _lock:
        s = _sign_ins.get((run_id, key))
        if s is None or not s.connected:
            return None

    async def refuse_redirect(url: str) -> None:
        raise SignInNeeded("it asked for a sign-in again")

    async def refuse_callback() -> tuple[str, str | None]:
        raise SignInNeeded("it asked for a sign-in again")

    def lost(exc: BaseException) -> None:
        if any(isinstance(leaf, SignInNeeded) for leaf in discovery._leaves(exc)):
            forget_sign_in(run_id, key)
            if on_lost is not None:
                on_lost()

    return _Provider(s, refuse_redirect, refuse_callback, lost)


def expired_message(summary: ServerSummary) -> str:
    return f"The {title_of(summary)} sign-in expired; you'll be asked to sign in again."


def forget_sign_in(run_id: str, key: ServerKey) -> None:
    """The server refused its tokens: sign in again (its client stays)."""
    with _lock:
        s = _sign_ins.get((run_id, key))
        if s is not None:
            s.connected = False
            s.tokens = None
            s.expiry = None


def _cancel(flow: _Flow) -> None:
    """End a flow (`_lock` held)."""
    if flow.failure is None:
        flow.failure = ("cancelled", "the sign-in was cancelled")
    if not flow.answer.done():
        flow.answer.cancel()
    if flow.state is not None:
        _by_state.pop(flow.state, None)
    _by_id.pop(flow.id, None)
    if flow.loop is not None and flow.task is not None:
        try:
            flow.loop.call_soon_threadsafe(flow.task.cancel)
        except RuntimeError:
            pass  # its loop has closed


def cancel(run_id: str, key: ServerKey) -> None:
    """"Continue without it": end its flow."""
    with _lock:
        s = _sign_ins.get((run_id, key))
        if s is not None and s.flow is not None and not s.flow.ended:
            _cancel(s.flow)


def cancel_server(run_id: str, key: ServerKey) -> None:
    """One server's access is revoked mid-run (for Story 4.2): end its
    flow and drop its tokens and client details; it is asked again if
    used."""
    with _lock:
        s = _sign_ins.pop((run_id, key), None)
        if s is None:
            return
        if s.flow is not None and not s.flow.ended:
            _cancel(s.flow)
        s.tokens = s.client = None
        s.connected = False
    _notify(s)


def end_run(run_id: str, *, final: bool = True) -> None:
    """The run ended or was stopped: cancel its flows and drop its tokens,
    client details and futures. With `final`, its values aren't hidden
    from logs any more either (its agents have stopped)."""
    with _lock:
        for (rid, key), s in list(_sign_ins.items()):
            if rid != run_id:
                continue
            if s.flow is not None and not s.flow.ended:
                _cancel(s.flow)
            s.tokens = s.client = None
            s.connected = False
            del _sign_ins[(rid, key)]
        for listen_key in [k for k in _listeners if k[0] == run_id]:
            del _listeners[listen_key]
        if final:
            _secrets.pop(run_id, None)
            scrub.register(_owner(run_id), ())


def clear_all() -> None:
    """The backend is stopping (or a test ended)."""
    with _lock:
        run_ids = {rid for rid, _ in _sign_ins} | set(_secrets)
    for run_id in run_ids:
        end_run(run_id)
    with _lock:
        for flow in list(_by_id.values()):
            _cancel(flow)
        _by_state.clear()
        _by_id.clear()
        _listeners.clear()


# ---- the browser's side ------------------------------------------------------


def _waiting(flow_id: object) -> _Flow | None:
    if not isinstance(flow_id, str) or len(flow_id) > 100:
        return None
    flow = _by_id.get(flow_id)
    if flow is None or flow.ended or flow.failure is not None or flow.state not in _by_state:
        return None
    return flow


def authorization_url(flow_id: str) -> str | None:
    """The company's sign-in page for a flow that waits on it and whose
    link hasn't been opened, else None. Changes nothing."""
    with _lock:
        flow = _waiting(flow_id)
        return flow.authorization_url if flow is not None and not flow.opened else None


def nonce_cookie(flow_id: str) -> str:
    return f"cw_sign_in_{flow_id}"


def open_sign_in(flow_id: str) -> tuple[str, str, str] | None:
    """Open a flow's sign-in link, once: the company's page, and the
    cookie (name, nonce) the browser must bring back to the callback."""
    with _lock:
        flow = _waiting(flow_id)
        if flow is None or flow.opened or not flow.authorization_url:
            return None
        flow.opened = True
        _remember(flow.sign_in.run_id, flow.nonce)
        return flow.authorization_url, nonce_cookie(flow.id), flow.nonce


def complete(state: object, code: object, error: object = None, cookies: object = None) -> bool:
    """The company sent the browser back. Resolves the flow only for a
    known, pending `state` whose link this browser opened (its nonce
    cookie matches, compared in constant time), once; anything else
    changes nothing."""
    if not isinstance(state, str) or not state or len(state) > MAX_STATE_CHARS:
        return False
    with _lock:
        flow = _by_state.get(state)
        if flow is None or flow.ended or flow.failure is not None or flow.answer.done() or not flow.opened:
            return False
        brought = cookies.get(nonce_cookie(flow.id)) if isinstance(cookies, dict) else None
        if not isinstance(brought, str) or not secrets.compare_digest(brought.encode(), flow.nonce.encode()):
            return False
        del _by_state[state]
        code_text = code if isinstance(code, str) and len(code) <= 4096 else None
        _remember(flow.sign_in.run_id, code_text)
        error_text = error if isinstance(error, str) and error else None
    try:
        flow.answer.set_result((code_text, state, error_text))
    except concurrent.futures.InvalidStateError:
        return False
    return True


class _HideOAuthQuery(logging.Filter):
    """Access logs never show a sign-in callback's query (its code and
    state), even one for an unknown state, nor a sign-in link's id."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and record.args:
            record.args = tuple(_hide(arg) for arg in record.args)
        if isinstance(record.msg, str):
            record.msg = _hide(record.msg)
        return True


_SIGN_IN_ID = re.compile(re.escape(SIGN_IN_PATH) + r"/[^\s?\"]+")


def _hide(value: Any) -> Any:
    if isinstance(value, str) and SIGN_IN_PATH + "/" in value:
        value = _SIGN_IN_ID.sub(SIGN_IN_PATH + "/[hidden]", value)
    if isinstance(value, str) and "/api/oauth/" in value and "?" in value:
        head, _, rest = value.partition("?")
        tail = rest.split(" ", 1)
        return head + "?[hidden]" + (" " + tail[1] if len(tail) > 1 else "")
    return value


_FILTER = _HideOAuthQuery()


def install_log_filter() -> None:
    """Idempotent: hide callback queries from uvicorn's access log."""
    access = logging.getLogger("uvicorn.access")
    if _FILTER not in access.filters:
        access.addFilter(_FILTER)


def _argv_port(argv: list[str]) -> int | None:
    """The port uvicorn was started with (`--port N` or `--port=N`), if any."""
    for i, arg in enumerate(argv):
        value = None
        if arg == "--port" and i + 1 < len(argv):
            value = argv[i + 1]
        elif arg.startswith("--port="):
            value = arg.split("=", 1)[1]
        if value is not None and value.isdigit():
            return int(value)
    return None


def startup_notes(argv: list[str]) -> list[tuple[int, str]]:
    """What the backend logs at start about sign-ins: the redirect URI, and
    a warning when the configured port isn't the one it serves on (when
    that can be told from its command line)."""
    notes = [(logging.INFO, f"Sign-in redirect URI: {redirect_uri()} (set {PORT_ENV} if the backend isn't on port {DEFAULT_PORT})")]
    bound = _argv_port(argv)
    if bound is not None and bound != backend_port():
        notes.append(
            (logging.WARNING, f"The backend serves on port {bound} but sign-ins use port {backend_port()}: set {PORT_ENV}={bound}")
        )
    return notes
