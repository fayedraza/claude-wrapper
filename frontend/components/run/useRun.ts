"use client";

import { useCallback, useEffect, useState } from "react";

import { followRun, RunMissingError, TERMINAL_STATUSES, type RunView } from "@/lib/runs-api";

/** Waits before reconnecting after live updates drop; after these, the
 * error and "Try again" are shown. */
export const RUN_RECONNECT_DELAYS_MS = [2_000, 4_000, 8_000];

/** Follow one run live, reconnecting as needed (Story 3.2). One connection,
 * shared by every way the run is shown. */
export function useRun(runId: string) {
  const [run, setRun] = useState<RunView | null>(null);
  const [error, setError] = useState<string | null>(null);
  // True when the run isn't stored, so there is nothing to retry.
  const [missing, setMissing] = useState(false);
  // True while dropped updates are being reconnected automatically.
  const [reconnecting, setReconnecting] = useState(false);
  // Bumped by "Try again" to reconnect after an error.
  const [connectAttempt, setConnectAttempt] = useState(0);
  // The backend's clock minus this browser's, in ms, as of the last update
  // (Story 4.1c): add it to Date.now() to time by the backend's clock.
  const [clockOffset, setClockOffset] = useState(0);

  useEffect(() => {
    let connection: AbortController | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    // True once there is nothing left to follow: the backend reported the
    // run's final status, or retries ran out.
    let done = false;

    async function follow() {
      const current = new AbortController();
      connection = current;
      let message = "Live updates stopped.";
      try {
        await followRun(
          runId,
          (next) => {
            if (current.signal.aborted) return;
            // Only the run's own status is final: every agent can be done a
            // moment before the backend records how the run ended.
            done = TERMINAL_STATUSES.has(next.status);
            failures = 0;
            setRun(next);
            const serverTime = next.server_time ? Date.parse(next.server_time) : NaN;
            setClockOffset(Number.isNaN(serverTime) ? 0 : serverTime - Date.now());
            setError(null);
            setReconnecting(false);
          },
          current.signal
        );
      } catch (err) {
        if (err instanceof Error) message = err.message;
        if (err instanceof RunMissingError && !current.signal.aborted) {
          done = true;
          setReconnecting(false);
          setMissing(true);
          return;
        }
      }
      if (current.signal.aborted || done) return;
      if (failures < RUN_RECONNECT_DELAYS_MS.length) {
        // Reconnect quietly with backoff before bothering the user.
        setReconnecting(true);
        timer = setTimeout(() => void follow(), RUN_RECONNECT_DELAYS_MS[failures]);
        failures += 1;
        return;
      }
      done = true;
      setReconnecting(false);
      setError(message);
    }

    function disconnect() {
      clearTimeout(timer);
      connection?.abort();
      connection = null;
    }

    // Browsers allow only about six connections to the backend across all
    // tabs, so a hidden tab gives its one up. Coming back reconnects, and
    // the first message is always the full current state.
    function onVisibilityChange() {
      if (document.hidden) disconnect();
      else if (connection === null && !done) void follow();
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    if (!document.hidden) void follow();
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      disconnect();
    };
  }, [runId, connectAttempt]);

  const retry = useCallback(() => {
    setError(null);
    setReconnecting(true);
    setConnectAttempt((n) => n + 1);
  }, []);

  const reload = useCallback(() => setConnectAttempt((n) => n + 1), []);

  return { run, error, missing, reconnecting, retry, reload, clockOffset };
}
