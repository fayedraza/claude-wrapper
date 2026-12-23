"use client";

import { useEffect, useId, useRef, useState } from "react";

import { isAbortError } from "@/lib/api-fetch";
import {
  tryCustomTool,
  type CustomTryResult,
  type PreflightItem,
  type TryParam,
  type TryTool,
} from "@/lib/preflight-api";

/** Story 4.6: "Test it" on a custom server's Pre-Flight row, collapsed by
 * default, usable before it is approved:
 *
 * - Try a tool: pick a tool, fill its inputs (a form from its params) and
 *   press Run it. Nothing is sent until then; a tool that can make changes
 *   asks once more. The backend starts the server, calls that one tool and
 *   stops it. The result is shown as plain text, never HTML. A key typed
 *   here stays in this panel's memory (until Pre-Flight closes) and is sent
 *   with each call only.
 * - Open in MCP Inspector: a command to copy and run in your own terminal.
 */

const BUTTON =
  "rounded-md border border-black/15 bg-surface px-space-3 py-[3px] text-label font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 disabled:cursor-not-allowed disabled:opacity-60 dark:border-white/15 dark:bg-surface-dark dark:text-text1-dark";
const INPUT =
  "min-w-0 flex-1 rounded-md border border-black/15 bg-bg px-space-2 py-[3px] font-mono text-[12px] text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/15 dark:bg-bg-dark dark:text-text1-dark";

type Phase =
  | { phase: "idle" }
  | { phase: "confirm" }
  | { phase: "running" }
  | { phase: "done"; result: CustomTryResult }
  | { phase: "error"; message: string };

/** The form's values as the tool's arguments: empty fields left out, and
 * numbers and booleans as such. A value that isn't one is an error naming
 * the field. */
export function toArguments(tool: TryTool, values: Record<string, string>): Record<string, unknown> | string {
  const out: Record<string, unknown> = {};
  for (const param of tool.params) {
    const raw = values[param.name] ?? "";
    if (raw === "") {
      if (param.required) return `${param.name}: required`;
      continue;
    }
    if (param.type === "integer" || param.type === "number") {
      const value = Number(raw);
      if (raw.trim() === "" || !Number.isFinite(value) || (param.type === "integer" && !Number.isInteger(value))) {
        return `${param.name}: must be ${param.type === "integer" ? "an integer" : "a number"}`;
      }
      out[param.name] = value;
    } else if (param.type === "boolean") {
      out[param.name] = raw === "true";
    } else {
      out[param.name] = raw;
    }
  }
  return out;
}

function ParamField({
  param,
  value,
  onChange,
  idPrefix,
}: {
  param: TryParam;
  value: string;
  onChange: (value: string) => void;
  idPrefix: string;
}) {
  const id = `${idPrefix}-${param.name}`;
  return (
    <div className="flex flex-col gap-[2px]">
      <div className="flex flex-wrap items-baseline gap-space-2">
        <label htmlFor={id} className="font-mono text-[12px] font-semibold text-text1 dark:text-text1-dark">
          {param.name}
        </label>
        <span className="text-[11px]">
          {param.type} · in {param.location}
          {param.required ? " · required" : ""}
        </span>
      </div>
      {param.type === "boolean" ? (
        <select id={id} value={value} onChange={(event) => onChange(event.target.value)} className={INPUT}>
          <option value="">{param.required ? "choose" : "leave out"}</option>
          <option value="true">true</option>
          <option value="false">false</option>
        </select>
      ) : (
        <input
          id={id}
          // Text, so a bad number reaches toArguments as typed and is named.
          type="text"
          inputMode={param.type === "integer" ? "numeric" : param.type === "number" ? "decimal" : undefined}
          value={value}
          required={param.required}
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => onChange(event.target.value)}
          className={INPUT}
        />
      )}
      {param.description && <span className="text-[11px]">{param.description}</span>}
    </div>
  );
}

