"use client";

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type Ref, type RefObject } from "react";

import AgentContextGraph from "@/components/task-list/AgentContextGraph";
import { followRun, isRunFinished, stopAgent, stopRun, TERMINAL_STATUSES, type AgentStatus, type RunAgentView, type RunView } from "@/lib/runs-api";

/** Waits before reconnecting after live updates drop; after these, the
 * error and "Try again" are shown. */
export const RUN_RECONNECT_DELAYS_MS = [2_000, 4_000, 8_000];

type RowStatus = AgentStatus | "planned";

interface StatusStyle {
  label: string;
  rail: string;
  chip: string;
  dot: string;
}

// `key-task-list.html` chip and rail colours; the label is always shown,
// so status is never conveyed by colour alone.
const STATUS_STYLES: Record<RowStatus, StatusStyle> = {
  planned: {
    label: "planned",
    rail: "bg-[#E4DFD0] dark:bg-white/15",
    chip: "bg-[rgba(107,107,125,.12)] text-[#55536B] dark:bg-white/8 dark:text-text2-dark",
    dot: "bg-status-cancelled dark:bg-white/35",
  },
  executing: {
    label: "executing",
    rail: "bg-status-executing dark:bg-status-executing-dark",
    chip: "bg-status-executing/13 text-[#1D6FA0] dark:text-status-executing-dark",
    dot: "bg-status-executing dark:bg-status-executing-dark",
  },
  completed: {
    label: "completed",
    rail: "bg-status-completed dark:bg-status-completed-dark",
    chip: "bg-status-completed/14 text-[#1F7A45] dark:text-status-completed-dark",
    dot: "bg-status-completed dark:bg-status-completed-dark",
  },
  trouble: {
    label: "trouble, needs a decision",
    rail: "bg-status-trouble dark:bg-status-trouble-dark",
    chip: "bg-status-trouble/16 text-[#B8571D] dark:text-status-trouble-dark",
    dot: "bg-status-trouble dark:bg-status-trouble-dark",
  },
  waiting_input: {
    label: "waiting on your input",
    rail: "bg-status-waiting-input dark:bg-status-waiting-input-dark",
    chip: "bg-status-waiting-input/16 text-[#92600C] dark:text-status-waiting-input-dark",
    dot: "bg-status-waiting-input dark:bg-status-waiting-input-dark",
  },
  cancelled: {
    label: "cancelled",
    rail: "bg-status-cancelled dark:bg-status-cancelled-dark",
    chip: "bg-status-cancelled/16 text-[#55536B] dark:text-status-cancelled-dark",
    dot: "bg-status-cancelled dark:bg-status-cancelled-dark",
  },
  failed: {
    label: "failed",
    rail: "bg-status-failed dark:bg-status-failed-dark",
    chip: "bg-status-failed/13 text-[#B03A2E] dark:text-status-failed-dark",
    dot: "bg-status-failed dark:bg-status-failed-dark",
  },
};

function formatSeconds(totalSeconds: number): string {
  const rounded = Math.max(0, Math.round(totalSeconds));
  const minutes = Math.floor(rounded / 60);
  const seconds = rounded % 60;
  return minutes === 0 ? `${seconds}s` : `${minutes}m ${String(seconds).padStart(2, "0")}s`;
}

function agentMeta(agent: RunAgentView): string[] {
  const meta: string[] = [];
  if (agent.input_tokens !== null || agent.output_tokens !== null) {
    const total = (agent.input_tokens ?? 0) + (agent.output_tokens ?? 0);
    meta.push(`${total.toLocaleString()} tokens`);
  }
  if (agent.cancelled_input_tokens || agent.cancelled_output_tokens) {
    const total = (agent.cancelled_input_tokens ?? 0) + (agent.cancelled_output_tokens ?? 0);
    meta.push(`at least ${total.toLocaleString()} tokens cancelled`);
  }
  if (agent.status === null) {
    meta.push("not started");
  } else if (agent.started_at && agent.finished_at) {
    const seconds = (Date.parse(agent.finished_at) - Date.parse(agent.started_at)) / 1000;
    if (Number.isFinite(seconds)) {
      meta.push(`${agent.status === "cancelled" ? "stopped after" : "done in"} ${formatSeconds(seconds)}`);
    };
  } else if (agent.status === "executing") {
    meta.push("running");
  }
  if (agent.status === "completed" || agent.status === "failed") meta.push("Finished, nothing to stop");
  return meta;
}

/** The first line of a reply with any text, without Markdown markers.
 * Code fence lines ("```json") say nothing about the reply, so skip them. */
