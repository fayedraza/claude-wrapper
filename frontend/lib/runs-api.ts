/**
 * Client for the run backend (Stories 3.1b and 3.2).
 *
 * Mirrors `backend/engine/models.py`. `startRun` applies the Pre-Flight
 * decisions to the stored plan and starts the run; `followRun` receives the
 * run's live updates (the backend serves them from the Redis mirror only).
 */

import { apiFetch } from "@/lib/api-fetch";
import type { ContextGraphNode, PlannedBlueprint, TaskType } from "@/lib/meta-planner-api";
import type { PreflightDecision, SetupNeed } from "@/lib/preflight-api";
import { readErrorMessage } from "@/lib/settings-api";
import type { Pause } from "@/lib/timing";

/** Architecture status enum. Only the Engine writes it. */
export type AgentStatus = "waiting_input" | "executing" | "trouble" | "completed" | "cancelled" | "failed";

export const TERMINAL_STATUSES: ReadonlySet<AgentStatus> = new Set(["completed", "cancelled", "failed"]);

/** A context node an agent reported starting to work from (Story 3.4). */
export interface EnteredNode {
  node_id: string;
  /** ISO 8601 UTC. */
  at: string;
}

/** One MCP tool call an agent made (Story 4.1b). Summaries are short and
 * scrubbed of the server's credentials. */
export interface ToolCallRecord {
  /** Empty when the agent named a tool it wasn't given. */
  server: string;
  tool: string;
  /** As approved in Pre-Flight: the tool isn't declared read-only. */
  can_make_changes?: boolean;
  input_summary: string;
  /** refused: never run (unknown tool, invalid input, over the limit).
   * cancelled: stopped while it ran, so it may have run. */
  outcome: "ok" | "error" | "refused" | "cancelled";
  result_summary: string;
  duration_seconds: number;
  /** ISO 8601 UTC. */
  at: string;
}

/** An MCP tool call running now (Story 4.1c). Live only: present while the
 * agent executes, never saved. */
export interface ActiveToolCall {
  server: string;
  tool: string;
  can_make_changes: boolean;
  /** ISO 8601 UTC. */
  started_at: string;
}

/** Why a server wasn't available to an agent's current or last call. */
export type UnavailableReason = "failed_to_start" | "not_configured" | "moved_scope" | "stopped" | "skipped";

/** Story 4.3a: a server found online that an agent waits on credentials for.
 * Names and descriptions only, never values. */
export interface AgentSetup {
  server: string;
  scope: string;
  needs: SetupNeed[];
  repo_url?: string | null;
  website_url?: string | null;
  /** Why the last credentials were rejected. */
  error?: string | null;
}

/** A server an agent's current or last call couldn't use (Story 4.1c). Its
 * text is in `server_problems`. */
export interface UnavailableServer {
  server: string;
  scope: string;
  reason_kind: UnavailableReason;
}

