"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

import {
  applySettingsChange,
  getCurrentConfiguration,
  proposeSettingsChange,
  type ConfigSummaryItem as ConfigSummaryItemData,
  type SettingAction,
} from "@/lib/settings-api";
import { isAbortError } from "@/lib/api-fetch";
import { getAppSettings, saveAppSettings, type AppSettings } from "@/lib/app-settings-api";
import ConfigSummaryItem from "./ConfigSummaryItem";
import ProposedChangeCard, { type ProposedChangeStatus } from "./ProposedChangeCard";

interface CardState {
  id: string;
  action: SettingAction;
  status: ProposedChangeStatus;
  errorMessage?: string;
}

type RequestState =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "result"; userSummary: string };

// FR-3: "Currently configured" section state, independent of the propose/
// approve flow above -- a failure here must never block the rest of the
// drawer (I/O matrix: "Fetch fails -- error message shown; rest of drawer
// still works").
type CurrentConfigState =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "loaded"; items: ConfigSummaryItemData[] };

/** Story 4.3a: the "Search the MCP Registry" switch (on by default).
 * Story 4.4: and "Build custom servers" (on by default). Both are saved
 * together, so changing one never resets the other. */
type McpSettingsState =
  | { phase: "loading" }
  | { phase: "error"; message: string; settings: AppSettings | null }
  | { phase: "loaded"; settings: AppSettings; saving: boolean };

type SwitchKey = keyof AppSettings;

function withDefaults(settings: Partial<AppSettings>): AppSettings {
  return {
    registry_search: settings.registry_search ?? true,
    build_custom_servers: settings.build_custom_servers ?? true,
  };
}

function SettingSwitch({
  id,
  label,
  hint,
  on,
  disabled,
  onToggle,
}: {
  id: string;
  label: string;
  hint: ReactNode;
  on: boolean | null;
  disabled: boolean;
  onToggle: () => void;
}) {
  return (
    <div className="mt-space-3 first:mt-0">
      <div className="flex items-start justify-between gap-space-4">
        <div>
          <p id={`${id}-label`} className="text-small font-semibold text-text1 dark:text-text1-dark">
            {label}
          </p>
          <p id={`${id}-hint`} className="mt-[2px] text-small leading-relaxed text-text2 dark:text-text2-dark">
            {hint}
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={on === true}
          aria-labelledby={`${id}-label`}
          aria-describedby={`${id}-hint`}
          aria-disabled={on === null || disabled}
          onClick={onToggle}
          className={`relative mt-[2px] h-[24px] w-[42px] flex-shrink-0 rounded-full transition-colors aria-disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 ${
            on ? "bg-accent" : "bg-black/20 dark:bg-white/20"
          }`}
        >
          <span
            aria-hidden
            className={`absolute top-[3px] h-[18px] w-[18px] rounded-full bg-white shadow transition-all ${on ? "left-[21px]" : "left-[3px]"}`}
          />
        </button>
      </div>
      <p className="mt-space-1 text-label text-text2 dark:text-text2-dark">
        {on === null ? "Loading…" : on ? "On" : "Off"}
      </p>
    </div>
  );
}

/** Mounted only while the drawer is open, so each opening reads afresh. */
function McpSettings() {
  const [state, setState] = useState<McpSettingsState>({ phase: "loading" });

  useEffect(() => {
    const controller = new AbortController();
    getAppSettings(controller.signal)
      .then((settings) => setState({ phase: "loaded", settings: withDefaults(settings), saving: false }))
      .catch((error: unknown) => {
        if (isAbortError(error) || controller.signal.aborted) return;
        setState({ phase: "error", message: error instanceof Error ? error.message : "Loading failed.", settings: null });
      });
    return () => controller.abort();
  }, []);

  const settings = state.phase === "loading" ? null : state.settings;
  const saving = state.phase === "loaded" && state.saving;

  async function toggle(key: SwitchKey) {
    if (settings === null || saving) return;
    const next = { ...settings, [key]: !settings[key] };
    setState({ phase: "loaded", settings: next, saving: true });
    try {
      const saved = await saveAppSettings(next);
      setState({ phase: "loaded", settings: withDefaults(saved), saving: false });
    } catch (error) {
      setState({ phase: "error", message: error instanceof Error ? error.message : "Saving failed.", settings });
    }
  }

  return (
    <div className="mt-space-6 border-t border-black/5 pt-space-5 dark:border-white/10">
      <p className="mb-space-2 text-label font-bold uppercase tracking-wide text-text2 dark:text-text2-dark">MCP servers</p>
      <SettingSwitch
        id="registry-search"
        label="Search the MCP Registry"
        hint={
          <>
            When none of your own servers fits a task, planning searches the public MCP Registry for companies&apos;
            own servers. Only short service names are sent, never your task, files or code. The app&apos;s built-in
            list of official servers is used either way, and community servers are never offered.
          </>
        }
        on={settings ? settings.registry_search : null}
        disabled={saving}
        onToggle={() => void toggle("registry_search")}
      />
      <SettingSwitch
        id="build-custom-servers"
        label="Build custom servers"
        hint={
          <>
            When a service has no official MCP server, or one of yours lacks a needed tool, planning asks Claude for a
            tool spec for the service&apos;s API (only short service and tool words are sent) and runs it with a fixed
            FastMCP server that ships with this app. Claude writes no code. You approve each one in Pre-Flight.
          </>
        }
        on={settings ? settings.build_custom_servers : null}
        disabled={saving}
        onToggle={() => void toggle("build_custom_servers")}
      />
      {state.phase === "error" && (
        <p role="alert" className="mt-space-1 text-small text-status-failed dark:text-status-failed-dark">
          {state.message}
        </p>
      )}
    </div>
  );
}

