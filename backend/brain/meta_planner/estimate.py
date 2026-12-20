"""Pre-run token, time and cost estimate for a whole plan.

Deterministic: the same plan, project and model always give the same
figures. No LLM call and no token-counting API call; nothing is learned from
history. The formula copies how the engine builds each agent's call
(`engine.agent_call.build_user_message`), so a dependency's estimated output
is part of its dependents' input.

Per agent:
- input = a fixed system-prompt-and-framing figure, plus the intent and the
  agent's id, type and responsibility, plus each required file (capped like
  the engine caps it), plus a flat figure for every other required node,
  plus each direct dependency's estimated output (or, when resuming, a kept
  agent's real result). Dependency results and files together are capped
  at the engine's prompt limit.
- output = a fixed allowance per task type, set from recorded runs, scaled
  by the share of its planned context the agent keeps after Pre-Flight:
  allowance x (0.5 + 0.5 x kept / planned).
- time = input at a reading rate + output at a writing rate + a round trip
  per required MCP node.
- cost = input and output at the run's model's own prices.

For the plan: tokens and cost are sums; duration is the longest path through
`depends_on`, since independent agents run in parallel.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from .flight_path import resolve_under_project, select_flight_path
from .models import AgentSpec, DagBlueprint
from .prompt_limits import MAX_EMBEDDED_CHARS, MAX_FILE_CHARS

# Newer models' tokenizer gives about 30% more tokens than chars/4.
CHARS_PER_TOKEN = 3

# The agent system prompt and the user message's own framing, in tokens.
OVERHEAD_TOKENS = 1_000

# A required node with no file to read: its line in the context list and
# the work of drawing on it.
FLAT_NODE_TOKENS = 500

# What an agent writes, reasoning included, by task type. Medians from
# recorded Opus 5.5 runs, rounded up. Build is lower than test: at 35,000 a
# small recorded build's time came out more than 3x its actual.
OUTPUT_TOKENS: dict[str | None, int] = {
    "research": 4_000,
    "plan": 8_000,
    "build": 28_000,
    "test": 35_000,
    "review": 16_000,
    "coordinate": 6_000,
    "document": 8_000,
}
# Plans from before task types existed.
DEFAULT_OUTPUT_TOKENS = 8_000

# Reading input is fast; writing is what takes the time. Fitted by least
# squares over the recorded runs in tests/brain/meta_planner/fixtures/
# recorded_runs.json (22 agents, Opus 5.5): about 1,960 input and 134 output
# tokens a second. Rounded down so time errs slightly high.
INPUT_TOKENS_PER_SECOND = 2_000.0
OUTPUT_TOKENS_PER_SECOND = 130.0
MCP_ROUND_TRIP_SECONDS = 1.5

# Dollars per million tokens, (input, output).
_PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.0, 5.0),
}
_FALLBACK_PRICES = _PRICES["claude-opus-5-5"]

# A dated or versioned id ("claude-haiku-4-5-20251001", "...@20251001",
# Bedrock's "...-v1:0") and a provider prefix ("us.anthropic.", "anthropic/").
_DATE_OR_VERSION = re.compile(r"(?:[-@]\d{8}.*|-v\d+(?::\d+)?)$")
_PROVIDER_PREFIX = re.compile(r"^.*(?:anthropic[./]|/)")


def prices_for(model: str) -> tuple[float, float]:
    """`(input, output)` dollars per million tokens for `model`. An unknown
    model is priced as Opus 5.5."""
    name = _DATE_OR_VERSION.sub("", _PROVIDER_PREFIX.sub("", model.strip().lower()))
    return _PRICES.get(name, _FALLBACK_PRICES)


def _tokens(chars: int) -> int:
    return -(-chars // CHARS_PER_TOKEN)


def output_tokens(agent: AgentSpec) -> int:
    return OUTPUT_TOKENS.get(agent.task_type, DEFAULT_OUTPUT_TOKENS)


class _Files:
    """Characters of each project file the engine would include, read once
    per estimate."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self._chars: dict[Path, int | None] = {}

    def resolve(self, ref: str) -> Path | None:
        try:
            return resolve_under_project(self.project_root, ref)
        except (OSError, ValueError):
            # e.g. a name too long for the file system
            return None

    def chars(self, path: Path) -> int | None:
        """Capped like the engine caps it; None for a binary or unreadable
        file."""
        if path not in self._chars:
            self._chars[path] = _read_chars(path)
        return self._chars[path]


def _read_chars(path: Path) -> int | None:
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_FILE_CHARS * 4 + 1)
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    return min(len(raw.decode("utf-8", errors="replace")), MAX_FILE_CHARS)


def _one_line_note(target: str) -> int:
    return len(f"### {target}\n(not readable: missing or outside the project, so not included)")


def _node_costs(agent: AgentSpec, files: _Files) -> tuple[int, int, int, int]:
    """`(embedded file chars, note chars, flat tokens, mcp nodes)` for an
    agent's required nodes. A file node is one the engine sends as a file:
    a `codebase_file` or `local_docs` node with a `source_ref`. One that
    doesn't resolve, or is binary or unreadable, is a one-line note."""
    embedded = notes = flat = mcp = 0
    for node in agent.nodes:
        if not node.required:
            continue
        if node.source == "mcp":
            mcp += 1
        ref = (node.source_ref or "").strip()
        if node.source not in ("codebase_file", "local_docs") or not ref:
            flat += FLAT_NODE_TOKENS
            continue
        resolved = files.resolve(ref)
        chars = None if resolved is None else files.chars(resolved)
        if chars is None:
            notes += _one_line_note(ref)
        else:
            embedded += chars
    return embedded, notes, flat, mcp


