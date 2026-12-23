"use client";

import Link from "next/link";
import dynamic from "next/dynamic";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";

import AgentContextGraph from "@/components/task-list/AgentContextGraph";
import type { PlannedBlueprint } from "@/lib/meta-planner-api";
import {
  activeCalls,
  callingText,
  revokedKeys,
  serversInUse,
  serversText as serversLine,
  toolCounts,
} from "@/lib/tool-activity";
import {
  isRunFinished,
  runHref,
  stopAgent,
  stopRun,
  TERMINAL_STATUSES,
  type RunAgentView,
  type RunViewMode,
  type ToolCallRecord,
} from "@/lib/runs-api";
import AgentGraphPanel from "./AgentGraphPanel";
import { KeepOfferLine, useKeepOffers } from "./KeepOffers";
import KeepServerDialog from "./KeepServerDialog";
import ResumePanel from "./ResumePanel";
import RunServers, { ServerNames } from "./RunServers";
import SavePanel from "./SavePanel";
import TaskTypeLabel from "./TaskTypeLabel";
import { agentTelemetry, isRunTiming, isTiming, runEndOf, runTelemetry, useNow } from "./telemetry";
import TelemetryLine from "./TelemetryLine";
import AgentDrawer, { type Decision } from "./AgentDrawer";
import { useRun } from "./useRun";
import StatusChip, { STATUS_STYLES, type RowStatus } from "./StatusChip";

// Loaded only when the canvas is opened: it brings in the drawing library.
const RunCanvas = dynamic(() => import("@/components/canvas/RunCanvas"), {
  ssr: false,
  loading: () => <p className="mt-space-3 text-small text-text2 dark:text-text2-dark">Drawing the canvas…</p>,
});

/** Status notes under a row; telemetry has its own line. */

/** Story 4.3f: what a setup pause waits on, in a few words. */
function setupNeed(setup: NonNullable<RunAgentView["setup"]>): string {
  const title = setup.title || setup.server;
  if (setup.kind === "token") return `${title} needs a token from you`;
  if (setup.kind === "oauth-client" && setup.needs.length > 0) return `${title} needs your app's client ID`;
  if (setup.kind === "oauth" || setup.kind === "oauth-client") return `sign in to ${title}`;
  return `${setup.server} needs a key from you`;
}

function agentMeta(agent: RunAgentView): string[] {
  const meta: string[] = [];
  if (agent.status === "completed" || agent.status === "failed") meta.push("Finished, nothing to stop");
  return meta;
}

/** The first line of a reply with any text, without Markdown markers.
 * Code fence lines ("```json") say nothing about the reply, so skip them. */
function firstLine(text: string): string {
  const line = text.split("\n").find((l) => /[\p{L}\p{N}]/u.test(l) && !/^\s*(```|~~~)/.test(l)) ?? "";
  return line.replace(/^\s*((#{1,6}|>|[-*+])\s+)+/, "").replace(/\*\*|`/g, "").trim();
}

/** One line saying what this agent is doing, or did. */
function summaryLine(agent: RunAgentView): string {
  switch (agent.status) {
    case null:
      return agent.depends_on.length > 0
        ? `After ${agent.depends_on.join(", ")}: ${agent.responsibility}`
        : `Up next: ${agent.responsibility}`;
    case "completed":
      return firstLine(agent.result ?? "") || "Finished.";
    case "failed":
      return agent.error ?? "Stopped with an error.";
    case "cancelled":
      return agent.error ?? "Not run.";
    case "waiting_input":
      // Story 4.3a: waiting on a found MCP server's credentials.
      if (agent.setup && !agent.question) return `Needs setup: ${setupNeed(agent.setup)}`;
      return `Blocked on a decision: ${agent.question || agent.responsibility}`;
    case "trouble":
      return `Needs your decision: ${agent.trouble_reason || agent.responsibility}`;
    default:
      return `Working on: ${agent.responsibility}`;
  }
}

/** Where the drawer keeps what is typed for an agent: guidance for trouble,
 * an answer for a question. */
function draftKey(agent: RunAgentView): string {
  return `${agent.status === "waiting_input" ? "answer" : "guidance"}:${agent.agent_id}`;
}

const ROW_BUTTON =
  "rounded-sm border border-black/10 bg-bg px-space-3 py-[5px] text-label font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text1-dark";

const STOP_BUTTON =
  "rounded-sm border border-status-failed/40 bg-surface px-space-3 py-[5px] text-label font-semibold text-[#B03A2E] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 aria-disabled:opacity-60 dark:border-status-failed-dark/50 dark:bg-bg-dark dark:text-status-failed-dark";

/** State of one Stop button. It stays "stopping" after the request succeeds,
 * until the live update removes the button. */
function useStop(stop: () => Promise<void>) {
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const press = () => {
    if (stopping) return;
    setStopping(true);
    setError(null);
    stop().catch((err: unknown) => {
      setStopping(false);
      setError(err instanceof Error ? err.message : "Stopping failed.");
    });
  };
  return { stopping, error, press };
}

const TEXT_LINK =
  "font-semibold text-[#1D6FA0] underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-status-executing-dark";

interface StopButtonProps {
  stopping: boolean;
  onPress: () => void;
  label?: string;
  /** Takes keyboard focus if the button disappears while focused. */
  focusAfter: RefObject<HTMLElement | null>;
  children: string;
}

/** Present only while there is something to stop. It goes away as soon as
 * there isn't, pressed or not, which would otherwise drop keyboard focus to
 * the top of the page. */
function StopButton({ stopping, onPress, label, focusAfter, children }: StopButtonProps) {
  const ref = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const button = ref.current;
    const target = focusAfter.current;
    return () => {
      // Runs just before the button leaves the page, while it still has focus.
      if (document.activeElement === button) target?.focus();
    };
  }, [focusAfter]);
  return (
    <button ref={ref} type="button" aria-label={label} aria-disabled={stopping} onClick={onPress} className={STOP_BUTTON}>
      {children}
    </button>
  );
}

