"use client";

import { useEffect, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import {
  chooseProject,
  createProject,
  getRecentProjects,
  NEEDS_CONFIRM,
  ProjectError,
  type CurrentProject,
  type RecentProject,
} from "@/lib/projects-api";
import CloneForm from "./CloneForm";
import FolderBrowser from "./FolderBrowser";
import { INPUT, LABEL, PRIMARY, SECONDARY } from "./styles";

export interface ChosenOptions {
  /** Show the git step next (branch step, or the offer to make a repo), as after opening or cloning. */
  gitStep?: boolean;
  /** It was just cloned: the branch step says which branch was checked out. */
  cloned?: boolean;
  /** Something to tell in the header area, e.g. `git init` failed. */
  notice?: string | null;
}

interface ProjectChooserProps {
  /** `gitStep`: show the branch step next, as after opening or cloning. */
  onChosen: (current: CurrentProject, options?: ChosenOptions) => void;
  /** Test mode: file:// clone URLs are allowed; a banner says so. */
  allowFileUrls?: boolean;
  /** Why the remembered project can't be used, if it can't. */
  problem?: string | null;
  /** A folder to offer, e.g. the one the app was started from. */
  suggestion?: string | null;
}

/**
 * Choose which project folder the app works on (Story 1.5a): a recent
 * project, an existing folder (pasted path or browser), or a new empty
 * folder. A broad folder (home, `/`, above home) needs a confirm first.
 */
export default function ProjectChooser({ onChosen, problem, suggestion, allowFileUrls }: ProjectChooserProps) {
  const [recent, setRecent] = useState<RecentProject[] | null>(null);
  const [openPath, setOpenPath] = useState("");
  const [parentPath, setParentPath] = useState("");
  const [newName, setNewName] = useState("");
  // Story 1.5b: `git init` the new folder too (no commit). On by default.
  const [initRepo, setInitRepo] = useState(true);
  const [browsing, setBrowsing] = useState<"open" | "parent" | null>(null);
  const [working, setWorking] = useState(false);
  // A clone is running: the other ways to choose wait for it.
  const [cloning, setCloning] = useState(false);
  const busy = working || cloning;
  const [error, setError] = useState<string | null>(null);
  // A broad folder waiting on the developer's confirm: its path and warning.
  const [confirm, setConfirm] = useState<{ path: string; warning: string } | null>(null);
  const confirmRef = useRef<HTMLDivElement>(null);
  const openInputRef = useRef<HTMLInputElement>(null);
  // Results that arrive after the chooser is gone are dropped.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // The confirm takes focus when it appears.
  useEffect(() => {
    if (confirm) confirmRef.current?.focus();
  }, [confirm]);

  function cancelConfirm() {
    setConfirm(null);
    openInputRef.current?.focus();
  }

  useEffect(() => {
    const controller = new AbortController();
    getRecentProjects(controller.signal)
      .then((projects) => {
        if (!controller.signal.aborted) setRecent(projects);
      })
      .catch((err: unknown) => {
        if (!isAbortError(err) && !controller.signal.aborted) setRecent([]);
      });
    return () => controller.abort();
  }, []);

  async function open(path: string, confirmBroad = false) {
    if (!path.trim() || busy) return;
    // Another folder replaces any confirm still waiting.
    if (!confirmBroad) setConfirm(null);
    setWorking(true);
    setError(null);
    try {
      const current = await chooseProject(path.trim(), confirmBroad);
      if (!mountedRef.current) return;
      setConfirm(null);
      onChosen(current, { gitStep: true });
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ProjectError && err.code === NEEDS_CONFIRM) {
        setConfirm({ path: path.trim(), warning: err.message });
      } else {
        setConfirm(null);
        setError(err instanceof Error ? err.message : "That folder could not be opened.");
      }
    } finally {
      if (mountedRef.current) setWorking(false);
    }
  }

  async function create() {
    if (!parentPath.trim() || !newName.trim() || busy) return;
    setConfirm(null);
    setWorking(true);
    setError(null);
    try {
      const current = await createProject(parentPath.trim(), newName.trim(), initRepo);
      if (!mountedRef.current) return;
      // The folder is the project now, whatever `git init` did: say what happened next to the header.
      onChosen(current, { notice: current.git_error ?? current.notice ?? null });
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error ? err.message : "The folder could not be created.");
    } finally {
      if (mountedRef.current) setWorking(false);
    }
  }

  return (
    <section aria-labelledby="project-chooser-heading" className="flex flex-col gap-space-5">
      <div>
        <h1 id="project-chooser-heading" className="text-heading-sm font-bold text-text1 dark:text-text1-dark">
          Choose a project
        </h1>
        <p className="mt-space-2 text-small leading-relaxed text-text2 dark:text-text2-dark">
          Planning, Settings, permissions and runs all work on the folder you choose, including its{" "}
          <code className="font-mono">.claude/</code>.
        </p>
        {problem && <p className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">{problem}</p>}
      </div>

      {allowFileUrls && (
        <p
          role="note"
          className="rounded-md border border-status-trouble/40 px-space-3 py-space-2 text-small font-semibold text-text1 dark:text-text1-dark"
        >
          Test mode: file:// clone URLs are allowed.
        </p>
      )}

      {error && (
        <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
          {error}
        </p>
      )}

      {confirm && (
        <div
          ref={confirmRef}
          tabIndex={-1}
          role="alertdialog"
          aria-labelledby="broad-folder-heading"
          aria-describedby="broad-folder-warning"
          onKeyDown={(event) => {
            // Escape cancels the confirm only, not a drawer around it.
            if (event.key !== "Escape") return;
            event.stopPropagation();
            event.nativeEvent.stopImmediatePropagation();
            if (!busy) cancelConfirm();
          }}
          className="rounded-md border border-status-trouble/40 bg-surface p-space-3 dark:bg-surface-dark"
        >
          <p id="broad-folder-heading" className="text-small font-semibold text-text1 dark:text-text1-dark">
            Open <span className="font-mono">{confirm.path}</span>?
          </p>
          <p id="broad-folder-warning" className="mt-space-1 text-small text-text2 dark:text-text2-dark">
            {confirm.warning}
          </p>
          <div className="mt-space-3 flex gap-space-2">
            <button type="button" className={PRIMARY} disabled={busy} onClick={() => void open(confirm.path, true)}>
              Open anyway
            </button>
            <button type="button" className={SECONDARY} disabled={busy} onClick={cancelConfirm}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {suggestion && (
        <div>
          <p className={LABEL}>Folder the app was started from</p>
          <button type="button" className={SECONDARY} disabled={busy} onClick={() => void open(suggestion)}>
            Open <span className="font-mono">{suggestion}</span>
          </button>
        </div>
      )}

      <div>
        <p className={LABEL}>Recent projects</p>
        {recent === null && <p className="text-small text-text2 dark:text-text2-dark">Loading…</p>}
        {recent?.length === 0 && <p className="text-small text-text2 dark:text-text2-dark">No recent projects yet.</p>}
        {recent && recent.length > 0 && (
          <ul aria-label="Recent projects" className="flex flex-col gap-space-1">
            {recent.map((project) => (
              <li key={project.path}>
                <button
                  type="button"
                  disabled={project.missing || busy}
                  onClick={() => void open(project.path)}
                  title={project.path}
                  className="flex w-full items-baseline gap-space-2 rounded-sm px-space-2 py-space-1 text-left hover:bg-surface focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-60 dark:hover:bg-surface-dark"
                >
                  <span className="text-small font-semibold text-text1 dark:text-text1-dark">{project.name}</span>
                  <span className="min-w-0 flex-1 truncate font-mono text-small text-text2 dark:text-text2-dark">
                    {project.path}
                  </span>
                  {project.missing && (
                    <span className="text-small text-status-failed dark:text-status-failed-dark">Missing</span>
                  )}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>

      <div>
        <p className={LABEL}>Open a folder</p>
        <form
          className="flex flex-wrap gap-space-2"
          onSubmit={(event) => {
            event.preventDefault();
            void open(openPath);
          }}
        >
          <label htmlFor="project-open-path" className="sr-only">
            Folder path
          </label>
          <input
            id="project-open-path"
            ref={openInputRef}
            value={openPath}
            onChange={(event) => {
              setOpenPath(event.target.value);
              setConfirm(null);
            }}
            placeholder="/Users/you/code/my-app"
            className={INPUT}
          />
          <button type="submit" className={PRIMARY} disabled={!openPath.trim() || busy}>
            Open
          </button>
          <button
            type="button"
            className={SECONDARY}
            onClick={() => {
              setConfirm(null);
              setBrowsing(browsing === "open" ? null : "open");
            }}
          >
            Browse…
          </button>
        </form>
        {browsing === "open" && (
          <FolderBrowser
            startPath={openPath.trim() || null}
            pickLabel="Open this folder"
            onCancel={() => setBrowsing(null)}
            onPick={(path) => {
              setOpenPath(path);
              setBrowsing(null);
              void open(path);
            }}
          />
        )}
      </div>

      <div>
        <p className={LABEL}>New folder</p>
        <form
          className="flex flex-col gap-space-2"
          onSubmit={(event) => {
            event.preventDefault();
            void create();
          }}
        >
          <div className="flex flex-wrap gap-space-2">
            <label htmlFor="project-new-parent" className="sr-only">
              Create it in
            </label>
            <input
              id="project-new-parent"
              value={parentPath}
              onChange={(event) => setParentPath(event.target.value)}
              placeholder="Create it in, e.g. /Users/you/code"
              className={INPUT}
            />
            <button
              type="button"
              className={SECONDARY}
              onClick={() => setBrowsing(browsing === "parent" ? null : "parent")}
            >
              Browse…
            </button>
          </div>
          {browsing === "parent" && (
            <FolderBrowser
              startPath={parentPath.trim() || null}
              pickLabel="Create it here"
              onCancel={() => setBrowsing(null)}
              onPick={(path) => {
                setParentPath(path);
                setBrowsing(null);
              }}
            />
          )}
          <div className="flex flex-wrap gap-space-2">
            <label htmlFor="project-new-name" className="sr-only">
              New folder name
            </label>
            <input
              id="project-new-name"
              value={newName}
              onChange={(event) => setNewName(event.target.value)}
              placeholder="Folder name, e.g. my-app"
              className={INPUT}
            />
            <button
              type="submit"
              className={PRIMARY}
              disabled={!parentPath.trim() || !newName.trim() || busy}
            >
              Create and open
            </button>
          </div>
          <label className="flex items-start gap-space-2 text-small text-text1 dark:text-text1-dark">
            <input
              type="checkbox"
              checked={initRepo}
              onChange={(event) => setInitRepo(event.target.checked)}
              className="mt-[3px]"
              aria-describedby="project-new-init-note"
            />
            <span>
              Create a git repo
              <span id="project-new-init-note" className="block text-text2 dark:text-text2-dark">
                Creates a git repo in the new folder (no commit). Uncheck to skip.
              </span>
            </span>
          </label>
        </form>
      </div>

      <CloneForm
        onCloned={(current) => onChosen(current, { gitStep: true, cloned: true })}
        onRunningChange={setCloning}
        disabled={working}
      />
    </section>
  );
}
