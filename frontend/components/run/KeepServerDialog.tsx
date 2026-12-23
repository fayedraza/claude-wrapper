"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import {
  keepServer,
  KeepRequestError,
  previewKeep,
  type KeepOffer,
  type KeepPlace,
  type KeepPlaceInfo,
  type KeepPreview,
} from "@/lib/runs-api";
import { PRIMARY_BUTTON, SECONDARY_BUTTON } from "./buttons";

const HEADING_ID = "keep-server-heading";
const FOCUSABLE_SELECTOR = 'button:not([disabled]), [href], input, [tabindex]:not([tabindex="-1"])';
const FIELD =
  "mt-space-1 w-full rounded-sm border border-black/15 bg-bg px-space-2 py-space-1 dark:border-white/15 dark:bg-bg-dark";

interface Problem {
  message: string;
  code: string | null;
}

function problemOf(err: unknown, fallback: string): Problem {
  if (err instanceof KeepRequestError) return { message: err.message, code: err.code };
  return { message: err instanceof Error ? err.message : fallback, code: null };
}

interface KeepServerDialogProps {
  runId: string;
  offer: KeepOffer;
  /** The places to choose from, with their notes, as the backend says. */
  places: KeepPlaceInfo[];
  /** How long a finished run's keys are held, as the backend says. */
  holdMinutes: number;
  onClose: () => void;
  /** Called with the offer once it is kept. */
  onKept: (offer: KeepOffer) => void;
  /** Called after a refusal that may mean the offers changed (409). */
  onStale: () => void;
  /** Put focus back where it belongs as the dialog goes. */
  restoreFocus: () => void;
}

/**
 * Story 4.3b: keep a server found online in the developer's Claude Code
 * config. Choose where (and the name), see exactly what will be written
 * (credentials only as `${VAR}` or `••••`), then Save; nothing is written
 * before. Same dialog behaviour as the other drawers: focus stays inside,
 * Escape closes it.
 */
