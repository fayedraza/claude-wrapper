"use client";

import { useCallback, useEffect, useState, type Ref } from "react";

import { isAbortError } from "@/lib/api-fetch";
import { getRun, isRunFinished, type AgentStatus, type RunAgentView, type RunView } from "@/lib/runs-api";

/** How often the run is re-read while any agent is still going. */
export const RUN_POLL_INTERVAL_MS = 2_000;

/** Waits before automatic retries after a failed poll; after these, the
 * error and "Try again" are shown. */
export const RUN_POLL_RETRY_DELAYS_MS = [2_000, 4_000, 8_000];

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
    label: "trouble",
    rail: "bg-status-trouble dark:bg-status-trouble-dark",
    chip: "bg-status-trouble/16 text-[#B8571D] dark:text-status-trouble-dark",
    dot: "bg-status-trouble dark:bg-status-trouble-dark",
  },
  waiting_input: {
    label: "waiting_input",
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
  if (agent.status === null) {
    meta.push("not started");
  } else if (agent.started_at && agent.finished_at) {
    const seconds = (Date.parse(agent.finished_at) - Date.parse(agent.started_at)) / 1000;
    if (Number.isFinite(seconds)) meta.push(`done in ${formatSeconds(seconds)}`);
  } else if (agent.status === "executing") {
    meta.push("running");
  }
  return meta;
}

function RunAgentRow({ agent }: { agent: RunAgentView }) {
  const status: RowStatus = agent.status ?? "planned";
  const style = STATUS_STYLES[status];
  const planned = agent.status === null;
  const meta = agentMeta(agent);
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
        <div className="mb-[5px] flex flex-wrap items-center gap-[10px]">
          <span className="text-[15px] font-bold text-text1 dark:text-text1-dark">{agent.agent_id}</span>
          <span className="text-label text-text2 dark:text-text2-dark">{agent.responsibility}</span>
          <span
            className={`inline-flex items-center gap-[5px] rounded-full py-[3px] pl-[8px] pr-[10px] text-[10.5px] font-bold ${style.chip}`}
          >
            <span aria-hidden className={`h-[6px] w-[6px] flex-shrink-0 rounded-full ${style.dot}`} />
            {style.label}
          </span>
        </div>
        {agent.depends_on.length > 0 && (
          <p className="text-label text-text2 dark:text-text2-dark">After {agent.depends_on.join(", ")}</p>
        )}
        {agent.error && (
          <p className="mt-space-1 text-small text-status-failed dark:text-status-failed-dark">{agent.error}</p>
        )}
        {agent.result && (
          <div className="mt-space-2 max-h-80 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-bg px-space-3 py-space-2 text-small leading-relaxed text-text1 dark:bg-bg-dark dark:text-text1-dark">
            {agent.result}
          </div>
        )}
        {meta.length > 0 && (
          <div className="mt-space-2 flex flex-wrap gap-space-4 text-label text-text2 dark:text-text2-dark">
            {meta.map((item) => (
              <span key={item}>{item}</span>
            ))}
          </div>
        )}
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
 * Run view (Story 3.1b, `key-task-list.html` rows): a simple status list
 * for every agent in the run. Polls the run every 2 s until every agent is
 * terminal; stops on unmount (including a new intent, which unmounts it).
 * Live push updates arrive in later stories.
 */
export default function RunStatusList({ runId, headingRef }: RunStatusListProps) {
  const [run, setRun] = useState<RunView | null>(null);
  const [error, setError] = useState<string | null>(null);
  // True while a failed poll is being retried automatically.
  const [retrying, setRetrying] = useState(false);
  // Bumped by "Try again" to resume polling after an error.
  const [pollAttempt, setPollAttempt] = useState(0);

  useEffect(() => {
    let controller: AbortController | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let stopped = false;
    let failures = 0;

    async function poll() {
      controller = new AbortController();
      try {
        const next = await getRun(runId, controller.signal);
        if (stopped) return;
        failures = 0;
        setRun(next);
        setError(null);
        setRetrying(false);
        if (!isRunFinished(next)) timer = setTimeout(() => void poll(), RUN_POLL_INTERVAL_MS);
      } catch (err) {
        if (stopped || isAbortError(err)) return;
        if (failures < RUN_POLL_RETRY_DELAYS_MS.length) {
          // Retry quietly with backoff before bothering the user.
          setRetrying(true);
          timer = setTimeout(() => void poll(), RUN_POLL_RETRY_DELAYS_MS[failures]);
          failures += 1;
          return;
        }
        setRetrying(false);
        setError(err instanceof Error ? err.message : "Loading the run failed.");
      }
    }

    void poll();
    return () => {
      stopped = true;
      if (timer !== null) clearTimeout(timer);
      controller?.abort();
    };
  }, [runId, pollAttempt]);

  const retry = useCallback(() => {
    setError(null);
    setPollAttempt((n) => n + 1);
  }, []);

  const finished = run !== null && isRunFinished(run);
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
      <p aria-live="polite" className="mt-space-2 text-small text-text2 dark:text-text2-dark">
        {finished && counts
          ? `Run finished: ${counts.completed} completed, ${counts.failed} failed, ${counts.cancelled} cancelled.`
          : error
            ? "Updates paused: the run status could not be loaded."
            : retrying
              ? "Could not reach the backend. Retrying…"
              : run === null
                ? "Starting…"
                : "Running. This list updates every 2 seconds."}
      </p>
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
            <RunAgentRow key={agent.agent_id} agent={agent} />
          ))}
        </ul>
      )}
    </section>
  );
}
