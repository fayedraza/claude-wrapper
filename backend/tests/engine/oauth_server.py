"""Story 4.3f: a fake company for signing in during a run, on this machine
only. One local process (FastMCP over streamable HTTP, behind a small ASGI
router) serves both:

- an MCP server at `/mcp` that answers 401 with `WWW-Authenticate` unless
  the request carries a valid `Authorization: Bearer` token;
- its OAuth authorization server: protected resource metadata,
  authorization server metadata, dynamic client registration (or none, for
  a server that needs your own app), `/authorize` (which "approves" at once
  and sends the browser back with a code, or with `error=` when told to
  deny), and `/token` (authorization code with PKCE, and refresh).

Every token, code and secret it issues starts with `SENTINEL-`, so tests
can scan for them. It logs each request (path, grant, client, auth) as a
JSON line. Never a real company: only `http://127.0.0.1:<port>`."""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

SOURCE = r'''
import base64, hashlib, json, sys, time
from urllib.parse import parse_qs, urlencode

import uvicorn
from fastmcp import FastMCP

log_path, port, options = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])
base = f"http://127.0.0.1:{port}"
auth_base = options.get("authorize_base") or base
mcp = FastMCP("company")


@mcp.tool(annotations={"readOnlyHint": True})
def read_channel(name: str) -> str:
    """Read a channel."""
    return f"#{name}: all quiet"


transport = options.get("transport", "http")
app = mcp.http_app(transport=transport)
mcp_paths = ("/sse", "/messages") if transport == "sse" else ("/mcp",)
resource = f"{base}/sse" if transport == "sse" else f"{base}/mcp"
# Asks for more access (403 insufficient_scope) once, after this many
# authorized requests.
step_up = [options.get("step_up")]
clients = {}
if options.get("client_id"):
    clients[options["client_id"]] = options.get("client_secret")
codes, access, refresh = {}, {}, {}
counter = [0]
if options.get("static_token"):
    access[options["static_token"]] = None


def new(kind):
    counter[0] += 1
    return f"SENTINEL-{kind}-{counter[0]}"


def record(entry):
    with open(log_path, "a") as f:
        f.write(json.dumps(entry) + "\n")


async def body_of(receive):
    data = b""
    while True:
        message = await receive()
        data += message.get("body", b"")
        if not message.get("more_body"):
            return data


async def reply(send, status, payload=None, headers=()):
    raw = json.dumps(payload).encode() if payload is not None else b""
    hdrs = [(b"content-type", b"application/json")] + [(k.encode(), v.encode()) for k, v in headers]
    await send({"type": "http.response.start", "status": status, "headers": hdrs})
    await send({"type": "http.response.body", "body": raw})


def issue(client_id, refreshing=False):
    token, again = new("AT"), new("RT")
    access[token] = time.time() + options.get("expires_in", 3600)
    reply = {"access_token": token, "token_type": "Bearer", "expires_in": options.get("expires_in", 3600)}
    if not (refreshing and options.get("refresh_without_rt")):
        refresh[again] = client_id
        reply["refresh_token"] = again
    return reply


def client_of(form, headers):
    """The client ID and secret, from the form or a Basic header."""
    auth = headers.get(b"authorization", b"").decode()
    if auth.startswith("Basic "):
        user, _, secret = base64.b64decode(auth[6:]).decode().partition(":")
        return user, secret, "basic"
    return form.get("client_id"), form.get("client_secret"), "post" if form.get("client_secret") else "none"


async def router(scope, receive, send):
    if scope["type"] != "http":
        return await app(scope, receive, send)
    path = scope["path"]
    query = parse_qs(scope.get("query_string", b"").decode())
    headers = dict(scope["headers"])
    if path == "/admin/revoke":
        access.clear()
        return await reply(send, 200, {})
    if path.startswith(mcp_paths):
        auth = headers.get(b"authorization", b"").decode()
        token = auth[7:] if auth.startswith("Bearer ") else ""
        expiry = access.get(token, -1) if token in access else -1
        ok = token in access and (expiry is None or expiry > time.time())
        record({"path": "/mcp", "auth": bool(token), "ok": ok})
        if ok and step_up[0] is not None and step_up[0] > 0:
            step_up[0] -= 1
        elif ok and step_up[0] == 0:
            step_up[0] = None
            insufficient = 'Bearer error="insufficient_scope", scope="more"'
            return await reply(send, 403, {"error": "insufficient_scope"}, [("www-authenticate", insufficient)])
        if not ok:
            metadata = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
            return await reply(send, 401, {"error": "invalid_token"}, [("www-authenticate", metadata)])
        return await app(scope, receive, send)
    if path.startswith("/.well-known/oauth-protected-resource"):
        record({"path": path})
        return await reply(send, 200, {"resource": resource, "authorization_servers": [base]})
    if path == "/.well-known/oauth-authorization-server":
        record({"path": path})
        metadata = {
            "issuer": options.get("issuer") or base,
            "authorization_endpoint": f"{auth_base}/authorize",
            "token_endpoint": options.get("token_endpoint") or f"{base}/token",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
        }
        if options.get("dcr"):
            metadata["registration_endpoint"] = f"{base}/register"
        if options.get("auth_methods"):
            metadata["token_endpoint_auth_methods_supported"] = options["auth_methods"]
        return await reply(send, 200, metadata)
    if path == "/register" and options.get("dcr"):
        data = json.loads(await body_of(receive) or b"{}")
        client_id = new("CLIENT")
        clients[client_id] = None
        record({"path": path, "redirect_uris": data.get("redirect_uris")})
        return await reply(send, 201, {**data, "client_id": client_id})
    if path == "/authorize":
        one = {k: v[0] for k, v in query.items()}
        record({"path": path, "client_id": one.get("client_id"), "redirect_uri": one.get("redirect_uri")})
        target = one.get("redirect_uri", "")
        if one.get("client_id") not in clients:
            location = target + "?" + urlencode({"error": "unauthorized_client", "state": one.get("state", "")})
        elif options.get("deny"):
            location = target + "?" + urlencode({"error": "access_denied", "state": one.get("state", "")})
        else:
            code = new("CODE")
            codes[code] = (one["client_id"], one.get("code_challenge"), target)
            location = target + "?" + urlencode({"code": code, "state": one.get("state", "")})
        await send({"type": "http.response.start", "status": 302, "headers": [(b"location", location.encode())]})
        return await send({"type": "http.response.body", "body": b""})
    if path == "/token":
        form = {k: v[0] for k, v in parse_qs((await body_of(receive)).decode()).items()}
        grant = form.get("grant_type")
        client_id, given_secret, method = client_of(form, headers)
        secret_ok = clients.get(client_id) in (None, given_secret)
        record({"path": path, "grant": grant, "client_id": client_id, "secret": bool(given_secret), "secret_ok": secret_ok, "method": method})
        if client_id not in clients or not secret_ok:
            return await reply(send, 401, {"error": "invalid_client"})
        if grant == "authorization_code":
            found = codes.pop(form.get("code", ""), None)
            verifier = form.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if found is None or found[0] != client_id or found[1] != challenge or found[2] != form.get("redirect_uri"):
                return await reply(send, 400, {"error": "invalid_grant"})
            return await reply(send, 200, issue(client_id))
        if grant == "refresh_token" and refresh.pop(form.get("refresh_token", ""), None) == client_id:
            return await reply(send, 200, issue(client_id, refreshing=True))
        return await reply(send, 400, {"error": "invalid_grant"})
    return await reply(send, 404, {"error": "not_found"})


class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        print("ready", flush=True)


Server(uvicorn.Config(router, host="127.0.0.1", port=port, log_level="error")).run()
'''