function firstLine(text: string): string {
  const line = text.split("\n").find((l) => /[\p{L}\p{N}]/u.test(l) && !/^\s*(```|~~~)/.test(l)) ?? "";
  return line.replace(/^\s*((#{1,6}|>|[-*+])\s+)+/, "").replace(/\*\*|`/g, "").trim();
}

/** One line saying what this agent is doing, or did. */
function summaryLine(agent: RunAgentView): string {
  switch (agent.status) {
    case null:
      return agent.depends_on.length > 0
        ? `After ${agent.depends_on.join(", ")}: ${agent.responsibility}`
        : `Up next: ${agent.responsibility}`;
    case "completed":
      return firstLine(agent.result ?? "") || "Finished.";
    case "failed":
      return agent.error ?? "Stopped with an error.";
    case "cancelled":
      return agent.error ?? "Not run.";
    case "waiting_input":
      return `Waiting for your answer: ${agent.responsibility}`;
    case "trouble":
      return `Needs your decision: ${agent.responsibility}`;
    default:
      return `Working on: ${agent.responsibility}`;
  }
}

const ROW_BUTTON =
  "rounded-sm border border-black/10 bg-bg px-space-3 py-[5px] text-label font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text1-dark";

const STOP_BUTTON =
  "rounded-sm border border-status-failed/40 bg-surface px-space-3 py-[5px] text-label font-semibold text-[#B03A2E] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 aria-disabled:opacity-60 dark:border-status-failed-dark/50 dark:bg-bg-dark dark:text-status-failed-dark";

/** State of one Stop button. It stays "stopping" after the request succeeds,
 * until the live update removes the button. */
function useStop(stop: () => Promise<void>) {
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const press = () => {
    if (stopping) return;
    setStopping(true);
    setError(null);
    stop().catch((err: unknown) => {
      setStopping(false);
      setError(err instanceof Error ? err.message : "Stopping failed.");
    });
  };
  return { stopping, error, press };
}

interface StopButtonProps {
  stopping: boolean;
  onPress: () => void;
  label?: string;
  /** Takes keyboard focus if the button disappears while focused. */
  focusAfter: RefObject<HTMLElement | null>;
  children: string;
}

/** Present only while there is something to stop. It goes away as soon as
 * there isn't, pressed or not, which would otherwise drop keyboard focus to
 * the top of the page. */
function StopButton({ stopping, onPress, label, focusAfter, children }: StopButtonProps) {
  const ref = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const button = ref.current;
    const target = focusAfter.current;
    return () => {
      // Runs just before the button leaves the page, while it still has focus.
      if (document.activeElement === button) target?.focus();
    };
  }, [focusAfter]);
  return (
    <button ref={ref} type="button" aria-label={label} aria-disabled={stopping} onClick={onPress} className={STOP_BUTTON}>
      {children}
    </button>
  );
}

