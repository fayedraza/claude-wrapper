"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import type { PlannedBlueprint } from "@/lib/meta-planner-api";
import {
  getCustomSpec,
  getPreflightChecklist,
  listFoundTools,
  type FoundTools,
  type CustomServer,
  type OtherService,
  type PreflightChecklist as PreflightChecklistData,
  type OtherServer,
  type PreflightItem,
} from "@/lib/preflight-api";
import { startRun } from "@/lib/runs-api";

import { CustomServerTest } from "./CustomServerTest";

type ChecklistState =
  | { phase: "loading" }
  | { phase: "error"; message: string }
  | { phase: "loaded"; checklist: PreflightChecklistData };

interface PreflightChecklistProps {
  /** The stored plan: the checklist and run start send only its `plan_id`. */
  blueprint: PlannedBlueprint;
  onClose: () => void;
  /** Called with the new run's id once Approve & Run has started it. */
  onStarted: (runId: string) => void;
  /** Told when a run start begins and ends, so the page can block a new
   * intent meanwhile (a run must never start invisibly). */
  onStartingChange?: (starting: boolean) => void;
}

const DIALOG_HEADING_ID = "preflight-checklist-heading";
const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])';

/** Item identity is `(agent_id, node_id)` -- node ids are only unique per agent. */
function itemKey(item: Pick<PreflightItem, "agent_id" | "node_id">): string {
  return `${item.agent_id}\u0000${item.node_id}`;
}

/** Story 4.1a: an MCP item from the developer's own configuration. */
function isConfiguredServer(item: PreflightItem): boolean {
  return item.kind === "mcp" && item.configured_server === true;
}

/** Story 4.3a: an MCP item for a server found in the MCP Registry. */
function isFoundServer(item: PreflightItem): boolean {
  return item.kind === "mcp" && item.found_server === true;
}

/** Story 4.4: a custom MCP server this app built with FastMCP. */
function isCustomServer(item: PreflightItem): boolean {
  return item.kind === "mcp" && item.custom_server === true;
}

/** Story 4.5: an MCP row's source, then what follows it on the same line
 * ("calls <host>"), then a configured server's scope. */
function sourceText(item: PreflightItem): string {
  let text = item.source_label ?? "";
  if (item.source_detail) text += ` · ${item.source_detail}`;
  if (isConfiguredServer(item) && item.scope) text += ` (${item.scope} scope)`;
  return text;
}

/** Story 4.3d: another found server for the same capability as a
 * recommended one in the same agent's items (shown under it). */
function isAlternative(item: PreflightItem, items: PreflightItem[]): boolean {
  return Boolean(item.alternative_of) && items.some((other) => other.node_id === item.alternative_of);
}

/** "N other services do this", led by why when the row above can't be used. */
function alternativesLine(item: PreflightItem, count: number, unusable: boolean): string {
  const others = count === 1 ? "1 other service does this" : `${count} other services do this`;
  if (!unusable) return others;
  return `${item.recommended ? "Can't use the recommended server" : "Can't use this server"} — ${others}`;
}

function alternativesOf(item: PreflightItem, items: PreflightItem[]): PreflightItem[] {
  return items.filter((other) => other.alternative_of === item.node_id && other.node_id !== item.node_id);
}

const FOUND_TOOLS_NOTE = "Its tools are listed when it starts. Approving lets the agent use any of them.";
const THIRD_PARTY_NOTE = "Runs third-party code on your machine with your permissions.";

/** Story 4.3a: what ticking a found server listed, per item. */
type Listing =
  | { phase: "listing" }
  | { phase: "done"; result: FoundTools }
  | { phase: "error"; message: string };

const POLICY_NOTE = "Blocked by your organisation's policy";

/** Story 4.3e: only an https link (from the app's built-in list) is shown. */
function isHttps(url: string | null | undefined): url is string {
  if (!url) return false;
  try {
    return new URL(url).protocol === "https:";
  } catch {
    return false;
  }
}

/** Story 4.3e: a service considered that has no official MCP server. */
function NoOfficialServer({ service }: { service: OtherService }) {
  return (
    <p data-testid="no-official-server" className="px-space-2 py-space-1 text-label text-text2 dark:text-text2-dark">
      <span className="font-semibold text-text1 dark:text-text1-dark">{service.title}</span> —{" "}
      {service.checked ? "no official server" : "not checked"}
    </p>
  );
}

/** Story 4.3e: a capability with no official MCP server. Story 4.4: shown
 * only when no custom server was built for it; the note says why. Not
 * tickable, and nothing is given to an agent for it. */
