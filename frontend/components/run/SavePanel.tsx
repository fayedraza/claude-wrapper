"use client";

import { useEffect, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import { previewSave, saveRun, type SavePreview } from "@/lib/runs-api";
import { PRIMARY_BUTTON, SECONDARY_BUTTON } from "./buttons";

function formatBytes(bytes: number): string {
  return bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(bytes < 10_240 ? 1 : 0)} KB`;
}

/**
 * Save a finished run as files in the project (Story 3.11): shows the folder,
 * the files and anything that looks like a secret before writing. The app
 * never commits them; that is left to the user.
 */
export default function SavePanel({ runId }: { runId: string }) {
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState<SavePreview | null>(null);
  const [hideSecrets, setHideSecrets] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [saving, setSaving] = useState(false);
  const [savedTo, setSavedTo] = useState<string | null>(null);
  const savedRef = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    previewSave(runId, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setPreview(next);
        setError(null);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : "Preparing the files failed.");
      });
    return () => controller.abort();
  }, [open, runId, attempt]);

  // The Save button is replaced by this message, so hand it keyboard focus.
  useEffect(() => {
    if (savedTo !== null) savedRef.current?.focus();
  }, [savedTo]);

  async function save() {
    if (saving) return;
    setSaving(true);
    setError(null);
    try {
      setSavedTo(await saveRun(runId, hideSecrets));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Saving failed.");
    }
    setSaving(false);
  }

  return (
    <>
      <button
        type="button"
        aria-expanded={open}
        aria-controls="save-panel"
        onClick={() => {
          setOpen((value) => !value);
          setSavedTo(null);
        }}
        className={SECONDARY_BUTTON}
      >
        {open ? "Close save" : "Save run"}
      </button>
      <section
        id="save-panel"
        aria-label="Save run"
        hidden={!open}
        className="order-last w-full rounded-md border border-black/10 bg-surface px-space-5 py-space-4 text-small text-text1 dark:border-white/10 dark:bg-surface-dark dark:text-text1-dark"
      >
        {savedTo !== null ? (
          <p
            ref={savedRef}
            tabIndex={-1}
            role="status"
            className="focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
          >
            Saved to <span className="break-all font-mono">{savedTo}</span>. Look the files over, then commit them to
            share the run.
          </p>
        ) : (
          <>
            {preview === null && !error && <p>Preparing the files…</p>}
            {preview && (
              <>
                <p>
                  {preview.updating ? "Updates the files already in " : "Creates "}
                  <span className="break-all font-mono">{preview.folder}</span>
                </p>
                <details className="mt-space-2">
                  <summary className="cursor-pointer font-semibold focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2">
                    {preview.files.length} files, {formatBytes(preview.files.reduce((sum, f) => sum + f.bytes, 0))}
                  </summary>
                  <ul className="mt-space-1">
                    {preview.files.map((file) => (
                      <li key={file.path} className="break-all font-mono text-label text-text2 dark:text-text2-dark">
                        {file.path} ({formatBytes(file.bytes)})
                      </li>
                    ))}
                  </ul>
                </details>
                {(preview.notes ?? []).map((note) => (
                  <p key={note} className="mt-space-2">
                    {note}
                  </p>
                ))}
                {preview.secrets.length > 0 ? (
                  <div className="mt-space-3">
                    <p className="font-semibold text-status-failed dark:text-status-failed-dark">
                      {preview.secrets.length === 1
                        ? "1 possible secret found"
                        : `${preview.secrets.length} possible secrets found`}
                    </p>
                    <ul className="mt-space-1">
                      {preview.secrets.map((secret, index) => (
                        <li key={index} className="break-words">
                          <span className="first-letter:uppercase inline-block">{secret.kind}</span> in {secret.agent_id ?? "the task"}, starting with{" "}
                          <span className="font-mono">{secret.starts_with}…</span>
                        </li>
                      ))}
                    </ul>
                    <label className="mt-space-2 flex cursor-pointer items-start gap-space-2">
                      <input
                        type="checkbox"
                        checked={hideSecrets}
                        onChange={(event) => setHideSecrets(event.target.checked)}
                        className="mt-[2px] h-[16px] w-[16px] flex-shrink-0 accent-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
                      />
                      <span>Hide these in the saved files. The run itself isn&apos;t changed.</span>
                    </label>
                  </div>
                ) : (
                  <p className="mt-space-3 text-text2 dark:text-text2-dark">
                    No common kinds of password or key were found. The check can miss some, so look the files over before
                    sharing them.
                  </p>
                )}
              </>
            )}
            {error && (
              <div className="mt-space-2 flex flex-wrap items-center gap-space-3">
                <p role="alert" className="break-words text-status-failed dark:text-status-failed-dark">
                  {error}
                </p>
                {preview === null && (
                  <button
                    type="button"
                    onClick={() => {
                      setError(null);
                      setAttempt((n) => n + 1);
                    }}
                    className={SECONDARY_BUTTON}
                  >
                    Try again
                  </button>
                )}
              </div>
            )}
            {preview && (
              <button
                type="button"
                aria-disabled={saving}
                onClick={() => void save()}
                className={`mt-space-4 ${PRIMARY_BUTTON}`}
              >
                {saving ? "Saving…" : "Save files"}
              </button>
            )}
          </>
        )}
      </section>
    </>
  );
}