export interface RunAgentView {
  agent_id: string;
  responsibility: string;
  /** Missing for runs from before Story 3.3. */
  task_type?: TaskType | null;
  depends_on: string[];
  /** The approved context this agent uses. */
  nodes: ContextGraphNode[];
  /** Planned order of `nodes` (Story 2.3). Missing for runs from before Story 3.4. */
  flight_path?: string[];
  /** The node it is working from now, or where it was when it stopped or
   * failed. Null once completed, or if it never reported. */
  current_node?: string | null;
  /** Every node it reported entering, in order; may differ from the plan. */
  entered_nodes?: EnteredNode[];
  /** Every MCP tool call it made, in order (Story 4.1b). Missing for older runs. */
  tool_calls?: ToolCallRecord[];
  /** Its MCP server problems, as plain text: one that couldn't start, tools not offered. */
  server_problems?: string[];
  /** The tool calls running now, in the order they started (Story 4.1c).
   * Empty once it pauses or ends; missing for older runs. */
  active_tool_calls?: ActiveToolCall[];
  /** The servers its current or last call couldn't use (Story 4.1c). */
  unavailable_servers?: UnavailableServer[];
  /** `null` until the agent starts; shown as "planned". */
  status: AgentStatus | null;
  result: string | null;
  error: string | null;
  /** Why it is in trouble, in plain words (Story 3.7). Null otherwise. */
  trouble_reason?: string | null;
  /** "reported" when Claude reported it, "failure" for a call that stopped early. */
  trouble_kind?: "reported" | "failure" | null;
  /** The question it is waiting on an answer to (Story 3.8), while
   * `waiting_input`. Null otherwise. */
  question?: string | null;
  /** What the agent wrote just before asking, shown above the question
   * (Story 3.8), while `waiting_input`. */
  question_context?: string | null;
  /** Story 4.3a: the found server it waits on credentials for, while
   * `waiting_input` with no question. */
  setup?: AgentSetup | null;
  /** Claude's newest summarized thinking, about 4,000 characters at most. */
  thinking?: string | null;
  /** False when the model can't show its thinking (Claude 4.5 and older). */
  thinking_available?: boolean;
  input_tokens: number | null;
  output_tokens: number | null;
  /** True when the reply ended before Claude reported its output, so the
   * count above is a lower bound. */
  tokens_estimated?: boolean;
  /** Spent on work that was stopped and discarded; never part of the totals
   * above. Output is a lower bound: Claude reports it only at the end. */
  cancelled_input_tokens?: number | null;
  cancelled_output_tokens?: number | null;
  /** The earlier run this result was kept from; this run didn't produce it. */
  kept_from?: string | null;
  started_at: string | null;
  finished_at: string | null;
  /** Each time it waited on the developer, as [start, end]; end is null
   * while it waits. Working time leaves these out (`lib/timing.ts`).
   * Missing for runs from before pauses were recorded. */
  pauses?: Pause[] | null;
  /** The approved estimate it ran with (Story 3.5), input and output
   * together. Null for kept agents; missing for runs from before Story 3.5. */
  estimated_tokens?: number | null;
  estimated_duration_seconds?: number | null;
}

export interface RunView {
  run_id: string;
  plan_id: string;
  intent: string;
  /** The Claude model every agent in this run uses. */
  model: string;
  /** Where the model was configured (env var, settings file, or default). */
  model_source: string | null;
  status: AgentStatus;
  created_at: string;
  finished_at: string | null;
  /** Why the run ended early when the engine ended it, e.g. a backend restart. */
  error?: string | null;
  /** The backend's clock when this view was read (ISO 8601 UTC, Story
   * 4.1c), so running calls are timed by the backend's clock. */
  server_time?: string | null;
  /** The project's Git commit when the run started; null if unknown. */
  git_commit?: string | null;
  git_dirty?: boolean | null;
  /** The project folder it ran in (Story 1.5a); null for runs from before. */
  project_root?: string | null;
  /** Links between a run and the one that continues it. */
  resumed_from?: string | null;
  resumed_by?: string | null;
  can_resume?: boolean;
  /** Why an unfinished run can't be resumed, when there is something to say. */
  resume_note?: string | null;
  agents: RunAgentView[];
}

/** One line of the Runs list. */
export interface RunSummary {
  run_id: string;
  /** False when the stored run can't be read; the rest is then empty. */
  readable: boolean;
  intent: string;
  status: AgentStatus | null;
  created_at: string | null;
  agent_count: number;
  completed_count: number;
  /** The project folder it is saved in, if it is. */
  saved_in?: string | null;
  /** Why it can't be read, when known. */
  problem?: string | null;
}

export interface RunList {
  runs: RunSummary[];
  /** Set when only saved runs could be listed, because Redis is down. */
  store_error: string | null;
}

/** What saving a run would write. */
export interface SavePreview {
  folder: string;
  /** True when this run is already saved there. */
  updating: boolean;
  files: { path: string; bytes: number }[];
  /** Text that looks like a credential; never the credential itself. */
  secrets: { kind: string; agent_id: string | null; starts_with: string }[];
  /** Plain notes about what the files hold, e.g. tool call summaries (Story 4.1b). */
  notes?: string[];
}

export interface ResumeAgent {
  agent_id: string;
  /** True if it will run; false if its result is kept. */
  runs: boolean;
  reason: string | null;
  completed: boolean;
  /** Files it read that have changed or gone since. */
  changed_files: string[];
  /** It ran before file changes were tracked. */
  changes_unknown: boolean;
}

/** The address has a run that isn't stored; retrying won't help. */
export class RunMissingError extends Error {}

/** The run can't be resumed (any more), e.g. another tab continued it. */
export class RunNotResumableError extends Error {}

