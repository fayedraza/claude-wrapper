"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";

import PermissionManagerDrawer from "@/components/permission-manager/PermissionManagerDrawer";
import PreflightChecklist from "@/components/preflight/PreflightChecklist";
import BranchStep from "@/components/project/BranchStep";
import ProjectChooser, { type ChosenOptions } from "@/components/project/ProjectChooser";
import ProjectChooserDrawer from "@/components/project/ProjectChooserDrawer";
import SettingsDrawer from "@/components/settings/SettingsDrawer";
import RunsDrawer from "@/components/run/RunsDrawer";
import RunStatusList from "@/components/run/RunStatusList";
import ProposedAgentList from "@/components/task-list/ProposedAgentList";
import { isAbortError, PROJECT_LOST_EVENT } from "@/lib/api-fetch";
import { decomposeTask, type PlannedBlueprint } from "@/lib/meta-planner-api";
import { getCurrentProject, type CurrentProject } from "@/lib/projects-api";
import { runHref, type RunViewMode } from "@/lib/runs-api";

type DecomposeState =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "result"; blueprint: PlannedBlueprint };

// Story 1.5a: the project every feature works on.
type ProjectState =
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "loaded"; current: CurrentProject };

const HEADER_BUTTON =
  "rounded-sm border border-black/10 bg-surface px-space-4 py-space-2 text-small font-semibold text-text1 transition-colors hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark dark:hover:bg-bg-dark";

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
 * Story 1.5a: the header shows the chosen project (and its Git branch, read
 * only) with a Change button; until a project is chosen, the chooser
 * replaces the task box.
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

  const [projectState, setProjectState] = useState<ProjectState>({ phase: "loading" });
  const [chooserOpen, setChooserOpen] = useState(false);
  // Story 1.5b: the branch step (or, outside a git repo, the offer to make
  // one); `cloned` when it follows a clone.
  const [branchStep, setBranchStep] = useState<{ cloned: boolean } | null>(null);
  // Story 1.5b: a line under the header, e.g. which branch agents will use.
  const [projectNotice, setProjectNotice] = useState<string | null>(null);
  const [projectAttempt, setProjectAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    getCurrentProject(controller.signal)
      .then((current) => {
        if (!controller.signal.aborted) setProjectState({ phase: "loaded", current });
      })
      .catch((error: unknown) => {
        if (isAbortError(error) || controller.signal.aborted) return;
        setProjectState({
          phase: "error",
          message: error instanceof Error ? error.message : "The current project could not be loaded.",
        });
      });
    return () => controller.abort();
  }, [projectAttempt]);
  // A call refused for want of a project: read the current project again,
  // so the chooser comes back if it is gone.
  useEffect(() => {
    const onLost = () => setProjectAttempt((n) => n + 1);
    window.addEventListener(PROJECT_LOST_EVENT, onLost);
    return () => window.removeEventListener(PROJECT_LOST_EVENT, onLost);
  }, []);
  const project = projectState.phase === "loaded" ? projectState.current.project : null;
  const projectLocked = projectState.phase === "loaded" && projectState.current.locked;
  // Until a project is known (loading, failed, or none chosen), nothing can
  // be planned and the drawers stay shut.
  const noProject = project === null;
  const closeChooser = useCallback(() => setChooserOpen(false), []);
  const closeBranchStep = useCallback((branch?: string | null) => {
    setBranchStep(null);
    if (branch) setProjectNotice(`Agents will use ${branch}.`);
  }, []);
  const allowFileUrls = projectState.phase === "loaded" && Boolean(projectState.current.allow_file_urls);

  // A plan belongs to the project it was made in, so a switch drops it,
  // with any open review and the run on show. A run already going is
  // untouched: it keeps its own project. Story 1.5b: after opening or
  // cloning a git repo, the branch step follows.
  function handleProjectChosen(current: CurrentProject, options: ChosenOptions = {}) {
    decomposeAbortRef.current?.abort();
    inFlightIntentRef.current = null;
    setDecomposeState({ phase: "idle" });
    closeOverlays();
    if (openRunId !== null) window.history.pushState(null, "", "/");
    setProjectState({ phase: "loaded", current });
    setProjectNotice(options.notice ?? null);
    const opened = current.project;
    // A git repo gets the branch step; a folder outside any repo the offer to make one.
    if (
      options.gitStep &&
      opened &&
      (opened.repo_root || (opened.repo_root === null && current.git_available !== false))
    ) {
      setBranchStep({ cloned: Boolean(options.cloned) });
    }
  }

  // One overlay at a time: each has its own Escape/Tab listener.
  function closeOverlays() {
    setChooserOpen(false);
    setBranchStep(null);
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
    overlayOpenRef.current = settingsOpen || permissionsOpen || runsOpen || chooserOpen;
  }, [settingsOpen, permissionsOpen, runsOpen, chooserOpen]);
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
    if (!trimmed || runStarting || noProject) return;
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
    <div className="flex flex-1 flex-col bg-bg dark:bg-bg-dark" data-project-state={projectState.phase}>
      <header className="flex flex-wrap items-center justify-between gap-space-2 border-b border-black/5 px-space-5 py-space-4 dark:border-white/10">
        <span className="flex items-center gap-space-2 text-body font-bold text-text1 dark:text-text1-dark">
          <span className="h-2 w-2 rounded-full bg-accent" aria-hidden />
          Claude Wrapper
        </span>
        {project && (
          <div className="flex min-w-0 flex-1 items-center gap-space-2" aria-label="Current project" role="group">
            <span
              title={project.path}
              data-testid="current-project"
              className="truncate text-small font-semibold text-text1 dark:text-text1-dark"
            >
              {project.name}
            </span>
            {(project.branch || project.repo_root) && (
              <button
                type="button"
                title={
                  project.repo_root && project.repo_root !== project.path
                    ? `Current Git branch of ${project.repo_root}. Choose a branch`
                    : "Current Git branch. Choose a branch"
                }
                data-testid="current-branch"
                onClick={() => {
                  closeOverlays();
                  setBranchStep({ cloned: false });
                }}
                className="truncate rounded-full border border-black/10 px-space-2 font-mono text-small text-text2 hover:bg-surface focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:text-text2-dark dark:hover:bg-surface-dark"
              >
                {!project.branch ? "No branch" : project.branch === "HEAD" ? "No branch (detached)" : project.branch}
              </button>
            )}
            {!project.branch &&
              project.repo_root === null &&
              projectState.phase === "loaded" &&
              projectState.current.git_available !== false && (
              <button
                type="button"
                data-testid="create-repo"
                onClick={() => {
                  closeOverlays();
                  setBranchStep({ cloned: false });
                }}
                className="truncate rounded-full border border-dashed border-black/20 px-space-2 text-small text-text2 hover:bg-surface focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/20 dark:text-text2-dark dark:hover:bg-surface-dark"
              >
                Create a git repo here
              </button>
            )}
            <button
              type="button"
              disabled={projectLocked}
              title={projectLocked ? "Set by CLAUDE_WRAPPER_CLAUDE_DIR" : undefined}
              onClick={() => {
                closeOverlays();
                setChooserOpen(true);
              }}
              className={HEADER_BUTTON}
            >
              Change
            </button>
          </div>
        )}
        <div className="flex items-center gap-space-2">
          <button
            type="button"
            disabled={noProject}
            onClick={() => {
              closeOverlays();
              setRunsOpen(true);
            }}
            className={HEADER_BUTTON}
          >
            Runs
          </button>
          <button
            type="button"
            disabled={noProject}
            onClick={() => {
              closeOverlays();
              setPermissionsOpen(true);
            }}
            className={HEADER_BUTTON}
          >
            Permissions
          </button>
          <button
            type="button"
            disabled={noProject}
            onClick={() => {
              closeOverlays();
              setSettingsOpen(true);
            }}
            className={HEADER_BUTTON}
          >
            Settings
          </button>
        </div>
      </header>
      {project && projectNotice && (
        <div
          role="status"
          data-testid="project-notice"
          className="flex items-center gap-space-2 border-b border-black/5 px-space-5 py-space-2 text-small text-text2 dark:border-white/10 dark:text-text2-dark"
        >
          <span className="min-w-0 flex-1">{projectNotice}</span>
          <button
            type="button"
            aria-label="Dismiss"
            onClick={() => setProjectNotice(null)}
            className="rounded-sm px-space-2 text-text2 hover:bg-surface focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent dark:text-text2-dark dark:hover:bg-surface-dark"
          >
            &times;
          </button>
        </div>
      )}

      <main
        className={`mx-auto flex w-full flex-1 flex-col px-space-5 py-space-6 ${
          openRunId !== null && mode === "canvas" ? "max-w-6xl" : "max-w-2xl"
        }`}
      >
        <div className="mx-auto flex w-full max-w-2xl flex-col">
        {projectState.phase === "loading" && (
          <p role="status" className="text-small text-text2 dark:text-text2-dark">
            Loading the project…
          </p>
        )}
        {projectState.phase === "error" && (
          <div>
            <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
              {projectState.message}
            </p>
            <button type="button" className={`mt-space-3 ${HEADER_BUTTON}`} onClick={() => setProjectAttempt((n) => n + 1)}>
              Try again
            </button>
          </div>
        )}
        {projectState.phase === "loaded" && project === null && (
          <ProjectChooser
            onChosen={handleProjectChosen}
            problem={projectState.current.problem}
            suggestion={projectState.current.suggestion}
            allowFileUrls={allowFileUrls}
          />
        )}
        {!noProject && (
        <>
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
        </>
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
            currentProjectPath={project?.path ?? null}
          />
        )}

        {openRunId === null && !noProject && decomposeState.phase === "idle" && (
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
      {chooserOpen && (
        <ProjectChooserDrawer
          onClose={closeChooser}
          onChosen={handleProjectChosen}
          problem={projectState.phase === "loaded" ? projectState.current.problem : null}
          suggestion={projectState.phase === "loaded" ? projectState.current.suggestion : null}
          allowFileUrls={allowFileUrls}
        />
      )}
      {branchStep && project && (
        <BranchStep
          project={project}
          cloned={branchStep.cloned}
          onClose={closeBranchStep}
          onChanged={(current) => setProjectState({ phase: "loaded", current })}
        />
      )}
      <SettingsDrawer open={settingsOpen} onClose={() => setSettingsOpen(false)} />
      <PermissionManagerDrawer open={permissionsOpen} onClose={() => setPermissionsOpen(false)} />
    </div>
  );
}
