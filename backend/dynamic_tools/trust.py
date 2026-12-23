"""Whether a server found in the MCP Registry is a company's own (Story 4.3d).

Story 4.3e: only official servers are ever offered. The 4.3c community path
(GitHub stars, owner match and the GitHub API checks) is gone: no GitHub
call is made anywhere.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit


# ---- official servers (Story 4.3d) ----------------------------------------------
#
# A company's own server: its registry name is a two-label domain namespace
# (`com.example/...`), which the registry verified the publisher controls,
# and one of its remotes is hosted on that domain or a subdomain of it
# (`https://mcp.example.com/...`). Decided from the registry entry alone: no
# network call, and no GitHub repository needed.

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def namespace_domain(registry_name: str) -> str | None:
    """The domain a two-label namespace names (`com.example/x` is
    `example.com`), or None: longer namespaces (`app.vercel.x`), shorter
    ones, `io.github`, and labels that aren't valid DNS labels."""
    if not isinstance(registry_name, str) or "/" not in registry_name:
        return None
    parts = registry_name.split("/", 1)[0].lower().split(".")
    if len(parts) != 2 or parts == ["io", "github"]:
        return None
    if not all(_DNS_LABEL.match(part) for part in parts):
        return None
    tld, name = parts
    return f"{name}.{tld}"


def hosted_on(url: Any, domain: str) -> bool:
    """Whether `url` is an https URL on `domain` or a subdomain of it, with
    no credentials and no port other than 443."""
    if not isinstance(url, str):
        return False
    try:
        split = urlsplit(url)
        port = split.port
    except ValueError:
        return False
    if split.scheme.lower() != "https" or split.username is not None or split.password is not None:
        return False
    if port not in (None, 443):
        return False
    host = (split.hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def official_remotes(server: Any) -> tuple[str, list[dict]] | None:
    """The domain and every remote of a registry server (the `server`
    object of an entry) hosted on it, in order, or None if there is none.
    The first of them that can be run makes the server official."""
    if not isinstance(server, dict):
        return None
    domain = namespace_domain(server.get("name"))  # type: ignore[arg-type]
    if domain is None:
        return None
    remotes = server.get("remotes") if isinstance(server.get("remotes"), list) else []
    on_domain = [r for r in remotes if isinstance(r, dict) and hosted_on(r.get("url"), domain)]
    return (domain, on_domain) if on_domain else None


def official_domain(entry: Any) -> str | None:
    """The domain an official registry entry is hosted on, or None."""
    if not isinstance(entry, dict):
        return None
    server = entry.get("server") if isinstance(entry.get("server"), dict) else entry
    found = official_remotes(server)
    return found[0] if found is not None else None


def official_line(domain: str) -> str:
    """How Pre-Flight labels an official server, in place of its trust line."""
    return f"official · hosted by {domain}"


def sign_in_note(domain: str) -> str:
    """An official server that asked for a sign-in when its tools were
    listed (Story 4.3d). Story 4.3f: it can be ticked; you sign in during
    the run."""
    article = "an" if domain[:1].lower() in "aeiou" else "a"
    return f"Needs {article} {domain} sign-in"
