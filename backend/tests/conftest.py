"""Shared pytest fixtures for the backend test suite."""

import queue
import threading

import pytest
import redis
from fastapi.testclient import TestClient

from gateway.main import app, get_redis


class _FakePipeline:
    """Buffers commands until `execute()`. `watch()` switches to immediate
    mode (like redis-py) until `multi()`; the fake never reports a conflict."""

    def __init__(self, owner: "FakeRedis") -> None:
        self._owner = owner
        self._queue: list[tuple[str, tuple, dict]] = []
        self._immediate = False
        self._watching = False

    def __enter__(self) -> "_FakePipeline":
        return self

    def __exit__(self, *exc) -> None:
        self._queue.clear()

    def watch(self, *keys: str) -> None:
        self._owner._check()
        self._immediate = self._watching = True

    def unwatch(self) -> None:
        self._immediate = False

    def multi(self) -> None:
        self._immediate = False

    def __getattr__(self, name: str):
        method = getattr(self._owner, name)

        def call(*args, **kwargs):
            if self._immediate:
                return method(*args, **kwargs)
            self._queue.append((name, args, kwargs))
            return self

        return call

    def execute(self) -> list:
        self._owner._check()
        queued, self._queue = self._queue, []
        results = [getattr(self._owner, name)(*args, **kwargs) for name, args, kwargs in queued]
        watching, self._watching = self._watching, False
        if watching and self._owner.lost_replies:
            # Applied, but the reply never arrived: redis-py reports a conflict.
            self._owner.lost_replies -= 1
            raise redis.exceptions.WatchError("connection lost while watching")
        return results


class _FakePubSub:
    def __init__(self, owner: "FakeRedis") -> None:
        self._owner = owner
        self._channels: set[str] = set()
        self.messages: queue.Queue[str] = queue.Queue()
        self.closed = False

    def subscribe(self, channel: str) -> None:
        self._owner._check()
        self._channels.add(channel)
        self._owner.subscribers.append(self)

    def get_message(self, timeout: float = 0) -> dict | None:
        self._owner._check()
        try:
            return {"type": "message", "data": self.messages.get(timeout=min(timeout, 0.02)) if timeout else self.messages.get_nowait()}
        except queue.Empty:
            return None

    def close(self) -> None:
        self.closed = True
        if self in self._owner.subscribers:
            self._owner.subscribers.remove(self)


class FakeRedis:
    """Dict-backed stand-in for the `redis.Redis` calls the Engine makes.
    `down=True` makes every call raise a connection error, like an
    unreachable server."""

    def __init__(self, down: bool = False) -> None:
        self.down = down
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self._lock = threading.RLock()
        self.subscribers: list[_FakePubSub] = []
        # How many upcoming watched transactions are applied but lose their reply.
        self.lost_replies = 0
        # True makes announcements fail while ordinary writes still work.
        self.publish_fails = False

    def pubsub(self, ignore_subscribe_messages: bool = False) -> _FakePubSub:
        return _FakePubSub(self)

    def publish(self, channel: str, message: str) -> int:
        self._check()
        if self.publish_fails:
            raise redis.exceptions.ResponseError("NOPERM")
        listening = [s for s in list(self.subscribers) if channel in s._channels]
        for subscriber in listening:
            subscriber.messages.put(message)
        return len(listening)

    def _check(self) -> None:
        if self.down:
            raise redis.exceptions.ConnectionError("Error 61 connecting to localhost:6379. Connection refused.")

    def ping(self) -> bool:
        self._check()
        return True

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
        self._check()
        with self._lock:
            if nx and key in self.strings:
                return None
            self.strings[key] = value
            if ex is not None:
                self.ttls[key] = ex
        return True

    def get(self, key: str) -> str | None:
        self._check()
        return self.strings.get(key)

    def delete(self, *keys: str) -> int:
        self._check()
        with self._lock:
            removed = 0
            for key in keys:
                removed += int(self.strings.pop(key, None) is not None or self.hashes.pop(key, None) is not None)
                self.ttls.pop(key, None)
        return removed

    def expire(self, key: str, seconds: int) -> bool:
        self._check()
        with self._lock:
            self.ttls[key] = seconds
        return True

    def persist(self, key: str) -> bool:
        self._check()
        with self._lock:
            return self.ttls.pop(key, None) is not None

    def exists(self, key: str) -> int:
        self._check()
        return int(key in self.strings or key in self.hashes)

    def hsetnx(self, key: str, field: str, value: str) -> int:
        self._check()
        with self._lock:
            fields = self.hashes.setdefault(key, {})
            if field in fields:
                return 0
            fields[field] = value
            return 1

    def hmget(self, key: str, fields) -> list[str | None]:
        return [self.hget(key, field) for field in fields]

    def hset(self, key: str, mapping: dict[str, str]) -> int:
        self._check()
        with self._lock:
            self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    def hget(self, key: str, field: str) -> str | None:
        self._check()
        with self._lock:
            return self.hashes.get(key, {}).get(field)

    def hgetall(self, key: str) -> dict[str, str]:
        self._check()
        with self._lock:
            return dict(self.hashes.get(key, {}))

    def type(self, key: str) -> str:
        self._check()
        if key in self.hashes:
            return "hash"
        return "string" if key in self.strings else "none"

    def scan_iter(self, match: str = "*", count: int | None = None):
        import fnmatch

        self._check()
        with self._lock:
            keys = list(self.strings) + list(self.hashes)
        return iter([k for k in keys if fnmatch.fnmatchcase(k, match)])

    def pipeline(self, transaction: bool = True) -> _FakePipeline:
        return _FakePipeline(self)


