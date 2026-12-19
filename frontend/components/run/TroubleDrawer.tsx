"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { cancelAgent, pushAgent, type RunAgentView } from "@/lib/runs-api";
import StatusChip from "./StatusChip";
import { SECONDARY_BUTTON } from "./buttons";
import { agentStats, isTiming, NONE_YET, useNow } from "./telemetry";

const HEADING_ID = "trouble-drawer-heading";
const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input, textarea, [tabindex]:not([tabindex="-1"])';

export const NO_REASONING_MESSAGE = "Reasoning isn't available for this model.";

const SECTION_LABEL = "mb-space-2 text-[11px] font-bold uppercase tracking-wide text-text2 dark:text-text2-dark";

const STAT_CARD =
  "flex-1 rounded-[14px] border border-[#EFE7DA] bg-bg px-[14px] py-[10px] dark:border-white/10 dark:bg-bg-dark";

const FOCUS_RING = "focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2";

interface TroubleDrawerProps {
  runId: string;
  agent: RunAgentView;
  /** Close, by the Close button, the backdrop or Escape. The agent stays in trouble. */
  onClose: () => void;
  /** Called as the drawer goes, however it goes, if it had focus: put focus
   * back where it belongs. */
  restoreFocus: () => void;
  /** The guidance typed so far, kept by the list so it survives a close. */
  guidance: string;
  onGuidanceChange: (guidance: string) => void;
  /** A push or cancel was saved: the drawer can go without waiting for the
   * live update. */
  onDecided: (kind: "push" | "cancel") => void;
  /** Read out politely, e.g. another agent that needs a decision. */
  announcement?: string;
}

type Pending = "push" | "cancel" | null;

/**
 * The decision on an agent in trouble (Story 3.7, `key-node-inspector.html`,
 * trouble framing): why it stopped, its tokens and time, Claude's reasoning,
 * and Push or Cancel. Right-docked over a dimmed page, which is inert while
 * it is open. Focus starts on the guidance field, stays inside, and Escape
 * closes it. It goes by itself once the agent is no longer in trouble.
 */