class FakeCompany:
    """The running fake company. `url` is its MCP endpoint."""

    def __init__(self, folder: Path, port: int, **options) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        if options.pop("off_host", False):
            # Its sign-in page on a host other than its authorization server.
            options["authorize_base"] = f"http://localhost:{port}"
        script = folder / "company.py"
        script.write_text(SOURCE, encoding="utf-8")
        self.log = folder / "company.log"
        self.port = port
        self.url = f"http://127.0.0.1:{port}/" + ("sse" if options.get("transport") == "sse" else "mcp")
        self._process = subprocess.Popen(
            [sys.executable, str(script), str(self.log), str(port), json.dumps(options)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert self._process.stdout is not None and self._process.stdout.readline().strip() == "ready"

    def revoke(self) -> None:
        """Every token it issued stops working."""
        httpx.post(f"http://127.0.0.1:{self.port}/admin/revoke")

    def requests(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def stop(self) -> None:
        self._process.terminate()
        self._process.wait(timeout=10)


@contextlib.contextmanager
def browser_quiet():
    """The simulated browser's own requests aren't the app's logs: keep
    them out of what tests scan (the app's own records still show)."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpx2", "httpcore")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


def approve_in_browser(api, sign_in_url: str) -> tuple[str, str, object]:
    """Do what the browser does: open this app's sign-in link (it sends the
    browser on to the company's page), let the company "approve", and follow
    it back to this app's callback. Returns the company page's URL, the
    callback's path and query, and the callback's response."""
    with browser_quiet():
        opened = api.get(urlsplit(sign_in_url).path, follow_redirects=False)
        assert opened.status_code == 302, opened.text
        page = opened.headers["location"]
        back = httpx.get(page, follow_redirects=False).headers["location"]
        split = urlsplit(back)
        assert f"{split.scheme}://{split.netloc}" == "http://localhost:8000"
        callback = f"{split.path}?{split.query}"
        return page, callback, api.get(callback)
