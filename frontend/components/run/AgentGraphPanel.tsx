"use client";

import { useEffect, useLayoutEffect, useRef } from "react";
import { createPortal } from "react-dom";

import AgentContextGraph from "@/components/task-list/AgentContextGraph";
import type { RunAgentView } from "@/lib/runs-api";
import StatusChip from "./StatusChip";
import { SECONDARY_BUTTON } from "./buttons";
import { agentTelemetry, isTiming, useNow } from "./telemetry";
import TelemetryLine from "./TelemetryLine";

const HEADING_ID = "agent-graph-panel-heading";
const FOCUSABLE_SELECTOR = 'button:not([disabled]), [href], input, [tabindex]:not([tabindex="-1"])';

interface AgentGraphPanelProps {
  agent: RunAgentView;
  /** The run's end once it has finished, else null (`runEndOf`). */
  runEnd?: number | null;
  /** Close, by the Close button, the backdrop or Escape. */
  onClose: () => void;
  /** Called as the panel goes, however it goes, if it had focus: put focus
   * back where it belongs. */
  restoreFocus: () => void;
  /** Read out politely, e.g. an agent that needs a decision (Story 3.7). */
  announcement?: string;
}

/**
 * One agent's own context graph, drawn, in a panel over the list (Story
 * 3.4b). Same dialog behaviour as the other drawers: focus starts on Close,
 * stays inside, and Escape closes it. Drawn over the whole page, which is
 * made inert and unscrollable meanwhile. Follows the run live.
 */
export default function AgentGraphPanel({
  agent,
  runEnd = null,
  onClose,
  restoreFocus,
  announcement = "",
}: AgentGraphPanelProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const restoreRef = useRef(restoreFocus);
  const telemetry = agentTelemetry(agent, useNow(isTiming(agent, runEnd)), runEnd);
  useLayoutEffect(() => {
    restoreRef.current = restoreFocus;
  }, [restoreFocus]);

  // A modal: the page behind can't be scrolled, reached or heard (its live
  // regions included) until the panel goes.
  useLayoutEffect(() => {
    const root = rootRef.current;
    const html = document.documentElement;
    const overflow = html.style.overflow;
    html.style.overflow = "hidden";
    const hidden = Array.from(document.body.children).filter(
      (element): element is HTMLElement => element instanceof HTMLElement && element !== root && !element.inert
    );
    for (const element of hidden) element.inert = true;
    closeRef.current?.focus();
    return () => {
      // Runs while the panel is still on the page, so focus can be checked.
      const active = document.activeElement;
      const hadFocus = !active || active === document.body || (root?.contains(active) ?? false);
      for (const element of hidden) element.inert = false;
      html.style.overflow = overflow;
      // After the rest of this update, so a row that went with it is gone.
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

  return createPortal(
    <div ref={rootRef} className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label="Close graph"
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={HEADING_ID}
        data-testid="agent-graph-panel"
        className="relative flex h-full w-full max-w-[1040px] flex-col border-l border-black/5 bg-surface shadow-[0_6px_24px_rgba(45,156,219,.10),-8px_0_32px_rgba(26,26,46,.14)] dark:border-white/10 dark:bg-surface-dark"
      >
        <div className="flex items-start justify-between gap-space-3 border-b border-black/5 px-space-5 py-space-4 dark:border-white/10">
          <div className="min-w-0">
            <h2 id={HEADING_ID} className="break-words text-heading-sm font-bold text-text1 dark:text-text1-dark">
              Context graph: {agent.agent_id}
            </h2>
            <div className="mt-space-1 flex flex-wrap items-center gap-space-2 text-small text-text2 dark:text-text2-dark">
              <StatusChip status={agent.status ?? "planned"} />
              <span className="min-w-0 break-words">{agent.responsibility}</span>
            </div>
            <TelemetryLine telemetry={telemetry} testId="panel-telemetry" />
          </div>
          <button ref={closeRef} type="button" onClick={onClose} className={`flex-shrink-0 ${SECONDARY_BUTTON}`}>
            Close
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-space-5 py-space-4">
          <AgentContextGraph
            agentId={agent.agent_id}
            nodes={agent.nodes}
            flightPath={agent.flight_path}
            tall
            progress={{
              status: agent.status,
              startedAt: agent.started_at,
              currentNode: agent.current_node,
              enteredNodes: agent.entered_nodes,
            }}
          />
        </div>
        <p aria-live="polite" className="sr-only">
          {announcement}
        </p>
      </div>
    </div>,
    document.body
  );
}