export default function TroubleDrawer({
  runId,
  agent,
  onClose,
  restoreFocus,
  guidance,
  onGuidanceChange,
  onDecided,
  announcement = "",
}: TroubleDrawerProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const guidanceRef = useRef<HTMLTextAreaElement>(null);
  const restoreRef = useRef(restoreFocus);
  const [pending, setPending] = useState<Pending>(null);
  const [error, setError] = useState<string | null>(null);
  // A new trouble (it went on and stopped again): nothing is pending.
  const troubleKey = `${agent.trouble_kind ?? ""}:${agent.trouble_reason ?? ""}`;
  const [shownTrouble, setShownTrouble] = useState(troubleKey);
  if (shownTrouble !== troubleKey) {
    setShownTrouble(troubleKey);
    setPending(null);
    setError(null);
  }
  const id = useId();
  const stats = agentStats(agent, useNow(isTiming(agent)));
  useLayoutEffect(() => {
    restoreRef.current = restoreFocus;
  }, [restoreFocus]);

  // A modal: the page behind can't be scrolled, reached or heard (its live
  // regions included) until the drawer goes.
  useLayoutEffect(() => {
    const root = rootRef.current;
    const html = document.documentElement;
    const overflow = html.style.overflow;
    html.style.overflow = "hidden";
    const hidden = Array.from(document.body.children).filter(
      (element): element is HTMLElement => element instanceof HTMLElement && element !== root && !element.inert
    );
    for (const element of hidden) element.inert = true;
    guidanceRef.current?.focus();
    return () => {
      // Runs while the drawer is still on the page, so focus can be checked.
      const active = document.activeElement;
      const hadFocus = !active || active === document.body || (root?.contains(active) ?? false);
      for (const element of hidden) element.inert = false;
      html.style.overflow = overflow;
      // After the rest of this update, so a button that went with it is gone.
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

  // Once saved, the drawer goes without waiting for the live update.
  const decide = (kind: Exclude<Pending, null>) => {
    if (pending) return;
    setPending(kind);
    setError(null);
    const request = kind === "push" ? pushAgent(runId, agent.agent_id, guidance) : cancelAgent(runId, agent.agent_id);
    request.then(() => onDecided(kind), (err: unknown) => {
      setPending(null);
      const fallback = kind === "push" ? "Pushing failed." : "Cancelling failed.";
      setError(`${kind === "push" ? "Not pushed." : "Not cancelled."} ${err instanceof Error ? err.message : fallback}`);
    });
  };

  const thinking = agent.thinking_available === false ? null : agent.thinking?.trim() || null;

  return createPortal(
    <div ref={rootRef} className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label="Close decision"
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={HEADING_ID}
        aria-describedby={`${id}-reason`}
        data-testid="trouble-drawer"
        className="relative flex h-full w-full max-w-[440px] flex-col border-l border-[#EFE7DA] bg-surface shadow-[0_6px_24px_rgba(45,156,219,.10),-8px_0_32px_rgba(26,26,46,.14)] dark:border-white/10 dark:bg-surface-dark"
      >
        <div className="border-b border-[#F1ECE0] px-space-5 pb-space-4 pt-space-5 dark:border-white/10">
          <div className="flex items-start justify-between gap-space-3">
            <div className="min-w-0">
              <h2 id={HEADING_ID} className="break-words text-[18px] font-bold text-text1 dark:text-text1-dark">
                {agent.agent_id}
              </h2>
              <p className="mt-[3px] break-words text-small text-text2 dark:text-text2-dark">{agent.responsibility}</p>
            </div>
            <button type="button" onClick={onClose} className={`flex-shrink-0 ${SECONDARY_BUTTON}`}>
              Close
            </button>
          </div>
          <div className="mt-space-3">
            <StatusChip status="trouble" />
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-space-5 py-space-5">
          <section aria-labelledby={`${id}-why`} className="mb-space-5">
            <h3 id={`${id}-why`} className={SECTION_LABEL}>
              Why it stopped
            </h3>
            <p id={`${id}-reason`} data-testid="trouble-reason" className="break-words text-small text-text1 dark:text-text1-dark">
              {agent.trouble_reason || "It needs your decision to go on."}
            </p>
          </section>

          <section aria-labelledby={`${id}-stats`} className="mb-space-5">
            <h3 id={`${id}-stats`} className={SECTION_LABEL}>
              Telemetry
            </h3>
            <dl data-testid="trouble-stats" className="flex gap-[10px]">
              <div className={STAT_CARD}>
                <dt className="text-[10.5px] uppercase tracking-wide text-text2 dark:text-text2-dark">Tokens used</dt>
                <dd className="mt-[2px] text-[16px] font-bold text-text1 dark:text-text1-dark">
                  {stats.tokens === NONE_YET ? <span aria-label="none yet">{NONE_YET}</span> : stats.tokens}
                </dd>
              </div>
              <div className={STAT_CARD}>
                <dt className="text-[10.5px] uppercase tracking-wide text-text2 dark:text-text2-dark">Time elapsed</dt>
                <dd className="mt-[2px] text-[16px] font-bold text-text1 dark:text-text1-dark">
                  {stats.time === NONE_YET ? <span aria-label="none yet">{NONE_YET}</span> : stats.time}
                </dd>
              </div>
            </dl>
          </section>

          <section aria-labelledby={`${id}-reasoning`} className="mb-space-5">
            <h3 id={`${id}-reasoning`} className={SECTION_LABEL}>
              Reasoning
            </h3>
            <div
              data-testid="trouble-reasoning"
              className="rounded-[14px] border border-l-[3px] border-[#EFE7DA] border-l-status-trouble bg-bg px-space-4 py-[14px] dark:border-white/10 dark:border-l-status-trouble-dark dark:bg-bg-dark"
            >
              <p className="mb-[7px] flex items-center gap-[6px] text-[11.5px] font-bold text-[#B8571D] dark:text-status-trouble-dark">
                <span aria-hidden className="h-[6px] w-[6px] rounded-full bg-status-trouble dark:bg-status-trouble-dark" />
                thinking
              </p>
              {thinking ? (
                <p
                  tabIndex={0}
                  className={`max-h-64 overflow-y-auto whitespace-pre-wrap break-words text-[13.5px] leading-relaxed text-text1 dark:text-text1-dark ${FOCUS_RING}`}
                >
                  {thinking}
                </p>
              ) : (
                <p className="text-[13.5px] leading-relaxed text-text2 dark:text-text2-dark">
                  {agent.thinking_available === false ? NO_REASONING_MESSAGE : "No reasoning was shared."}
                </p>
              )}
            </div>
          </section>

          <section aria-labelledby={`${id}-decision`} className="border-t border-[#F1ECE0] pt-[18px] dark:border-white/10">
            <h3 id={`${id}-decision`} className={SECTION_LABEL}>
              Decision needed
            </h3>
            <p className="mb-space-3 text-small leading-relaxed text-text2 dark:text-text2-dark">
              {agent.trouble_kind === "failure"
                ? "This agent's call to Claude stopped before it finished. Push to continue from what it had written, or cancel it."
                : "This agent paused rather than guess. Give it direction and it continues from what it has written, or cancel it."}
            </p>
            <label htmlFor={`${id}-guidance`} className="mb-space-1 block text-label font-semibold text-text1 dark:text-text1-dark">
              Guidance (optional)
            </label>
            <textarea
              ref={guidanceRef}
              id={`${id}-guidance`}
              value={guidance}
              onChange={(event) => onGuidanceChange(event.target.value)}
              maxLength={10000}
              rows={3}
              placeholder="Leave empty to let it continue as it was."
              className={`mb-[10px] w-full resize-none rounded-[14px] border-[1.5px] border-[#DDD6C4] bg-surface px-[14px] py-space-3 text-[13.5px] text-text1 placeholder:text-[#9C96A8] focus-visible:border-accent dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark ${FOCUS_RING}`}
            />
            <button
              type="button"
              aria-disabled={pending !== null}
              onClick={() => decide("push")}
              className={`mb-[10px] w-full rounded-[12px] bg-accent px-[18px] py-[11px] text-[13.5px] font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] aria-disabled:opacity-60 ${FOCUS_RING}`}
            >
              {pending === "push" ? "Pushing forward…" : "Push forward with this guidance"}
            </button>
            <div
              aria-hidden
              className="my-[10px] flex items-center gap-[10px] text-[11px] uppercase tracking-wide text-text2 before:h-px before:flex-1 before:bg-[#F1ECE0] after:h-px after:flex-1 after:bg-[#F1ECE0] dark:text-text2-dark dark:before:bg-white/10 dark:after:bg-white/10"
            >
              or
            </div>
            <button
              type="button"
              aria-disabled={pending !== null}
              onClick={() => decide("cancel")}
              className={`w-full rounded-[12px] border border-[#F0B79A] bg-surface px-[18px] py-[11px] text-[13.5px] font-semibold text-[#B8571D] hover:bg-status-trouble/8 aria-disabled:opacity-60 dark:border-status-trouble-dark/50 dark:bg-surface-dark dark:text-status-trouble-dark ${FOCUS_RING}`}
            >
              {pending === "cancel" ? "Cancelling…" : "Cancel this agent"}
            </button>
            {error && (
              <p role="alert" className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">
                {error}
              </p>
            )}
          </section>
        </div>
        <p aria-live="polite" className="sr-only">
          {announcement}
        </p>
      </div>
    </div>,
    document.body
  );
}