export function CustomServerTest({ planId, item }: { planId: string; item: PreflightItem }) {
  const tools = item.try_tools ?? [];
  const needsKey = Boolean(item.key_note);
  const host = item.host ?? "its API";
  const idPrefix = useId().replace(/:/g, "");
  const [toolName, setToolName] = useState(tools[0]?.name ?? "");
  const [values, setValues] = useState<Record<string, string>>({});
  // In memory only, for this panel's life: never stored.
  const [key, setKey] = useState("");
  const [state, setState] = useState<Phase>({ phase: "idle" });
  const [copied, setCopied] = useState<"idle" | "copied" | "failed">("idle");
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => () => abortRef.current?.abort(), []);

  const tool = tools.find((t) => t.name === toolName) ?? tools[0];

  function chooseTool(name: string) {
    setToolName(name);
    setValues({});
    setState({ phase: "idle" });
  }

  async function run() {
    if (!tool) return;
    const args = toArguments(tool, values);
    if (typeof args === "string") {
      setState({ phase: "error", message: args });
      return;
    }
    if (needsKey && !key) {
      setState({ phase: "error", message: "Enter its API key first: it is used for this call only." });
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setState({ phase: "running" });
    try {
      const result = await tryCustomTool(planId, item.target, tool.name, args, needsKey ? key : null, controller.signal);
      setState({ phase: "done", result });
    } catch (error) {
      if (isAbortError(error)) return;
      setState({ phase: "error", message: error instanceof Error ? error.message : "Trying the tool failed." });
    }
  }

  function onRun() {
    if (!tool) return;
    if (tool.can_make_changes && state.phase !== "confirm") {
      setState({ phase: "confirm" });
      return;
    }
    void run();
  }

  async function copy() {
    if (!item.inspector) return;
    try {
      await navigator.clipboard.writeText(item.inspector.command);
      setCopied("copied");
    } catch {
      setCopied("failed");
    }
  }

  const running = state.phase === "running";
  return (
    <details data-testid="custom-server-test" className="mt-space-1 rounded-md border border-black/10 dark:border-white/10">
      <summary className="cursor-pointer rounded-sm px-space-2 py-space-1 text-label font-semibold text-text1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:text-text1-dark">
        Test it
      </summary>
      <div className="flex flex-col gap-space-3 px-space-2 pb-space-2">
        <section aria-labelledby={`${idPrefix}-try`} className="flex flex-col gap-space-2">
          <h4 id={`${idPrefix}-try`} className="font-semibold text-text1 dark:text-text1-dark">
            Try a tool
          </h4>
          {tools.length === 0 ? (
            <p>It has no tools to try.</p>
          ) : (
            <>
              <div className="flex flex-wrap items-center gap-space-2">
                <label htmlFor={`${idPrefix}-tool`} className="font-semibold text-text1 dark:text-text1-dark">
                  Tool
                </label>
                <select
                  id={`${idPrefix}-tool`}
                  value={tool?.name ?? ""}
                  onChange={(event) => chooseTool(event.target.value)}
                  className={INPUT}
                >
                  {tools.map((t) => (
                    <option key={t.name} value={t.name}>
                      {t.name}
                      {t.can_make_changes ? " (can make changes)" : ""}
                    </option>
                  ))}
                </select>
              </div>
              {tool && (
                <p data-testid="custom-try-request" className="font-mono text-[12px]">
                  {tool.method} on {host}
                  {tool.can_make_changes ? " · can make changes" : ""}
                </p>
              )}
              {tool?.description && <p>{tool.description}</p>}
              {tool?.params.map((param) => (
                <ParamField
                  key={`${tool.name}\u0000${param.name}`}
                  param={param}
                  idPrefix={`${idPrefix}-${tool.name}`}
                  value={values[param.name] ?? ""}
                  onChange={(value) => setValues((current) => ({ ...current, [param.name]: value }))}
                />
              ))}
              {needsKey && (
                <div className="flex flex-col gap-[2px]">
                  <label htmlFor={`${idPrefix}-key`} className="font-semibold text-text1 dark:text-text1-dark">
                    API key
                  </label>
                  <input
                    id={`${idPrefix}-key`}
                    type="password"
                    value={key}
                    autoComplete="off"
                    spellCheck={false}
                    onChange={(event) => setKey(event.target.value)}
                    className={INPUT}
                  />
                  <span className="text-[11px]">Used for this call only: never saved, logged or shown again.</span>
                </div>
              )}
              <p data-testid="custom-try-note" className="font-semibold text-status-trouble dark:text-status-trouble-dark">
                This makes a real request to {host} when you press Run it.
              </p>
              {state.phase === "confirm" && tool ? (
                <div role="alert" data-testid="custom-try-confirm" className="flex flex-wrap items-center gap-space-2">
                  <span className="font-semibold text-text1 dark:text-text1-dark">
                    {tool.name} can make changes on {host}. Run it anyway?
                  </span>
                  <button type="button" onClick={() => void run()} className={BUTTON}>
                    Yes, run it
                  </button>
                  <button type="button" onClick={() => setState({ phase: "idle" })} className={BUTTON}>
                    Cancel
                  </button>
                </div>
              ) : (
                <div>
                  <button type="button" onClick={onRun} disabled={running} className={BUTTON}>
                    {running ? "Running…" : "Run it"}
                  </button>
                </div>
              )}
              {running && <p role="status">Starting it and calling {tool?.name}…</p>}
              {state.phase === "error" && (
                <p role="alert" className="font-semibold text-status-failed dark:text-status-failed-dark">
                  {state.message}
                </p>
              )}
              {state.phase === "done" && (
                <div className="flex flex-col gap-[2px]">
                  <p
                    role="status"
                    className={
                      state.result.ok
                        ? "font-semibold text-text1 dark:text-text1-dark"
                        : "font-semibold text-status-failed dark:text-status-failed-dark"
                    }
                  >
                    {state.result.ok ? "Result" : "It returned an error"}
                  </p>
                  {/* Plain text: React escapes it; never rendered as HTML. */}
                  <pre
                    data-testid="custom-try-result"
                    className="max-h-[280px] overflow-auto whitespace-pre-wrap break-all rounded-md border border-black/10 bg-bg p-space-2 font-mono text-[12px] text-text1 dark:border-white/10 dark:bg-bg-dark dark:text-text1-dark"
                  >
                    {state.result.text}
                  </pre>
                </div>
              )}
            </>
          )}
        </section>
        {item.inspector && (
          <section aria-labelledby={`${idPrefix}-inspector`} className="flex flex-col gap-space-1">
            <h4 id={`${idPrefix}-inspector`} className="font-semibold text-text1 dark:text-text1-dark">
              Open in MCP Inspector
            </h4>
            <p>Run this in your own terminal to inspect it and call its tools in the MCP Inspector:</p>
            <div className="flex flex-wrap items-center gap-space-2">
              <input
                readOnly
                aria-label="MCP Inspector command"
                data-testid="custom-inspector-command"
                value={item.inspector.command}
                onFocus={(event) => event.target.select()}
                className={INPUT}
              />
              <button type="button" onClick={() => void copy()} className={BUTTON}>
                {copied === "copied" ? "Copied" : "Copy"}
              </button>
            </div>
            {copied === "failed" && <p role="alert">Couldn&apos;t copy it: select the command and copy it yourself.</p>}
            {item.inspector.notes.map((note) => (
              <p key={note} data-testid="custom-inspector-note">
                {note}
              </p>
            ))}
          </section>
        )}
      </div>
    </details>
  );
}