export default function KeepServerDialog({
  runId,
  offer,
  places,
  holdMinutes,
  onClose,
  onKept,
  onStale,
  restoreFocus,
}: KeepServerDialogProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const firstRef = useRef<HTMLInputElement>(null);
  const restoreRef = useRef(restoreFocus);
  const id = useId();
  const [place, setPlace] = useState<KeepPlace | null>(null);
  const [name, setName] = useState(offer.config_name);
  const [preview, setPreview] = useState<KeepPreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState<Problem | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [kept, setKept] = useState<KeepOffer | null>(null);

  useLayoutEffect(() => {
    restoreRef.current = restoreFocus;
  }, [restoreFocus]);

  useLayoutEffect(() => {
    const root = rootRef.current;
    const html = document.documentElement;
    const overflow = html.style.overflow;
    html.style.overflow = "hidden";
    const hidden = Array.from(document.body.children).filter(
      (element): element is HTMLElement => element instanceof HTMLElement && element !== root && !element.inert
    );
    for (const element of hidden) element.inert = true;
    firstRef.current?.focus();
    return () => {
      const active = document.activeElement;
      const hadFocus = !active || active === document.body || (root?.contains(active) ?? false);
      for (const element of hidden) element.inert = false;
      html.style.overflow = overflow;
      if (hadFocus) queueMicrotask(() => restoreRef.current());
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if (event.key === "Escape") {
        event.preventDefault();
        return onClose();
      }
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

  // A new preview for each place or name chosen (and each "Review again");
  // only the latest request's answer is used. `then` is shown afterwards.
  const request = useRef(0);
  const load = (chosen: KeepPlace, chosenName: string, then: Problem | null = null) => {
    const mine = ++request.current;
    setPlace(chosen);
    setLoading(true);
    setPreview(null);
    setProblem(then);
    previewKeep(runId, offer, chosen, chosenName.trim())
      .then((shown) => mine === request.current && setPreview(shown))
      .catch((err: unknown) => {
        if (mine !== request.current) return;
        setProblem(problemOf(err, "Preparing the preview failed."));
        if (err instanceof KeepRequestError && err.status === 409) onStale();
      })
      .finally(() => mine === request.current && setLoading(false));
  };

  const save = () => {
    if (!preview || saving || loading) return;
    const asked = preview.needs_values;
    if (asked.some((need) => !(values[need.name] ?? "").trim())) {
      setProblem({ message: "Fill in every field.", code: null });
      return;
    }
    setSaving(true);
    setProblem(null);
    const typed = asked.length > 0 ? Object.fromEntries(asked.map((need) => [need.name, values[need.name]])) : null;
    keepServer(runId, preview, typed)
      .then((result) => {
        setValues({});
        setKept(result);
        onKept(result);
      })
      .catch((err: unknown) => {
        const found = problemOf(err, "Saving failed.");
        if (found.code === "keep.invalid_values") {
          // The held key ran out meanwhile: the preview now asks for it.
          load(preview.place, preview.config_name, found);
          return;
        }
        setProblem(found);
        if (err instanceof KeepRequestError && err.status === 409) onStale();
      })
      .finally(() => setSaving(false));
  };

  const nameChanged = () => {
    if (place !== null && name.trim() !== preview?.config_name) load(place, name);
  };

  return createPortal(
    <div ref={rootRef} className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label="Close"
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={HEADING_ID}
        data-testid="keep-server-dialog"
        className="relative flex h-full w-full max-w-[640px] flex-col border-l border-black/5 bg-surface shadow-[-8px_0_32px_rgba(26,26,46,.14)] dark:border-white/10 dark:bg-surface-dark"
      >
        <div className="flex items-start justify-between gap-space-3 border-b border-black/5 px-space-5 py-space-4 dark:border-white/10">
          <div className="min-w-0">
            <h2 id={HEADING_ID} className="break-words text-heading-sm font-bold text-text1 dark:text-text1-dark">
              Keep {offer.config_name} in your Claude Code config
            </h2>
            <p className="mt-space-1 break-words text-small text-text2 dark:text-text2-dark">
              Found online as <span className="font-mono">{offer.server}</span>. Future plans list it as one of your
              servers.
            </p>
          </div>
          <button type="button" onClick={onClose} className={`flex-shrink-0 ${SECONDARY_BUTTON}`}>
            Close
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-space-5 py-space-4 text-small text-text1 dark:text-text1-dark">
          {kept ? (
            <div data-testid="keep-result">
              <p role="status" className="font-semibold">
                {kept.message}
              </p>
              {kept.env_notes.length > 0 && (
                <ul className="mt-space-2 list-disc pl-space-4">
                  {kept.env_notes.map((note) => (
                    <li key={note}>{note}</li>
                  ))}
                </ul>
              )}
            </div>
          ) : (
            <>
              <fieldset>
                <legend className="font-semibold">Where to keep it</legend>
                {places.map((option, index) => (
                  <label key={option.place} className="mt-space-2 flex gap-space-2">
                    <input
                      ref={index === 0 ? firstRef : undefined}
                      type="radio"
                      name={`${id}-place`}
                      value={option.place}
                      checked={place === option.place}
                      onChange={() => load(option.place, name)}
                      aria-describedby={`${id}-${option.place}-note`}
                    />
                    <span>
                      <span className="font-semibold">{option.label}</span>
                      <span id={`${id}-${option.place}-note`} className="block text-text2 dark:text-text2-dark">
                        {option.note}
                      </span>
                    </span>
                  </label>
                ))}
              </fieldset>
              <label className="mt-space-3 block">
                <span className="font-semibold">Name in your config</span>
                <input
                  type="text"
                  value={name}
                  spellCheck={false}
                  onChange={(event) => setName(event.target.value)}
                  onBlur={nameChanged}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") nameChanged();
                  }}
                  className={`${FIELD} font-mono`}
                />
              </label>
              {loading && <p className="mt-space-3 text-text2 dark:text-text2-dark">Preparing the preview…</p>}
              {preview && (
                <div className="mt-space-4">
                  <p className="font-semibold">
                    What will be written to <span className="font-mono">{preview.file}</span>
                  </p>
                  <pre
                    data-testid="keep-preview"
                    tabIndex={0}
                    className="mt-space-1 max-h-72 overflow-auto rounded-md bg-bg px-space-3 py-space-2 font-mono text-label dark:bg-bg-dark"
                  >
                    {preview.preview}
                  </pre>
                  {preview.settings_preview && (
                    <>
                      <p className="mt-space-3 font-semibold">
                        And in <span className="font-mono">.claude/settings.local.json</span>, so Claude Code starts it
                      </p>
                      <pre
                        data-testid="keep-settings-preview"
                        tabIndex={0}
                        className="mt-space-1 max-h-40 overflow-auto rounded-md bg-bg px-space-3 py-space-2 font-mono text-label dark:bg-bg-dark"
                      >
                        {preview.settings_preview}
                      </pre>
                    </>
                  )}
                  {[...preview.env_notes, ...preview.warnings].length > 0 && (
                    <ul className="mt-space-3 list-disc pl-space-4 text-text2 dark:text-text2-dark">
                      {[...preview.env_notes, ...preview.warnings].map((note) => (
                        <li key={note}>{note}</li>
                      ))}
                    </ul>
                  )}
                  {[preview.sign_in_note, preview.method_note, preview.backup_note]
                    .filter((note): note is string => !!note)
                    .map((note) => (
                      <p key={note} data-testid="keep-note" className="mt-space-2 text-text2 dark:text-text2-dark">
                        {note}
                      </p>
                    ))}
                  {preview.needs_values.length > 0 && (
                    <div className="mt-space-3">
                      <p>
                        Keys are held for {preview.hold_minutes || holdMinutes} minutes after a run ends, and this one
                        no longer is. Enter it again to save it:
                      </p>
                      {preview.needs_values.map((need) => (
                        <label key={need.name} className="mt-space-2 block">
                          <span className="block font-mono">{need.name}</span>
                          {need.description && (
                            <span className="block text-text2 dark:text-text2-dark">{need.description}</span>
                          )}
                          <input
                            type="password"
                            autoComplete="off"
                            aria-label={need.name}
                            value={values[need.name] ?? ""}
                            onChange={(event) => setValues((all) => ({ ...all, [need.name]: event.target.value }))}
                            className={FIELD}
                          />
                        </label>
                      ))}
                    </div>
                  )}
                </div>
              )}
              {problem && (
                <div className="mt-space-3 flex flex-wrap items-center gap-space-3">
                  <p role="alert" data-testid="keep-error" className="text-status-failed dark:text-status-failed-dark">
                    {problem.message}
                  </p>
                  {problem.code === "keep.config_changed" && place !== null && (
                    <button type="button" onClick={() => load(place, name)} className={SECONDARY_BUTTON}>
                      Review again
                    </button>
                  )}
                </div>
              )}
            </>
          )}
        </div>
        {!kept && (
          <div className="flex justify-end gap-space-2 border-t border-black/5 px-space-5 py-space-4 dark:border-white/10">
            <button type="button" onClick={onClose} className={SECONDARY_BUTTON}>
              Cancel
            </button>
            <button type="button" aria-disabled={!preview || saving || loading} onClick={save} className={PRIMARY_BUTTON}>
              {saving ? "Saving…" : "Save"}
            </button>
          </div>
        )}
      </div>
    </div>,
    document.body
  );
}