def _context_tokens(agent: AgentSpec, files: _Files) -> int:
    """The token cost of an agent's required nodes."""
    embedded, notes, flat, _ = _node_costs(agent, files)
    return _tokens(embedded + notes) + flat


def scaled_output(allowance: int, kept: int, planned: int) -> int:
    """Expected output for an agent that keeps `kept` of its `planned`
    context tokens: allowance x (0.5 + 0.5 x kept / planned). The full
    allowance when nothing was planned or nothing was rejected."""
    if planned <= 0 or kept >= planned:
        return allowance
    return round(allowance * (0.5 + 0.5 * kept / planned))


def _estimate_agent(
    agent: AgentSpec,
    intent: str,
    dependency_chars: list[int],
    files: _Files,
    prices: tuple[float, float],
    output: int,
) -> AgentSpec:
    framing_chars = len(intent) + len(agent.node_id) + len(agent.task_type or "") + len(agent.responsibility)
    embedded, notes, flat, mcp = _node_costs(agent, files)
    embedded = min(embedded + sum(dependency_chars), MAX_EMBEDDED_CHARS)

    input_tokens = OVERHEAD_TOKENS + _tokens(framing_chars + embedded + notes) + flat
    in_price, out_price = prices
    return agent.model_copy(
        update={
            "estimated_tokens": input_tokens + output,
            "estimated_duration_seconds": input_tokens / INPUT_TOKENS_PER_SECOND
            + output / OUTPUT_TOKENS_PER_SECOND
            + mcp * MCP_ROUND_TRIP_SECONDS,
            "estimated_cost_usd": (input_tokens * in_price + output * out_price) / 1_000_000,
        }
    )


def _dependency_order(agents: list[AgentSpec]) -> list[str]:
    """Agent ids, each after the agents it depends on. A cycle (never in a
    validated plan) is broken where it is found."""
    by_id = {a.node_id: a for a in agents}
    order: list[str] = []
    state: dict[str, int] = {}  # 1 visiting, 2 done
    for root in agents:
        if root.node_id in state:
            continue
        stack: list[tuple[str, int]] = [(root.node_id, 0)]
        state[root.node_id] = 1
        while stack:
            node_id, i = stack.pop()
            deps = by_id[node_id].depends_on
            if i < len(deps):
                stack.append((node_id, i + 1))
                dep = deps[i]
                if dep in by_id and dep not in state:
                    state[dep] = 1
                    stack.append((dep, 0))
            else:
                state[node_id] = 2
                order.append(node_id)
    return order


def longest_path_seconds(agents: Iterable[AgentSpec]) -> float:
    """The run's duration: the longest chain of estimated durations through
    `depends_on`. Dependencies outside `agents` take no time."""
    agents = list(agents)
    by_id = {a.node_id: a for a in agents}
    finish: dict[str, float] = {}
    for node_id in _dependency_order(agents):
        agent = by_id[node_id]
        start = max((finish.get(dep, 0.0) for dep in agent.depends_on), default=0.0)
        finish[node_id] = start + agent.estimated_duration_seconds
    return max(finish.values(), default=0.0)


def with_aggregates(blueprint: DagBlueprint) -> DagBlueprint:
    """The plan with its run-level figures set from its agents' own."""
    agents = blueprint.agents
    return blueprint.model_copy(
        update={
            "aggregate_estimated_tokens": sum(a.estimated_tokens for a in agents),
            "aggregate_estimated_duration_seconds": longest_path_seconds(agents),
            "aggregate_estimated_cost_usd": sum(a.estimated_cost_usd for a in agents),
        }
    )


def estimate_plan(
    blueprint: DagBlueprint,
    project_root: Path,
    model: str,
    kept_results: Mapping[str, str | None] | None = None,
    planned: DagBlueprint | None = None,
) -> DagBlueprint:
    """Every agent's flight path and estimates, recomputed in dependency
    order, and the plan's aggregates.

    `planned` is the whole plan before Pre-Flight decisions, kept agents
    included. An agent that lost some of its planned context is expected to
    write less, and its dependents count that smaller output.

    `kept_results` are the results of agents kept from an earlier run (not
    in `blueprint`); a dependent counts each at its real length. A kept
    agent with no result counts its output allowance instead."""
    kept = kept_results or {}
    prices = prices_for(model)
    files = _Files(project_root)
    by_id = {a.node_id: a for a in blueprint.agents}
    before = {a.node_id: a for a in planned.agents} if planned is not None else {}
    estimated: dict[str, AgentSpec] = {}
    outputs: dict[str, int] = {}
    for node_id in _dependency_order(blueprint.agents):
        agent = select_flight_path(by_id[node_id])
        dependency_chars: list[int] = []
        for dep in dict.fromkeys(agent.depends_on):
            if dep in outputs:
                dependency_chars.append(outputs[dep] * CHARS_PER_TOKEN)
            elif (result := kept.get(dep)) is not None:
                dependency_chars.append(len(result))
            elif dep in kept or dep in before:
                # A kept agent whose result is missing: as planned, nothing
                # of its context was decided away.
                spec = before.get(dep)
                dependency_chars.append(output_tokens(spec) * CHARS_PER_TOKEN if spec else 0)
        output = output_tokens(agent)
        if node_id in before:
            output = scaled_output(output, _context_tokens(agent, files), _context_tokens(before[node_id], files))
        outputs[node_id] = output
        estimated[node_id] = _estimate_agent(agent, blueprint.intent, dependency_chars, files, prices, output)
    return with_aggregates(blueprint.model_copy(update={"agents": [estimated[a.node_id] for a in blueprint.agents]}))
