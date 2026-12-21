"use client";

import { useEffect, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import {
  cancelClone,
  chooseProject,
  CLONE_NOT_FOUND,
  defaultCloneName,
  getClone,
  NEEDS_CONFIRM,
  ProjectError,
  startClone,
  type CloneJob,
  type CurrentProject,
} from "@/lib/projects-api";
import FolderBrowser from "./FolderBrowser";
import { INPUT, LABEL, PRIMARY, SECONDARY } from "./styles";

interface CloneFormProps {
  /** The clone succeeded and was opened as the current project. */
  onCloned: (current: CurrentProject) => void;
  /** A clone started (true) or ended (false), so the rest of the chooser waits. */
  onRunningChange?: (running: boolean) => void;
  /** Another chooser action is in flight. */
  disabled?: boolean;
}

const POLL_MS = 500;
const LOST = "The clone was lost; check the folder and try again.";

/**
 * Clone a repo into a folder (Story 1.5b), with the developer's own git
 * setup: a URL, a parent folder (browser or path) and a name that defaults
 * from the repo. Shows git's progress; Cancel stops git and removes the
 * partial folder. A broad result needs a confirm first. A clone never
 * becomes the project by itself: once it succeeds, this opens it.
 */
export default function CloneForm({ onCloned, onRunningChange, disabled = false }: CloneFormProps) {
  const [url, setUrl] = useState("");
  const [parent, setParent] = useState("");
  const [name, setName] = useState("");
  // Until the name is edited, it follows the URL.
  const [nameEdited, setNameEdited] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [starting, setStarting] = useState(false);
  const [job, setJob] = useState<CloneJob | null>(null);
  // Opening the finished clone as the project.
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const confirmRef = useRef<HTMLDivElement>(null);
  // Whether the clone's folder was confirmed as broad, for opening it.
  const confirmedBroadRef = useRef(false);
  const mountedRef = useRef(true);
  const onClonedRef = useRef(onCloned);
  const onRunningChangeRef = useRef(onRunningChange);
  useEffect(() => {
    onClonedRef.current = onCloned;
    onRunningChangeRef.current = onRunningChange;
  }, [onCloned, onRunningChange]);

  const active = job?.state === "running" || job?.state === "cancelling";
  const jobId = active ? job.id : null;
  const busyClone = active || opening;

  useEffect(() => {
    onRunningChangeRef.current?.(busyClone);
  }, [busyClone]);

  useEffect(() => {
    if (confirm) confirmRef.current?.focus();
  }, [confirm]);

  // A finished clone: open it, or say why it ended.
  async function settle(next: CloneJob) {
    setJob(next);
    if (next.state === "failed") {
      setError(next.error ?? "The clone failed.");
    } else if (next.state === "succeeded") {
      setOpening(true);
      try {
        const current = await chooseProject(next.target, confirmedBroadRef.current);
        if (mountedRef.current) onClonedRef.current(current);
      } catch (err) {
        if (mountedRef.current) {
          setError(
            `Cloned into ${next.target}, but it could not be opened: ${err instanceof Error ? err.message : "unknown error"}`
          );
        }
      } finally {
        if (mountedRef.current) setOpening(false);
      }
    }
  }

  // Poll a running clone until it finishes.
  useEffect(() => {
    if (!jobId) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const poll = () => {
      getClone(jobId, controller.signal)
        .then((next) => {
          if (controller.signal.aborted) return;
          if (next.state === "running" || next.state === "cancelling") {
            setJob(next);
            timer = window.setTimeout(poll, POLL_MS);
          } else {
            void settle(next);
          }
        })
        .catch((err: unknown) => {
          if (isAbortError(err) || controller.signal.aborted) return;
          if (err instanceof ProjectError && err.code === CLONE_NOT_FOUND) {
            setJob(null);
            setError(LOST);
            return;
          }
          // A missed poll is retried; the clone keeps going.
          timer = window.setTimeout(poll, POLL_MS * 4);
        });
    };
    timer = window.setTimeout(poll, POLL_MS);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [jobId]);

  // A clone still going when the chooser closes is stopped, so it never
  // finishes unseen.
  const activeIdRef = useRef<string | null>(null);
  useEffect(() => {
    activeIdRef.current = job?.state === "running" ? job.id : null;
  }, [job]);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (activeIdRef.current) void cancelClone(activeIdRef.current).catch(() => undefined);
      onRunningChangeRef.current?.(false);
    };
  }, []);

  async function start(confirmBroad = false) {
    if (!url.trim() || !parent.trim() || !name.trim() || starting || busyClone) return;
    setStarting(true);
    setError(null);
    if (!confirmBroad) setConfirm(null);
    try {
      const started = await startClone(url.trim(), parent.trim(), name.trim(), confirmBroad);
      confirmedBroadRef.current = confirmBroad;
      setConfirm(null);
      setJob(started);
    } catch (err) {
      if (err instanceof ProjectError && err.code === NEEDS_CONFIRM) {
        setConfirm(err.message);
      } else {
        setConfirm(null);
        setError(err instanceof Error ? err.message : "The clone could not be started.");
      }
    } finally {
      setStarting(false);
    }
  }

  async function cancel() {
    if (!job || job.state !== "running") return;
    setJob({ ...job, state: "cancelling" });
    try {
      const next = await cancelClone(job.id);
      if (!mountedRef.current) return;
      // Still cleaning up: polling goes on until it is final.
      if (next.state === "running" || next.state === "cancelling") setJob({ ...next, state: "cancelling" });
      else void settle(next);
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ProjectError && err.code === CLONE_NOT_FOUND) {
        setJob(null);
        setError(LOST);
      } else {
        setError(err instanceof Error ? err.message : "The clone could not be cancelled.");
      }
    }
  }

  const busy = disabled || starting || busyClone;

  return (
    <div>
      <p className={LABEL}>Clone a repo</p>
      <form
        aria-label="Clone a repo"
        className="flex flex-col gap-space-2"
        onSubmit={(event) => {
          event.preventDefault();
          void start();
        }}
      >
        <label htmlFor="project-clone-url" className="sr-only">
          Repo URL
        </label>
        <input
          id="project-clone-url"
          value={url}
          disabled={busyClone}
          onChange={(event) => {
            setUrl(event.target.value);
            if (!nameEdited) setName(defaultCloneName(event.target.value));
          }}
          placeholder="https://github.com/you/repo.git or git@github.com:you/repo.git"
          className={INPUT}
        />
        <div className="flex flex-wrap gap-space-2">
          <label htmlFor="project-clone-parent" className="sr-only">
            Clone it into
          </label>
          <input
            id="project-clone-parent"
            value={parent}
            disabled={busyClone}
            onChange={(event) => {
              setParent(event.target.value);
              setConfirm(null);
            }}
            placeholder="Clone it into, e.g. /Users/you/code"
            className={INPUT}
          />
          <button type="button" className={SECONDARY} disabled={busyClone} onClick={() => setBrowsing(!browsing)}>
            Browse…
          </button>
        </div>
        {browsing && (
          <FolderBrowser
            startPath={parent.trim() || null}
            pickLabel="Clone it here"
            onCancel={() => setBrowsing(false)}
            onPick={(path) => {
              setParent(path);
              setConfirm(null);
              setBrowsing(false);
            }}
          />
        )}
        <div className="flex flex-wrap gap-space-2">
          <label htmlFor="project-clone-name" className="sr-only">
            Clone folder name
          </label>
          <input
            id="project-clone-name"
            value={name}
            disabled={busyClone}
            onChange={(event) => {
              setName(event.target.value);
              setNameEdited(true);
            }}
            placeholder="Folder name"
            className={INPUT}
          />
          <button type="submit" className={PRIMARY} disabled={!url.trim() || !parent.trim() || !name.trim() || busy}>
            Clone and open
          </button>
        </div>
        <p className="text-small text-text2 dark:text-text2-dark">
          Uses your own git setup (SSH keys or credential helper). The app never asks for or keeps a password.
        </p>
      </form>

      {confirm && (
        <div
          ref={confirmRef}
          tabIndex={-1}
          role="alertdialog"
          aria-labelledby="clone-broad-heading"
          aria-describedby="clone-broad-warning"
          onKeyDown={(event) => {
            if (event.key !== "Escape") return;
            event.stopPropagation();
            event.nativeEvent.stopImmediatePropagation();
            if (!starting) setConfirm(null);
          }}
          className="mt-space-2 rounded-md border border-status-trouble/40 bg-surface p-space-3 dark:bg-surface-dark"
        >
          <p id="clone-broad-heading" className="text-small font-semibold text-text1 dark:text-text1-dark">
            Clone into <span className="font-mono">{`${parent.trim().replace(/\/+$/, "")}/${name.trim()}`}</span>?
          </p>
          <p id="clone-broad-warning" className="mt-space-1 text-small text-text2 dark:text-text2-dark">
            {confirm}
          </p>
          <div className="mt-space-3 flex gap-space-2">
            <button type="button" className={PRIMARY} disabled={starting} onClick={() => void start(true)}>
              Clone anyway
            </button>
            <button type="button" className={SECONDARY} disabled={starting} onClick={() => setConfirm(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {active && (
        <div
          role="status"
          aria-label="Clone progress"
          className="mt-space-2 flex flex-wrap items-center gap-space-2 rounded-md border border-black/10 p-space-3 dark:border-white/10"
        >
          <div className="min-w-0 flex-1">
            <p className="text-small font-semibold text-text1 dark:text-text1-dark">
              {job.state === "cancelling" ? "Cancelling…" : "Cloning…"}
            </p>
            {job.progress && (
              <p data-testid="clone-progress" className="truncate font-mono text-small text-text2 dark:text-text2-dark">
                {job.progress}
              </p>
            )}
          </div>
          <button type="button" className={SECONDARY} disabled={job.state !== "running"} onClick={() => void cancel()}>
            Cancel clone
          </button>
        </div>
      )}
      {opening && (
        <p role="status" className="mt-space-2 text-small text-text2 dark:text-text2-dark">
          Opening the clone…
        </p>
      )}
      {job?.state === "cancelled" && (
        <p role="status" className="mt-space-2 text-small text-text2 dark:text-text2-dark">
          {job.created_target
            ? "Clone cancelled; its folder was removed."
            : "Clone cancelled; the folder was emptied."}
        </p>
      )}
      {error && (
        <p role="alert" className="mt-space-2 whitespace-pre-wrap text-small text-status-failed dark:text-status-failed-dark">
          {error}
        </p>
      )}
    </div>
  );
}
