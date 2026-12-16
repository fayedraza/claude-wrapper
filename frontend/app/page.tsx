"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";

import PermissionManagerDrawer from "@/components/permission-manager/PermissionManagerDrawer";
import PreflightChecklist from "@/components/preflight/PreflightChecklist";
import SettingsDrawer from "@/components/settings/SettingsDrawer";
import RunsDrawer from "@/components/run/RunsDrawer";
import RunStatusList from "@/components/run/RunStatusList";
import ProposedAgentList from "@/components/task-list/ProposedAgentList";
import { isAbortError } from "@/lib/api-fetch";
import { decomposeTask, type PlannedBlueprint } from "@/lib/meta-planner-api";
import { runHref, type RunViewMode } from "@/lib/runs-api";

type DecomposeState =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "result"; blueprint: PlannedBlueprint };

/**
 * App shell (Story 1.2's first real frontend surface). A persistent header
 * with the Settings and Permissions entry points -- each opens as its own
 * drawer/overlay, not a route (DESIGN.md Layout & Spacing; UX-DR6: a
 * persistent header entry next to Settings). Story 2.1 replaces the
 * placeholder `<main>` with the Meta-Planner preview (EXPERIENCE.md "Task
 * List (planned)"): submit an intent, see the proposed agent breakdown --
 * nothing executes until the user approves. Story 3.1b: Approve & Run in the
 * Pre-Flight checklist starts the run, and the proposed plan is replaced by
 * the run's status list. The full two-pane task-list/canvas live-run layout
 * belongs to later Epic 3 stories. Story 3.10: the open run is in the page
 * address (`?run=<id>`), so it survives a refresh and can be linked to.
 */
export default function Home() {
  // The address is only known in the browser, hence the boundary.
  return (
    <Suspense fallback={null}>
      <HomeContent />
    </Suspense>
  );
}