interface RunAgentRowProps {
  runId: string;
  agent: RunAgentView;
  /** The run's end once it has finished, else null (`runEndOf`). */
  runEnd: number | null;
  /** In the list: open this agent's drawn context graph in a panel, given
   * the button to return focus to. Without it, the row is the canvas's
   * detail panel and shows the agent's context itself. */
  onViewGraph?: (button: HTMLButtonElement) => void;
  /** Open this agent's drawer (Stories 3.7 and 3.8), given the button to
   * return focus to. Its framing follows the agent's status. */
  onOpenDrawer?: (button: HTMLButtonElement) => void;
  /** The backend's clock minus this browser's, in ms (`useRun`). */
  clockOffset?: number;
  /** Story 4.2: the servers revoked during the run. */
  revoked?: ReadonlySet<string>;
}

const NO_REVOKED: ReadonlySet<string> = new Set();

// `key-task-list.html`: a live card that needs a decision gets a soft ring,
// trouble orange or, for a question, amber.
const TROUBLE_RING = "shadow-[0_2px_8px_rgba(0,0,0,.05),0_0_0_2px_rgba(255,140,66,.30)]";
const QUESTION_RING = "shadow-[0_2px_8px_rgba(0,0,0,.05),0_0_0_2px_rgba(245,166,35,.32)]";

/** One recorded tool call, as plain text. */
function toolCallText(call: ToolCallRecord): string {
  const name = call.server ? `${call.server}/${call.tool}` : call.tool;
  const changes = call.can_make_changes ? " (can make changes)" : "";
  return `${name}${changes}: ${call.outcome}, ${call.duration_seconds.toFixed(1)} s. Input: ${call.input_summary}. Result: ${call.result_summary}`;
}

/** Story 4.1b: the agent's MCP tool calls -- those run and those refused,
 * apart -- and its server problems, as plain text (the live view comes
 * later). */
function AgentToolActivity({ agent }: { agent: RunAgentView }) {
  const calls = agent.tool_calls ?? [];
  const ran = calls.filter((call) => call.outcome !== "refused");
  const refused = calls.filter((call) => call.outcome === "refused");
  const problems = agent.server_problems ?? [];
  if (calls.length === 0 && problems.length === 0) return null;
  const sections: { label: string; items: string[] }[] = [
    { label: "MCP server problems", items: problems },
    { label: `Tool calls (${ran.length})`, items: ran.map(toolCallText) },
    { label: `Tool calls refused, not run (${refused.length})`, items: refused.map(toolCallText) },
  ];
  return (
    <div className="mb-space-2 break-words text-small text-text1 dark:text-text1-dark">
      {sections
        .filter((section) => section.items.length > 0)
        .map((section) => (
          <div key={section.label} className="mb-space-2">
            <p>{section.label}:</p>
            <ul aria-label={`${section.label.replace(/ \(\d+\)$/, "")} of ${agent.agent_id}`} className="list-disc pl-space-4">
              {section.items.map((item, index) => (
                <li key={`${index}-${item}`}>{item}</li>
              ))}
            </ul>
          </div>
        ))}
    </div>
  );
}

