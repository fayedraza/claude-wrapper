/**
 * Shared number formats for estimates and live telemetry (Stories 2.3 and
 * 3.5), so the plan screen and the run show figures the same way.
 */

/** Whole seconds, minutes and hours, e.g. "3s", "2m 5s" or "1h 2m 5s". No
 * fractions: estimates aren't that precise, and elapsed time ticks by the
 * second. */
export function formatDuration(seconds: number): string {
  const rounded = Math.max(0, Math.round(seconds));
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const remainingSeconds = rounded % 60;
  if (hours > 0) return `${hours}h ${minutes}m ${remainingSeconds}s`;
  if (minutes > 0) return `${minutes}m ${remainingSeconds}s`;
  return `${remainingSeconds}s`;
}

/** e.g. "12,000 tokens": grouped for readability. */
export function formatTokens(tokens: number): string {
  return `${tokens.toLocaleString()} token${tokens === 1 ? "" : "s"}`;
}

/** A short count, e.g. "850", "7.2k", "5k" or "1.3M", where space is tight
 * or several figures share a line. */
export function formatTokenCount(tokens: number): string {
  const short = (value: number, unit: string) => `${value.toFixed(1).replace(/\.0$/, "")}${unit}`;
  if (tokens < 1000) return String(tokens);
  if (tokens < 999_950) return short(tokens / 1000, "k");
  return short(tokens / 1_000_000, "M");
}