async function resumeFailure(response: Response): Promise<Error> {
  const message = await readErrorMessage(response, `Preparing to resume failed (${response.status}).`);
  return response.status === 409 ? new RunNotResumableError(message) : new Error(message);
}

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

/** Approve & Run: apply per-run decisions to the stored plan and start it. */
export async function startRun(
  planId: string,
  decisions: PreflightDecision[],
  signal?: AbortSignal
): Promise<string> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/runs`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_id: planId, decisions }),
    },
    { signal }
  );

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Starting the run failed (${response.status}).`));
  }

  return ((await response.json()) as { run_id: string }).run_id;
}

/** How a run is shown: as a list, or as a map of its agents. */
export type RunViewMode = "list" | "canvas";

/** The address of a run's page. */
export function runHref(runId: string, mode: RunViewMode = "list"): string {
  return `/?run=${encodeURIComponent(runId)}${mode === "canvas" ? "&view=canvas" : ""}`;
}

/** Every stored or saved run, newest first. */
export async function listRuns(signal?: AbortSignal): Promise<RunList> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs`, {}, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Loading runs failed (${response.status}).`));
  return (await response.json()) as RunList;
}

/** What saving would write, with likely secrets listed. Writes nothing. */
export async function previewSave(runId: string, signal?: AbortSignal): Promise<SavePreview> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}/save`, {}, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Preparing the files failed (${response.status}).`));
  return (await response.json()) as SavePreview;
}

/** Write the run to the project as files; returns the folder. */
export async function saveRun(runId: string, hideSecrets: boolean): Promise<string> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}/save`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ hide_secrets: hideSecrets }),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Saving failed (${response.status}).`));
  return ((await response.json()) as { folder: string }).folder;
}

/** What resuming would keep and run, if the `rerun` agents run again too. */
export async function previewResume(runId: string, rerun: string[], signal?: AbortSignal): Promise<ResumeAgent[]> {
  const query = rerun.map((id) => `rerun=${encodeURIComponent(id)}`).join("&");
  const response = await apiFetch(
    `${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}/resume${query && `?${query}`}`,
    {},
    { signal }
  );
  if (!response.ok) throw await resumeFailure(response);
  return ((await response.json()) as { agents: ResumeAgent[] }).agents;
}

/** A plan that continues this run, ready for Pre-Flight. Starts nothing. */
export async function createResumePlan(
  runId: string,
  rerun: string[],
  signal?: AbortSignal
): Promise<PlannedBlueprint> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}/resume`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rerun }) },
    { mutates: false, signal }
  );
  if (!response.ok) throw await resumeFailure(response);
  return (await response.json()) as PlannedBlueprint;
}

async function postStop(path: string): Promise<void> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${path}`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Stopping failed (${response.status}).`));
}

/** Stop one agent now, and cancel everything that depends on it. Resolves
 * once the stop is saved; the new statuses arrive through `followRun`. */
export function stopAgent(runId: string, agentId: string): Promise<void> {
  return postStop(`${encodeURIComponent(runId)}/agents/${encodeURIComponent(agentId)}/stop`);
}

async function postDecision(path: string, init: RequestInit, fallback: string): Promise<void> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${path}`, { method: "POST", ...init });
  if (!response.ok) throw new Error(await readErrorMessage(response, `${fallback} (${response.status}).`));
}

function agentPath(runId: string, agentId: string, action: string): string {
  return `${encodeURIComponent(runId)}/agents/${encodeURIComponent(agentId)}/${action}`;
}

/** Push an agent in trouble on (Story 3.7). Empty guidance means "continue".
 * Fails with the backend's message if it is no longer in trouble. */
export function pushAgent(runId: string, agentId: string, guidance: string): Promise<void> {
  return postDecision(
    agentPath(runId, agentId, "push"),
    { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ guidance }) },
    "Pushing failed"
  );
}

/** Answer the question an agent is waiting on (Story 3.8). The answer must
 * not be empty. Fails with the backend's message if it is no longer waiting,
 * e.g. because it was stopped first. */
export async function answerAgent(runId: string, agentId: string, answer: string): Promise<void> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${agentPath(runId, agentId, "answer")}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ answer }),
  });
  if (response.status === 422) throw new Error(ANSWER_REJECTED_MESSAGE);
  if (!response.ok) throw new Error(await readErrorMessage(response, `Sending failed (${response.status}).`));
}

/** Shown when the backend refuses an answer's text (empty, or too long). */
export const ANSWER_REJECTED_MESSAGE = "The answer must have text and be at most 10,000 characters.";