function RunAgentRow({ runId, agent }: { runId: string; agent: RunAgentView }) {
  const [contextOpen, setContextOpen] = useState(false);
  const [resultOpen, setResultOpen] = useState(false);
  const id = useId();
  const status: RowStatus = agent.status ?? "planned";
  const style = STATUS_STYLES[status];
  const planned = agent.status === null;
  const stopped = agent.status === "failed" || agent.status === "cancelled";
  const summary = summaryLine(agent);
  const meta = agentMeta(agent);
  const finished = agent.status !== null && TERMINAL_STATUSES.has(agent.status);
  const stop = useStop(() => stopAgent(runId, agent.agent_id));
  const graphButtonRef = useRef<HTMLButtonElement>(null);
  return (
    <li
      data-testid={`run-agent-${agent.agent_id}`}
      data-status={status}
      className={
        planned
          ? "flex gap-space-4 rounded-[18px] border-[1.5px] border-dashed border-[#D9D2C0] bg-surface px-space-5 py-space-4 dark:border-white/15 dark:bg-surface-dark"
          : "flex gap-space-4 rounded-[18px] border border-[#EFE7DA] bg-surface px-space-5 py-space-4 shadow-[0_2px_8px_rgba(0,0,0,.05)] dark:border-white/10 dark:bg-surface-dark"
      }
    >
      <span aria-hidden className={`w-[6px] flex-shrink-0 self-stretch rounded-full ${style.rail}`} />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-start justify-between gap-space-3">
          <div className="flex flex-wrap items-center gap-[10px]">
            <span className="text-[15px] font-bold text-text1 dark:text-text1-dark">{agent.agent_id}</span>
            <span
              className={`inline-flex items-center gap-[5px] rounded-full py-[3px] pl-[8px] pr-[10px] text-[10.5px] font-bold ${style.chip}`}
            >
              <span aria-hidden className={`h-[6px] w-[6px] flex-shrink-0 rounded-full ${style.dot}`} />
              {style.label}
            </span>
            {agent.status === "waiting_input" && (
              <span className="rounded-full border border-status-waiting-input px-[8px] py-[2px] text-[10.5px] font-bold text-text1 dark:text-text1-dark">
                ? Question
              </span>
            )}
          </div>
          <div className="flex flex-shrink-0 gap-space-2">
            {agent.result && (
              <button
                type="button"
                aria-expanded={resultOpen}
                aria-controls={`${id}-result`}
                aria-label={`${resultOpen ? "Hide" : "Show"} result from ${agent.agent_id}`}
                onClick={() => setResultOpen((open) => !open)}
                className={ROW_BUTTON}
              >
                {resultOpen ? "Hide result" : "Show result"}
              </button>
            )}
            <button
              ref={graphButtonRef}
              type="button"
              aria-expanded={contextOpen}
              aria-controls={`${id}-context`}
              aria-label={`${contextOpen ? "Hide" : "View"} graph for ${agent.agent_id}`}
              onClick={() => setContextOpen((open) => !open)}
              className={ROW_BUTTON}
            >
              {contextOpen ? "Hide graph" : "View graph"}
            </button>
            {!finished && (
              <StopButton
                stopping={stop.stopping}
                onPress={stop.press}
                label={`${stop.stopping ? "Stopping" : "Stop"} ${agent.agent_id}`}
                focusAfter={graphButtonRef}
              >
                {stop.stopping ? "Stopping…" : "Stop"}
              </StopButton>
            )}
          </div>
        </div>
        {/* An error is shown in full; everything else keeps to one line. */}
        <p
          data-testid="agent-summary"
          title={stopped ? undefined : summary}
          className={`mt-space-1 text-small ${
            agent.status === "failed"
              ? "break-words text-status-failed dark:text-status-failed-dark"
              : `text-text2 dark:text-text2-dark ${stopped ? "break-words" : "truncate"}`
          }`}
        >
          {summary}
        </p>
        {stop.error && !finished && (
          <p role="alert" className="mt-space-1 text-small text-status-failed dark:text-status-failed-dark">
            Not stopped. {stop.error}
          </p>
        )}
        {meta.length > 0 && (
          <div className="mt-space-2 flex flex-wrap gap-space-4 text-label text-text2 dark:text-text2-dark">
            {meta.map((item) => (
              <span key={item}>{item}</span>
            ))}
          </div>
        )}
        <div id={`${id}-result`} hidden={!resultOpen || !agent.result}>
          <div
            tabIndex={0}
            role="region"
            aria-label={`Result from ${agent.agent_id}`}
            className="mt-space-3 max-h-80 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-bg px-space-3 py-space-2 text-small leading-relaxed text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent dark:bg-bg-dark dark:text-text1-dark"
          >
            {agent.result}
          </div>
        </div>
        <div id={`${id}-context`} hidden={!contextOpen}>
          <p className="mb-space-2 mt-space-3 break-words text-small text-text1 dark:text-text1-dark">
            Task: {agent.responsibility}
          </p>
          {contextOpen && <AgentContextGraph nodes={agent.nodes} />}
        </div>
      </div>
    </li>
  );
}

interface RunStatusListProps {
  runId: string;
  /** Receives the run heading, so the page can move focus to it. */
  headingRef?: Ref<HTMLHeadingElement>;
}

/**
 * Live task list (Story 3.2, `key-task-list.html` rows): every agent in the
 * run, updated the moment the backend pushes a change. Follows the run until
 * it finishes; stops on unmount (including a new intent, which unmounts it).
 * If updates drop, the last known list stays up while it reconnects. A
 * hidden tab disconnects until it is shown again.
 */