interface SettingsDrawerProps {
  open: boolean;
  onClose: () => void;
}

const DIALOG_HEADING_ID = "settings-drawer-heading";
const FOCUSABLE_SELECTOR = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

/** Settings drawer (FR-1/FR-2): natural-language request box + proposed-change card list + approval gate. */
export default function SettingsDrawer({ open, onClose }: SettingsDrawerProps) {
  const [requestText, setRequestText] = useState("");
  const [requestState, setRequestState] = useState<RequestState>({ phase: "idle" });
  const [cards, setCards] = useState<CardState[]>([]);
  const [currentConfigState, setCurrentConfigState] = useState<CurrentConfigState>({ phase: "idle" });

  const dialogRef = useRef<HTMLDivElement>(null);
  const previouslyFocusedRef = useRef<HTMLElement | null>(null);
  // Guards against out-of-order responses: loadCurrentConfiguration() can be
  // triggered twice in quick succession (rapid close/reopen, or approving
  // multiple cards back to back) -- only the response matching the latest
  // call's token is allowed to write state, so a slower, older request can
  // never clobber a newer one that already resolved.
  const currentConfigRequestIdRef = useRef(0);
  // The in-flight propose request, if any -- aborted on close and on
  // resubmit so a late LLM response can never repopulate a closed (or
  // superseded) drawer. Propose writes nothing, so aborting it is safe;
  // writes (apply) are never aborted, only timed out.
  const proposeAbortRef = useRef<AbortController | null>(null);

  // Abort any in-flight propose if the drawer unmounts entirely.
  useEffect(() => () => proposeAbortRef.current?.abort(), []);

  // Abort the in-flight propose whenever the drawer closes, however it was
  // closed (Close button, Escape, backdrop, or page.tsx opening the other
  // drawer). handleSubmit's catch resets the request state to idle when its
  // controller is still the current one (i.e. aborted by close, not by a
  // resubmit), so the drawer never reopens stuck in "Thinking…".
  useEffect(() => {
    if (!open) proposeAbortRef.current?.abort();
  }, [open]);

  // Docked slide-over drawer over a dimmed backdrop (DESIGN.md) -- Escape closes it (matching the
  // rest of the drawer family) and Tab is trapped inside the dialog while it's open.
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        // Duplicates handleClose()'s body rather than calling it directly --
        // referencing a component-scoped function from inside this effect
        // would need it in the dependency array, which (since it's
        // recreated every render) would re-subscribe the listener on every
        // render instead of only when `open`/`onClose` change.
        setRequestText("");
        setRequestState({ phase: "idle" });
        setCards([]);
        onClose();
        return;
      }
      if (event.key !== "Tab") return;

      const dialog = dialogRef.current;
      if (!dialog) return;
      const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];

      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  // Move focus into the dialog on open, and restore it to whatever triggered
  // the drawer on close (accessibility floor: full keyboard navigation).
  useEffect(() => {
    if (open) {
      previouslyFocusedRef.current = document.activeElement as HTMLElement | null;
      const frame = window.requestAnimationFrame(() => {
        dialogRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)?.focus();
      });
      return () => window.cancelAnimationFrame(frame);
    }
    previouslyFocusedRef.current?.focus();
    previouslyFocusedRef.current = null;
  }, [open]);

  // FR-3: fetch the "Currently configured" summary each time the drawer opens
  // (I/O matrix: no stale snapshot carried across opens).
  useEffect(() => {
    if (!open) return;
    void loadCurrentConfiguration();
  }, [open]);

  if (!open) return null;

  function handleClose() {
    // The drawer stays mounted across close/reopen (page.tsx toggles
    // `open`, not whether this component exists), so its state otherwise
    // survives closing -- clear the propose/approve flow (request text,
    // LLM response, cards) here so reopening starts fresh instead of
    // showing a stale result from a previous visit. "Currently configured"
    // is untouched -- it always refetches live truth on open regardless.
    // An in-flight propose is aborted by the effect on `open` above.
    setRequestText("");
    setRequestState({ phase: "idle" });
    setCards([]);
    onClose();
  }

  async function loadCurrentConfiguration() {
    const requestId = ++currentConfigRequestIdRef.current;
    // Only blank the section to "Loading…" for the first fetch -- a refresh
    // (e.g. after Approve & Apply) keeps the previous items visible instead
    // of flashing empty, since they're still valid until this resolves.
    setCurrentConfigState((prev) => (prev.phase === "loaded" ? prev : { phase: "loading" }));
    try {
      const result = await getCurrentConfiguration();
      if (requestId !== currentConfigRequestIdRef.current) return; // a newer request already landed
      setCurrentConfigState({ phase: "loaded", items: result.items });
    } catch (error) {
      if (requestId !== currentConfigRequestIdRef.current) return; // a newer request already landed
      setCurrentConfigState({
        phase: "error",
        message: error instanceof Error ? error.message : "Failed to load current configuration.",
      });
    }
  }

  async function handleSubmit() {
    const trimmed = requestText.trim();
    if (!trimmed) return;

    proposeAbortRef.current?.abort();
    const controller = new AbortController();
    proposeAbortRef.current = controller;

    setRequestState({ phase: "loading" });
    setCards([]);
    try {
      const output = await proposeSettingsChange(trimmed, controller.signal);
      if (controller.signal.aborted) {
        if (proposeAbortRef.current === controller) setRequestState({ phase: "idle" }); // closed
        return; // closed or superseded
      }
      setRequestState({ phase: "result", userSummary: output.user_summary });
      setCards(
        output.updates.map((action) => ({
          id: crypto.randomUUID(),
          action,
          status: "pending",
        }))
      );
    } catch (error) {
      if (isAbortError(error) || controller.signal.aborted) {
        // Closed (this is still the current request): back to idle so a
        // reopen isn't stuck loading. Superseded by a resubmit: ignore.
        if (proposeAbortRef.current === controller) setRequestState({ phase: "idle" });
        return;
      }
      setRequestState({ phase: "error", message: error instanceof Error ? error.message : "Something went wrong." });
    }
  }

  // Cards are identified by a stable id, not array position -- rejecting one card
  // shrinks the array, and an approve already in flight for a different card must
  // still land on the right element when its promise resolves.
  function updateCard(id: string, patch: Partial<CardState>) {
    setCards((prev) => prev.map((card) => (card.id === id ? { ...card, ...patch } : card)));
  }

  function handleReject(id: string) {
    // FR-2: rejecting touches no files -- there is no backend call at all, the card is just discarded.
    setCards((prev) => prev.filter((card) => card.id !== id));
  }

  async function handleApprove(id: string) {
    const card = cards.find((c) => c.id === id);
    if (!card) return;

    updateCard(id, { status: "applying", errorMessage: undefined });
    try {
      await applySettingsChange(card.action);
      updateCard(id, { status: "applied" });
      // FR-3: reflect the applied change in "Currently configured" without
      // requiring the drawer to be closed and reopened.
      void loadCurrentConfiguration();
    } catch (error) {
      updateCard(id, {
        status: "error",
        errorMessage: error instanceof Error ? error.message : "Failed to apply this change.",
      });
    }
  }

  const hasSubmittedAnything = requestState.phase !== "idle";
  const showEmptyState = requestState.phase === "result" && cards.length === 0;

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label="Close settings"
        onClick={handleClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />

      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={DIALOG_HEADING_ID}
        className="relative flex h-full w-full max-w-[520px] flex-col border-l border-black/5 bg-surface shadow-[0_6px_24px_rgba(45,156,219,.10),-8px_0_32px_rgba(26,26,46,.14)] dark:border-white/10 dark:bg-surface-dark"
      >
        <div className="border-b border-black/5 px-space-5 py-space-5 dark:border-white/10">
          <div className="flex items-start justify-between gap-space-3">
            <div>
              <h1 id={DIALOG_HEADING_ID} className="text-heading-sm font-bold text-text1 dark:text-text1-dark">
                Settings
              </h1>
              <p className="text-small text-text2 dark:text-text2-dark">Project rules &amp; configuration</p>
            </div>
            <button
              type="button"
              aria-label="Close settings"
              onClick={handleClose}
              className="flex h-[30px] w-[30px] flex-shrink-0 items-center justify-center rounded-sm border border-black/10 bg-bg text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text2-dark"
            >
              &times;
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-space-5 py-space-5">
          <p className="mb-space-2 text-label font-bold uppercase tracking-wide text-text2 dark:text-text2-dark">
            Add a rule or preference
          </p>
          <p className="mb-space-3 text-small leading-relaxed text-text2 dark:text-text2-dark">
            Describe it in plain language. Claude Wrapper figures out which{" "}
            <code className="rounded-[5px] bg-accent/10 px-[5px] py-[1px] font-mono text-[0.93em] text-text1 dark:text-text1-dark">
              .claude/
            </code>{" "}
            file it belongs in and shows you the exact change before writing anything.
          </p>

          <textarea
            value={requestText}
            onChange={(event) => setRequestText(event.target.value)}
            rows={3}
            placeholder="e.g. always use pytest, never commit .env files"
            className="w-full rounded-md border-[1.5px] border-black/10 bg-bg px-space-3 py-space-3 font-sans text-small text-text1 focus-visible:border-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text1-dark"
          />

          <button
            type="button"
            onClick={handleSubmit}
            disabled={requestState.phase === "loading" || !requestText.trim()}
            className="mt-space-3 rounded-sm bg-accent px-space-4 py-space-2 text-small font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] transition-transform active:scale-[0.98] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50"
          >
            {requestState.phase === "loading" ? "Thinking…" : "Submit request"}
          </button>

          {requestState.phase === "error" && (
            <p role="alert" className="mt-space-3 text-small text-status-failed dark:text-status-failed-dark">
              {requestState.message}
            </p>
          )}

          {requestState.phase === "result" && cards.length > 0 && (
            <span className="mt-space-4 inline-flex items-center gap-space-2 rounded-full border border-[rgba(245,166,35,.40)] bg-[rgba(245,166,35,.15)] px-space-3 py-[4px] text-label font-bold text-[#92600C]">
              <span className="h-[7px] w-[7px] rounded-full bg-[#F5A623]" />
              Proposal ready — not yet applied
            </span>
          )}

          {requestState.phase === "result" && (
            <p className="mt-space-3 text-small leading-relaxed text-text1 dark:text-text1-dark">
              {requestState.userSummary}
            </p>
          )}

          {showEmptyState && (
            <p className="mt-space-2 text-small leading-relaxed text-text2 dark:text-text2-dark">
              Nothing to change — try describing a specific rule, permission, or persona.
            </p>
          )}

          {cards.length > 0 && (
            <div className="mt-space-4 flex flex-col gap-space-3">
              {cards.map((card) => (
                <ProposedChangeCard
                  key={card.id}
                  action={card.action}
                  status={card.status}
                  errorMessage={card.errorMessage}
                  onApprove={() => handleApprove(card.id)}
                  onReject={() => handleReject(card.id)}
                />
              ))}
            </div>
          )}

          {!hasSubmittedAnything && (
            <p className="mt-space-5 text-small text-text2 dark:text-text2-dark">
              Nothing submitted yet — describe a rule or preference above to get started.
            </p>
          )}

          <McpSettings />

          <div className="mt-space-6 border-t border-black/5 pt-space-5 dark:border-white/10">
            <p className="mb-space-2 text-label font-bold uppercase tracking-wide text-text2 dark:text-text2-dark">
              Currently configured
            </p>

            {currentConfigState.phase === "loading" && (
              <p className="text-small text-text2 dark:text-text2-dark">Loading…</p>
            )}

            {currentConfigState.phase === "error" && (
              <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
                {currentConfigState.message}
              </p>
            )}

            {currentConfigState.phase === "loaded" && currentConfigState.items.length === 0 && (
              <p className="text-small leading-relaxed text-text2 dark:text-text2-dark">
                Nothing configured yet — rules, agent personas, and permission grants will show up here.
              </p>
            )}

            {currentConfigState.phase === "loaded" && currentConfigState.items.length > 0 && (
              <div className="flex flex-col gap-space-2">
                {currentConfigState.items.map((item, index) => (
                  <ConfigSummaryItem key={`${item.kind}-${item.path}-${index}`} item={item} />
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
