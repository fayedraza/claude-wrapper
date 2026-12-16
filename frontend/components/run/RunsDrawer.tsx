"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import { listRuns, runHref, type RunSummary } from "@/lib/runs-api";
import StatusChip from "./StatusChip";

interface RunsDrawerProps {
  onClose: () => void;
  /** The run already on the page, if any. */
  currentRunId: string | null;
  /** Called as a run is opened, before the page moves to it. */
  onOpenRun: (runId: string) => void;
}

const HEADING_ID = "runs-drawer-heading";
const FOCUSABLE_SELECTOR = 'button:not([disabled]), [href], input, [tabindex]:not([tabindex="-1"])';

function formatTime(iso: string | null): string {
  const time = iso ? new Date(iso) : null;
  if (!time || Number.isNaN(time.getTime())) return "Unknown time";
  return time.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

/**
 * Past runs (Story 3.10), newest first. Same dialog behaviour as the other
 * drawers (focus trap, Escape, backdrop). Rendered only while open, so every
 * opening loads a fresh list.
 */
export default function RunsDrawer({ onClose, currentRunId, onOpenRun }: RunsDrawerProps) {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const dialogRef = useRef<HTMLDivElement>(null);
  const openedRunRef = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    listRuns(controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setRuns(next.runs);
        setError(next.store_error && `Only saved runs can be shown. ${next.store_error}`);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : "Loading runs failed.");
      });
    return () => controller.abort();
  }, [attempt]);

  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null;
    dialogRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)?.focus();
    return () => {
      // A newly opened run takes focus itself.
      if (!openedRunRef.current && opener?.isConnected) opener.focus();
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") return onClose();
      const dialog = dialogRef.current;
      if (event.key !== "Tab" || !dialog) return;
      const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;
      if (!dialog.contains(active) || (event.shiftKey ? active === first : active === last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label="Close runs"
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={HEADING_ID}
        className="relative flex h-full w-full max-w-[520px] flex-col border-l border-black/5 bg-surface shadow-[0_6px_24px_rgba(45,156,219,.10),-8px_0_32px_rgba(26,26,46,.14)] dark:border-white/10 dark:bg-surface-dark"
      >
        <div className="flex items-start justify-between gap-space-3 border-b border-black/5 px-space-5 py-space-5 dark:border-white/10">
          <div>
            <h2 id={HEADING_ID} className="text-heading-sm font-bold text-text1 dark:text-text1-dark">
              Runs
            </h2>
            <p className="text-small text-text2 dark:text-text2-dark">Open a past run, or continue one that didn&apos;t finish</p>
          </div>
          <button
            type="button"
            aria-label="Close runs"
            onClick={onClose}
            className="flex h-[30px] w-[30px] flex-shrink-0 items-center justify-center rounded-sm border border-black/10 bg-bg text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text2-dark"
          >
            &times;
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-space-5 py-space-4 text-small text-text2 dark:text-text2-dark">
          {runs === null && !error && <p>Loading…</p>}
          {error && (
            <div className="flex flex-wrap items-center gap-space-3">
              <p role="alert" className="text-status-failed dark:text-status-failed-dark">
                {error}
              </p>
              <button
                type="button"
                onClick={() => {
                  setError(null);
                  setAttempt((n) => n + 1);
                }}
                className="rounded-sm border border-black/15 bg-surface px-space-3 py-space-1 font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark"
              >
                Try again
              </button>
            </div>
          )}
          {runs?.length === 0 && !error && <p>No runs yet. Plan a task and approve it to start one.</p>}
          {runs && runs.length > 0 && (
            <ul className={`flex flex-col gap-space-2 ${error ? "mt-space-4" : ""}`}>
              {runs.map((run) =>
                run.readable ? (
                  <li key={run.run_id}>
                    <Link
                      href={runHref(run.run_id)}
                      // Not onClick, which also fires for "open in a new tab".
                      onNavigate={() => {
                        openedRunRef.current = run.run_id !== currentRunId;
                        onOpenRun(run.run_id);
                      }}
                      className="block rounded-md border border-black/10 px-space-4 py-space-3 hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:hover:bg-bg-dark"
                    >
                      <span className="flex items-start justify-between gap-space-3">
                        <span className="line-clamp-2 min-w-0 break-words font-semibold text-text1 dark:text-text1-dark">
                          {run.intent}
                        </span>
                        <StatusChip status={run.status ?? "planned"} />
                      </span>
                      <span className="mt-space-1 block text-label">
                        {formatTime(run.created_at)} · {run.completed_count} of {run.agent_count} agents completed
                        {run.saved_in ? " · Saved" : ""}
                      </span>
                    </Link>
                  </li>
                ) : (
                  <li
                    key={run.saved_in ?? run.run_id}
                    className="break-words rounded-md border border-dashed border-black/10 px-space-4 py-space-3 dark:border-white/10"
                  >
                    {run.saved_in ? (
                      <>
                        <span className="break-all font-mono">{run.saved_in}</span> can&apos;t be opened. {run.problem}
                      </>
                    ) : (
                      "This run's stored data can't be read."
                    )}
                  </li>
                )
              )}
            </ul>
          )}
        </div>
      </div>
    </div>
  );
}
