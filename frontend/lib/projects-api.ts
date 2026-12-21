/**
 * Client for choosing the project (Story 1.5a). Mirrors the `/api/projects/*`
 * models in `backend/gateway/main.py` and `backend/projects/browse.py`.
 */

import { apiFetch } from "./api-fetch";
import type { ErrorEnvelope } from "./settings-api";

export interface ProjectInfo {
  path: string;
  name: string;
  /** The current Git branch, read-only; null when it isn't a Git repository. */
  branch: string | null;
}

export interface CurrentProject {
  project: ProjectInfo | null;
  /** Set by CLAUDE_WRAPPER_CLAUDE_DIR: the chooser is off. */
  locked: boolean;
  /** Why the remembered project can't be used, if it can't. */
  problem: string | null;
  /** The folder the app was started from, when it could be the project. */
  suggestion: string | null;
}

export interface RecentProject {
  path: string;
  name: string;
  opened_at: string;
  /** Its folder is gone; it can't be opened. */
  missing: boolean;
}

export interface FolderEntry {
  name: string;
  path: string;
}

export interface FolderListing {
  path: string;
  parent: string | null;
  entries: FolderEntry[];
  truncated: boolean;
}

/** A refusal from the backend, with its `error_code`. */
export class ProjectError extends Error {
  constructor(
    message: string,
    readonly code: string | null
  ) {
    super(message);
  }
}

/** The warning for a broad folder: confirm, then choose again with `confirmBroad`. */
export const NEEDS_CONFIRM = "project.needs_confirm";

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

async function readJson<T>(response: Response, fallback: string): Promise<T> {
  if (response.ok) return (await response.json()) as T;
  let body: Partial<ErrorEnvelope> = {};
  try {
    body = (await response.json()) as Partial<ErrorEnvelope>;
  } catch {
    // Not the error envelope: use the fallback.
  }
  throw new ProjectError(body.message ?? fallback, body.error_code ?? null);
}

export async function getCurrentProject(signal?: AbortSignal): Promise<CurrentProject> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/current`, {}, { signal });
  return readJson(response, "The current project could not be loaded.");
}

export async function chooseProject(path: string, confirmBroad = false): Promise<CurrentProject> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/current`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, confirm_broad: confirmBroad }),
  });
  return readJson(response, "That folder could not be opened.");
}

export async function createProject(parent: string, name: string): Promise<CurrentProject> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/create`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ parent, name }),
  });
  return readJson(response, "The folder could not be created.");
}

export async function getRecentProjects(signal?: AbortSignal): Promise<RecentProject[]> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/recent`, {}, { signal });
  return (await readJson<{ projects: RecentProject[] }>(response, "Recent projects could not be loaded.")).projects;
}

export async function browseFolders(
  path: string | null,
  showHidden: boolean,
  signal?: AbortSignal
): Promise<FolderListing> {
  const params = new URLSearchParams();
  if (path) params.set("path", path);
  if (showHidden) params.set("show_hidden", "true");
  const query = params.toString();
  const response = await apiFetch(`${API_BASE_URL}/api/projects/browse${query && `?${query}`}`, {}, { signal });
  return readJson(response, "That folder could not be read.");
}
