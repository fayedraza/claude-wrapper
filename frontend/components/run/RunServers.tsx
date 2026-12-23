"use client";

import { useEffect, useRef, useState } from "react";

import { isRunFinished, revokeServer, TERMINAL_STATUSES, type RunView, type ServerRevocation } from "@/lib/runs-api";
import { revokedKeys, serverKey, serverLabel, serversInUse, sharesName, type ServerInUse } from "@/lib/tool-activity";
import { SECONDARY_BUTTON } from "./buttons";

const REVOKE_BUTTON =
  "rounded-sm border border-status-failed/40 bg-surface px-space-3 py-[3px] text-label font-semibold text-[#B03A2E] focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 aria-disabled:opacity-60 dark:border-status-failed-dark/50 dark:bg-bg-dark dark:text-status-failed-dark";

/** Story 4.2: a server's name, crossed out once revoked, with its origin
 * and, if revoked, the word "revoked" (never the strike alone). */
export function ServerNames({ servers, among }: { servers: ServerInUse[]; among?: ServerInUse[] }) {
  const all = among ?? servers;
  return (
    <>
      {servers.map((server, index) => (
        <span key={serverKey(server.name, server.scope)} data-revoked={server.revoked || undefined}>
          {index > 0 && ", "}
          {server.revoked ? <s>{server.name}</s> : server.name}
          {serverLabel(server, all).slice(server.name.length)}
        </span>
      ))}
    </>
  );
}

interface RunServer extends ServerInUse {
  /** The unfinished agents approved to use it. */
  agents: string[];
}

/** Every server the run's agents use, once each by name. */
function runServers(run: RunView): RunServer[] {
  const revoked = revokedKeys(run);
  const found = new Map<string, RunServer>();
  for (const agent of run.agents) {
    const unfinished = agent.status === null || !TERMINAL_STATUSES.has(agent.status);
    for (const server of serversInUse(agent, revoked)) {
      const key = serverKey(server.name, server.scope);
      const entry = found.get(key) ?? { ...server, agents: [] };
      entry.revoked = entry.revoked || server.revoked;
      if (unfinished) entry.agents.push(agent.agent_id);
      found.set(key, entry);
    }
  }
  return [...found.values()];
}

function timeOf(at: string): string {
  const date = new Date(at);
  return Number.isNaN(date.getTime()) ? at : date.toLocaleTimeString();
}

/** e.g. "github revoked at 10:42:03; stopped: a, b". */
export function revocationLine(revocation: ServerRevocation): string {
  const stopped = revocation.stopped.length > 0 ? revocation.stopped.join(", ") : "none";
  const via = revocation.source === "grant" ? " (permission revoked)" : "";
  return `${revocation.server} revoked at ${timeOf(revocation.at)}${via}; stopped: ${stopped}`;
}

function ServerRow({
  runId,
  server,
  servers,
  canRevoke,
}: {
  runId: string;
  server: RunServer;
  servers: RunServer[];
  canRevoke: boolean;
}) {
  // "github", or "github (project scope)" beside a same-named server.
  const shown = sharesName(server, servers) ? `${server.name} (${server.scope} scope)` : server.name;
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  // Revoked from here: no second Revoke while the live update comes.
  const [done, setDone] = useState(false);
  const revokeRef = useRef<HTMLButtonElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const noteRef = useRef<HTMLParagraphElement>(null);
  // Where focus goes once the question closes: back to Revoke, or (after a
  // revoke) to what it did.
  const focusNext = useRef<"revoke" | "note" | null>(null);
  useEffect(() => {
    if (confirming) {
      confirmRef.current?.focus();
      return;
    }
    const next = focusNext.current;
    focusNext.current = null;
    if (next === "revoke") revokeRef.current?.focus();
    if (next === "note") noteRef.current?.focus();
  }, [confirming]);

  const confirm = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const result = await revokeServer(runId, server.name, server.scope);
      setNote(result.message);
      setDone(true);
      focusNext.current = "note";
      setConfirming(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Revoking failed.");
    } finally {
      setBusy(false);
    }
  };

  const using = server.agents.length > 0 ? `Used by ${server.agents.join(", ")}` : "No agent left to use it";
  return (
    <li
      data-testid={`run-server-${server.name}`}
      data-scope={server.scope}
      data-revoked={server.revoked || undefined}
      className="py-space-1"
    >
      <div className="flex flex-wrap items-center justify-between gap-space-2">
        <p className="min-w-0 break-words text-small text-text1 dark:text-text1-dark">
          <ServerNames servers={[server]} among={servers} />
          <span className="text-text2 dark:text-text2-dark"> · {using}</span>
        </p>
        {canRevoke && !server.revoked && !done && !confirming && (
          <button
            ref={revokeRef}
            type="button"
            aria-label={`Revoke ${shown}`}
            onClick={() => setConfirming(true)}
            className={REVOKE_BUTTON}
          >
            Revoke
          </button>
        )}
      </div>
      {confirming && !server.revoked && (
        <div role="group" aria-label={`Revoke ${shown}?`} className="mt-space-1 flex flex-wrap items-center gap-space-2">
          <p className="text-small text-text1 dark:text-text1-dark">
            Cut off every agent using {shown} in this run?
          </p>
          <button ref={confirmRef} type="button" aria-disabled={busy} onClick={confirm} className={REVOKE_BUTTON}>
            {busy ? "Revoking…" : `Revoke ${shown}`}
          </button>
          <button
            type="button"
            onClick={() => {
              focusNext.current = "revoke";
              setConfirming(false);
            }}
            className={SECONDARY_BUTTON}
          >
            Cancel
          </button>
        </div>
      )}
      {error && (
        <p role="alert" className="mt-space-1 text-small text-status-failed dark:text-status-failed-dark">
          Not revoked. {error}
        </p>
      )}
      <p
        ref={noteRef}
        tabIndex={-1}
        aria-live="polite"
        className="text-label text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent dark:text-text2-dark"
      >
        {note}
      </p>
    </li>
  );
}

/**
 * Story 4.2: the MCP servers this run's agents use, each with Revoke while
 * the run goes on, and the run's revoke history. Revoking asks first, then
 * cuts off every agent using it in this run.
 */
export default function RunServers({ run }: { run: RunView }) {
  const servers = runServers(run);
  const history = run.revocations ?? [];
  if (servers.length === 0 && history.length === 0) return null;
  const canRevoke = !isRunFinished(run);
  return (
    <section aria-labelledby="run-servers-heading" data-testid="run-servers" className="mt-space-3">
      <h3
        id="run-servers-heading"
        className="text-label font-bold uppercase tracking-wide text-text2 dark:text-text2-dark"
      >
        MCP servers in use
      </h3>
      {servers.length > 0 && (
        <ul className="mt-space-1">
          {servers.map((server) => (
            <ServerRow
              key={serverKey(server.name, server.scope)}
              runId={run.run_id}
              server={server}
              servers={servers}
              canRevoke={canRevoke}
            />
          ))}
        </ul>
      )}
      {history.length > 0 && (
        <ul aria-label="Revoke history" data-testid="revoke-history" className="mt-space-1 list-disc pl-space-4">
          {history.map((revocation) => (
            <li key={`${revocation.server}:${revocation.scope}:${revocation.at}`} className="text-small text-text2 dark:text-text2-dark">
              {revocationLine(revocation)}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