/** Story 4.1c: the tool call it is making now (live), how many it has made
 * and its server problems, as text on the row. Not a live region: nothing
 * here is announced as it changes. */
function AgentToolLine({
  agent,
  clockOffset,
  revoked,
}: {
  agent: RunAgentView;
  clockOffset: number;
  revoked: ReadonlySet<string>;
}) {
  const calls = activeCalls(agent);
  const now = useNow(calls.length > 0) + clockOffset;
  const parts = [callingText(calls, now), ...toolCounts(agent)].filter((part): part is string => part !== null);
  // Story 4.5: each server it uses, labelled existing or custom. Story
  // 4.2: a revoked one crossed out, and saying so.
  const serversText = serversLine(agent, revoked);
  if (parts.length === 0 && !serversText) return null;
  const text = parts.join(" · ");
  return (
    <>
      {serversText && (
        <p data-testid="agent-servers" title={serversText} className="mt-space-1 truncate text-label text-text2 dark:text-text2-dark">
          MCP: <ServerNames servers={serversInUse(agent, revoked)} />
        </p>
      )}
      {parts.length > 0 && (
        <p data-testid="agent-tools" title={text} className="mt-space-1 truncate text-label text-text2 dark:text-text2-dark">
          {text}
        </p>
      )}
    </>
  );
}

