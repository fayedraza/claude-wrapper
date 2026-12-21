"""Story 4.1a: credentials from MCP server config never appear in a
failure reason or a log record."""

from __future__ import annotations

import logging
from pathlib import Path

from dynamic_tools import discovery
from dynamic_tools.discovery import discover_servers
from dynamic_tools.scrub import HIDDEN, scrub, secret_parts
from tests.dynamic_tools.conftest import write_json

SENTINEL = "sentinel-bare-5d2e90"


def test_secret_parts_cover_the_pieces_of_a_value() -> None:
    parts = set(
        secret_parts(
            command="node",
            args=["--api-key=argsecret1", "-y"],
            env=["x"],
            url="https://user:pass1234@example.com/mcp?token=querysecret&mode=fast",
            headers=["Bearer headertoken", "Basic dXNlcjpwYXNz"],
        )
    )

    for expected in (
        "argsecret1",
        "--api-key=argsecret1",
        "pass1234",
        "user:pass1234",
        "querysecret",
        "headertoken",
        "Bearer headertoken",
        "dXNlcjpwYXNz",
        "x",
    ):
        assert expected in parts, expected
    # URL-encoded forms too.
    assert "Bearer%20headertoken" in parts
    # Short values outside env and headers are too ordinary to hide.
    assert "-y" not in parts


def test_short_values_are_only_hidden_where_they_stand_alone() -> None:
    assert scrub("value 1 in HTTP 401", ["1"]) == f"value {HIDDEN} in HTTP 401"
    assert scrub("abc-secret-xyz", ["secret"]) == f"abc-{HIDDEN}-xyz"


def test_a_bare_bearer_token_is_scrubbed_from_reasons_and_child_logs(
    project: Path, home: Path, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    write_json(
        home / ".claude.json",
        {
            "projects": {
                str(project): {
                    "mcpServers": {
                        "remote": {
                            "type": "http",
                            "url": "https://example.invalid/mcp",
                            "headers": {"Authorization": f"Bearer {SENTINEL}"},
                        }
                    }
                }
            }
        },
    )

    async def _failing(config, timeout):
        logging.getLogger("mcp.client.streamable_http.inner").warning("sending token %s", SENTINEL)
        logging.getLogger("httpx._client").info("GET with %s", SENTINEL)
        try:
            raise ValueError(f"rejected token {SENTINEL}")
        except ValueError:
            logging.getLogger("httpcore.connection").exception("failed")
            raise

    monkeypatch.setattr(discovery, "list_tools", _failing)

    [server] = discover_servers(project)

    assert server.status == "failed"
    assert server.reason == f"Couldn't start: ValueError: rejected token {HIDDEN}"
    assert "sending token" in caplog.text
    assert SENTINEL not in caplog.text

    # Still scrubbed after the start is over: the registry outlives it.
    logging.getLogger("mcp.later").error("late %s", SENTINEL)
    assert SENTINEL not in caplog.text


def test_exception_groups_join_distinct_reasons(project: Path, home: Path, monkeypatch) -> None:
    write_json(
        home / ".claude.json",
        {"projects": {str(project): {"mcpServers": {"s": {"command": "unused", "env": {"T": SENTINEL}}}}}},
    )

    async def _failing(config, timeout):
        raise ExceptionGroup(
            "x", [ValueError(f"one {SENTINEL}"), ExceptionGroup("y", [ValueError(f"one {SENTINEL}"), TimeoutError()])]
        )

    monkeypatch.setattr(discovery, "list_tools", _failing)

    [server] = discover_servers(project, timeout=15.0)

    assert server.reason == f"Couldn't start: ValueError: one {HIDDEN}; it didn't respond within 15 seconds"