@pytest.fixture(autouse=True)
def _isolate_claude_config(tmp_path_factory, monkeypatch) -> None:
    """Keep the developer's own ANTHROPIC_MODEL / ~/.claude/settings.json
    out of every test's model resolution, along with any machine-wide
    Claude Code managed settings."""
    import brain.claude_model as claude_model

    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_MODEL", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    no_managed = tmp_path_factory.mktemp("no-managed-settings")
    monkeypatch.setattr(claude_model, "default_managed_dir", lambda: no_managed)


@pytest.fixture(autouse=True)
def _fresh_mcp_discovery() -> None:
    """Story 4.1a: every test starts with no cached MCP tool lists."""
    from dynamic_tools.discovery import clear_cache

    clear_cache()


LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})


@pytest.fixture(autouse=True)
def _no_network(monkeypatch) -> None:
    """Story 4.3e: any real httpx request to a host other than this machine
    fails, whatever code sends it: the registry, GitHub, or a company's MCP
    endpoint. Stand-ins (`httpx.MockTransport`) and local test servers still
    work."""
    import httpx

    real_sync = httpx.HTTPTransport.handle_request
    real_async = httpx.AsyncHTTPTransport.handle_async_request

    def check(request: httpx.Request) -> None:
        if request.url.host not in LOCAL_HOSTS:
            raise httpx.ConnectError(f"tests never reach {request.url.host}", request=request)

    def sync(self, request):
        check(request)
        return real_sync(self, request)

    async def async_(self, request):
        check(request)
        return await real_async(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_)


@pytest.fixture(autouse=True)
def _no_real_mcp_registry(monkeypatch) -> None:
    """Story 4.3a: no test ever reaches the real MCP Registry. A search
    that isn't given its own transport fails as unreachable; tests that
    search pass an `httpx.MockTransport`. Story 4.3e: nor GitHub (no code
    calls it any more) or any company's MCP endpoint, and the built-in list
    of official servers is loaded afresh."""
    import httpx

    from dynamic_tools import credentials, registry

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("tests never reach the real MCP Registry", request=request)

    monkeypatch.setattr(registry, "_default_transport", lambda: httpx.MockTransport(refuse))
    from dynamic_tools import official_list

    official_list.reset()
    # No DNS in tests: every host resolves to a public address unless a
    # test says otherwise.
    monkeypatch.setattr(registry, "_resolve", lambda host: ["93.184.216.34"])
    # Story 4.3d: nor any remote MCP server (an official server is hosted
    # on its vendor's domain): only servers on this machine are connected
    # to. Tests that stand in a session of their own replace this.
    from urllib.parse import urlsplit

    from dynamic_tools import discovery, runtime

    real_open_session = discovery.open_session

    def local_only(config, *args, **kwargs):
        if config.kind != "stdio" and urlsplit(config.url).hostname not in ("127.0.0.1", "localhost", "::1"):
            raise httpx.ConnectError("tests never reach a remote MCP server")
        return real_open_session(config, *args, **kwargs)

    monkeypatch.setattr(discovery, "open_session", local_only)
    monkeypatch.setattr(runtime, "open_session", local_only)
    monkeypatch.delenv(registry.TEST_COMMAND_ENV, raising=False)
    monkeypatch.delenv(registry.TEST_LOCAL_URLS_ENV, raising=False)
    # Story 4.3f: the redirect URI is always the default port in tests.
    from dynamic_tools import oauth

    monkeypatch.delenv(oauth.PORT_ENV, raising=False)
    registry.clear_listings()
    # Story 4.3b: never the real Claude Code CLI; tests that use one give
    # a fake on a temporary PATH.
    from dynamic_tools import keep

    monkeypatch.setattr(keep, "find_claude", lambda: None)
    yield
    registry.clear_listings()
    official_list.reset()
    # Story 4.3b: held credentials (and their timers) and started marks.
    credentials.clear_all()
    with credentials._lock:
        credentials._started.clear()
    # Story 4.3f: every sign-in, its tokens and its flows.
    oauth.clear_all()


@pytest.fixture(autouse=True)
def _as_this_app(monkeypatch) -> None:
    """Story 4.2 review: state-changing endpoints accept only this app's
    requests (JSON, this machine's Host). A TestClient made without a
    `base_url` talks to `localhost:8000`, and its writes say JSON, as the
    app's page does; tests of the guard itself pass their own `base_url`
    and headers."""
    real_init = TestClient.__init__
    real_request = TestClient.request

    def init(self, app, base_url: str = "http://localhost:8000", *args, **kwargs):
        real_init(self, app, base_url, *args, **kwargs)

    def request(self, method, url, *args, **kwargs):
        if str(method).upper() in ("POST", "PUT", "PATCH", "DELETE"):
            headers = dict(kwargs.get("headers") or {})
            if not any(k.lower() == "content-type" for k in headers) and not any(
                kwargs.get(k) is not None for k in ("content", "data", "files", "json")
            ):
                headers["content-type"] = "application/json"
            kwargs["headers"] = headers
        return real_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)
    monkeypatch.setattr(TestClient, "request", request)


@pytest.fixture(autouse=True)
def fake_redis() -> FakeRedis:
    """Every gateway test gets an in-memory Redis instead of a real one."""
    fake = FakeRedis()
    app.dependency_overrides[get_redis] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_redis, None)


def choose_project(root) -> None:
    """Make `root` the current project, as the chooser would (Story 1.5a).
    HOME is a temp folder per test, so this never touches the real one."""
    from projects import store

    store.set_current(root.resolve())


@pytest.fixture
def client() -> TestClient:
    """A TestClient wired to the FastAPI gateway app, for API-level tests."""
    return TestClient(app)
