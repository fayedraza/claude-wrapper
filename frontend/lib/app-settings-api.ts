/**
 * Client for the app's own settings (Story 4.3a), kept by the backend in
 * `~/.claude-wrapper/settings.json`. Mirrors `backend/projects/app_settings.py`.
 */

import { apiFetch } from "@/lib/api-fetch";
import { readErrorMessage } from "@/lib/settings-api";

export interface AppSettings {
  /** Search the public MCP Registry when none of your servers fits. On by default. */
  registry_search: boolean;
  /** Story 4.4: build a custom MCP server (FastMCP, from a tool spec) when a
   * service has no official one. On by default. */
  build_custom_servers: boolean;
}

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

export async function getAppSettings(signal?: AbortSignal): Promise<AppSettings> {
  const response = await apiFetch(`${API_BASE_URL}/api/app-settings`, {}, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Loading settings failed (${response.status}).`));
  return (await response.json()) as AppSettings;
}

export async function saveAppSettings(settings: AppSettings): Promise<AppSettings> {
  const response = await apiFetch(`${API_BASE_URL}/api/app-settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(settings),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Saving settings failed (${response.status}).`));
  return (await response.json()) as AppSettings;
}
