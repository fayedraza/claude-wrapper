"use client";

import { type MouseEvent, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import {
  answerAgent,
  cancelAgent,
  giveSetup,
  pushAgent,
  stopWaitingAgent,
  type RunAgentView,
} from "@/lib/runs-api";
import StatusChip from "./StatusChip";
import { SECONDARY_BUTTON } from "./buttons";
import { agentStats, isTiming, NONE_YET, useNow } from "./telemetry";

const HEADING_ID = "agent-drawer-heading";
const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input, textarea, [tabindex]:not([tabindex="-1"])';

export const NO_REASONING_MESSAGE = "Reasoning isn't available for this model.";

export const NO_REASONING_YET = "No reasoning yet.";

export const EMPTY_ANSWER_MESSAGE = "Write an answer first.";

export const EMPTY_SETUP_MESSAGE = "Fill in every field, or continue without this server.";

export const EMPTY_REQUIRED_MESSAGE = "Fill in the required fields, or continue without this server.";

export const SIGN_IN_PENDING = "Getting the sign-in link…";

/** Story 4.3f: only this app's own sign-in link (on this machine) or an
 * https page is ever opened. */
export function safeLink(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (parsed.username || parsed.password) return null;
    if (parsed.protocol === "https:") return parsed.toString();
    if (parsed.protocol === "http:" && (parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1")) {
      return parsed.toString();
    }
  } catch {
    return null;
  }
  return null;
}

/** Story 4.3f: what a setup pause asks for, in words. */
function setupIntro(setup: NonNullable<RunAgentView["setup"]>): string {
  const title = setup.title || setup.server;
  if (setup.kind === "token") {
    return `${title} needs a personal token before this agent can use it. Create a ${title} token, then paste it here. It is sent to ${title} as "Authorization: Bearer …", is used for this run only, and is never sent to Claude.`;
  }
  if (setup.kind === "oauth-client" && setup.needs.length > 0) {
    return `${title} needs your own app before this agent can use it. Create a ${title} app, add the redirect URL below to it, then paste its client ID (and client secret, if it has one). They are used for this run only and never sent to Claude.`;
  }
  if (setup.kind === "oauth" || setup.kind === "oauth-client") {
    return `Sign in to ${title} so this agent can use it. The sign-in page opens in a new tab (the link works once); after you approve, come back here: the run continues by itself, or this drawer says what went wrong. Nothing from the sign-in is sent to Claude.`;
  }
  return "";
}

const SECTION_LABEL = "mb-space-2 text-[11px] font-bold uppercase tracking-wide text-text2 dark:text-text2-dark";

const STAT_CARD =
  "flex-1 rounded-[14px] border border-[#EFE7DA] bg-bg px-[14px] py-[10px] dark:border-white/10 dark:bg-bg-dark";

const FOCUS_RING = "focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2";

const FIELD = `w-full resize-none rounded-[14px] border-[1.5px] border-[#DDD6C4] bg-surface px-[14px] py-space-3 text-[13.5px] text-text1 placeholder:text-[#9C96A8] focus-visible:border-accent dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark ${FOCUS_RING}`;

const MAIN_BUTTON = `w-full rounded-[12px] bg-accent px-[18px] py-[11px] text-[13.5px] font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] aria-disabled:opacity-60 ${FOCUS_RING}`;

/** What the drawer shows, which follows the agent's status as it changes. */
export type Framing = "trouble" | "question" | "setup" | "reasoning";

export function framingOf(agent: RunAgentView): Framing {
  if (agent.status === "trouble") return "trouble";
  // Story 4.3a: waiting on a found MCP server's credentials, not a question.
  if (agent.status === "waiting_input" && agent.setup && !agent.question) return "setup";
  if (agent.status === "waiting_input") return "question";
  return "reasoning";
}

/** What was decided in the drawer and saved. */
export type Decision = "push" | "cancel" | "answer" | "stop" | "setup" | "skip";

// The reasoning block's accent, per framing.
const REASONING_ACCENT: Record<Framing, { rail: string; label: string; dot: string }> = {
  trouble: {
    rail: "border-l-status-trouble dark:border-l-status-trouble-dark",
    label: "text-[#B8571D] dark:text-status-trouble-dark",
    dot: "bg-status-trouble dark:bg-status-trouble-dark",
  },
  setup: {
    rail: "border-l-status-waiting-input dark:border-l-status-waiting-input-dark",
    label: "text-[#8A5A0F] dark:text-status-waiting-input-dark",
    dot: "bg-status-waiting-input dark:bg-status-waiting-input-dark",
  },
  question: {
    rail: "border-l-status-waiting-input dark:border-l-status-waiting-input-dark",
    label: "text-[#8A5A0F] dark:text-status-waiting-input-dark",
    dot: "bg-status-waiting-input dark:bg-status-waiting-input-dark",
  },
  reasoning: {
    rail: "border-l-status-executing dark:border-l-status-executing-dark",
    label: "text-[#1D6FA0] dark:text-status-executing-dark",
    dot: "bg-status-executing dark:bg-status-executing-dark",
  },
};

interface AgentDrawerProps {
  runId: string;
  agent: RunAgentView;
  /** The run's end once it has finished, else null (`runEndOf`), so a
   * finished run's agent stops ticking. */
  runEnd?: number | null;
  /** Close, by the Close button, the backdrop or Escape. The agent is unchanged. */
  onClose: () => void;
  /** Called as the drawer goes, however it goes, if it had focus: put focus
   * back where it belongs. */
  restoreFocus: () => void;
  /** The guidance or answer typed so far, for the current framing, kept by
   * the list so it survives a close. */
  draft: string;
  onDraftChange: (text: string) => void;
  /** A decision was saved: the drawer can go without waiting for the live
   * update. */
  onDecided: (decision: Decision) => void;
  /** Read out politely, e.g. another agent that needs a decision. */
  announcement?: string;
}

/**
 * One right-docked drawer for an agent (Stories 3.7 and 3.8), over a dimmed
 * page that is inert while it is open. Its framing follows the agent's
 * status, live:
 * - trouble (`key-node-inspector.html`): why it stopped, its figures, its
 *   reasoning, and Push or Cancel;
 * - question (`key-question-response.html`): its reasoning, its figures, the
 *   question, an answer field with Send, and a neutral Stop;
 * - reasoning, any other status: its reasoning and figures only.
 * Focus starts on the field (or Close), stays inside, and Escape closes it.
 */
export default function AgentDrawer({
  runId,
  agent,
  runEnd = null,
  onClose,
  restoreFocus,
  draft,
  onDraftChange,
  onDecided,
  announcement = "",
}: AgentDrawerProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const fieldRef = useRef<HTMLTextAreaElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const restoreRef = useRef(restoreFocus);
  const [pending, setPending] = useState<Decision | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Story 4.3a: the credentials typed, held only in this drawer (never in a
  // draft kept by the list) and cleared with each new pause.
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  // Story 4.3f: the redirect URL was copied.
  const [copied, setCopied] = useState(false);
  const firstSecretRef = useRef<HTMLInputElement>(null);
  const framing = framingOf(agent);
  // A new pause (it went on and stopped or asked again), or a new framing:
  // nothing is pending.
  // The number of pauses so far changes on every new pause, even one that
  // looks the same as the last (Story 4.3a: asking for a key again).
  const pauseKey = `${framing}:${agent.pauses?.length ?? 0}:${agent.trouble_kind ?? ""}:${agent.trouble_reason ?? ""}:${
    agent.question ?? ""
  }:${agent.setup ? `${agent.setup.server}:${agent.setup.kind ?? "keys"}:${agent.setup.needs.length}:${agent.setup.error ?? ""}` : ""}`;
  const [shownPause, setShownPause] = useState(pauseKey);
  if (shownPause !== pauseKey) {
    setShownPause(pauseKey);
    setPending(null);
    setError(null);
    setSecrets({});
    setCopied(false);
  }
  // The pause now shown, so a request sent for an earlier one can tell that
  // its result no longer applies.
  const currentPause = useRef(pauseKey);
  useLayoutEffect(() => {
    currentPause.current = pauseKey;
  }, [pauseKey]);
  const id = useId();
  const stats = agentStats(agent, useNow(isTiming(agent, runEnd)), runEnd);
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
    (fieldRef.current ?? firstSecretRef.current ?? closeRef.current)?.focus();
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

  // The framing changed while open: if the focused control went with it,
  // focus the new framing's field (or Close).
  const shownFraming = useRef(framing);
  useLayoutEffect(() => {
    if (shownFraming.current === framing) return;
    shownFraming.current = framing;
    if (!dialogRef.current?.contains(document.activeElement)) {
      (fieldRef.current ?? firstSecretRef.current ?? closeRef.current)?.focus();
    }
  }, [framing]);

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

  // Pressing Push or Send keeps focus in the field: on some systems the
  // first click otherwise only takes focus away (committing a highlighted
  // correction or prediction) and never reaches the button.
  const keepFieldFocus = (event: MouseEvent) => {
    if (document.activeElement === fieldRef.current) event.preventDefault();
  };

  // Once saved, the drawer goes without waiting for the live update.
  const decide = (decision: Decision) => {
    if (pending) return;
    // The field as it is now: a word still being composed or corrected by the
    // system (shown highlighted) may not have reached `draft` yet.
    const text = fieldRef.current?.value ?? draft;
    if (text !== draft) onDraftChange(text);
    if (decision === "answer" && !text.trim()) {
      setError(EMPTY_ANSWER_MESSAGE);
      fieldRef.current?.focus();
      return;
    }
    const setup = agent.setup;
    if (decision === "setup" && setup && setup.needs.some((need) => !need.optional && !(secrets[need.name] ?? "").trim())) {
      setError(setup.needs.some((need) => need.optional) ? EMPTY_REQUIRED_MESSAGE : EMPTY_SETUP_MESSAGE);
      firstSecretRef.current?.focus();
      return;
    }
    setPending(decision);
    setError(null);
    const sentFor = pauseKey;
    const request = {
      push: () => pushAgent(runId, agent.agent_id, text),
      cancel: () => cancelAgent(runId, agent.agent_id),
      answer: () => answerAgent(runId, agent.agent_id, text),
      // Only while it is still waiting: never a resumed agent.
      stop: () => stopWaitingAgent(runId, agent.agent_id),
      setup: () =>
        giveSetup(
          runId,
          agent.agent_id,
          setup?.server ?? "",
          setup?.scope ?? "",
          Object.fromEntries((setup?.needs ?? []).map((need) => [need.name, secrets[need.name] ?? ""]))
        ),
      skip: () => giveSetup(runId, agent.agent_id, setup?.server ?? "", setup?.scope ?? "", null),
    }[decision]();
    const failure = {
      push: ["Not pushed.", "Pushing failed."],
      cancel: ["Not cancelled.", "Cancelling failed."],
      answer: ["Not sent.", "Sending failed."],
      stop: ["Not stopped.", "Stopping failed."],
      setup: ["Not saved.", "Saving failed."],
      skip: ["Not saved.", "Saving failed."],
    }[decision];
    // A result for an earlier pause (it was answered, pushed or asked again
    // meanwhile) says nothing about the one shown now: ignore it.
    request.then(() => {
      // The values leave the page once sent.
      if (decision === "setup") setSecrets({});
      if (currentPause.current === sentFor) onDecided(decision);
    }, (err: unknown) => {
      if (currentPause.current !== sentFor) return;
      setPending(null);
      setError(`${failure[0]} ${err instanceof Error ? err.message : failure[1]}`);
    });
  };

  const thinking = agent.thinking_available === false ? null : agent.thinking?.trim() || null;
  const accent = REASONING_ACCENT[framing];
  const describedBy =
    framing === "trouble"
      ? `${id}-reason`
      : framing === "question"
        ? `${id}-question`
        : framing === "setup"
          ? `${id}-setup`
          : undefined;

  const errorLine = error && (
    <p role="alert" className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">
      {error}
    </p>
  );

  const reasoning = (
    <section aria-labelledby={`${id}-reasoning`} className="mb-space-5">
      <h3 id={`${id}-reasoning`} className={SECTION_LABEL}>
        Reasoning
      </h3>
      <div
        data-testid="trouble-reasoning"
        className={`rounded-[14px] border border-l-[3px] border-[#EFE7DA] bg-bg px-space-4 py-[14px] dark:border-white/10 dark:bg-bg-dark ${accent.rail}`}
      >
        <p className={`mb-[7px] flex items-center gap-[6px] text-[11.5px] font-bold ${accent.label}`}>
          <span aria-hidden className={`h-[6px] w-[6px] rounded-full ${accent.dot}`} />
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
            {agent.thinking_available === false
              ? NO_REASONING_MESSAGE
              : framing === "trouble"
                ? "No reasoning was shared."
                : NO_REASONING_YET}
          </p>
        )}
      </div>
    </section>
  );

  const telemetry = (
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
          <dt className="text-[10.5px] uppercase tracking-wide text-text2 dark:text-text2-dark">Time working</dt>
          <dd className="mt-[2px] text-[16px] font-bold text-text1 dark:text-text1-dark">
            {stats.time === NONE_YET ? <span aria-label="none yet">{NONE_YET}</span> : stats.time}
          </dd>
        </div>
        {stats.waited !== null && (
          <div className={STAT_CARD}>
            <dt className="text-[10.5px] uppercase tracking-wide text-text2 dark:text-text2-dark">Waiting for you</dt>
            <dd className="mt-[2px] text-[16px] font-bold text-text1 dark:text-text1-dark">{stats.waited}</dd>
          </div>
        )}
      </dl>
    </section>
  );

  return createPortal(
    <div ref={rootRef} className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label={framing === "reasoning" ? "Close reasoning" : "Close decision"}
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={HEADING_ID}
        aria-describedby={describedBy}
        data-testid="trouble-drawer"
        data-framing={framing}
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
            <button ref={closeRef} type="button" onClick={onClose} className={`flex-shrink-0 ${SECONDARY_BUTTON}`}>
              Close
            </button>
          </div>
          <div className="mt-space-3">
            <StatusChip status={agent.status ?? "planned"} />
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-space-5 py-space-5">
          {framing === "trouble" && (
            <>
              <section aria-labelledby={`${id}-why`} className="mb-space-5">
                <h3 id={`${id}-why`} className={SECTION_LABEL}>
                  Why it stopped
                </h3>
                <p id={`${id}-reason`} data-testid="trouble-reason" className="break-words text-small text-text1 dark:text-text1-dark">
                  {agent.trouble_reason || "It needs your decision to go on."}
                </p>
              </section>
              {telemetry}
              {reasoning}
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
                  ref={fieldRef}
                  id={`${id}-guidance`}
                  value={draft}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.nativeEvent.isComposing) {
                      event.preventDefault();
                      decide("push");
                    }
                  }}
                  onChange={(event) => onDraftChange(event.target.value)}
                  maxLength={10000}
                  rows={3}
                  placeholder="Leave empty to let it continue as it was."
                  className={`mb-[10px] ${FIELD}`}
                />
                <button
                  type="button"
                  aria-disabled={pending !== null}
                  onMouseDown={keepFieldFocus}
                  onClick={() => decide("push")}
                  className={`mb-[10px] ${MAIN_BUTTON}`}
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
                {errorLine}
              </section>
            </>
          )}

          {framing === "question" && (
            <>
              {reasoning}
              {telemetry}
              <section aria-labelledby={`${id}-question-label`} className="mb-space-5">
                <h3 id={`${id}-question-label`} className={SECTION_LABEL}>
                  Question
                </h3>
                <div data-testid="question-context" className="mb-space-3">
                  <p className="mb-[4px] text-[11px] font-bold uppercase tracking-wide text-text2 dark:text-text2-dark">
                    Context
                  </p>
                  {agent.question_context ? (
                    <p className="whitespace-pre-wrap break-words text-[13.5px] leading-relaxed text-text1 dark:text-text1-dark">
                      {agent.question_context}
                    </p>
                  ) : (
                    <p className="text-[13px] text-text2 dark:text-text2-dark">
                      The agent didn&apos;t write any context before asking. Its reasoning above may help.
                    </p>
                  )}
                </div>
                <div
                  data-testid="question-card"
                  className="rounded-[16px] border-[1.5px] border-status-waiting-input/45 bg-[#FFFBF3] px-[18px] py-space-4 dark:border-status-waiting-input-dark/45 dark:bg-bg-dark"
                >
                  <p className="mb-[9px] flex items-center gap-[7px] text-[11px] font-bold uppercase tracking-wide text-[#8A5A0F] dark:text-status-waiting-input-dark">
                    <span
                      aria-hidden
                      className="flex h-[16px] w-[16px] flex-shrink-0 items-center justify-center rounded-full bg-status-waiting-input text-[10.5px] font-extrabold text-white dark:bg-status-waiting-input-dark dark:text-text1"
                    >
                      ?
                    </span>
                    Blocked until you answer
                  </p>
                  <p
                    id={`${id}-question`}
                    data-testid="question-text"
                    className="break-words text-[14.5px] font-semibold leading-snug text-text1 dark:text-text1-dark"
                  >
                    {agent.question}
                  </p>
                </div>
              </section>
              <section aria-label="Reply" className="border-t border-[#F1ECE0] pt-[18px] dark:border-white/10">
                <p id={`${id}-hint`} className="mb-space-3 text-[13px] leading-relaxed text-text2 dark:text-text2-dark">
                  Answer the way you would in a terminal session. A short instruction is enough. The agent resumes as
                  soon as you send it. Press Cmd+Enter (Ctrl+Enter) to send.
                </p>
                <label
                  htmlFor={`${id}-answer`}
                  className="mb-[6px] flex items-center gap-[6px] text-[12px] font-semibold text-text2 dark:text-text2-dark"
                >
                  <span aria-hidden className="font-bold text-accent">
                    &gt;
                  </span>
                  Your answer
                </label>
                <textarea
                  ref={fieldRef}
                  id={`${id}-answer`}
                  value={draft}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.nativeEvent.isComposing) {
                      event.preventDefault();
                      decide("answer");
                    }
                  }}
                  onChange={(event) => {
                    onDraftChange(event.target.value);
                    if (error === EMPTY_ANSWER_MESSAGE) setError(null);
                  }}
                  aria-describedby={`${id}-hint`}
                  aria-required="true"
                  maxLength={10000}
                  rows={3}
                  placeholder="e.g. Use an HttpOnly cookie, no rotation policy for now."
                  className={`mb-space-3 min-h-[84px] ${FIELD}`}
                />
                <button
                  type="button"
                  aria-disabled={pending !== null}
                  aria-keyshortcuts="Meta+Enter Control+Enter"
                  onMouseDown={keepFieldFocus}
                  onClick={() => decide("answer")}
                  className={MAIN_BUTTON}
                >
                  {pending === "answer" ? "Sending…" : "Send"}
                </button>
                {errorLine}
                <div className="mt-[18px] flex items-center justify-between gap-space-3 border-t border-[#F1ECE0] pt-space-4 dark:border-white/10">
                  <span className="text-[12px] leading-normal text-text2 dark:text-text2-dark">
                    Not ready to answer? You can stop the agent instead.
                  </span>
                  <button
                    type="button"
                    aria-label={`${pending === "stop" ? "Stopping" : "Stop"} ${agent.agent_id}`}
                    aria-disabled={pending !== null}
                    onClick={() => decide("stop")}
                    className={`flex-shrink-0 rounded-[12px] border border-[#E4E1D8] bg-surface px-space-4 py-[9px] text-[13.5px] font-semibold text-text2 hover:bg-bg hover:text-text1 aria-disabled:opacity-60 dark:border-white/15 dark:bg-surface-dark dark:text-text2-dark ${FOCUS_RING}`}
                  >
                    {pending === "stop" ? "Stopping…" : "Stop"}
                  </button>
                </div>
              </section>
            </>
          )}

          {framing === "setup" && agent.setup && (
            <>
              <section aria-labelledby={`${id}-setup-label`} className="mb-space-5">
                <h3 id={`${id}-setup-label`} className={SECTION_LABEL}>
                  Server setup
                </h3>
                <div
                  data-testid="setup-card"
                  className="rounded-[16px] border-[1.5px] border-status-waiting-input/45 bg-[#FFFBF3] px-[18px] py-space-4 dark:border-status-waiting-input-dark/45 dark:bg-bg-dark"
                >
                  <p className="mb-[9px] text-[11px] font-bold uppercase tracking-wide text-[#8A5A0F] dark:text-status-waiting-input-dark">
                    Blocked until you set it up
                  </p>
                  {(agent.setup.kind ?? "keys") === "keys" ? (
                    <p id={`${id}-setup`} className="break-words text-[14px] leading-snug text-text1 dark:text-text1-dark">
                      <span className="font-mono text-[12.5px] font-semibold">{agent.setup.server}</span> needs{" "}
                      {agent.setup.needs.length === 1 ? "a credential" : "credentials"} before this agent can use it. Create{" "}
                      {agent.setup.needs.length === 1 ? "it" : "them"} with the provider
                      {agent.setup.website_url || agent.setup.repo_url ? " (see the links below)" : ""}, then paste{" "}
                      {agent.setup.needs.length === 1 ? "it" : "them"} here. It is used for this run only and never sent to
                      Claude.
                    </p>
                  ) : (
                    <p
                      id={`${id}-setup`}
                      data-testid="setup-intro"
                      className="break-words text-[14px] leading-snug text-text1 dark:text-text1-dark"
                    >
                      {setupIntro(agent.setup)}
                    </p>
                  )}
                  {(agent.setup.kind ?? "keys") === "keys" && (agent.setup.website_url || agent.setup.repo_url) && (
                    <ul className="mt-space-2 flex flex-col gap-[2px] text-[13px]">
                      {agent.setup.website_url && (
                        <li>
                          Website:{" "}
                          <a href={agent.setup.website_url} target="_blank" rel="noopener noreferrer" className={`break-all text-accent underline ${FOCUS_RING}`}>
                            {agent.setup.website_url}
                          </a>
                        </li>
                      )}
                      {agent.setup.repo_url && (
                        <li>
                          Repository:{" "}
                          <a href={agent.setup.repo_url} target="_blank" rel="noopener noreferrer" className={`break-all text-accent underline ${FOCUS_RING}`}>
                            {agent.setup.repo_url}
                          </a>
                        </li>
                      )}
                    </ul>
                  )}
                  {(agent.setup.kind ?? "keys") !== "keys" && (
                    <ul className="mt-space-2 flex flex-col gap-[2px] text-[13px]">
                      {agent.setup.kind === "token" && safeLink(agent.setup.docs_url) && (
                        <li>
                          Where to create it:{" "}
                          <a href={safeLink(agent.setup.docs_url) ?? undefined} target="_blank" rel="noopener noreferrer" className={`break-all text-accent underline ${FOCUS_RING}`}>
                            {agent.setup.docs_url}
                          </a>
                        </li>
                      )}
                      {safeLink(agent.setup.signup_url) && agent.setup.signup_url !== agent.setup.docs_url && (
                        <li data-testid="setup-signup">
                          No account? Sign up at{" "}
                          <a href={safeLink(agent.setup.signup_url) ?? undefined} target="_blank" rel="noopener noreferrer" className={`break-all text-accent underline ${FOCUS_RING}`}>
                            {agent.setup.signup_url}
                          </a>
                        </li>
                      )}
                    </ul>
                  )}
                  {agent.setup.kind === "oauth-client" && agent.setup.redirect_uri && (
                    <div data-testid="setup-redirect-uri" className="mt-space-3">
                      <p className="mb-[4px] text-[12.5px] font-semibold text-text1 dark:text-text1-dark">
                        Redirect URL to add to your app
                      </p>
                      <div className="flex items-center gap-space-2">
                        <code className="min-w-0 flex-1 break-all rounded-[8px] bg-bg px-space-2 py-[6px] font-mono text-[12px] text-text1 dark:bg-bg-dark dark:text-text1-dark">
                          {agent.setup.redirect_uri}
                        </code>
                        <button
                          type="button"
                          onClick={() => {
                            const uri = agent.setup?.redirect_uri ?? "";
                            navigator.clipboard?.writeText(uri).then(
                              () => setCopied(true),
                              () => setCopied(false)
                            );
                          }}
                          className={`flex-shrink-0 rounded-[10px] border border-[#E4E1D8] bg-surface px-space-3 py-[6px] text-[12.5px] font-semibold text-text1 hover:bg-bg dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark ${FOCUS_RING}`}
                        >
                          {copied ? "Copied" : "Copy"}
                        </button>
                      </div>
                    </div>
                  )}
                  {(agent.setup.kind === "oauth" || agent.setup.kind === "oauth-client") && agent.setup.needs.length === 0 && (
                    <div className="mt-space-3">
                      {safeLink(agent.setup.sign_in_url) ? (
                        <a
                          data-testid="setup-sign-in"
                          href={safeLink(agent.setup.sign_in_url) ?? undefined}
                          target="_blank"
                          rel="noopener noreferrer"
                          className={`inline-block rounded-[12px] bg-accent px-[18px] py-[11px] text-[13.5px] font-semibold text-white ${FOCUS_RING}`}
                        >
                          Sign in to {agent.setup.title || agent.setup.server}
                        </a>
                      ) : (
                        <p role="status" className="text-[13px] text-text2 dark:text-text2-dark">
                          {SIGN_IN_PENDING}
                        </p>
                      )}
                    </div>
                  )}
                  {agent.setup.error && (
                    <p data-testid="setup-error" className="mt-space-3 break-words text-small font-semibold text-status-trouble dark:text-status-trouble-dark">
                      {agent.setup.error}
                    </p>
                  )}
                </div>
              </section>
              <section aria-label="Credentials" className="border-t border-[#F1ECE0] pt-[18px] dark:border-white/10">
                {agent.setup.needs.length > 0 && (
                <form
                  onSubmit={(event) => {
                    event.preventDefault();
                    decide("setup");
                  }}
                >
                  {agent.setup.needs.map((need, index) => (
                    <div key={need.name} className="mb-space-3">
                      <label
                        htmlFor={`${id}-secret-${index}`}
                        className="mb-[4px] block font-mono text-[12.5px] font-semibold text-text1 dark:text-text1-dark"
                      >
                        {need.name}
                        {need.optional ? " (optional)" : ""}
                      </label>
                      {need.description && (
                        <p id={`${id}-secret-${index}-hint`} className="mb-[4px] text-[12.5px] text-text2 dark:text-text2-dark">
                          {need.description}
                        </p>
                      )}
                      <input
                        ref={index === 0 ? firstSecretRef : undefined}
                        id={`${id}-secret-${index}`}
                        type="password"
                        autoComplete="off"
                        spellCheck={false}
                        aria-required={need.optional ? "false" : "true"}
                        aria-describedby={need.description ? `${id}-secret-${index}-hint` : undefined}
                        value={secrets[need.name] ?? ""}
                        onChange={(event) => {
                          const value = event.target.value;
                          setSecrets((prev) => ({ ...prev, [need.name]: value }));
                          if (error === EMPTY_SETUP_MESSAGE) setError(null);
                        }}
                        maxLength={10000}
                        className={FIELD}
                      />
                    </div>
                  ))}
                  <button type="submit" aria-disabled={pending !== null} className={MAIN_BUTTON}>
                    {pending === "setup" ? "Continuing…" : "Continue"}
                  </button>
                </form>
                )}
                <button
                  type="button"
                  aria-disabled={pending !== null}
                  onClick={() => decide("skip")}
                  className={`mt-[10px] w-full rounded-[12px] border border-[#E4E1D8] bg-surface px-[18px] py-[11px] text-[13.5px] font-semibold text-text1 hover:bg-bg aria-disabled:opacity-60 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark ${FOCUS_RING}`}
                >
                  {pending === "skip" ? "Continuing…" : "Continue without this server"}
                </button>
                {errorLine}
                <div className="mt-[18px] flex items-center justify-between gap-space-3 border-t border-[#F1ECE0] pt-space-4 dark:border-white/10">
                  <span className="text-[12px] leading-normal text-text2 dark:text-text2-dark">
                    Don&apos;t want to go on? You can stop the agent instead.
                  </span>
                  <button
                    type="button"
                    aria-label={`${pending === "stop" ? "Stopping" : "Stop"} ${agent.agent_id}`}
                    aria-disabled={pending !== null}
                    onClick={() => decide("stop")}
                    className={`flex-shrink-0 rounded-[12px] border border-[#E4E1D8] bg-surface px-space-4 py-[9px] text-[13.5px] font-semibold text-text2 hover:bg-bg hover:text-text1 aria-disabled:opacity-60 dark:border-white/15 dark:bg-surface-dark dark:text-text2-dark ${FOCUS_RING}`}
                  >
                    {pending === "stop" ? "Stopping…" : "Stop"}
                  </button>
                </div>
              </section>
              {telemetry}
            </>
          )}

          {framing === "reasoning" && (
            <>
              {reasoning}
              {telemetry}
            </>
          )}
        </div>
        <p aria-live="polite" className="sr-only">
          {announcement}
        </p>
      </div>
    </div>,
    document.body
  );
}
