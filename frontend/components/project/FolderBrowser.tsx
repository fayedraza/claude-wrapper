"use client";

import { useEffect, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import { browseFolders, type FolderListing } from "@/lib/projects-api";

interface FolderBrowserProps {
  /** Where to start; the home folder when null. */
  startPath: string | null;
  /** Label of the pick button, e.g. "Open this folder". */
  pickLabel: string;
  onPick: (path: string) => void;
  onCancel: () => void;
}

const BUTTON =
  "rounded-sm border border-black/10 bg-surface px-space-3 py-space-1 text-small font-semibold text-text1 hover:bg-bg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark dark:hover:bg-bg-dark";

/**
 * A folder browser served by the backend (Story 1.5a): folders only, never
 * files; hidden folders on request; at most 500 per folder.
 */
export default function FolderBrowser({ startPath, pickLabel, onPick, onCancel }: FolderBrowserProps) {
  // A new object each time, so going to the same folder (Home twice) reloads.
  const [target, setTarget] = useState<{ path: string | null; showHidden: boolean }>({
    path: startPath,
    showHidden: false,
  });
  const [listing, setListing] = useState<FolderListing | null>(null);
  const [error, setError] = useState<string | null>(null);

  // The listing is cleared with every move, so "pick" can never take the
  // folder that was on show before.
  function go(path: string | null, showHidden = target.showHidden) {
    setListing(null);
    setError(null);
    setTarget({ path, showHidden });
  }

  useEffect(() => {
    const controller = new AbortController();
    browseFolders(target.path, target.showHidden, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setListing(next);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        const message = err instanceof Error ? err.message : "That folder could not be read.";
        if (target.path !== null) {
          // Nothing to show: fall back to home, keeping the reason.
          setError(`${message} Showing your home folder instead.`);
          setTarget({ path: null, showHidden: target.showHidden });
        } else {
          setError(message);
        }
      });
    return () => controller.abort();
  }, [target]);

  return (
    <div
      role="group"
      aria-label="Folder browser"
      className="mt-space-3 rounded-md border border-black/10 bg-bg p-space-3 dark:border-white/10 dark:bg-bg-dark"
    >
      <div className="flex flex-wrap items-center gap-space-2">
        <button
          type="button"
          className={BUTTON}
          disabled={!listing?.parent}
          onClick={() => listing?.parent && go(listing.parent)}
        >
          Up
        </button>
        <button type="button" className={BUTTON} onClick={() => go(null)}>
          Home
        </button>
        <span className="min-w-0 flex-1 truncate font-mono text-small text-text1 dark:text-text1-dark" title={listing?.path}>
          {listing?.path ?? "Loading…"}
        </span>
      </div>
      <label className="mt-space-2 flex items-center gap-space-2 text-small text-text2 dark:text-text2-dark">
        <input
          type="checkbox"
          checked={target.showHidden}
          onChange={(event) => go(listing?.path ?? target.path, event.target.checked)}
        />
        Show hidden folders
      </label>
      {error && (
        <p role="alert" className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">
          {error}
        </p>
      )}
      {listing && (
        <ul aria-label="Folders" className="mt-space-2 max-h-64 overflow-y-auto">
          {listing.entries.length === 0 && (
            <li className="py-space-1 text-small text-text2 dark:text-text2-dark">No folders here.</li>
          )}
          {listing.entries.map((entry) => (
            <li key={entry.path}>
              <button
                type="button"
                onClick={() => go(entry.path)}
                className="w-full truncate rounded-sm px-space-2 py-space-1 text-left text-small text-text1 hover:bg-surface focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent dark:text-text1-dark dark:hover:bg-surface-dark"
              >
                {entry.name}
              </button>
            </li>
          ))}
        </ul>
      )}
      {listing?.truncated && (
        <p className="mt-space-1 text-small text-text2 dark:text-text2-dark">
          Only the first 500 folders are shown. Paste a path to reach the others.
        </p>
      )}
      <div className="mt-space-3 flex gap-space-2">
        <button
          type="button"
          disabled={!listing}
          onClick={() => listing && onPick(listing.path)}
          className="rounded-sm bg-accent px-space-3 py-space-1 text-small font-semibold text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50"
        >
          {pickLabel}
        </button>
        <button type="button" className={BUTTON} onClick={onCancel}>
          Close browser
        </button>
      </div>
    </div>
  );
}