/** Stop an agent waiting on a question, as Stop does (Story 3.8). Fails,
 * stopping nothing, if it is no longer waiting, e.g. because it was
 * answered first, so a resumed agent is never stopped from a stale drawer. */
export function stopWaitingAgent(runId: string, agentId: string): Promise<void> {
  return postDecision(agentPath(runId, agentId, "stop-waiting"), {}, "Stopping failed");
}

/** Give the credentials a found server needs (Story 4.3a), or with `values`
 * null go on without it. The values go to the backend's memory for this run
 * only; they are never shown again. Fails if it no longer waits on it. */
export async function giveSetup(
  runId: string,
  agentId: string,
  server: string,
  scope: string,
  values: Record<string, string> | null
): Promise<void> {
  const body = values === null ? { server, scope, skip: true } : { server, scope, values };
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${agentPath(runId, agentId, "setup")}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Saving failed (${response.status}).`));
}

/** Cancel an agent in trouble, as Stop does (Story 3.7). Fails if it is no
 * longer in trouble, e.g. because a push got there first. */
export function cancelAgent(runId: string, agentId: string): Promise<void> {
  return postDecision(agentPath(runId, agentId, "cancel"), {}, "Cancelling failed");
}

/** Stop every agent that hasn't finished. */
export function stopRun(runId: string): Promise<void> {
  return postStop(`${encodeURIComponent(runId)}/stop`);
}

/** The backend sends something at least every 5 s; silence for this long
 * means the connection is dead even if it never closed. */
export const RUN_STREAM_SILENCE_MS = 20_000;

/**
 * Follow a run's live updates (Server-Sent Events). `onRun` gets the full
 * run now and after every change. Resolves when the backend closes the
 * stream, which it does once the run has finished; rejects with a readable
 * message on failure, or an AbortError when `signal` aborts.
 *
 * Reads the stream with `fetch` rather than `EventSource`, which hides the
 * backend's error message and reconnects after a finished run.
 */
export async function followRun(
  runId: string,
  onRun: (run: RunView) => void,
  signal: AbortSignal
): Promise<void> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal.aborted) abort();
  signal.addEventListener("abort", abort, { once: true });

  let silent = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const resetSilenceTimer = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      silent = true;
      controller.abort();
    }, RUN_STREAM_SILENCE_MS);
  };

  try {
    resetSilenceTimer();
    const response = await fetch(`${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}/events`, {
      headers: { Accept: "text/event-stream" },
      cache: "no-store",
      signal: controller.signal,
    });
    if (response.status === 404) {
      throw new RunMissingError(await readErrorMessage(response, "This run was not found."));
    }
    if (!response.ok || !response.body) {
      throw new Error(await readErrorMessage(response, `Loading the run failed (${response.status}).`));
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      resetSilenceTimer();
      buffer += decoder.decode(value, { stream: true });
      const messages = buffer.split("\n\n");
      buffer = messages.pop() ?? "";
      for (const message of messages) {
        const event = parseEvent(message);
        if (event?.name === "run") onRun(JSON.parse(event.data) as RunView);
        else if (event?.name === "error") throw new Error((JSON.parse(event.data) as { message: string }).message);
      }
    }
  } catch (error) {
    if (silent && !signal.aborted) throw new Error("The backend stopped sending updates.");
    // fetch reports an unreachable server as a bare TypeError ("Failed to fetch").
    if (error instanceof TypeError) throw new Error("The backend could not be reached.");
    throw error;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", abort);
    controller.abort();
  }
}

/** One SSE message; `null` for comments (keep-alives). */
function parseEvent(message: string): { name: string; data: string } | null {
  let name = "message";
  let data: string | null = null;
  for (const line of message.split("\n")) {
    if (line.startsWith("event: ")) name = line.slice(7);
    else if (line.startsWith("data: ")) data = line.slice(6);
  }
  return data === null ? null : { name, data };
}

/** True once the run is over: the run itself is terminal or has a
 * `finished_at`, or every agent has reached a terminal status. */
export function isRunFinished(run: RunView): boolean {
  if (TERMINAL_STATUSES.has(run.status) || run.finished_at !== null) return true;
  if (run.agents.length === 0) return false;
  return run.agents.every((agent) => agent.status !== null && TERMINAL_STATUSES.has(agent.status));
}
