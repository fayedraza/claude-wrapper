import { Fragment } from "react";

import { NONE_YET, type Telemetry } from "./telemetry";

/** A figure, with the bare dash read out as words. */
function Figure({ text }: { text: string }) {
  const parts = text.split(NONE_YET);
  return (
    <>
      {parts.map((part, index) => (
        <Fragment key={index}>
          {index > 0 && (
            <span role="img" aria-label="none yet">
              {NONE_YET}
            </span>
          )}
          {part}
        </Fragment>
      ))}
    </>
  );
}

/** Expected vs actual, as plain text (Story 3.5). */
export default function TelemetryLine({
  telemetry,
  testId,
  label,
  extra,
}: {
  telemetry: Telemetry;
  testId: string;
  label?: string;
  extra?: string;
}) {
  // Fixed slots, so each keeps its place (and key) as the figures change.
  const items = [telemetry.tokens, telemetry.time, telemetry.cancelled, extra ?? null];
  return (
    <div data-testid={testId} className="mt-space-2 flex flex-wrap gap-x-space-4 gap-y-space-1 text-label text-text2 dark:text-text2-dark">
      {label && <span className="font-semibold text-text1 dark:text-text1-dark">{label}</span>}
      {items.map(
        (item, slot) =>
          item && (
            <span key={slot}>
              <Figure text={item} />
            </span>
          )
      )}
    </div>
  );
}
