"""Story 4.6 review: more of "Try a tool" -- only this app's page may try
(JSON only, its Origin, this machine's Host), a stored server whose name
or plan isn't one the app makes, number inputs, a key sent in the query,
and a try after the server's folder was swept. Same rules as
`test_custom_try.py`: the real template against a fake API on 127.0.0.1;
the test key appears nowhere."""

from __future__ import annotations

import json
import logging
from urllib.parse import quote, quote_plus

import pytest
from fastapi.testclient import TestClient

from dynamic_tools.custom import build
from dynamic_tools.custom.spec import CustomSpec
from gateway.main import app

from .test_custom_try import KEY, LOCAL, NAME, PLAN, assert_key_nowhere, body, custom_server, store, try_


def raw_try(content: str, *, base_url: str = LOCAL, **headers: str):
    return TestClient(app, base_url=base_url).post("/api/preflight/custom-try", content=content, headers=headers)


# --- only this app's page ---------------------------------------------------------------


def test_a_body_that_isnt_json_is_415(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    for content_type in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"):
        response = raw_try(json.dumps(body(arguments={"id": "1"})), **{"Content-Type": content_type})
        assert response.status_code == 415 and response.json()["error_code"] == "preflight.try_not_json"
    assert api.requests == []


def test_a_foreign_origin_is_403(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    for origin in ("https://evil.example", "http://localhost:3001", "null"):
        response = raw_try(json.dumps(body(arguments={"id": "1"})), **{"Content-Type": "application/json", "Origin": origin})
        assert response.status_code == 403 and response.json()["error_code"] == "preflight.try_forbidden"
    assert api.requests == []


def test_a_foreign_host_is_403(fake_redis, project, api) -> None:
    """DNS rebinding: a page on evil.example that resolves to 127.0.0.1."""
    store(fake_redis, project, custom_server(api))

    for base_url in ("http://evil.example:8000", "http://testserver", "http://localhost.evil.example"):
        response = raw_try(json.dumps(body(arguments={"id": "1"})), base_url=base_url, **{"Content-Type": "application/json"})
        assert response.status_code == 403
    assert api.requests == []


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1", "[::1]:8000"])
def test_this_machine_with_no_origin_or_the_apps_origin_is_allowed(fake_redis, project, api, host) -> None:
    store(fake_redis, project, custom_server(api, {"kind": "none"}))

    for headers in ({}, {"Origin": "http://127.0.0.1:3000"}):
        response = raw_try(
            json.dumps(body(arguments={"id": "1"}, key=None)), **{"Content-Type": "application/json", "Host": host, **headers}
        )
        assert response.status_code == 200, response.text


# --- a stored server the app wouldn't make -----------------------------------------------


def test_a_stored_server_with_a_name_the_app_doesnt_make_is_400(fake_redis, project, api) -> None:
    bad = custom_server(api).model_copy(update={"name": "evil/../name"})
    store(fake_redis, project, bad)

    response = try_(body(arguments={"id": "1"}) | {"server": "evil/../name"})

    assert response.status_code == 400 and response.json()["error_code"] == "preflight.invalid_try"
    assert api.requests == []


# --- number inputs ------------------------------------------------------------------------


def priced(api) -> CustomSpec:
    spec = custom_server(api, {"kind": "none"}).custom
    tool = {
        "name": "price",
        "description": "A note's price.",
        "method": "GET",
        "path": "/notes/{id}",
        "params": [
            {"name": "id", "type": "string", "in": "path", "required": True},
            {"name": "max", "type": "number", "in": "query"},
        ],
    }
    return CustomSpec.model_validate(spec.model_dump(by_alias=True) | {"tools": [tool]})


@pytest.mark.parametrize("bad", ["3", True, None])
def test_a_number_input_of_the_wrong_type_is_400(fake_redis, project, api, bad) -> None:
    server = custom_server(api).model_copy(update={"custom": priced(api)})
    store(fake_redis, project, server)

    response = try_(body("price", {"id": "1", "max": bad}, key=None))

    if bad is None:  # left out: it's optional
        assert response.status_code == 200
    else:
        assert response.status_code == 400 and response.json()["message"] == "max: must be a number"


def test_nan_and_infinity_are_not_numbers(fake_redis, project, api) -> None:
    server = custom_server(api).model_copy(update={"custom": priced(api)})
    store(fake_redis, project, server)

    for text in ("NaN", "Infinity", "-Infinity"):
        sent = '{"plan_id": "%s", "server": "%s", "tool": "price", "arguments": {"id": "1", "max": %s}}' % (PLAN, NAME, text)
        response = raw_try(sent, **{"Content-Type": "application/json"})
        assert response.status_code == 400 and response.json()["message"] == "max: must be a number"
    assert api.requests == []
    good = try_(body("price", {"id": "1", "max": 2.5}, key=None))
    assert good.json()["ok"] is True and api.requests[0]["target"] == "/v1/notes/1?max=2.5"


# --- a key that goes in the query ---------------------------------------------------------


def test_a_query_key_goes_in_the_query_only_and_is_hidden_everywhere(fake_redis, project, api, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    store(fake_redis, project, custom_server(api, {"kind": "query", "name": "api_key", "how_to_get": "Ask."}))

    got = try_(body(arguments={"id": "1"}))
    echoed = try_(body("echo"))

    assert got.json()["ok"] is True
    (first, second) = api.requests
    assert first["target"].startswith("/v1/notes/1?") and f"api_key={quote_plus(KEY)}" in first["target"]
    assert all(KEY not in value for value in first["headers"].values())
    # The API echoed the query back: hidden, in every encoded form.
    assert "[hidden]" in echoed.json()["text"]
    for form in (KEY, quote(KEY, safe=""), quote_plus(KEY)):
        assert form not in echoed.text and form not in got.text and form not in caplog.text
    assert second["target"].startswith("/v1/echo?")
    assert_key_nowhere(fake_redis, caplog, got, echoed)


# --- after the folder was swept -----------------------------------------------------------


def test_a_try_after_the_folder_was_swept_writes_it_again(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))
    assert try_(body(arguments={"id": "1"})).json()["ok"] is True
    folder = build.server_dir(PLAN, NAME)

    assert build.sweep(keep_seconds=0) == 1
    assert not folder.exists()

    response = try_(body(arguments={"id": "2"}))

    assert response.json()["ok"] is True
    assert (folder / "server.py").read_bytes() == build.TEMPLATE_PATH.read_bytes()
    assert json.loads((folder / "spec.json").read_text())["base_url"].endswith("/v1")
