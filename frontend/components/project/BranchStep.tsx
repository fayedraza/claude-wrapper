"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { isAbortError } from "@/lib/api-fetch";
import {
  changeBranch,
  getBranches,
  initRepo,
  ProjectError,
  RUN_EXECUTING,
  RUN_UNKNOWN,
  type BranchList,
  type CurrentProject,
  type ProjectInfo,
} from "@/lib/projects-api";
import { ProjectDrawer } from "./ProjectChooserDrawer";
import { INPUT, LABEL, PRIMARY, SECONDARY } from "./styles";

interface BranchStepProps {
  project: ProjectInfo;
  /** The project was just cloned: say which branch was checked out. */
  cloned?: boolean;
  /** The project changed (branch switched or created, repo made). */
  onChanged: (current: CurrentProject) => void;
  /** Closed; `branch` is the one agents will use, when known. */
  onClose: (branch?: string | null) => void;
}

const DIRTY_NOTE = "This folder has uncommitted changes. Commit or stash them in your terminal first.";
const REMOTE_NOTE =
  "Remote branches as of your last fetch; they may be out of date. Run `git fetch` in your terminal to refresh.";

/** A change waiting on the confirm that a run may be using the project. */
type Pending = { name: string; create: boolean; warning: string };

function isRunWarning(err: unknown): err is ProjectError {
  return err instanceof ProjectError && (err.code === RUN_EXECUTING || err.code === RUN_UNKNOWN);
}

function branchLabel(list: BranchList): string {
  return list.detached ? "No branch (detached)" : (list.current ?? "");
}

/**
 * Story 1.5b: the branch step, after opening or cloning a git repo and from
 * the header's branch label: keep the current branch, switch to a local or
 * remote one, or create one from the current branch. Switch and create are
 * refused with changes to tracked files, and need a confirm while a run of
 * this project may be executing. For a folder that isn't a git repo, it
 * offers to create one (`git init`, no commit).
 */
export default function BranchStep({ project, cloned = false, onChanged, onClose }: BranchStepProps) {
  const isRepo = project.repo_root !== null;
  // The branch on show, so closing can say which one agents will use.
  const shownRef = useRef<string | null>(null);
  const close = useCallback(() => onClose(isRepo ? shownRef.current : null), [isRepo, onClose]);
  return (
    <ProjectDrawer label={isRepo ? "Choose a branch" : "Create a git repo"} closeLabel="Close branch step" onClose={close}>
      {isRepo ? (
        <BranchPicker
          project={project}
          cloned={cloned}
          onChanged={onChanged}
          onClose={onClose}
          onShown={(branch) => {
            shownRef.current = branch;
          }}
        />
      ) : (
        <InitOffer project={project} onChanged={onChanged} onClose={() => onClose(null)} />
      )}
    </ProjectDrawer>
  );
}

function RunConfirm({
  title,
  warning,
  action,
  busy,
  onConfirm,
  onCancel,
}: {
  title: ReactNode;
  warning: string;
  action: string;
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => ref.current?.focus(), []);
  return (
    <div
      ref={ref}
      tabIndex={-1}
      role="alertdialog"
      aria-labelledby="run-warning-heading"
      aria-describedby="run-warning-text"
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        event.nativeEvent.stopImmediatePropagation();
        if (!busy) onCancel();
      }}
      className="rounded-md border border-status-trouble/40 bg-surface p-space-3 dark:bg-surface-dark"
    >
      <p id="run-warning-heading" className="text-small font-semibold text-text1 dark:text-text1-dark">
        {title}
      </p>
      <p id="run-warning-text" className="mt-space-1 text-small text-text2 dark:text-text2-dark">
        {warning}
      </p>
      <div className="mt-space-3 flex gap-space-2">
        <button type="button" className={PRIMARY} disabled={busy} onClick={onConfirm}>
          {action}
        </button>
        <button type="button" className={SECONDARY} disabled={busy} onClick={onCancel}>
          Cancel
        </button>
      </div>
    </div>
  );
}

