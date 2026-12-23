/**
 * Client for the Permission Manager backend (FR-6 + the standing half of
 * FR-5 -- "future runs respect it automatically").
 *
 * Mirrors `backend/brain/settings_router/models.py`'s permission-grant
 * models and `backend/gateway/errors.py` exactly -- these types are the
 * wire contract, not independently designed. Grants persist in one of two
 * files, chosen by `scope`: `"local"` (personal, `.claude/settings.local.json`,
 * not committed) or `"team"` (shared, `.claude/settings.json`, usually
 * committed).
 */

import { apiFetch } from "./api-fetch";
import { readErrorMessage } from "./settings-api";

export type PermissionGrantKind = "file" | "mcp";

// Which settings file a grant lives in -- see module docstring.
export type GrantScope = "local" | "team";

export interface PermissionGrant {
  id: string;
  kind: PermissionGrantKind;
  target: string;
  scope: GrantScope;
  // Display-only: for a "file" grant, whether that path exists on disk right
  // now. Always null/undefined for "mcp" (reachability isn't a filesystem
  // check). Never affects add/update -- targets are never validated for
  // existence at write time, this is only a UI hint.
  exists?: boolean | null;
}

export interface PermissionGrantsList {
  grants: PermissionGrant[];
}

export interface UpdatePermissionGrantFields {
  kind?: PermissionGrantKind;
  target?: string;
  scope?: GrantScope;
}

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

/** FR-6: list every grant currently persisted, across both local and team scope. */
export async function listPermissionGrants(signal?: AbortSignal): Promise<PermissionGrantsList> {
  const response = await apiFetch(`${API_BASE_URL}/api/permission-grants`, {}, { signal });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Loading permission grants failed (${response.status}).`));
  }

  return (await response.json()) as PermissionGrantsList;
}

/**
 * FR-6: add a grant anytime, no run required, to whichever scope (`local`
 * by default). Idempotent for an already-granted `kind`+`target` pair
 * within that same scope -- the existing grant is returned, not
 * duplicated.
 */
export async function addPermissionGrant(
  kind: PermissionGrantKind,
  target: string,
  scope: GrantScope = "local"
): Promise<PermissionGrant> {
  const response = await apiFetch(`${API_BASE_URL}/api/permission-grants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, target, scope }),
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Adding this grant failed (${response.status}).`));
  }

  return (await response.json()) as PermissionGrant;
}

/**
 * Edit an existing grant's kind/target, and/or move it between `local` and
 * `team` scope -- regardless of which file it currently lives in. Only the
 * provided fields change.
 */
export async function updatePermissionGrant(
  id: string,
  fields: UpdatePermissionGrantFields
): Promise<PermissionGrant> {
  const response = await apiFetch(`${API_BASE_URL}/api/permission-grants/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Updating this grant failed (${response.status}).`));
  }

  return (await response.json()) as PermissionGrant;
}

/** Story 4.2: what revoking an MCP grant cut off in one running run. */
export interface GrantCutOff {
  run_id: string;
  server: string;
  message: string;
  stopped: string[];
  cancelled: string[];
}

export interface RevokeGrantResult {
  /** Story 4.2: for an MCP grant, the running runs it was cut off in. */
  cut_off?: GrantCutOff[];
  /** Set when the grant was revoked but running runs couldn't be checked. */
  cut_off_error?: string;
}

/** FR-6: revoke one grant by id, regardless of which scope it's in. Story
 * 4.2: an MCP grant's server is also cut off in this project's running
 * runs. */
export async function revokePermissionGrant(id: string): Promise<RevokeGrantResult> {
  const response = await apiFetch(`${API_BASE_URL}/api/permission-grants/${encodeURIComponent(id)}`, {
    method: "DELETE",
    // Story 4.2 review: only this app's page can send JSON cross-origin.
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Revoking this grant failed (${response.status}).`));
  }
  return (await response.json()) as RevokeGrantResult;
}

/** Story 4.2: for each MCP grant, how many unfinished agents of this
 * project's running runs revoking it would cut off (only those with any). */
export interface GrantCutOffs {
  /** Per grant id: the agents revoking it would stop. */
  agents: Record<string, number>;
  /** Per grant id: the unfinished agents that would run without it. */
  without: Record<string, number>;
}

export async function listGrantCutOffs(signal?: AbortSignal): Promise<GrantCutOffs> {
  const response = await apiFetch(`${API_BASE_URL}/api/permission-grants/cut-offs`, {}, { signal });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Checking running runs failed (${response.status}).`));
  }
  const body = (await response.json()) as Partial<GrantCutOffs>;
  return { agents: body.agents ?? {}, without: body.without ?? {} };
}
