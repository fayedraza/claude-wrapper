"""Fixtures for the Story 4.6 "Try a tool" tests: a fake API on
127.0.0.1 and a temp project. (A test module's own `api` fixture, as in
`test_custom_planning.py`, takes precedence.)"""

from __future__ import annotations

from pathlib import Path

import pytest

from dynamic_tools import registry
from tests.dynamic_tools.test_custom_template import FakeApi


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    fake = FakeApi()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    return root