function CustomServers({ servers }: { servers: CustomServer[] }) {
  return (
    <section aria-labelledby="preflight-custom-servers" className="border-t border-black/5 py-space-4 dark:border-white/10">
      <h3 id="preflight-custom-servers" className="text-small font-bold text-text1 dark:text-text1-dark">
        No official MCP server
      </h3>
      <ul className="mt-space-2 flex flex-col gap-space-2">
        {servers.map((server) => (
          <li key={`${server.need}\u0000${server.service}`} data-testid="custom-server" className="text-label">
            <p className="text-text1 dark:text-text1-dark">
              <span className="font-mono text-[13px] font-semibold">{server.label}</span> — {server.note}
            </p>
            <p className="text-text2 dark:text-text2-dark">
              Needed for: {server.need} — {server.reason}
            </p>
            {server.falls_short && (
              <p data-testid="custom-server-falls-short" className="text-text1 dark:text-text1-dark">
                {server.falls_short}
              </p>
            )}
            {server.without_official.length > 0 && (
              <details className="mt-space-1 rounded-md border border-black/10 dark:border-white/10">
                <summary className="cursor-pointer rounded-sm px-space-2 py-space-1 font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text1-dark">
                  {server.without_official.length === 1
                    ? "1 other service does this"
                    : `${server.without_official.length} other services do this`}
                </summary>
                {server.without_official.map((other) => (
                  <NoOfficialServer key={other.title} service={other} />
                ))}
              </details>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

export const SIGN_IN_FALLBACK = "You'll be asked to sign in when the agent needs it.";

/** Story 4.3f: what a server that signs you in will ask for during the run,
 * from the checklist or from listing it; null if it doesn't. It can be
 * ticked. */
function signInWarning(item: PreflightItem, listing: Listing | undefined): string | null {
  if (item.needs_sign_in) return item.sign_in_warning ?? SIGN_IN_FALLBACK;
  if (listing?.phase === "done" && listing.result.status === "needs_sign_in") {
    return listing.result.reason ?? SIGN_IN_FALLBACK;
  }
  return null;
}

/** A found server that can't be ticked: the policy denies it, or it is a
 * community server from an old plan. */
function cantTick(item: PreflightItem): boolean {
  return item.blocked_by_policy === true || item.not_offered === true;
}

/** Story 4.3a: why a found server is offered, what it says it does, who
 * publishes it, how it runs, the credentials it will ask for, and once it
 * is ticked and listed, its tools, each of which can be unticked (warnings
 * in text, never colour alone). Outside the row's label, so links and tool
 * boxes never toggle the server's own checkbox. */
function FoundServerDetails({
  item,
  listing,
  chosen,
  onToggleTool,
}: {
  item: PreflightItem;
  listing: Listing | undefined;
  chosen: Set<string> | undefined;
  onToggleTool: (tool: string, checked: boolean) => void;
}) {
  const needs = item.setup_needs ?? [];
  const listed = listing?.phase === "done" && listing.result.status === "listed" ? listing.result : null;
  const signIn = signInWarning(item, listing);
  const changing = listed ? listed.tools.filter((tool) => tool.can_make_changes).length : 0;
  return (
    <div data-testid="found-server-details" className="flex flex-col gap-[3px] pb-space-2 pl-[38px] text-label text-text2 dark:text-text2-dark">
      <p className="text-text1 dark:text-text1-dark">
        Needed for: {item.capability || "a missing capability"} — {item.agent_id}: {item.reason || "No further reason given"}
      </p>
      {item.recommended && item.recommendation && (
        <p data-testid="found-server-recommendation" className="text-text1 dark:text-text1-dark">
          Recommended: {item.recommendation}
        </p>
      )}
      {item.description && <p>From the MCP Registry: {item.description}</p>}
      <p>
        {item.publisher ? `Published by ${item.publisher}` : "Publisher unknown"}
        {item.version ? ` · version ${item.version}` : ""}
        {item.runs ? ` · ${item.runs}` : ""}
      </p>
      {item.official_line && (
        <p data-testid="found-server-official" className="font-semibold text-text1 dark:text-text1-dark">
          {item.official_line}
        </p>
      )}
      {item.access_need && (
        <p data-testid="found-server-access-need" className="font-semibold text-text1 dark:text-text1-dark">
          {item.access_need}
        </p>
      )}
      {isHttps(item.signup_url) && (
        <p data-testid="found-server-signup">
          No account? Sign up at{" "}
          <a
            href={item.signup_url ?? undefined}
            target="_blank"
            rel="noopener noreferrer"
            className="break-all text-accent underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
          >
            {item.signup_url}
          </a>
        </p>
      )}
      {item.version_note && <p>{item.version_note}</p>}
      {item.repo_url && (
        <p>
          Repository:{" "}
          <a
            href={item.repo_url}
            target="_blank"
            rel="noopener noreferrer"
            className="break-all font-mono text-[12px] text-accent underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
          >
            {item.repo_url}
          </a>
        </p>
      )}
      {item.blocked_by_policy && (
        <p className="font-semibold text-status-trouble dark:text-status-trouble-dark">{POLICY_NOTE}</p>
      )}
      {item.not_offered && (
        <p data-testid="found-server-not-offered" className="font-semibold text-status-trouble dark:text-status-trouble-dark">
          {item.not_offered_note ?? "No longer offered: not the service's own server"}
        </p>
      )}
      {/* Story 4.3d: a registry-only server that asked for a sign-in. */}
      {item.sign_in_note && (
        <p data-testid="found-server-sign-in-note" className="font-semibold text-text1 dark:text-text1-dark">
          {item.sign_in_note}
        </p>
      )}
      {/* Story 4.3f: tickable; what you'll be asked for during the run. */}
      {signIn && (
        <p data-testid="found-server-sign-in" className="font-semibold text-status-trouble dark:text-status-trouble-dark">
          ⚠ {signIn}
        </p>
      )}
      {item.runs_locally && (
        <p className="font-semibold text-status-trouble dark:text-status-trouble-dark">{THIRD_PARTY_NOTE}</p>
      )}
      {item.host && (
        <p className="font-semibold text-status-trouble dark:text-status-trouble-dark">
          Sends the agent&apos;s tool requests, which may include project details, to {item.host}.
        </p>
      )}
      {needs.map((need) => (
        <p key={need.name} className="font-semibold text-status-trouble dark:text-status-trouble-dark">
          ⚠ Needs <span className="font-mono text-[12px]">{need.name}</span>
          {need.description ? ` — ${need.description}` : ""}. You&apos;ll be asked for it during the run.
        </p>
      ))}
      {(needs.length > 0 || !listing || signIn) && !item.blocked_by_policy && !item.not_offered && <p>{FOUND_TOOLS_NOTE}</p>}
      {listing?.phase === "listing" && <p role="status">Starting it to list its tools…</p>}
      {listing?.phase === "error" && (
        <p role="alert" className="font-semibold text-status-failed dark:text-status-failed-dark">
          Couldn&apos;t list its tools: {listing.message}
        </p>
      )}
      {listing?.phase === "done" &&
        listing.result.status !== "listed" &&
        listing.result.status !== "needs_setup" &&
        listing.result.status !== "needs_sign_in" && (
        <p role="alert" className="font-semibold text-status-failed dark:text-status-failed-dark">
          {listing.result.status === "blocked" ? POLICY_NOTE : `Couldn't start it: ${listing.result.reason ?? "unknown reason"}`}
        </p>
      )}
      {listed && (
        <fieldset className="mt-space-1">
          <legend className="font-semibold text-text1 dark:text-text1-dark">
            {listed.tools.length} tool{listed.tools.length === 1 ? "" : "s"}
            {changing > 0 ? `, ${changing} can make changes` : ", all read-only"}
            {listed.tools_truncated ? " (the server has more tools than were listed)" : ""} — untick any the agent shouldn&apos;t use
          </legend>
          <ul aria-label={`Tools of ${item.target}`} className="mt-space-1 flex flex-col gap-[3px]">
            {listed.tools.map((tool, index) => (
              <li key={`${tool.name}\u0000${index}`} className="flex flex-wrap items-baseline gap-space-2">
                <label className="flex cursor-pointer items-baseline gap-space-2">
                  <input
                    type="checkbox"
                    checked={chosen?.has(tool.name) ?? true}
                    onChange={(event) => onToggleTool(tool.name, event.target.checked)}
                    className="h-[15px] w-[15px] cursor-pointer accent-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
                  />
                  <span className="font-mono text-[12px] text-text1 dark:text-text1-dark">{tool.name}</span>
                </label>
                {tool.can_make_changes && (
                  <span className="rounded-full border border-status-trouble px-space-2 py-[1px] text-[11px] font-semibold text-text1 dark:border-status-trouble-dark dark:text-text1-dark">
                    can make changes
                  </span>
                )}
                {tool.description && <span className="min-w-0 basis-full">{tool.description}</span>}
              </li>
            ))}
          </ul>
        </fieldset>
      )}
    </div>
  );
}

/** Story 4.4: what "View spec" shows, per item. */
type SpecView =
  | { phase: "loading" }
  | { phase: "done"; spec: string }
  | { phase: "error"; message: string };

/** Story 4.4: a custom server's row details: why it was built, why one of
 * your servers was passed over, the host it calls, the key it will ask
 * for, its tools (flagged when they can make changes), and its spec, read
 * only. Outside the row's label, so nothing here toggles the checkbox. */
function CustomServerDetails({
  planId,
  item,
  spec,
  onViewSpec,
}: {
  planId: string;
  item: PreflightItem;
  spec: SpecView | undefined;
  onViewSpec: () => void;
}) {
  const specId = `custom-spec-${item.agent_id}-${item.node_id}`.replace(/[^A-Za-z0-9_-]/g, "_");
  return (
    <div data-testid="custom-server-details" className="flex flex-col gap-[3px] pb-space-2 pl-[38px] text-label text-text2 dark:text-text2-dark">
      <p className="text-text1 dark:text-text1-dark">
        Needed for: {item.capability || "a missing capability"} — {item.agent_id}: {item.reason || "No further reason given"}
      </p>
      {item.recommendation && <p data-testid="custom-server-recommendation">{item.recommendation}</p>}
      {item.falls_short && (
        <p data-testid="custom-server-falls-short" className="font-semibold text-text1 dark:text-text1-dark">
          {item.falls_short}
        </p>
      )}
      <p>Built by this app from a tool spec Claude wrote: no code written by Claude runs.</p>
      {item.host && (
        <p className="font-semibold text-status-trouble dark:text-status-trouble-dark">
          Sends the agent&apos;s tool requests, which may include project details, to {item.host} only.
        </p>
      )}
      {item.key_note && (
        <p data-testid="custom-server-key-note" className="font-semibold text-status-trouble dark:text-status-trouble-dark">
          ⚠ {item.key_note}.
        </p>
      )}
      {item.key_note && item.how_to_get && <p data-testid="custom-server-how-to-get">How to get it: {item.how_to_get}</p>}
      {isHttps(item.signup_url) && (
        <p data-testid="custom-server-signup">
          Sign up or read the docs at{" "}
          <a
            href={item.signup_url ?? undefined}
            target="_blank"
            rel="noopener noreferrer"
            className="break-all text-accent underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
          >
            {item.signup_url}
          </a>
        </p>
      )}
      {item.blocked_by_policy && (
        <p className="font-semibold text-status-trouble dark:text-status-trouble-dark">{POLICY_NOTE}</p>
      )}
      <div className="-ml-[38px]">
        <ServerTools item={item} />
      </div>
      <div>
        <button
          type="button"
          aria-expanded={spec?.phase === "done"}
          aria-controls={specId}
          onClick={onViewSpec}
          className="rounded-md border border-black/15 bg-surface px-space-3 py-[3px] text-label font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark"
        >
          {spec?.phase === "done" ? "Hide spec" : "View spec"}
        </button>
      </div>
      {spec?.phase === "loading" && <p role="status">Loading its spec…</p>}
      {spec?.phase === "error" && (
        <p role="alert" className="font-semibold text-status-failed dark:text-status-failed-dark">
          {spec.message}
        </p>
      )}
      {spec?.phase === "done" && (
        <pre
          id={specId}
          aria-label={`Spec of ${item.target}`}
          data-testid="custom-server-spec"
          className="mt-space-1 max-h-[280px] overflow-auto whitespace-pre-wrap break-all rounded-md border border-black/10 bg-bg p-space-2 font-mono text-[12px] text-text1 dark:border-white/10 dark:bg-bg-dark dark:text-text1-dark"
        >
          {spec.spec}
        </pre>
      )}
      {/* Story 4.6: test it before any agent uses it, approved or not. */}
      <CustomServerTest planId={planId} item={item} />
    </div>
  );
}

const CREDENTIALS_NOTE =
  "This server uses credentials from your configuration; they're never sent to Claude or shown.";
const GRANT_NAME_ONLY_NOTE = "Matches a saved permission's name, but it comes from this project's .mcp.json.";

function itemNote(item: PreflightItem): string {
  if (isFoundServer(item)) return "Found online, not installed. Nothing runs unless you tick it.";
  if (isCustomServer(item)) return "Built for this plan, not ticked for you. Nothing runs unless you tick it.";
  if (isConfiguredServer(item)) {
    // Story 4.1b: the agent calls the approved server's tools while it runs.
    const note = "The agent can call this server's tools while it runs.";
    return item.saved_grant ? `${note} Matches a saved grant.` : note;
  }
  if (item.unnamed) return "Read-only MCP access. The plan did not name this server.";
  if (item.kind === "mcp") {
    return item.saved_grant ? "Read-only MCP access. Matches a saved grant." : "Read-only MCP access.";
  }
  return item.saved_grant ? "Read access only. Matches a saved grant." : "Read access only.";
}

/** A planned server that changed since planning (with the trouble-colour
 * flag, never colour alone). */
function serverStatusNote(item: PreflightItem): string | null {
  if (!isConfiguredServer(item)) return null;
  if (item.status === "no_longer_configured") {
    return "No longer configured — this server isn't in your Claude Code configuration any more.";
  }
  if (item.status === "no_longer_approved") {
    return "No longer approved — Claude Code or your organisation's policy no longer allows this server.";
  }
  return null;
}

/** The expandable tool list of a configured server, each tool flagged in
 * text when it can make changes. Outside the row's label, so opening it
 * never toggles the checkbox. */
function ServerTools({ item }: { item: PreflightItem }) {
  const tools = item.tools ?? [];
  const changing = tools.filter((tool) => tool.can_make_changes).length;
  const incomplete = item.tools_truncated ? " (the server has more tools than were listed)" : "";
  if (tools.length === 0) {
    return (
      <p className="pb-space-2 pl-[38px] text-label text-text2 dark:text-text2-dark">
        This server lists no tools.{incomplete}
      </p>
    );
  }
  return (
    <details className="pb-space-2 pl-[38px] text-label text-text2 dark:text-text2-dark">
      <summary className="cursor-pointer rounded-sm font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text1-dark">
        {tools.length} tool{tools.length === 1 ? "" : "s"}
        {changing > 0 ? `, ${changing} can make changes` : ", all read-only"}
        {incomplete}
      </summary>
      <ul aria-label={`Tools of ${item.target}`} className="mt-space-1 flex flex-col gap-[3px]">
        {tools.map((tool, index) => (
          <li key={`${tool.name}\u0000${index}`} className="flex flex-wrap items-baseline gap-space-2">
            <span className="font-mono text-[12px] text-text1 dark:text-text1-dark">{tool.name}</span>
            {tool.can_make_changes && (
              <span className="rounded-full border border-status-trouble px-space-2 py-[1px] text-[11px] font-semibold text-text1 dark:border-status-trouble-dark dark:text-text1-dark">
                can make changes
              </span>
            )}
            {tool.description && <span className="min-w-0 basis-full">{tool.description}</span>}
          </li>
        ))}
      </ul>
    </details>
  );
}

/** Story 4.1a: configured servers the plan doesn't use, each with its
 * status in words. */
function OtherServers({ servers }: { servers: OtherServer[] }) {
  return (
    <section aria-labelledby="preflight-other-servers" className="border-t border-black/5 py-space-4 dark:border-white/10">
      <h3 id="preflight-other-servers" className="text-small font-bold text-text1 dark:text-text1-dark">
        Your other MCP servers
      </h3>
      <p className="mt-[2px] text-label text-text2 dark:text-text2-dark">Configured, but not used by this plan.</p>
      <ul className="mt-space-2 flex flex-col gap-[3px]">
        {servers.map((server, index) => (
          <li key={`${server.name}\u0000${index}`} className="flex flex-wrap items-baseline gap-space-2 text-label">
            <span className="font-mono text-[12px] font-semibold text-text1 dark:text-text1-dark">{server.name}</span>
            <span className="text-text2 dark:text-text2-dark">({server.scope} scope)</span>
            <span className="text-text2 dark:text-text2-dark">
              {server.reason ?? (server.status === "available" ? "Available" : server.status)}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** The text that goes with the trouble-colour flag (never colour alone). */
function sensitiveNote(item: PreflightItem): string | null {
  if (item.outside_project) return "Outside this project — this file is not under the project folder. Read access only.";
  if (item.sensitive) return "Sensitive — this file likely contains secrets. Read access only.";
  return null;
}

/**
 * Pre-Flight checklist overlay (Story 3.1a, `key-preflight-checklist.html`):
 * one checkbox per file/MCP item, grouped by agent. Checked means approved,
 * unchecked means rejected, so every item always has a decision. The backend
 * picks the initial state (`pre_approved`): items the agent needs start
 * checked unless sensitive, outside the project or unnamed; optional items
 * start unchecked; a saved grant also checks its item. Decisions apply to this run only -- nothing is written to
 * `.claude/`. Approve & Run (Story 3.1b) sends the decisions with the
 * stored plan's id and starts the run.
 *
 * Dialog chrome mirrors `PermissionManagerDrawer` (focus trap, Escape,
 * backdrop close, focus restore), as a centered panel instead of a
 * right-docked one. Rendered only while open, so every opening starts from
 * a fresh checklist fetch; unmounting restores focus to the opener.
 */
export default function PreflightChecklist({
  blueprint,
  onClose,
  onStarted,
  onStartingChange,
}: PreflightChecklistProps) {
  const [checklistState, setChecklistState] = useState<ChecklistState>({ phase: "loading" });
  const [approved, setApproved] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  // Story 4.3a: found servers' tool listings and the tools ticked, by item.
  const [listings, setListings] = useState<Record<string, Listing>>({});
  const [chosen, setChosen] = useState<Record<string, Set<string>>>({});
  // Story 4.4: custom servers' specs, shown by "View spec", by item.
  const [specs, setSpecs] = useState<Record<string, SpecView>>({});
  const listingControllers = useRef(new Map<string, AbortController>());
  // Closing stops every listing still running.
  useEffect(() => {
    const controllers = listingControllers.current;
    return () => {
      for (const controller of controllers.values()) controller.abort();
    };
  }, []);
  // Bumped by "Try again" to refetch the checklist after a load error.
  const [loadAttempt, setLoadAttempt] = useState(0);

  const dialogRef = useRef<HTMLDivElement>(null);
  const previouslyFocusedRef = useRef<HTMLElement | null>(null);
  // Set synchronously on the first Approve click, so a second click landing
  // before the disabled re-render can't start a second run.
  const submittingRef = useRef(false);

  // While a run is starting, closing is blocked: the start request is never
  // aborted, and its run_id must reach the page.
  const requestClose = useCallback(() => {
    if (!submittingRef.current) onClose();
  }, [onClose]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        requestClose();
        return;
      }
      if (event.key !== "Tab") return;

      const dialog = dialogRef.current;
      if (!dialog) return;
      const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
      if (focusable.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;

      if (!dialog.contains(active)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      } else if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [requestClose]);

  useEffect(() => {
    previouslyFocusedRef.current = document.activeElement as HTMLElement | null;
    const frame = window.requestAnimationFrame(() => {
      dialogRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)?.focus();
    });
    return () => {
      window.cancelAnimationFrame(frame);
      const opener = previouslyFocusedRef.current;
      // Skip if the opener left the page (e.g. replaced by the run view).
      if (opener?.isConnected) opener.focus();
    };
  }, []);

  // Story 4.3a: ticking a keyless found server approves running it, so it
  // is started and its tools listed; unticking cancels a listing. Story
  // 4.3d: one that asks for a sign-in stays ticked (Story 4.3f: you sign
  // in during the run).
  const listTools = useCallback(
    (item: PreflightItem) => {
      const key = itemKey(item);
      listingControllers.current.get(key)?.abort();
      const controller = new AbortController();
      listingControllers.current.set(key, controller);
      setListings((prev) => ({ ...prev, [key]: { phase: "listing" } }));
      listFoundTools(blueprint.plan_id, item.agent_id, item.node_id, controller.signal)
        .then((result) => {
          if (controller.signal.aborted) return;
          setListings((prev) => ({ ...prev, [key]: { phase: "done", result } }));
          setChosen((prev) => ({ ...prev, [key]: new Set(result.tools.map((tool) => tool.name)) }));
        })
        .catch((error: unknown) => {
          if (isAbortError(error) || controller.signal.aborted) return;
          const message = error instanceof Error ? error.message : "Listing its tools failed.";
          setListings((prev) => ({ ...prev, [key]: { phase: "error", message } }));
        })
        .finally(() => {
          if (listingControllers.current.get(key) === controller) listingControllers.current.delete(key);
        });
    },
    [blueprint.plan_id]
  );

  useEffect(() => {
    const controller = new AbortController();

    getPreflightChecklist(blueprint.plan_id, controller.signal)
      .then((checklist) => {
        if (controller.signal.aborted) return;
        const ticked = checklist.agents.flatMap((group) => group.items.filter((i) => i.pre_approved));
        setApproved(new Set(ticked.map(itemKey)));
        setChecklistState({ phase: "loaded", checklist });
        // Story 4.3d: a found server ticked from the start (an official,
        // recommended one) lists its tools straight away, as if ticked.
        for (const item of ticked) {
          const keyless = (item.setup_needs ?? []).length === 0;
          if (isFoundServer(item) && keyless && !item.blocked_by_policy && !item.needs_sign_in && !item.not_offered) {
            listTools(item);
          }
        }
      })
      .catch((error: unknown) => {
        if (isAbortError(error) || controller.signal.aborted) return;
        setChecklistState({
          phase: "error",
          message: error instanceof Error ? error.message : "Failed to load the access checklist.",
        });
      });

    // Closing (or a new plan) drops any in-flight checklist/start call.
    return () => controller.abort();
  }, [blueprint.plan_id, loadAttempt, listTools]);

  const groups = checklistState.phase === "loaded" ? checklistState.checklist.agents : [];
  const otherServers = checklistState.phase === "loaded" ? (checklistState.checklist.other_servers ?? []) : [];
  const registryNotes = checklistState.phase === "loaded" ? (checklistState.checklist.registry_notes ?? []) : [];
  const customServers = checklistState.phase === "loaded" ? (checklistState.checklist.custom_servers ?? []) : [];
  const listingNow = Object.values(listings).some((listing) => listing.phase === "listing");
  const allItems = groups.flatMap((group) => group.items);
  const approvedCount = allItems.filter((item) => approved.has(itemKey(item))).length;
  const agentsById = new Map(blueprint.agents.map((agent) => [agent.node_id, agent]));

  function toggleFound(item: PreflightItem, checked: boolean) {
    const key = itemKey(item);
    if (checked) {
      // Story 4.3f: a server that signs you in is never contacted before
      // the run.
      if ((item.setup_needs ?? []).length > 0 || cantTick(item) || item.needs_sign_in) return;
      const listing = listings[key];
      if (!listing || listing.phase === "error") listTools(item);
      return;
    }
    const controller = listingControllers.current.get(key);
    if (controller) {
      controller.abort();
      listingControllers.current.delete(key);
      setListings((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  }

  function toggleTool(item: PreflightItem, tool: string, checked: boolean) {
    const key = itemKey(item);
    setChosen((prev) => {
      const next = new Set(prev[key] ?? []);
      if (checked) next.add(tool);
      else next.delete(tool);
      return { ...prev, [key]: next };
    });
  }

  function toggle(item: PreflightItem, checked: boolean) {
    if (checked && isFoundServer(item) && cantTick(item)) return;
    if (checked && isCustomServer(item) && item.blocked_by_policy) return;
    if (isFoundServer(item)) toggleFound(item, checked);
    setApproved((prev) => {
      const next = new Set(prev);
      if (checked) next.add(itemKey(item));
      else next.delete(itemKey(item));
      return next;
    });
  }

  function toggleSpec(item: PreflightItem) {
    const key = itemKey(item);
    const current = specs[key];
    if (current?.phase === "done" || current?.phase === "loading") {
      setSpecs((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
      return;
    }
    setSpecs((prev) => ({ ...prev, [key]: { phase: "loading" } }));
    getCustomSpec(blueprint.plan_id, item.agent_id, item.node_id)
      .then((view) => setSpecs((prev) => (prev[key] ? { ...prev, [key]: { phase: "done", spec: view.spec } } : prev)))
      .catch((error: unknown) => {
        const message = error instanceof Error ? error.message : "Loading its spec failed.";
        setSpecs((prev) => (prev[key] ? { ...prev, [key]: { phase: "error", message } } : prev));
      });
  }

  function handleRetry() {
    setChecklistState({ phase: "loading" });
    setLoadAttempt((n) => n + 1);
  }

  /** The tools ticked for a found server that was listed, else undefined. */
  function foundToolsOf(item: PreflightItem): string[] | undefined {
    const key = itemKey(item);
    const listing = listings[key];
    if (!isFoundServer(item) || listing?.phase !== "done" || listing.result.status !== "listed") return undefined;
    return Array.from(chosen[key] ?? []);
  }

  async function handleApprove() {
    if (checklistState.phase !== "loaded" || submittingRef.current) return;
    submittingRef.current = true;
    setSubmitting(true);
    setSubmitError(null);
    onStartingChange?.(true);
    let started = false;
    try {
      // Deliberately no abort signal: once sent, the start is seen through.
      const runId = await startRun(
        blueprint.plan_id,
        allItems.map((item) => ({
          agent_id: item.agent_id,
          node_id: item.node_id,
          approved: approved.has(itemKey(item)),
          ...(foundToolsOf(item) ? { tools: foundToolsOf(item) } : {}),
        }))
      );
      started = true;
      submittingRef.current = false;
      onStartingChange?.(false);
      onStarted(runId);
    } catch (error) {
      setSubmitError(error instanceof Error ? error.message : "Starting the run failed.");
    } finally {
      if (!started) {
        submittingRef.current = false;
        onStartingChange?.(false);
        setSubmitting(false);
      }
    }
  }

  /** One checklist row. Story 4.3d: a recommended found server's
   * alternatives follow it, collapsed. */
  function renderItem(item: PreflightItem, alternatives: PreflightItem[] = []) {
    const key = itemKey(item);
    const checked = approved.has(key);
    const configured = isConfiguredServer(item);
    const foundOnline = isFoundServer(item);
    const custom = isCustomServer(item);
    const leadUnusable = foundOnline && cantTick(item);
    // Story 4.3e: the services considered that have no official server.
    const withoutOfficial = foundOnline ? (item.without_official ?? []) : [];
    const otherCount = alternatives.length + withoutOfficial.length;
    return (
      <div key={key}>
        <label
          className="flex cursor-pointer items-start gap-space-3 rounded-md px-space-2 py-space-2 hover:bg-bg dark:hover:bg-bg-dark"
        >
          <input
            type="checkbox"
            checked={checked}
            onChange={(event) => toggle(item, event.target.checked)}
            disabled={(foundOnline && cantTick(item)) || (custom && item.blocked_by_policy === true)}
            className="mt-[2px] h-[18px] w-[18px] flex-shrink-0 cursor-pointer rounded-sm accent-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2"
          />
          <span className="min-w-0 flex-1">
            <span className="flex flex-wrap items-center gap-space-2">
              <span
                className={
                  item.unnamed
                    ? "text-[13px] font-semibold italic text-text2 dark:text-text2-dark"
                    : "break-all font-mono text-[13px] font-semibold text-text1 dark:text-text1-dark"
                }
              >
                {item.target}
              </span>
              <span
                className={
                  item.kind === "mcp"
                    ? "rounded-full bg-status-completed/15 px-space-2 py-[2px] text-[10px] font-bold uppercase tracking-wide text-[#1F7A45] dark:text-status-completed-dark"
                    : "rounded-full bg-accent/12 px-space-2 py-[2px] text-[10px] font-bold uppercase tracking-wide text-[#1D6FA0] dark:text-status-executing-dark"
                }
              >
                {item.kind === "mcp" ? "mcp server" : "read"}
              </span>
              {foundOnline && item.recommended && (
                <span
                  data-testid="found-server-recommended"
                  className="rounded-full border border-accent px-space-2 py-[1px] text-[11px] font-semibold text-text1 dark:text-text1-dark"
                >
                  Recommended
                </span>
              )}
              {/* Story 4.5: every MCP row's source, the same way for every kind. */}
              {item.kind === "mcp" && item.source_label && (
                <span data-testid="mcp-source-label" className="text-label text-text2 dark:text-text2-dark">
                  {sourceText(item)}
                </span>
              )}
              {!item.required && (
                <span className="rounded-full border border-black/15 px-space-2 py-[1px] text-label text-text2 dark:border-white/15 dark:text-text2-dark">
                  optional
                </span>
              )}
            </span>
            {sensitiveNote(item) && (
              <span className="mt-[3px] block text-label font-semibold text-status-trouble dark:text-status-trouble-dark">
                {sensitiveNote(item)}
              </span>
            )}
            {serverStatusNote(item) && (
              <span className="mt-[3px] block text-label font-semibold text-status-trouble dark:text-status-trouble-dark">
                {serverStatusNote(item)}
              </span>
            )}
            {configured && item.grant_name_only && (
              <span className="mt-[3px] block text-label text-text2 dark:text-text2-dark">
                {GRANT_NAME_ONLY_NOTE}
              </span>
            )}
            {configured && item.uses_credentials && (
              <span className="mt-[3px] block text-label text-text2 dark:text-text2-dark">
                {CREDENTIALS_NOTE}
              </span>
            )}
            <span className="mt-[3px] block text-label text-text2 dark:text-text2-dark">
              {itemNote(item)}
            </span>
          </span>
        </label>
        {configured && <ServerTools item={item} />}
        {custom && (
          <CustomServerDetails planId={blueprint.plan_id} item={item} spec={specs[key]} onViewSpec={() => toggleSpec(item)} />
        )}
        {foundOnline && (
          <FoundServerDetails
            item={item}
            listing={listings[key]}
            chosen={chosen[key]}
            onToggleTool={(tool, on) => toggleTool(item, tool, on)}
          />
        )}
        {otherCount > 0 && (
          <details
            data-testid="found-server-alternatives"
            // Story 4.3d: when this row can't be used, the others are shown
            // straight away (none is ticked for you).
            open={leadUnusable && alternatives.length > 0}
            className="mb-space-2 ml-[38px] rounded-md border border-black/10 dark:border-white/10"
          >
            <summary className="cursor-pointer rounded-sm px-space-2 py-space-1 text-label font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text1-dark">
              {alternativesLine(item, otherCount, leadUnusable && alternatives.length > 0)}
            </summary>
            <div className="flex flex-col gap-[2px]">
              {alternatives.map((alternative) => renderItem(alternative))}
              {withoutOfficial.map((other) => (
                <NoOfficialServer key={other.title} service={other} />
              ))}
            </div>
          </details>
        )}
      </div>
    );
  }

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto px-space-5 py-space-6">
      <button
        type="button"
        aria-label="Close access review"
        tabIndex={-1}
        onClick={requestClose}
        className="fixed inset-0 bg-text1/32 dark:bg-black/50"
      />

      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={DIALOG_HEADING_ID}
        className="relative flex max-h-full w-full max-w-[760px] flex-col overflow-hidden rounded-lg bg-surface shadow-[0_6px_24px_rgba(45,156,219,.10),0_12px_40px_rgba(26,26,46,.18)] dark:bg-surface-dark"
      >
        <div className="border-b border-black/5 px-space-5 py-space-5 dark:border-white/10">
          <div className="flex items-start justify-between gap-space-3">
            <div>
              <h2 id={DIALOG_HEADING_ID} className="text-heading-sm font-bold text-text1 dark:text-text1-dark">
                Review access before this run starts
              </h2>
              <p className="mt-space-1 text-small leading-relaxed text-text2 dark:text-text2-dark">
                These agents are requesting access to run{" "}
                <strong className="font-semibold text-text1 dark:text-text1-dark">{blueprint.intent}</strong>.
                Approve or reject each item individually. Only checked items are granted, for this run only.
              </p>
            </div>
            <button
              type="button"
              aria-label="Close access review"
              onClick={requestClose}
              aria-disabled={submitting}
              className="flex h-[30px] aria-disabled:opacity-50 w-[30px] flex-shrink-0 items-center justify-center rounded-sm border border-black/10 bg-bg text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text2-dark"
            >
              &times;
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-space-5 py-space-2">
          {checklistState.phase === "loading" && (
            <p className="py-space-4 text-small text-text2 dark:text-text2-dark">Loading…</p>
          )}

          {checklistState.phase === "error" && (
            <div className="flex flex-wrap items-center gap-space-3 py-space-4">
              <p role="alert" className="text-small text-status-failed dark:text-status-failed-dark">
                {checklistState.message}
              </p>
              <button
                type="button"
                onClick={handleRetry}
                className="rounded-md border border-black/15 bg-surface px-space-3 py-space-1 text-small font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark"
              >
                Try again
              </button>
            </div>
          )}

          {registryNotes.length > 0 && (
            <ul aria-label="MCP Registry search" className="pt-space-3 text-small text-text2 dark:text-text2-dark">
              {registryNotes.map((note) => (
                <li key={note}>{note}.</li>
              ))}
            </ul>
          )}

          {checklistState.phase === "loaded" && allItems.length === 0 && (
            <p className="py-space-4 text-small text-text2 dark:text-text2-dark">
              This plan doesn&apos;t need access to any of your files or MCP servers, so there&apos;s nothing to
              approve.
            </p>
          )}

          {allItems.length > 0 && groups.map((group) => {
            const agent = agentsById.get(group.agent_id);
            const selected = group.items.filter((item) => approved.has(itemKey(item))).length;
            return (
              <section
                key={group.agent_id}
                aria-label={`Access for ${group.agent_id}`}
                className="border-b border-black/5 py-space-4 last:border-b-0 dark:border-white/10"
              >
                <div className="mb-space-3 flex items-center justify-between gap-space-3">
                  <div className="flex min-w-0 flex-wrap items-baseline gap-space-2">
                    <span className="text-body font-bold text-text1 dark:text-text1-dark">{group.agent_id}</span>
                    <span className="text-label text-text2 dark:text-text2-dark">
                      {agent?.parent_id === null ? "Orchestrator" : agent?.responsibility}
                    </span>
                  </div>
                  {group.items.length > 0 && (
                    <span className="flex-shrink-0 rounded-full border border-black/10 bg-bg px-space-3 py-[3px] text-label font-semibold text-text2 dark:border-white/10 dark:bg-bg-dark dark:text-text2-dark">
                      {selected} of {group.items.length} selected
                    </span>
                  )}
                </div>

                {group.items.length === 0 ? (
                  <p className="text-small text-text2 dark:text-text2-dark">No file or MCP access requested</p>
                ) : (
                  <div className="flex flex-col gap-[2px]">
                    {group.items
                      .filter((item) => !isAlternative(item, group.items))
                      .map((item) => renderItem(item, alternativesOf(item, group.items)))}
                  </div>
                )}
              </section>
            );
          })}

          {customServers.length > 0 && <CustomServers servers={customServers} />}

          {otherServers.length > 0 && <OtherServers servers={otherServers} />}
        </div>

        <div className="flex flex-wrap items-center justify-between gap-space-3 border-t border-black/5 bg-bg px-space-5 py-space-4 dark:border-white/10 dark:bg-bg-dark">
          <p className="text-small text-text2 dark:text-text2-dark">
            {checklistState.phase === "loaded" ? (
              <>
                <strong className="text-text1 dark:text-text1-dark">
                  {approvedCount} of {allItems.length}
                </strong>{" "}
                items approved across {groups.length} agent{groups.length === 1 ? "" : "s"}
              </>
            ) : (
              " "
            )}
          </p>
          <div className="flex gap-space-2">
            <button
              type="button"
              onClick={() => {
                // Unticking a found server cancels its listing.
                for (const controller of listingControllers.current.values()) controller.abort();
                listingControllers.current.clear();
                setListings((prev) =>
                  Object.fromEntries(Object.entries(prev).filter(([, listing]) => listing.phase !== "listing"))
                );
                setApproved(new Set());
              }}
              disabled={checklistState.phase !== "loaded" || submitting}
              className="rounded-md border border-black/15 bg-surface px-space-4 py-space-2 text-small font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark"
            >
              Reject all
            </button>
            <button
              type="button"
              onClick={() => void handleApprove()}
              disabled={checklistState.phase !== "loaded" || submitting || listingNow}
              className="rounded-md bg-accent px-space-4 py-space-2 text-small font-semibold text-white shadow-[0_2px_8px_rgba(45,156,219,.28)] transition-transform active:scale-[0.98] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:opacity-50"
            >
              {submitting ? "Starting…" : listingNow ? "Listing tools…" : "Approve & Run"}
            </button>
          </div>
        </div>

        {submitError && (
          <p
            role="alert"
            className="border-t border-black/5 px-space-5 py-space-3 text-small text-status-failed dark:border-white/10 dark:text-status-failed-dark"
          >
            {submitError}
          </p>
        )}
      </div>
    </div>
  );
}
