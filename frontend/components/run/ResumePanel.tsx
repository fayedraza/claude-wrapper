"use client";

import { useEffect, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import type { PlannedBlueprint } from "@/lib/meta-planner-api";
import { createResumePlan, previewResume, RunNotResumableError, type ResumeAgent } from "@/lib/runs-api";

interface ResumePanelProps {
  runId: string;
  onPlan: (plan: PlannedBlueprint) => void;
  /** The run can't be resumed any more; what is shown of it is out of date. */
  onStale: () => void;
}

const PRIMARY_BUTTON =
  "rounded-sm bg-accent px-space-4 py-space-2 text-small font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 aria-disabled:opacity-50";
const SECONDARY_BUTTON =
  "rounded-sm border border-black/15 bg-surface px-space-3 py-space-1 text-small font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark";

/**
 * Resume an unfinished run (Story 3.10): shows which agents keep their
 * results and which will run, lets the user re-run a kept agent whose files
 * have changed, then hands a plan to Pre-Flight. Nothing runs from here.
 */
export default function ResumePanel({ runId, onPlan, onStale }: ResumePanelProps) {
  const [open, setOpen] = useState(false);
  const [rerun, setRerun] = useState<string[]>([]);
  const [agents, setAgents] = useState<ResumeAgent[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  // True while `agents` doesn't match the ticked boxes yet.
  const [updating, setUpdating] = useState(false);
  const [planning, setPlanning] = useState(false);
  // Aborted when the panel goes away, so a late plan can't open a review
  // over whatever the user moved on to.
  const planAbortRef = useRef<AbortController | null>(null);
  useEffect(() => () => planAbortRef.current?.abort(), []);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    previewResume(runId, rerun, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setAgents(next);
        setError(null);
        setUpdating(false);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        setUpdating(false);
        if (err instanceof RunNotResumableError) onStale();
        setError(err instanceof Error ? err.message : "Preparing to resume failed.");
      });
    return () => controller.abort();
  }, [open, runId, rerun, attempt, onStale]);

  function toggle(agentId: string, checked: boolean) {
    setUpdating(true);
    setError(null);
    setRerun((prev) => (checked ? [...prev, agentId] : prev.filter((id) => id !== agentId)));
  }

  async function review() {
    if (planning || updating || error !== null) return;
    const controller = new AbortController();
    planAbortRef.current = controller;
    setPlanning(true);
    try {
      const plan = await createResumePlan(runId, rerun, controller.signal);
      if (controller.signal.aborted) return;
      onPlan(plan);
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted) return;
      if (err instanceof RunNotResumableError) onStale();
      setError(err instanceof Error ? err.message : "Preparing to resume failed.");
    }
    setPlanning(false);
  }

  const kept = agents?.filter((a) => !a.runs) ?? [];
  const running = agents?.filter((a) => a.runs) ?? [];
  // Offered only where it matters; stays visible once ticked.
  const changed = agents?.filter((a) => a.changed_files.length > 0) ?? [];
  const unknown = kept.filter((a) => a.changes_unknown);

  return (
    <div className="mt-space-3">
      <button
        type="button"
        aria-expanded={open}
        aria-controls="resume-panel"
        onClick={() => setOpen((value) => !value)}
        className={open ? SECONDARY_BUTTON : PRIMARY_BUTTON}
      >
        {open ? "Close resume" : "Resume run"}
      </button>
      <section
        id="resume-panel"
        aria-label="Resume run"
        hidden={!open}
        className="mt-space-3 rounded-md border border-black/10 bg-surface px-space-5 py-space-4 text-small text-text1 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark"
      >
        {agents === null && !error && <p>Checking what can be kept…</p>}
        {agents && (
          <>
            <p className="font-semibold">
              {running.length} of {agents.length} agents will run
            </p>
            <ul className="mt-space-1 flex flex-col gap-space-1">
              {running.map((agent) => (
                <li key={agent.agent_id} className="break-words">
                  <span className="font-semibold">{agent.agent_id}</span>
                  <span className="text-text2 dark:text-text2-dark"> — {agent.reason}</span>
                </li>
              ))}
            </ul>
            {kept.length > 0 && (
              <>
                <p className="mt-space-3 font-semibold">Kept, at no extra cost</p>
                <p className="mt-space-1 break-words text-text2 dark:text-text2-dark">
                  {kept.map((a) => a.agent_id).join(", ")}
                </p>
              </>
            )}
            {changed.length > 0 && (
              <fieldset className="mt-space-3">
                <legend className="font-semibold">Some files have changed since these agents read them</legend>
                {changed.map((agent) => (
                  <label key={agent.agent_id} className="mt-space-2 flex cursor-pointer items-start gap-space-2">
                    <input
                      type="checkbox"
                      checked={rerun.includes(agent.agent_id)}
                      onChange={(event) => toggle(agent.agent_id, event.target.checked)}
                      className="mt-[2px] h-[16px] w-[16px] flex-shrink-0 accent-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
                    />
                    <span className="min-w-0 break-words">
                      Run {agent.agent_id} again, and everything that depends on it
                      <span className="block break-all font-mono text-label text-text2 dark:text-text2-dark">
                        {agent.changed_files.join(", ")}
                      </span>
                    </span>
                  </label>
                ))}
              </fieldset>
            )}
            {unknown.length > 0 && (
              <p className="mt-space-3 break-words text-text2 dark:text-text2-dark">
                Can&apos;t check whether files changed for {unknown.map((a) => a.agent_id).join(", ")}, because this run
                is older than that feature.
              </p>
            )}
          </>
        )}
        {error && (
          <div className="mt-space-2 flex flex-wrap items-center gap-space-3">
            <p role="alert" className="text-status-failed dark:text-status-failed-dark">
              {error}
            </p>
            <button
              type="button"
              onClick={() => {
                setError(null);
                setUpdating(true);
                setAttempt((n) => n + 1);
              }}
              className={SECONDARY_BUTTON}
            >
              Try again
            </button>
          </div>
        )}
        {agents && (
          <button
            type="button"
            // Not `disabled`, which would drop the keyboard focus that Pre-Flight
            // hands back here when it closes.
            aria-disabled={planning || updating || error !== null}
            onClick={() => void review()}
            className={`mt-space-4 ${PRIMARY_BUTTON}`}
          >
            {planning ? "Preparing…" : "Review access"}
          </button>
        )}
      </section>
    </div>
  );
}