export default function RunStatusList({ runId, headingRef }: RunStatusListProps) {
  const [run, setRun] = useState<RunView | null>(null);
  const [error, setError] = useState<string | null>(null);
  // True while dropped updates are being reconnected automatically.
  const [reconnecting, setReconnecting] = useState(false);
  // Bumped by "Try again" to reconnect after an error.
  const [connectAttempt, setConnectAttempt] = useState(0);

  useEffect(() => {
    let connection: AbortController | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    // True once there is nothing left to follow: the backend reported the
    // run's final status, or retries ran out.
    let done = false;

    async function follow() {
      const current = new AbortController();
      connection = current;
      let message = "Live updates stopped.";
      try {
        await followRun(
          runId,
          (next) => {
            if (current.signal.aborted) return;
            // Only the run's own status is final: every agent can be done a
            // moment before the backend records how the run ended.
            done = TERMINAL_STATUSES.has(next.status);
            failures = 0;
            setRun(next);
            setError(null);
            setReconnecting(false);
          },
          current.signal
        );
      } catch (err) {
        if (err instanceof Error) message = err.message;
      }
      if (current.signal.aborted || done) return;
      if (failures < RUN_RECONNECT_DELAYS_MS.length) {
        // Reconnect quietly with backoff before bothering the user.
        setReconnecting(true);
        timer = setTimeout(() => void follow(), RUN_RECONNECT_DELAYS_MS[failures]);
        failures += 1;
        return;
      }
      done = true;
      setReconnecting(false);
      setError(message);
    }

    function disconnect() {
      clearTimeout(timer);
      connection?.abort();
      connection = null;
    }

    // Browsers allow only about six connections to the backend across all
    // tabs, so a hidden tab gives its one up. Coming back reconnects, and
    // the first message is always the full current state.
    function onVisibilityChange() {
      if (document.hidden) disconnect();
      else if (connection === null && !done) void follow();
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    if (!document.hidden) void follow();
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      disconnect();
    };
  }, [runId, connectAttempt]);

  const retry = useCallback(() => {
    setError(null);
    setReconnecting(true);
    setConnectAttempt((n) => n + 1);
  }, []);

  const finished = run !== null && isRunFinished(run);
  const stop = useStop(() => stopRun(runId));
  const statusRef = useRef<HTMLParagraphElement>(null);
  const counts = run
    ? {
        completed: run.agents.filter((a) => a.status === "completed").length,
        failed: run.agents.filter((a) => a.status === "failed").length,
        cancelled: run.agents.filter((a) => a.status === "cancelled").length,
      }
    : null;

  return (
    <section aria-labelledby="run-heading" className="mt-space-5">
      <h2
        id="run-heading"
        ref={headingRef}
        tabIndex={-1}
        className="text-label font-bold uppercase tracking-wide text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text2-dark"
      >
        Run
      </h2>
      {run && (
        <p className="mt-space-2 text-small leading-relaxed text-text2 dark:text-text2-dark">
          Model <span className="font-mono text-text1 dark:text-text1-dark">{run.model}</span>
          {run.model_source ? <> (from {run.model_source})</> : null}. Agents are read-only:
          they read the files you approved and reply with text. Nothing is written.
        </p>
      )}
      <div className="mt-space-2 flex flex-wrap items-center justify-between gap-space-3">
        <p
          ref={statusRef}
          tabIndex={-1}
          aria-live="polite"
          className="text-small text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text2-dark"
        >
          {finished && counts
            ? `Run finished: ${counts.completed} completed, ${counts.failed} failed, ${counts.cancelled} cancelled.`
            : error
              ? "Live updates stopped. This list may be out of date."
              : reconnecting
                ? "Live updates dropped. Reconnecting…"
                : run === null
                  ? "Starting…"
                  : `Running: ${run.agents.filter((a) => a.status !== null && TERMINAL_STATUSES.has(a.status)).length} of ${run.agents.length} agents finished.`}
        </p>
        {run && !finished && (
          <StopButton stopping={stop.stopping} onPress={stop.press} focusAfter={statusRef}>
            {stop.stopping ? "Stopping run…" : "Stop run"}
          </StopButton>
        )}
      </div>
      {stop.error && !finished && (
        <p role="alert" className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">
          Run not stopped. {stop.error}
        </p>
      )}
      {run?.error && (
        <p className="mt-space-2 text-small font-semibold text-status-failed dark:text-status-failed-dark">
          {run.error}
        </p>
      )}
      {error && (
        <div className="mt-space-2 flex flex-wrap items-center gap-space-3">
          <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
            {error}
          </p>
          <button
            type="button"
            onClick={retry}
            className="rounded-md border border-black/15 bg-surface px-space-3 py-space-1 text-small font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark"
          >
            Try again
          </button>
        </div>
      )}
      {run && (
        <ul className="mt-space-3 flex flex-col gap-space-3">
          {run.agents.map((agent) => (
            <RunAgentRow key={agent.agent_id} runId={runId} agent={agent} />
          ))}
        </ul>
      )}
    </section>
  );
}
