/**
 * Client for choosing the project (Story 1.5a) and its git actions (Story
 * 1.5b: clone, the branch step, creating a repo). Mirrors the `/api/projects/*`
 * models in `backend/gateway/main.py` and `backend/projects/browse.py`.
 */

import { apiFetch } from "./api-fetch";
import type { ErrorEnvelope } from "./settings-api";

export interface ProjectInfo {
  path: string;
  name: string;
  /** The current Git branch, read-only; null when it isn't a Git repository. */
  branch: string | null;
  /** The top of the git repo it is in (a parent's for a subfolder); null when none. */
  repo_root: string | null;
}

export interface CurrentProject {
  project: ProjectInfo | null;
  /** Set by CLAUDE_WRAPPER_CLAUDE_DIR: the chooser is off. */
  locked: boolean;
  /** Why the remembered project can't be used, if it can't. */
  problem: string | null;
  /** The folder the app was started from, when it could be the project. */
  suggestion: string | null;
  /** Test mode: file:// clone URLs are allowed. */
  allow_file_urls?: boolean;
  /** A new folder was made and opened, but `git init` failed. */
  git_error?: string | null;
  /** Something to tell about a new folder, e.g. no new repo: already in one. */
  notice?: string | null;
  /** Whether git can be run at all. */
  git_available?: boolean;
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

/** A run of this project is executing: confirm, then retry with `confirmRunning`. */
export const RUN_EXECUTING = "project.run_executing";
/** Runs couldn't be checked: confirm, then retry with `confirmRunning`. */
export const RUN_UNKNOWN = "project.run_unknown";
/** The backend no longer knows the clone (e.g. it restarted). */
export const CLONE_NOT_FOUND = "project.clone_not_found";

export type CloneState = "running" | "cancelling" | "succeeded" | "failed" | "cancelled";

export interface CloneJob {
  id: string;
  state: CloneState;
  /** The clone's folder; on success the chooser opens it. */
  target: string;
  /** True: the clone made its folder (removed on failure); false: it was given an empty one (emptied). */
  created_target: boolean;
  /** git's latest progress line. */
  progress: string;
  error: string | null;
}

export interface Branch {
  name: string;
  current: boolean;
}

export interface BranchList {
  repo_root: string;
  /** null when detached. */
  current: string | null;
  detached: boolean;
  /** Uncommitted changes: switch and create are refused. */
  dirty: boolean;
  local: Branch[];
  /** Remote branches not yet local, as of the last fetch. */
  remote: Branch[];
}

export interface BranchChange {
  current: CurrentProject;
  branches: BranchList;
}

/** The folder name a clone gets by default: the repo's name. */
export function defaultCloneName(url: string): string {
  const tail = url.trim().replace(/\/+$/, "").split(/[/:]/).pop() ?? "";
  return tail.replace(/\.git$/, "");
}

// Git calls run a few commands of up to 15 s each on the backend.
const GIT_TIMEOUT_MS = 60_000;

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

export async function createProject(parent: string, name: string, init = false): Promise<CurrentProject> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/create`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ parent, name, init }),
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

export async function startClone(url: string, parent: string, name: string, confirmBroad = false): Promise<CloneJob> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/clone`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url, parent, name, confirm_broad: confirmBroad }),
  });
  return readJson(response, "The clone could not be started.");
}

export async function getClone(id: string, signal?: AbortSignal): Promise<CloneJob> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/clone/${encodeURIComponent(id)}`, {}, { signal });
  return readJson(response, "The clone's progress could not be read.");
}

export async function cancelClone(id: string): Promise<CloneJob> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/clone/${encodeURIComponent(id)}`, {
    method: "DELETE",
  }, { timeoutMs: GIT_TIMEOUT_MS });
  return readJson(response, "The clone could not be cancelled.");
}

export async function getBranches(signal?: AbortSignal): Promise<BranchList> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/branches`, {}, { signal, timeoutMs: GIT_TIMEOUT_MS });
  return readJson(response, "The branches could not be read.");
}

export async function changeBranch(name: string, create: boolean, confirmRunning = false): Promise<BranchChange> {
  const response = await apiFetch(`${API_BASE_URL}/api/projects/branch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, create, confirm_running: confirmRunning }),
  }, { timeoutMs: GIT_TIMEOUT_MS });
  return readJson(response, create ? "The branch could not be created." : "The branch could not be switched.");
}

export async function initRepo(confirmRunning = false): Promise<CurrentProject> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/projects/init`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm_running: confirmRunning }),
    },
    { timeoutMs: GIT_TIMEOUT_MS }
  );
  return readJson(response, "The git repo could not be created.");
}
