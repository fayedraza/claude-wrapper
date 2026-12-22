"use client";

import { useCallback, useEffect, useState } from "react";

import { dismissKeep, KeepRequestError, listKeepOffers, type KeepOffer, type KeepOffers } from "@/lib/runs-api";
import { SECONDARY_BUTTON } from "./buttons";

const EMPTY: KeepOffers = { offers: [], places: [], hold_minutes: 0 };

/** Story 4.3b: the finished run's Keep offers. Read when `ready` turns true
 * (the run's status is terminal) and again on `reload`. */
export function useKeepOffers(runId: string, ready: boolean) {
  const [data, setData] = useState<KeepOffers>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController();
    listKeepOffers(runId, controller.signal)
      .then((found) => {
        setData(found);
        setError(null);
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : "Loading failed.");
      });
    return () => controller.abort();
  }, [runId, ready, version]);
  const reload = useCallback(() => setVersion((n) => n + 1), []);
  const replace = useCallback((offer: KeepOffer) => {
    setData((all) => ({
      ...all,
      offers: all.offers.map((o) => (o.server === offer.server && o.scope === offer.scope ? offer : o)),
    }));
  }, []);
  const dismiss = useCallback(
    async (offer: KeepOffer) => {
      try {
        setData(await dismissKeep(runId, offer));
      } catch (err) {
        // Something changed meanwhile (e.g. kept elsewhere): read it again.
        if (err instanceof KeepRequestError && err.status === 409) reload();
        throw err;
      }
    },
    [runId, reload]
  );
  return { ...(ready ? data : EMPTY), error: ready ? error : null, reload, replace, dismiss };
}

interface KeepOfferLineProps {
  offer: KeepOffer;
  onKeep: (button: HTMLButtonElement) => void;
  /** Dismiss it; on success the line goes, and focus moves on. */
  onDismiss: () => Promise<void>;
}

/** One offer: "Keep <name> in your Claude Code config" with Keep… and
 * Not now, or what became of it. */
export function KeepOfferLine({ offer, onKeep, onDismiss }: KeepOfferLineProps) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  if (offer.state === "dismissed") return null;
  return (
    <div data-testid="keep-offer-run" data-state={offer.state} className="mt-space-2 text-small">
      <div className="flex flex-wrap items-center gap-space-2">
        <span className="break-words text-text1 dark:text-text1-dark">{offer.message}</span>
        {offer.state === "offered" && (
          <>
            <button
              type="button"
              aria-label={`Keep ${offer.config_name}`}
              onClick={(event) => onKeep(event.currentTarget)}
              className={SECONDARY_BUTTON}
            >
              Keep…
            </button>
            <button
              type="button"
              aria-label={`Not now: ${offer.config_name}`}
              aria-disabled={busy}
              onClick={() => {
                if (busy) return;
                setBusy(true);
                setError(null);
                onDismiss()
                  .catch((err: unknown) => setError(err instanceof Error ? err.message : "Dismissing failed."))
                  .finally(() => setBusy(false));
              }}
              className={SECONDARY_BUTTON}
            >
              Not now
            </button>
          </>
        )}
      </div>
      {offer.state === "kept" && offer.env_notes.length > 0 && (
        <ul className="mt-space-1 list-disc pl-space-4 text-text2 dark:text-text2-dark">
          {offer.env_notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {error && (
        <p role="alert" className="mt-space-1 text-status-failed dark:text-status-failed-dark">
          {error}
        </p>
      )}
    </div>
  );
}