function InitOffer({
  project,
  onChanged,
  onClose,
}: {
  project: ProjectInfo;
  onChanged: (current: CurrentProject) => void;
  onClose: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null);

  async function init(confirmRunning = false) {
    setBusy(true);
    setError(null);
    try {
      onChanged(await initRepo(confirmRunning));
      onClose();
    } catch (err) {
      if (isRunWarning(err)) {
        setWarning(err.message);
      } else {
        setWarning(null);
        setError(err instanceof Error ? err.message : "The git repo could not be created.");
      }
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="init-heading" className="flex flex-col gap-space-3">
      <h2 id="init-heading" className="text-heading-sm font-bold text-text1 dark:text-text1-dark">
        Create a git repo
      </h2>
      <p className="text-small text-text2 dark:text-text2-dark">
        <span className="font-mono">{project.path}</span> isn&apos;t a git repo. Creating one runs{" "}
        <code className="font-mono">git init</code> with your default branch setting. No commit is made.
      </p>
      {error && (
        <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
          {error}
        </p>
      )}
      {warning && (
        <RunConfirm
          title="Create a git repo here?"
          warning={warning}
          action="Create anyway"
          busy={busy}
          onConfirm={() => void init(true)}
          onCancel={() => setWarning(null)}
        />
      )}
      <div className="flex gap-space-2">
        <button type="button" className={PRIMARY} disabled={busy} onClick={() => void init()}>
          Create a git repo here
        </button>
        <button type="button" className={SECONDARY} disabled={busy} onClick={onClose}>
          Not now
        </button>
      </div>
    </section>
  );
}

function BranchPicker({
  project,
  cloned,
  onChanged,
  onClose,
  onShown,
}: {
  project: ProjectInfo;
  cloned: boolean;
  onChanged: (current: CurrentProject) => void;
  onClose: (branch?: string | null) => void;
  onShown: (branch: string | null) => void;
}) {
  const [branches, setBranches] = useState<BranchList | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    getBranches(controller.signal)
      .then((list) => {
        if (controller.signal.aborted) return;
        setBranches(list);
        setSelected(list.current);
        onShown(branchLabel(list) || null);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        setLoadError(err instanceof Error ? err.message : "The branches could not be read.");
      });
    return () => controller.abort();
    // onShown only writes a ref.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reload]);

  async function apply(name: string, create: boolean, confirmRunning = false) {
    setBusy(true);
    setError(null);
    try {
      const change = await changeBranch(name, create, confirmRunning);
      setPending(null);
      onChanged(change.current);
      onClose(branchLabel(change.branches) || null);
    } catch (err) {
      if (isRunWarning(err)) {
        setPending({ name, create, warning: err.message });
      } else {
        setPending(null);
        setError(err instanceof Error ? err.message : "The branch could not be changed.");
        // What git refused may have changed what is true now.
        setReload((n) => n + 1);
      }
      setBusy(false);
    }
  }

  if (loadError) {
    return (
      <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
        {loadError}
      </p>
    );
  }
  if (!branches) return <p className="text-small text-text2 dark:text-text2-dark">Loading branches…</p>;

  const keep = selected === branches.current;
  const blocked = branches.dirty;
  const radio = (name: string, label: string) => (
    <li key={name}>
      <label className="flex items-center gap-space-2 rounded-sm px-space-2 py-space-1 text-small hover:bg-bg dark:hover:bg-bg-dark">
        <input type="radio" name="branch" value={name} checked={selected === name} onChange={() => setSelected(name)} />
        <span className="font-mono text-text1 dark:text-text1-dark">{label}</span>
      </label>
    </li>
  );

  return (
    <section aria-labelledby="branch-heading" className="flex flex-col gap-space-4">
      <div>
        <h2 id="branch-heading" className="text-heading-sm font-bold text-text1 dark:text-text1-dark">
          Choose a branch
        </h2>
        <p className="mt-space-1 text-small text-text2 dark:text-text2-dark">
          Current:{" "}
          <span data-testid="branch-step-current" className="font-mono">
            {branchLabel(branches)}
          </span>
        </p>
        {cloned && branches.current && (
          <p className="mt-space-1 text-small text-text2 dark:text-text2-dark">
            Checked out the repo&apos;s default branch, <span className="font-mono">{branches.current}</span>.
          </p>
        )}
        {branches.repo_root !== project.path && (
          <p className="mt-space-1 text-small text-text2 dark:text-text2-dark">
            This folder is inside the git repo at <span className="font-mono">{branches.repo_root}</span>. These are
            that repo&apos;s branches.
          </p>
        )}
      </div>

      {blocked && (
        <p role="note" className="text-small font-semibold text-status-trouble dark:text-status-trouble-dark">
          {DIRTY_NOTE}
        </p>
      )}
      {error && (
        <p role="alert" className="whitespace-pre-wrap text-small text-status-failed dark:text-status-failed-dark">
          {error}
        </p>
      )}

      {pending && (
        <RunConfirm
          title={
            <>
              {pending.create ? "Create" : "Switch to"} <span className="font-mono">{pending.name}</span>?
            </>
          }
          warning={pending.warning}
          action={pending.create ? "Create anyway" : "Switch anyway"}
          busy={busy}
          onConfirm={() => void apply(pending.name, pending.create, true)}
          onCancel={() => setPending(null)}
        />
      )}

      <fieldset className="flex flex-col gap-space-2">
        <legend className={LABEL}>Branches</legend>
        {branches.local.length === 0 && branches.remote.length === 0 && (
          <p className="text-small text-text2 dark:text-text2-dark">No branches yet.</p>
        )}
        <ul aria-label="Local branches" className="flex flex-col">
          {branches.local.map((b) => radio(b.name, b.name))}
        </ul>
        {branches.remote.length > 0 && (
          <>
            <p className="text-small text-text2 dark:text-text2-dark">{REMOTE_NOTE}</p>
            <ul aria-label="Remote branches" className="flex flex-col">
              {branches.remote.map((b) => radio(b.name, `${b.name} (remote)`))}
            </ul>
          </>
        )}
        <div className="flex gap-space-2">
          {keep || selected === null ? (
            <button type="button" className={PRIMARY} disabled={busy} onClick={() => onClose(branchLabel(branches) || null)}>
              Keep {branches.detached ? "as is" : branches.current}
            </button>
          ) : (
            <button
              type="button"
              className={PRIMARY}
              disabled={busy || blocked}
              onClick={() => void apply(selected, false)}
            >
              Switch to {selected}
            </button>
          )}
        </div>
      </fieldset>

      <form
        aria-label="Create a branch"
        className="flex flex-col gap-space-2"
        onSubmit={(event) => {
          event.preventDefault();
          if (newName.trim()) void apply(newName.trim(), true);
        }}
      >
        <p className={LABEL}>New branch</p>
        <div className="flex flex-wrap gap-space-2">
          <label htmlFor="branch-new-name" className="sr-only">
            New branch name
          </label>
          <input
            id="branch-new-name"
            value={newName}
            onChange={(event) => setNewName(event.target.value)}
            placeholder="feature/my-change"
            className={INPUT}
          />
          <button type="submit" className={SECONDARY} disabled={!newName.trim() || busy || blocked}>
            Create branch
          </button>
        </div>
        <p className="text-small text-text2 dark:text-text2-dark">
          From {branches.detached ? "the current commit" : branches.current}.
        </p>
      </form>
    </section>
  );
}