function RunAgentRow({
  runId,
  agent,
  runEnd,
  onViewGraph,
  onOpenDrawer,
  clockOffset = 0,
  revoked = NO_REVOKED,
}: RunAgentRowProps) {
  const [resultOpen, setResultOpen] = useState(false);
  // Always open on the canvas, which is where its details are shown.
  const [detailsOpen, setDetailsOpen] = useState(!onViewGraph);
  const id = useId();
  const status: RowStatus = agent.status ?? "planned";
  const planned = agent.status === null;
  const inTrouble = agent.status === "trouble";
  const asking = agent.status === "waiting_input";
  const stopped = agent.status === "failed" || agent.status === "cancelled";
  const summary = summaryLine(agent);
  const meta = agentMeta(agent);
  const telemetry = agentTelemetry(agent, useNow(isTiming(agent, runEnd)), runEnd);
  const finished = agent.status !== null && TERMINAL_STATUSES.has(agent.status);
  const stop = useStop(() => stopAgent(runId, agent.agent_id));
  const graphButtonRef = useRef<HTMLButtonElement>(null);
  const nameRef = useRef<HTMLSpanElement>(null);
  return (
    <li
      data-testid={`run-agent-${agent.agent_id}`}
      data-status={status}
      className={
        planned
          ? "flex gap-space-4 rounded-[18px] border-[1.5px] border-dashed border-[#D9D2C0] bg-surface px-space-5 py-space-4 dark:border-white/15 dark:bg-surface-dark"
          : `flex gap-space-4 rounded-[18px] border border-[#EFE7DA] bg-surface px-space-5 py-space-4 dark:border-white/10 dark:bg-surface-dark ${
              inTrouble ? TROUBLE_RING : asking ? QUESTION_RING : "shadow-[0_2px_8px_rgba(0,0,0,.05)]"
            }`
      }
    >
      <span aria-hidden className={`w-[6px] flex-shrink-0 self-stretch rounded-full ${STATUS_STYLES[status].rail}`} />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-start justify-between gap-space-3">
          <div className="flex flex-wrap items-center gap-[10px]">
            <span
              ref={nameRef}
              tabIndex={-1}
              className="text-[15px] font-bold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text1-dark"
            >
              {agent.agent_id}
            </span>
            <span className="text-label">
              <TaskTypeLabel type={agent.task_type} />
            </span>
            <StatusChip status={status} />
            {asking && onOpenDrawer && (
              <button
                type="button"
                aria-label={
                  agent.setup && !agent.question
                    ? `Set up ${agent.setup.server} for ${agent.agent_id}`
                    : `Answer the question from ${agent.agent_id}`
                }
                onClick={(event) => onOpenDrawer(event.currentTarget)}
                className="rounded-full border border-status-waiting-input/45 bg-status-waiting-input/14 px-[8px] py-[2px] text-[10.5px] font-bold text-[#92600C] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-status-waiting-input-dark/60 dark:text-status-waiting-input-dark"
              >
                {agent.setup && !agent.question ? "⚠ Setup" : "? Question"}
              </button>
            )}
          </div>
          <div className="flex min-w-0 flex-wrap gap-space-2">
            {inTrouble && onOpenDrawer && (
              <button
                type="button"
                aria-label={`Decide on ${agent.agent_id}`}
                onClick={(event) => onOpenDrawer(event.currentTarget)}
                className="rounded-sm border border-status-trouble/60 bg-status-trouble/10 px-space-3 py-[5px] text-label font-semibold text-[#B8571D] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-status-trouble-dark/60 dark:text-status-trouble-dark"
              >
                Decide
              </button>
            )}
            {onOpenDrawer && (
              <button
                type="button"
                aria-label={`Reasoning of ${agent.agent_id}`}
                onClick={(event) => onOpenDrawer(event.currentTarget)}
                className={ROW_BUTTON}
              >
                Reasoning
              </button>
            )}
            {agent.result && (
              <button
                type="button"
                aria-expanded={resultOpen}
                aria-controls={`${id}-result`}
                aria-label={`${resultOpen ? "Hide" : "Show"} result from ${agent.agent_id}`}
                onClick={() => setResultOpen((open) => !open)}
                className={ROW_BUTTON}
              >
                {resultOpen ? "Hide result" : "Show result"}
              </button>
            )}
            {onViewGraph && (
              <button
                type="button"
                aria-expanded={detailsOpen}
                aria-controls={`${id}-details`}
                aria-label={`${detailsOpen ? "Hide" : "Show"} details of ${agent.agent_id}`}
                onClick={() => setDetailsOpen((open) => !open)}
                className={ROW_BUTTON}
              >
                {detailsOpen ? "Hide details" : "Details"}
              </button>
            )}
            {onViewGraph && (
              <button
                ref={graphButtonRef}
                type="button"
                aria-label={`View graph for ${agent.agent_id}`}
                onClick={(event) => onViewGraph(event.currentTarget)}
                className={ROW_BUTTON}
              >
                View graph
              </button>
            )}
            {!finished && (
              <StopButton
                stopping={stop.stopping}
                onPress={stop.press}
                label={`${stop.stopping ? "Stopping" : "Stop"} ${agent.agent_id}`}
                focusAfter={onViewGraph ? graphButtonRef : nameRef}
              >
                {stop.stopping ? "Stopping…" : "Stop"}
              </StopButton>
            )}
          </div>
        </div>
        {/* An error is shown in full; everything else keeps to one line. */}
        <p
          data-testid="agent-summary"
          title={stopped ? undefined : summary}
          className={`mt-space-1 text-small ${
            agent.status === "failed"
              ? "break-words text-status-failed dark:text-status-failed-dark"
              : `text-text2 dark:text-text2-dark ${stopped ? "break-words" : inTrouble || asking ? "line-clamp-2 break-words" : "truncate"}`
          }`}
        >
          {summary}
        </p>
        <AgentToolLine agent={agent} clockOffset={clockOffset} revoked={revoked} />
        {stop.error && !finished && (
          <p role="alert" className="mt-space-1 text-small text-status-failed dark:text-status-failed-dark">
            Not stopped. {stop.error}
          </p>
        )}
        <TelemetryLine telemetry={telemetry} testId="agent-telemetry" />
        {meta.length > 0 && (
          <div className="mt-space-1 flex flex-wrap gap-space-4 text-label text-text2 dark:text-text2-dark">
            {meta.map((item) => (
              <span key={item}>{item}</span>
            ))}
          </div>
        )}
        <div id={`${id}-result`} hidden={!resultOpen || !agent.result}>
          <div
            tabIndex={0}
            role="region"
            aria-label={`Result from ${agent.agent_id}`}
            className="mt-space-3 max-h-80 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-bg px-space-3 py-space-2 text-small leading-relaxed text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent dark:bg-bg-dark dark:text-text1-dark"
          >
            {agent.result}
          </div>
        </div>
        {detailsOpen && (
          <div id={`${id}-details`}>
            <p className="mb-space-2 mt-space-3 break-words text-small text-text1 dark:text-text1-dark">
              Task: {agent.responsibility}
            </p>
            {agent.depends_on.length > 0 && (
              <p className="mb-space-2 break-words text-small text-text1 dark:text-text1-dark">
                Uses results from: {agent.depends_on.join(", ")}
              </p>
            )}
            <AgentToolActivity agent={agent} />
            <AgentContextGraph
              agentId={agent.agent_id}
              nodes={agent.nodes}
              flightPath={agent.flight_path}
              progress={{
                status: agent.status,
                startedAt: agent.started_at,
                currentNode: agent.current_node,
                enteredNodes: agent.entered_nodes,
              }}
            />
          </div>
        )}
      </div>
    </li>
  );
}