function HomeContent() {
  const searchParams = useSearchParams();
  const openRunId = searchParams.get("run");
  const mode: RunViewMode = searchParams.get("view") === "canvas" ? "canvas" : "list";
  const [runsOpen, setRunsOpen] = useState(false);
  // The run the user just started or opened here, which gets keyboard focus.
  const [focusRunId, setFocusRunId] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [permissionsOpen, setPermissionsOpen] = useState(false);
  const [intent, setIntent] = useState("");
  const [decomposeState, setDecomposeState] = useState<DecomposeState>({ phase: "idle" });
  // The plan being reviewed in Pre-Flight: a new one, or one resuming a run.
  const [preflightPlan, setPreflightPlan] = useState<PlannedBlueprint | null>(null);
  // True while Approve & Run's start request is in flight: a new intent is
  // blocked so the run can never start invisibly.
  const [runStarting, setRunStarting] = useState(false);
  // The in-flight decompose request, if any -- aborted on resubmit (so only
  // the latest result is ever shown) and on unmount (decompose is read-only,
  // so aborting it never leaves a half-applied server-side write).
  const decomposeAbortRef = useRef<AbortController | null>(null);
  // The trimmed intent of the in-flight decompose, if any. An aborted
  // decompose keeps running (and billing) on the backend, so a repeat click
  // with the same intent is ignored; only a changed intent aborts and restarts.
  const inFlightIntentRef = useRef<string | null>(null);

  useEffect(() => () => decomposeAbortRef.current?.abort(), []);

  // One overlay at a time: each has its own Escape/Tab listener.
  function closeOverlays() {
    setSettingsOpen(false);
    setPermissionsOpen(false);
    setRunsOpen(false);
    setPreflightPlan(null);
  }

  function openPreflight(plan: PlannedBlueprint) {
    closeOverlays();
    setPreflightPlan(plan);
  }

  // A resume plan arriving after the user opened something else is dropped:
  // it must not replace what they are looking at.
  const overlayOpenRef = useRef(false);
  useEffect(() => {
    overlayOpenRef.current = settingsOpen || permissionsOpen || runsOpen;
  }, [settingsOpen, permissionsOpen, runsOpen]);
  const reviewResume = useCallback((plan: PlannedBlueprint) => {
    if (!overlayOpenRef.current) setPreflightPlan(plan);
  }, []);

  // Going back or forward changes the page under an open review, so close it.
  // Not while a run is starting: its id must still reach the page.
  useEffect(() => {
    if (runStarting) return;
    const onPopState = () => setPreflightPlan(null);
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [runStarting]);

  const intentRef = useRef<HTMLTextAreaElement>(null);
  function handleNavigate(runId: string | null) {
    setFocusRunId(runId);
    if (runId === null) intentRef.current?.focus();
  }

  const closeRuns = useCallback(() => setRunsOpen(false), []);

  async function handleSubmit() {
    const trimmed = intent.trim();
    if (!trimmed || runStarting) return;
    if (inFlightIntentRef.current === trimmed) return; // same intent already in flight

    decomposeAbortRef.current?.abort();
    const controller = new AbortController();
    decomposeAbortRef.current = controller;
    inFlightIntentRef.current = trimmed;

    // Resubmitting clears any open review and stops showing any run.
    setPreflightPlan(null);
    if (openRunId !== null) window.history.pushState(null, "", "/");
    setDecomposeState({ phase: "loading" });
    try {
      const blueprint = await decomposeTask(trimmed, controller.signal);
      if (controller.signal.aborted) return;
      setDecomposeState({ phase: "result", blueprint });
    } catch (error) {
      if (isAbortError(error) || controller.signal.aborted) return; // superseded or unmounted
      setDecomposeState({
        phase: "error",
        message: error instanceof Error ? error.message : "Something went wrong.",
      });
    } finally {
      if (decomposeAbortRef.current === controller) inFlightIntentRef.current = null;
    }
  }

  return (
    <div className="flex flex-1 flex-col bg-bg dark:bg-bg-dark">
      <header className="flex flex-wrap items-center justify-between gap-space-2 border-b border-black/5 px-space-5 py-space-4 dark:border-white/10">
        <span className="flex items-center gap-space-2 text-body font-bold text-text1 dark:text-text1-dark">
          <span className="h-2 w-2 rounded-full bg-accent" aria-hidden />
          Claude Wrapper
        </span>
        <div className="flex items-center gap-space-2">
          <button
            type="button"
            onClick={() => {
              closeOverlays();
              setRunsOpen(true);
            }}
            className="rounded-sm border border-black/10 bg-surface px-space-4 py-space-2 text-small font-semibold text-text1 transition-colors hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark dark:hover:bg-bg-dark"
          >
            Runs
          </button>
          <button
            type="button"
            onClick={() => {
              closeOverlays();
              setPermissionsOpen(true);
            }}
            className="rounded-sm border border-black/10 bg-surface px-space-4 py-space-2 text-small font-semibold text-text1 transition-colors hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark dark:hover:bg-bg-dark"
          >
            Permissions
          </button>
          <button
            type="button"
            onClick={() => {
              closeOverlays();
              setSettingsOpen(true);
            }}
            className="rounded-sm border border-black/10 bg-surface px-space-4 py-space-2 text-small font-semibold text-text1 transition-colors hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark dark:hover:bg-bg-dark"
          >
            Settings
          </button>
        </div>
      </header>

      <main
        className={`mx-auto flex w-full flex-1 flex-col px-space-5 py-space-6 ${
          openRunId !== null && mode === "canvas" ? "max-w-6xl" : "max-w-2xl"
        }`}
      >
        <div className="mx-auto flex w-full max-w-2xl flex-col">
        <h1 className="text-heading-sm font-bold text-text1 dark:text-text1-dark">What do you want to get done?</h1>
        <p className="mt-space-2 text-small leading-relaxed text-text2 dark:text-text2-dark">
          Describe a task in plain language. Claude Wrapper decomposes it into a main orchestrator and
          subagents and shows you the breakdown before anything runs.
        </p>

        <label htmlFor="intent-textarea" className="sr-only">
          Describe the task you want to get done
        </label>
        <textarea
          ref={intentRef}
          id="intent-textarea"
          value={intent}
          onChange={(event) => setIntent(event.target.value)}
          rows={4}
          placeholder="e.g. add OAuth2 login to the app"
          className="mt-space-4 w-full rounded-md border-[1.5px] border-black/10 bg-bg px-space-3 py-space-3 font-sans text-small text-text1 focus-visible:border-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text1-dark"
        />

        <button
          type="button"
          onClick={() => void handleSubmit()}
          // Deliberately NOT disabled while loading: resubmitting aborts the
          // in-flight decompose (handleSubmit) and only the latest result is shown.
          disabled={!intent.trim() || runStarting}
          className="mt-space-3 self-start rounded-sm bg-accent px-space-4 py-space-2 text-small font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] transition-transform active:scale-[0.98] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50"
        >
          {decomposeState.phase === "loading" ? "Decomposing…" : "Decompose task"}
        </button>

        {openRunId === null && decomposeState.phase === "error" && (
          <p role="alert" className="mt-space-3 text-small text-status-failed dark:text-status-failed-dark">
            {decomposeState.message}
          </p>
        )}

        {openRunId === null && decomposeState.phase === "result" && (
          <div className="mt-space-5">
            <p className="mb-space-2 text-label font-bold uppercase tracking-wide text-text2 dark:text-text2-dark">
              Proposed agents
            </p>
            <ProposedAgentList
              agents={decomposeState.blueprint.agents}
              aggregateEstimatedTokens={decomposeState.blueprint.aggregate_estimated_tokens}
              aggregateEstimatedDurationSeconds={decomposeState.blueprint.aggregate_estimated_duration_seconds}
              aggregateEstimatedCostUsd={decomposeState.blueprint.aggregate_estimated_cost_usd}
            />
            {decomposeState.blueprint.agents.length > 0 && (
              <button
                type="button"
                onClick={() => openPreflight(decomposeState.blueprint)}
                className="mt-space-4 rounded-sm bg-accent px-space-4 py-space-2 text-small font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] transition-transform active:scale-[0.98] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
              >
                Review access
              </button>
            )}
          </div>
        )}

        </div>
        {openRunId !== null && (
          <RunStatusList
            mode={mode}
            // Replaced, not added: Back should leave the run, not undo a switch.
            onModeChange={(next) => window.history.replaceState(null, "", runHref(openRunId, next))}
            key={openRunId}
            runId={openRunId}
            focusOnOpen={focusRunId === openRunId}
            onNavigate={handleNavigate}
            onResumePlan={reviewResume}
          />
        )}

        {openRunId === null && decomposeState.phase === "idle" && (
          <p className="mt-space-5 text-small text-text2 dark:text-text2-dark">
            Open Settings to submit a natural-language configuration request for{" "}
            <code className="font-mono">.claude/</code>, or open Permissions to view, add, or revoke
            permission grants.
          </p>
        )}
      </main>

      {preflightPlan && (
        <PreflightChecklist
          key={preflightPlan.plan_id}
          blueprint={preflightPlan}
          onClose={() => setPreflightPlan(null)}
          onStartingChange={setRunStarting}
          onStarted={(runId) => {
            setPreflightPlan(null);
            // A plan runs once, so it isn't offered again on going back. A
            // different plan waiting there (this one resumed a run) stays.
            setDecomposeState((prev) =>
              prev.phase === "result" && prev.blueprint.plan_id === preflightPlan.plan_id ? { phase: "idle" } : prev
            );
            setFocusRunId(runId);
            window.history.pushState(null, "", runHref(runId));
          }}
        />
      )}
      {runsOpen && (
        <RunsDrawer
          onClose={closeRuns}
          currentRunId={openRunId}
          onOpenRun={(runId) => {
            setFocusRunId(runId);
            setRunsOpen(false);
          }}
        />
      )}
      <SettingsDrawer open={settingsOpen} onClose={() => setSettingsOpen(false)} />
      <PermissionManagerDrawer open={permissionsOpen} onClose={() => setPermissionsOpen(false)} />
    </div>
  );
}
