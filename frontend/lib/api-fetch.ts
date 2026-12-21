/**
 * Shared `fetch` wrapper for every backend call: applies a per-call timeout
 * and honors an optional caller `AbortSignal`, so a hung backend can never
 * leave the UI loading forever and a stale response can be cancelled.
 *
 * The timeout and the abort cover the whole request, body included: the body
 * is read here, inside the protected scope, and handed back as a fresh
 * in-memory `Response`, so callers keep using `response.ok`/`.json()` as is.
 *
 * A timeout surfaces as a readable `Error`; a caller abort is rethrown as an
 * `AbortError` so callers can tell it apart via `isAbortError` and ignore it.
 */

/** LLM-backed calls (decompose, settings propose) can legitimately take minutes. */
export const LLM_TIMEOUT_MS = 300_000;

/** Every other call (reads, writes) should answer quickly. */
export const DEFAULT_TIMEOUT_MS = 15_000;

export interface ApiFetchOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
  /**
   * Whether the call changes server state, which picks the timeout message.
   * Defaults to true for any method other than GET/HEAD. Pass `false` for a
   * POST that writes nothing (decompose, settings propose).
   */
  mutates?: boolean;
}

/**
 * Fired on `window` when a call is refused because there is no usable
 * project (Story 1.5a), so the page re-reads the current project and the
 * chooser comes back.
 */
export const PROJECT_LOST_EVENT = "claude-wrapper:project-lost";

const PROJECT_LOST_CODES = new Set(["project.not_chosen", "project.invalid_folder"]);

function announceProjectLost(url: string, status: number, text: string): void {
  if ((status !== 409 && status !== 400) || url.includes("/api/projects/") || typeof window === "undefined") return;
  try {
    const code = (JSON.parse(text) as { error_code?: unknown }).error_code;
    if (typeof code === "string" && PROJECT_LOST_CODES.has(code)) window.dispatchEvent(new Event(PROJECT_LOST_EVENT));
  } catch {
    // Not the error envelope.
  }
}

// Statuses whose Response must have a null body (the constructor throws otherwise).
const NULL_BODY_STATUSES = new Set([101, 204, 205, 304]);

/** True when the error came from the caller aborting the request (not a timeout or failure). */
export function isAbortError(error: unknown): boolean {
  return (
    typeof error === "object" && error !== null && (error as { name?: unknown }).name === "AbortError"
  );
}

function timeoutMessage(timeoutMs: number, mutates: boolean): string {
  const seconds = timeoutMs / 1000;
  if (!mutates) {
    return `The request timed out after ${seconds} s. The backend may be unavailable — please try again.`;
  }
  // A write may have reached the server before the timeout, so a blind retry
  // could apply it twice.
  return (
    `The request timed out after ${seconds} s. The change may still have been applied — ` +
    "refresh and check before retrying."
  );
}

export async function apiFetch(
  url: string,
  init: RequestInit = {},
  { timeoutMs = DEFAULT_TIMEOUT_MS, signal, mutates }: ApiFetchOptions = {}
): Promise<Response> {
  const method = (init.method ?? "GET").toUpperCase();
  const isWrite = mutates ?? (method !== "GET" && method !== "HEAD");
  const controller = new AbortController();
  let timedOut = false;

  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  // Both a caller `signal` option and an `init.signal` are honored: either
  // one aborting cancels the request.
  const callerSignals = [signal, init.signal ?? undefined].filter((s): s is AbortSignal => s != null);
  const onCallerAbort = () => controller.abort();
  for (const s of callerSignals) {
    if (s.aborted) controller.abort();
    else s.addEventListener("abort", onCallerAbort, { once: true });
  }

  try {
    const response = await fetch(url, { ...init, signal: controller.signal });
    const text = await response.text();
    announceProjectLost(url, response.status, text);
    return new Response(NULL_BODY_STATUSES.has(response.status) ? null : text, {
      status: response.status,
      statusText: response.statusText,
      headers: response.headers,
    });
  } catch (error) {
    if (timedOut) {
      throw new Error(timeoutMessage(timeoutMs, isWrite));
    }
    if (callerSignals.some((s) => s.aborted)) {
      throw new DOMException("The request was aborted.", "AbortError");
    }
    throw error;
  } finally {
    clearTimeout(timer);
    for (const s of callerSignals) s.removeEventListener("abort", onCallerAbort);
  }
}
