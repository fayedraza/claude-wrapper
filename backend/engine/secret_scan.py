"""Find text that looks like a credential (Story 3.11).

A safety net for files people are about to share, not a guarantee: it knows
common formats only. Findings never contain the secret itself.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

# Every repeat is bounded, or has nothing after it to backtrack for: this
# runs on whatever an agent wrote, and a slow match would stall the backend.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private key",
        re.compile(
            r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z)", re.DOTALL
        ),
    ),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}")),
    ("Stripe key", re.compile(r"\b(?:sk|rk|whsec)_(?:live_|test_)?[A-Za-z0-9]{20,}")),
    ("API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Google key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("Slack token", re.compile(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}")),
    (
        "signed token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,500}\.eyJ[A-Za-z0-9_-]{10,4000}\.[A-Za-z0-9_-]{10,}"),
    ),
    # The password in scheme://user:password@host; the user may be empty.
    ("password", re.compile(r"(?<=://)(?P<user>[^\s:/@]{0,100}):(?P<value>[^\s/@]{3,200})(?=@)")),
    (
        "password or key",
        re.compile(
            r"(?i)(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)[\w-]{0,40}[\"']?[ \t]{0,5}[:=][ \t]{0,5}"
            r"(?:\"(?P<double>[^\"\n]{8,200})\"|'(?P<single>[^'\n]{8,200})'|(?P<value>[^\s\"'`,;]{8,200}))"
        ),
    ),
]
# A value that only stands in for a credential.
_PLACEHOLDER = re.compile(
    r"(?i)\$\{?[\w.:-]+\}?|<.*>|\{.*\}|\[.*|%\w+%|(?:your|example|placeholder|change[-_ ]?me)\b.*|your[-_].*"
    r"|x{4,}.*|\*{3,}.*|\.{3}.*"
)
# An expression that reads it from somewhere else.
_CODE = re.compile(r"(?i)(?:process|os|config|settings|env|self|this|secrets)\..*|[a-z_.]+\(.*")
_EXAMPLE_PASSWORDS = frozenset({"password", "passwd", "pass", "secret", "pw"})


class SecretFinding(BaseModel):
    kind: str
    # The agent whose text it is in, or None for the run itself.
    agent_id: str | None
    # Its first characters, enough to recognise it.
    starts_with: str


def _is_credential(kind: str, match: re.Match[str], value: str) -> bool:
    if kind not in ("password", "password or key"):
        return True
    if _PLACEHOLDER.fullmatch(value):
        return False
    if kind == "password":
        # user:user@ is what example and local development addresses use.
        return match.group("user") != value and value.lower() not in _EXAMPLE_PASSWORDS
    # Real ones mix letters and digits; prose and identifiers rarely do.
    return not _CODE.fullmatch(value) and bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-z]", value))


# Names the app itself made from [a-z0-9-], which must keep matching.
_ID_FIELDS = frozenset({"agent_id", "node_id", "parent_id", "run_id", "depends_on", "neighbors", "flight_path", "current_node"})


class SecretScanner:
    """Hides likely secrets in text and collects what it found. The same
    secret used repeatedly by one agent is reported once."""

    def __init__(self) -> None:
        self.findings: list[SecretFinding] = []
        self._seen: set[tuple[str | None, str]] = set()

    def text(self, text: str, agent_id: str | None = None) -> str:
        for kind, pattern in _PATTERNS:

            def replace(match: re.Match[str], kind: str = kind) -> str:
                group = next((g for g in ("double", "single", "value") if match.groupdict().get(g) is not None), 0)
                value = match.group(group)
                if not _is_credential(kind, match, value):
                    return match.group(0)
                if (agent_id, value) not in self._seen:
                    self._seen.add((agent_id, value))
                    shown = value[: min(4, len(value) // 3)]
                    self.findings.append(SecretFinding(kind=kind, agent_id=agent_id, starts_with=shown))
                start, end = match.start(group) - match.start(), match.end(group) - match.start()
                return f"{match.group(0)[:start]}[hidden: looks like a {kind}]{match.group(0)[end:]}"

            text = pattern.sub(replace, text)
        return text

    def value(self, value: Any, agent_id: str | None = None) -> Any:
        """`text` for every string inside plain JSON data."""
        if isinstance(value, str):
            return self.text(value, agent_id)
        if isinstance(value, list):
            return [self.value(v, agent_id) for v in value]
        if isinstance(value, dict):
            return {k: v if k in _ID_FIELDS else self.value(v, agent_id) for k, v in value.items()}
        return value