interface RunStatusListProps {
  runId: string;
  /** List or canvas; part of the page address, so the page owns it. */
  mode: RunViewMode;
  onModeChange: (mode: RunViewMode) => void;
  /** Move keyboard focus to the run's heading when it first appears. */
  focusOnOpen?: boolean;
  /** Called as a link here moves the page to another run, or to a new task. */
  onNavigate: (runId: string | null) => void;
  /** Called with a plan that continues this run, ready for Pre-Flight. */
  onResumePlan: (plan: PlannedBlueprint) => void;
  /** The current project's folder, to say when the run is from another one. */
  currentProjectPath?: string | null;
}

/** The last part of a folder path. */
function folderName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? path;
}

/**
 * Live task list (Story 3.2, `key-task-list.html` rows): every agent in the
 * run, updated the moment the backend pushes a change. Follows the run until
 * it finishes; stops on unmount (including a new intent, which unmounts it).
 * If updates drop, the last known list stays up while it reconnects. A
 * hidden tab disconnects until it is shown again.
 */
export default function RunStatusList({
  runId,
  mode,
  onModeChange,
  focusOnOpen = false,
  onNavigate,
  onResumePlan,
  currentProjectPath = null,
}: RunStatusListProps) {
  const { run, error, missing, reconnecting, retry, reload, clockOffset } = useRun(runId);
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Read once, at mount: later renders must not steal focus.
  const focusOnOpenRef = useRef(focusOnOpen);
  useEffect(() => {
    if (focusOnOpenRef.current) headingRef.current?.focus();
  }, []);

  // The agent whose details the canvas shows.
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = run?.agents.find((agent) => agent.agent_id === selectedId);
  // The agent whose own graph is open in the panel, and the button that
  // opened it, which gets focus back on close.
  const [graphAgentId, setGraphAgentId] = useState<string | null>(null);
  const graphOpenerRef = useRef<HTMLButtonElement | null>(null);
  const graphAgent = mode === "list" ? run?.agents.find((agent) => agent.agent_id === graphAgentId) : undefined;
  // Its agent gone, the run gone, or the page moved to the canvas: closed
  // for good, so it never comes back by itself later.
  if (graphAgentId !== null && !graphAgent) setGraphAgentId(null);
  const closeGraph = useCallback(() => setGraphAgentId(null), []);

  // Stories 3.7 and 3.8: the agent whose drawer is open, and the button
  // that opened it (none when it opened by itself). One drawer at a time;
  // its framing follows the agent's status.
  const [drawerAgentId, setDrawerAgentId] = useState<string | null>(null);
  const [drawerOpener, setDrawerOpener] = useState<HTMLButtonElement | null>(null);
  const statusRef = useRef<HTMLParagraphElement>(null);
  const drawerAgent = run?.agents.find((agent) => agent.agent_id === drawerAgentId);
  // Its agent gone: it closes.
  if (drawerAgentId !== null && !drawerAgent) setDrawerAgentId(null);
  // Which agents needed you (in trouble or asking) at the last update, so
  // the drawer opens by itself only as an agent starts needing you, and
  // only when no other panel is open. Otherwise the row shows its ring and
  // Decide or "? Question".
  const [knownPaused, setKnownPaused] = useState<string>("");
  // Said out loud when an agent needs you but its drawer can't open.
  const [announcement, setAnnouncement] = useState("");
  // Guidance and answers typed per agent, kept across closing and reopening.
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const pausedNow = run
    ? run.agents
        .filter((a) => a.status === "trouble" || a.status === "waiting_input")
        // The question or reason too: asking again (or a new trouble) before
        // an update in between was seen still counts as new.
        .map((a) => ({
          id: a.agent_id,
          asking: a.status === "waiting_input",
          // Story 4.3a: waiting on a found server's key.
          settingUp: a.status === "waiting_input" && !!a.setup && !a.question,
          key: JSON.stringify([
            a.agent_id,
            a.status,
            a.pauses?.length ?? 0,
            a.status === "waiting_input" ? a.question ?? a.setup?.server ?? "" : a.trouble_reason ?? "",
          ]),
        }))
    : [];
  const pausedKey = pausedNow.map((a) => a.key).join("\n");
  if (pausedKey !== knownPaused) {
    const before = new Set(knownPaused ? knownPaused.split("\n") : []);
    setKnownPaused(pausedKey);
    const entered = pausedNow.filter((a) => !before.has(a.key));
    let waiting = entered;
    if (entered.length > 0 && drawerAgentId === null && graphAgentId === null) {
      setDrawerOpener(null);
      setDrawerAgentId(entered[0].id);
      waiting = entered.slice(1);
    } else if (drawerAgentId !== null) {
      // The open drawer's own agent switches framing in place.
      waiting = entered.filter((a) => a.id !== drawerAgentId);
    }
    if (waiting.length > 0) {
      const say = (ids: string[], one: string, many: string) =>
        ids.length > 0 ? `${ids.join(", ")} ${ids.length === 1 ? one : many}` : "";
      const asking = waiting.filter((a) => a.asking && !a.settingUp).map((a) => a.id);
      const settingUp = waiting.filter((a) => a.settingUp).map((a) => a.id);
      const troubled = waiting.filter((a) => !a.asking).map((a) => a.id);
      setAnnouncement(
        [
          say(asking, "has a question for you.", "have questions for you."),
          say(settingUp, "needs setup.", "need setup."),
          say(troubled, "needs your decision.", "need your decision."),
        ]
          .filter(Boolean)
          .join(" ")
      );
    }
  }
  const closeDrawer = useCallback(() => setDrawerAgentId(null), []);
  const decided = useCallback((agentId: string, decision: Decision) => {
    setDrawerAgentId(null);
    if (decision === "push") setDrafts((all) => ({ ...all, [`guidance:${agentId}`]: "" }));
    // Answered or stopped: that answer is done with.
    if (decision === "answer" || decision === "stop") setDrafts((all) => ({ ...all, [`answer:${agentId}`]: "" }));
  }, []);
  const openDrawer = useCallback((agentId: string, button: HTMLButtonElement) => {
    setDrawerOpener(button);
    setDrawerAgentId(agentId);
  }, []);
  const listButtonRef = useRef<HTMLButtonElement>(null);
  const restoreDrawerFocus = useCallback(() => {
    const target = drawerOpener?.isConnected ? drawerOpener : (statusRef.current ?? headingRef.current);
    target?.focus({ preventScroll: true });
  }, [drawerOpener]);
  const restoreGraphFocus = useCallback(() => {
    const opener = graphOpenerRef.current;
    const target = opener?.isConnected ? opener : (listButtonRef.current ?? headingRef.current);
    target?.focus({ preventScroll: true });
  }, []);

  const finished = run !== null && isRunFinished(run);
  // Story 4.3b: keep a found server the run used.
  // Asked once the run's own status is terminal, and only for runs that
  // used a server found online.
  const usedFound =
    run?.agents.some((agent) => agent.nodes.some((node) => node.mcp_server?.origin === "registry")) ?? false;
  const keep = useKeepOffers(runId, run !== null && TERMINAL_STATUSES.has(run.status) && usedFound);
  const [keeping, setKeeping] = useState<{ server: string; scope: string; opener: HTMLButtonElement } | null>(null);
  const keepingOffer = keeping
    ? keep.offers.find((offer) => offer.server === keeping.server && offer.scope === keeping.scope)
    : undefined;
  const openKeep = useCallback(
    (server: string, scope: string, opener: HTMLButtonElement) => setKeeping({ server, scope, opener }),
    []
  );
  const closeKeep = useCallback(() => setKeeping(null), []);
  const restoreKeepFocus = useCallback(() => {
    const opener = keeping?.opener;
    const target = opener?.isConnected ? opener : statusRef.current;
    target?.focus({ preventScroll: true });
  }, [keeping]);
  const stop = useStop(() => stopRun(runId));
  // Story 4.2: the same set until a revoke changes it, so the canvas
  // doesn't redraw its cards on every update.
  const revokedKey = run ? [...revokedKeys(run)].join("\n") : "";
  const revoked = useMemo(() => (revokedKey ? new Set(revokedKey.split("\n")) : NO_REVOKED), [revokedKey]);
  const now = useNow(run !== null && isRunTiming(run));
  const totals = run ? runTelemetry(run, now) : null;
  const runEnd = run ? runEndOf(run) : null;
  const counts = run
    ? {
        completed: run.agents.filter((a) => a.status === "completed").length,
        failed: run.agents.filter((a) => a.status === "failed").length,
        cancelled: run.agents.filter((a) => a.status === "cancelled").length,
      }
    : null;

  return (
    <section aria-labelledby="run-heading" className="mt-space-5">
      <div className="mx-auto w-full max-w-2xl">
      <h2
        id="run-heading"
        ref={headingRef}
        tabIndex={-1}
        className="text-label font-bold uppercase tracking-wide text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text2-dark"
      >
        Run
      </h2>
      {missing && (
        <p role="alert" className="mt-space-2 text-small text-text1 dark:text-text1-dark">
          This run is no longer stored, or the address is wrong.{" "}
          <Link href="/" onNavigate={() => onNavigate(null)} className={TEXT_LINK}>
            Start a new task
          </Link>
        </p>
      )}
      {run && <p className="mt-space-2 break-words text-body font-semibold text-text1 dark:text-text1-dark">{run.intent}</p>}
      {run && !run.project_root && (
        <p data-testid="run-project" className="mt-space-1 text-small text-text2 dark:text-text2-dark">
          Project unknown
        </p>
      )}
      {run?.project_root && run.project_root !== currentProjectPath && (
        <p data-testid="run-project" className="mt-space-1 text-small text-text2 dark:text-text2-dark">
          From project <span title={run.project_root}>{folderName(run.project_root)}</span>
        </p>
      )}
      {run?.resumed_from && (
        <p className="mt-space-1 text-small text-text2 dark:text-text2-dark">
          Continues{" "}
          <Link
            href={runHref(run.resumed_from)}
            onNavigate={() => onNavigate(run.resumed_from ?? null)}
            className={TEXT_LINK}
          >
            an earlier run
          </Link>
          . Finished agents were kept.
        </p>
      )}
      {run?.resumed_by && (
        <p className="mt-space-1 text-small text-text2 dark:text-text2-dark">
          Continued in{" "}
          <Link
            href={runHref(run.resumed_by)}
            onNavigate={() => onNavigate(run.resumed_by ?? null)}
            className={TEXT_LINK}
          >
            a newer run
          </Link>
          .
        </p>
      )}
      {run && (
        <p className="mt-space-2 text-small leading-relaxed text-text2 dark:text-text2-dark">
          Model <span className="font-mono text-text1 dark:text-text1-dark">{run.model}</span>
          {run.model_source ? <> (from {run.model_source})</> : null}. Agents are read-only:
          they read the files you approved and reply with text. Nothing is written.
          {run.git_commit && (
            <>
              {" "}
              Started from commit <span className="font-mono">{run.git_commit.slice(0, 7)}</span>
              {run.git_dirty ? " with uncommitted changes" : ""}.
            </>
          )}
        </p>
      )}
      {totals && (
        <TelemetryLine
          telemetry={totals}
          testId="run-telemetry"
          label="Whole run"
          extra={totals.reused ? `${totals.reused} reused agent${totals.reused === 1 ? "" : "s"} not counted` : undefined}
        />
      )}
      <div className="mt-space-2 flex flex-wrap items-center justify-between gap-space-3">
        <p
          ref={statusRef}
          tabIndex={-1}
          aria-live="polite"
          className="text-small text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text2-dark"
        >
          {missing
            ? ""
            : finished && counts
            ? `Run finished: ${counts.completed} completed, ${counts.failed} failed, ${counts.cancelled} cancelled.`
            : error
              ? "Live updates stopped. This list may be out of date."
              : reconnecting
                ? "Live updates dropped. Reconnecting…"
                : run === null
                  ? "Starting…"
                  : `Running: ${run.agents.filter((a) => a.status !== null && TERMINAL_STATUSES.has(a.status)).length} of ${run.agents.length} agents finished.`}
        </p>
        {run && !finished && (
          <StopButton stopping={stop.stopping} onPress={stop.press} focusAfter={statusRef}>
            {stop.stopping ? "Stopping run…" : "Stop run"}
          </StopButton>
        )}
      </div>
      {stop.error && !finished && (
        <p role="alert" className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">
          Run not stopped. {stop.error}
        </p>
      )}
      {run && <RunServers run={run} />}
      {run?.error && (
        <p className="mt-space-2 text-small font-semibold text-status-failed dark:text-status-failed-dark">
          {run.error}
        </p>
      )}
      {error && (
        <div className="mt-space-2 flex flex-wrap items-center gap-space-3">
          <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
            {error}
          </p>
          <button
            type="button"
            onClick={retry}
            className="rounded-md border border-black/15 bg-surface px-space-3 py-space-1 text-small font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark"
          >
            Try again
          </button>
        </div>
      )}
      {run && TERMINAL_STATUSES.has(run.status) && (
        <div className="mt-space-3 flex flex-wrap items-center gap-space-2">
          {run.can_resume && <ResumePanel runId={runId} onPlan={onResumePlan} onStale={reload} />}
          <SavePanel runId={runId} />
        </div>
      )}
      {keep.offers.length > 0 && (
        <div data-testid="keep-offers" className="mt-space-2">
          {keep.offers.map((offer) => (
            <KeepOfferLine
              key={`${offer.scope}:${offer.server}`}
              offer={offer}
              onKeep={(button) => openKeep(offer.server, offer.scope, button)}
              onDismiss={async () => {
                await keep.dismiss(offer);
                // Its buttons are gone: the run's status line takes focus.
                statusRef.current?.focus({ preventScroll: true });
              }}
            />
          ))}
        </div>
      )}
      {keep.error && (
        <p role="alert" data-testid="keep-offers-error" className="mt-space-2 text-small text-status-failed dark:text-status-failed-dark">
          Couldn&apos;t check which servers you can keep: {keep.error}
        </p>
      )}
      {run?.resume_note && (
        <p className="mt-space-2 text-small text-text2 dark:text-text2-dark">{run.resume_note}</p>
      )}
      </div>
      {run && (
        <div className="mx-auto mt-space-4 w-full max-w-2xl">
          <div
            role="group"
            aria-label="Show this run as"
            className="inline-flex rounded-sm border border-black/10 bg-bg p-[3px] dark:border-white/10 dark:bg-bg-dark"
          >
            {(["list", "canvas"] as const).map((option) => (
              <button
                key={option}
                ref={option === "list" ? listButtonRef : undefined}
                type="button"
                aria-pressed={mode === option}
                onClick={() => onModeChange(option)}
                className={`rounded-[6px] px-space-4 py-[5px] text-small font-semibold capitalize focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 ${
                  mode === option
                    ? "bg-surface text-text1 shadow-[0_1px_3px_rgba(0,0,0,.12)] dark:bg-surface-dark dark:text-text1-dark"
                    : "text-text2 dark:text-text2-dark"
                }`}
              >
                {option}
              </button>
            ))}
          </div>
          {mode === "list" && (
            <ul className="mt-space-3 flex flex-col gap-space-3">
              {run.agents.map((agent) => (
                <RunAgentRow
                  key={agent.agent_id}
                  runId={runId}
                  agent={agent}
                  runEnd={runEnd}
                  clockOffset={clockOffset}
                  revoked={revoked}
                  onViewGraph={(button) => {
                    graphOpenerRef.current = button;
                    setGraphAgentId(agent.agent_id);
                  }}
                  onOpenDrawer={(button) => openDrawer(agent.agent_id, button)}
                />
              ))}
            </ul>
          )}
        </div>
      )}
      {run && mode === "canvas" && (
        <>
          <div className="mx-auto mt-space-3 w-full max-w-2xl">
            <button
              type="button"
              onClick={() => {
                onModeChange("list");
                listButtonRef.current?.focus();
              }}
              className={ROW_BUTTON}
            >
              <span aria-hidden="true">← </span>Back to list
            </button>
          </div>
          <RunCanvas agents={run.agents} revoked={revoked} selectedId={selectedId} onSelect={setSelectedId} />
          <div className="mx-auto mt-space-3 w-full max-w-2xl" aria-live="polite">
            {!selected && (
              <p className="text-small text-text2 dark:text-text2-dark">
                Select an agent to see its task, files and result.
              </p>
            )}
          </div>
          {selected && (
            <ul aria-label="Selected agent" className="mx-auto w-full max-w-2xl">
              <RunAgentRow
                key={selected.agent_id}
                runId={runId}
                agent={selected}
                runEnd={runEnd}
                clockOffset={clockOffset}
                revoked={revoked}
                onOpenDrawer={(button) => openDrawer(selected.agent_id, button)}
              />
            </ul>
          )}
        </>
      )}
      {graphAgent && (
        <AgentGraphPanel
          agent={graphAgent}
          runEnd={runEnd}
          onClose={closeGraph}
          restoreFocus={restoreGraphFocus}
          announcement={announcement}
        />
      )}
      {keepingOffer && keepingOffer.state !== "dismissed" && (
        <KeepServerDialog
          runId={runId}
          offer={keepingOffer}
          places={keep.places}
          holdMinutes={keep.hold_minutes}
          onClose={closeKeep}
          onKept={(offer) => {
            keep.replace(offer);
            keep.reload();
          }}
          onStale={keep.reload}
          restoreFocus={restoreKeepFocus}
        />
      )}
      {drawerAgent && !graphAgent && (
        <AgentDrawer
          key={drawerAgent.agent_id}
          runId={runId}
          agent={drawerAgent}
          runEnd={runEnd}
          onClose={closeDrawer}
          restoreFocus={restoreDrawerFocus}
          draft={drafts[draftKey(drawerAgent)] ?? ""}
          onDraftChange={(text) => setDrafts((all) => ({ ...all, [draftKey(drawerAgent)]: text }))}
          onDecided={(decision) => decided(drawerAgent.agent_id, decision)}
          announcement={announcement}
        />
      )}
    </section>
  );
}
