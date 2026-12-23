---
title: 'Story 4.3d: Official vendor servers, and recommending the best of several'
type: 'feature'
created: '2026-12-22'
status: 'done'
review_loop_iteration: 0
baseline_commit: '2a2ee588f380771c76fd4c1ddf148953ce2133bd'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-3c-trusted-registry-search.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3b-keep-found-server.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Many companies publish their own MCP server in the registry under a domain they own (e.g. `com.example/mcp`) and host it on that domain (e.g. `https://mcp.example.com/mcp`), often with no public GitHub repository. The 4.3c rule ("no GitHub repo means not offered") rejects every one of them, so GitHub stars are the wrong test for a company's own hosted server. Separately, when several servers do the same job, all are offered unticked with nothing saying which to pick. This applies to any domain and any capability; nothing here is specific to one vendor.

**Approach (developer decisions, 2026-12-22):**
- **Official path:** a server is "official" when both hold:
  - its registry name is a two-label domain namespace (`com.example`), which the registry has verified;
  - one of its remotes is an `https://` URL whose host is that domain or a subdomain of it (`mcp.example.com` under `example.com`).
  - An official server is offered without the GitHub bar, and starts **ticked** in Pre-Flight (you can untick it), labelled "official · hosted by <domain>".
- **Several candidates for one capability:** rank official first, then the 4.3c GitHub signals (stars, then most recent update). The planner's second pass sees the ranked candidates and picks one per capability, with a one-line reason. Pre-Flight shows it as "Recommended", and the others as alternatives you can switch to.

## Boundaries & Constraints

**Always:**
- **Official check:** no network call; it uses only the registry entry.
  - Namespace `<tld>.<name>` with exactly two labels, both valid DNS labels, not `io.github`. Domain = `<name>.<tld>`.
  - Remote URL host (lower-cased, no port other than 443, no userinfo, `https`) equals the domain or ends with `.` + the domain.
  - Only the official remote is used to run it (never a package or another remote of the same entry).
  - The latest version of the entry decides; a repository field is not needed.
- **Third-party servers:** unchanged 4.3c gate (owner match and the stars bar). They stay unticked.
- **Ranking per capability (keyword):** official > passed-the-bar, then by stars (official servers have none, so official first in registry order), then by most recent push. Caps (5 per keyword, 10 overall) apply after ranking, as before.
- **Recommendation:**
  - The second planner pass receives, per capability, the ranked candidates: name, publisher, description, how it runs, signals, and tool names when already known from an earlier listing. All of these are fenced as untrusted, as in 4.3a.
  - It returns, per capability, `recommended` (a registry name from the list) and `reason` (one sentence: why it fits what the step needs).
  - Server-side validation: the name must be one of the candidates, or it is ignored and the top-ranked one is used with the reason "Ranked first: official / most stars". The reason is cleaned like other untrusted text (length cap, no markup).
  - This is added to the slim planner reply schema; the reply schema test (< 6000 chars) must still pass.
- **Pre-Flight:**
  - Per capability, the recommended server comes first with a "Recommended" badge and the reason. The alternatives follow, collapsed under "N other servers do this" and expandable.
  - At most one server per capability is ticked by default: the recommended one, if it is official. If the recommendation is not official, nothing is ticked by default (as today).
  - Ticking an alternative does not untick the recommended one automatically; both can be used.
  - The official label is text, not colour alone: "official · hosted by <domain>". It replaces the trust line for that row.
  - An official server is ticked, so Pre-Flight lists its tools right away through the existing found-tools listing (`POST /api/preflight/found-tools`), as if you had ticked it.
- **Sign-in (OAuth) servers:** when listing an official remote's tools gets HTTP 401 with a `WWW-Authenticate` header, or an MCP auth error, the row says "Needs a <domain> sign-in, which this app can't do yet", and the row is unticked and can't be ticked. No token or sign-in flow is built here.
- **Privacy:** unchanged. Only search words go to the registry, only `/repos/<owner>/<repo>` to GitHub. The only new network call is the existing tool listing of a ticked server.

**Ask First:**
- Probing a server, or calling any vendor URL, before it is ticked.
- Building the OAuth sign-in.

**Never:**
- Ticking a third-party server by default.
- Treating a namespace with more than two labels (e.g. `app.vercel.x`, `ai.payments.managed`) as official.
- Treating a remote on another domain as official (`com.example` with `https://example-mcp.other.io`).
- Starting a package (npm/pypi/oci) as official.
- Sending your intent, code or project details to the registry, GitHub or a vendor.

</frozen-after-approval>

## I/O & Edge-Case Matrix

| Case | Input | Result |
|---|---|---|
| Official remote | `com.example/mcp`, remote `https://mcp.example.com/mcp`, no repository | Offered, ticked, "official · hosted by <domain>"; no GitHub call |
| Exact domain host | `com.acme/x`, remote `https://acme.com/mcp` | Official |
| Look-alike host | `com.example/x`, remote `https://mcp.example.com.evil.io/mcp` or `https://evilexample.com/mcp` | Not official; goes through the 4.3c gate |
| Other domain | `com.example/x`, remote `https://example.other.io` | Not official |
| http or port | `http://mcp.example.com`, `https://mcp.example.com:8443` | Not official |
| Subdomain namespace | `app.vercel.example/x`, remote on `example.vercel.app` | Not official |
| Package only | `com.example/x` with an npm package and no remote | Not official; 4.3c gate |
| Several candidates | official + 2 passing third-party servers for one keyword | All shown; planner recommends one with a reason; official ticked if recommended |
| Planner names an unknown server | `recommended: "io.github.evil/x"` not in the list | Ignored; top-ranked used with the default reason |
| Planner gives no recommendation | missing | Top-ranked used with the default reason |
| Sign-in needed | listing an official remote gets 401 + `WWW-Authenticate` | Row unticked, can't be ticked, "Needs an example.com sign-in, which this app can't do yet" |
| Listing fails otherwise | timeout or other error | Existing 4.3a behaviour for a failed listing |
| Recommended is third-party | only third-party candidates | Recommended badge and reason, unticked |

## Code Map

- `backend/dynamic_tools/trust.py`: `official_domain(entry) -> str | None` (namespace plus remote host rules) and the "official · hosted by <domain>" line.
- `backend/dynamic_tools/registry.py`: official entries skip the GitHub gate; ranking (official first, then stars, then push date); the official remote chosen as the install spec.
- `backend/dynamic_tools/models.py`: `ServerSummary.official: str | None` (the domain), recommended flag and reason.
- `backend/brain/meta_planner/models.py` and `decompose.py`: per-capability recommendation in the second pass (slim reply schema), validation and fallback.
- `backend/brain/meta_planner/preflight.py`: grouping per capability, recommended first, alternatives, default tick for an official recommended server, the sign-in-needed state.
- The found-tools listing path (4.3a): detect a 401 with `WWW-Authenticate` or an MCP auth error, and report "needs sign-in".
- `frontend/components/preflight/PreflightChecklist.tsx`, `frontend/lib/preflight-api.ts`: Recommended badge and reason, the collapsed alternatives, the official label, the default tick, the disabled sign-in row, and listing tools on load for ticked rows.
- Tests (use generic example domains such as `com.example`; no real vendor names): `backend/tests/dynamic_tools/` (a new file for official servers), `backend/tests/brain/meta_planner/test_decompose_found.py`, `test_preflight.py`, `tests/e2e/preflight.spec.ts` (or a new e2e file if it nears 1000 lines).

## Tasks & Acceptance

- [x] Official check with every matrix row as a unit test.
- [x] Ranking and caps with official servers mixed in.
- [x] Planner recommendation: schema, prompt, validation, fallback.
- [x] Pre-Flight grouping, default tick, alternatives, and the sign-in state (backend and UI).
- [x] E2E: official row ticked with its label; Recommended badge and reason; alternatives expand; sign-in row disabled.

**Acceptance:**
- Given a task needing an outside service, and the registry listing that company's own server under its domain namespace and hosted on that domain, when planning runs, then Pre-Flight shows it ticked as "official · hosted by <domain>", recommended with a reason, and any well-established community servers for the same capability as alternatives.
- Given that listing its tools returns 401 with `WWW-Authenticate`, then the row says it needs a <domain> sign-in this app can't do yet, and it can't be ticked.

## Verification

- `cd backend && uv run pytest -q`
- `cd backend && uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (run by the lead, with the developer's OK)

## Spec Change Log

- 2026-12-22, implementation choices (recorded after review; the frozen intent is unchanged):
  - **An official recommended server that needs a key starts ticked**: the developer chose "automatically use" for official servers. It isn't listed before the run; the key is asked for mid-run, as in 4.3a.
  - **Alternatives are sibling nodes**: for each capability an agent's planner node uses, the server adds the other candidates as optional nodes. They are marked `alternative_of` (the recommended server's row) and get ids after the planner's are resolved, so they never clash. When no planner node of that agent uses the recommended server, it gets a row of its own (not an alternative). The planner's own nodes are never alternatives and keep their default tick, even when two use the same server or two found servers share a capability.
  - **Ranking among official servers is registry order**. Third-party servers still rank by the 4.3c match score, then stars, then the most recent push.
  - **Sign-in detection covers official servers only**: HTTP 401 with `WWW-Authenticate` (streamable HTTP or SSE), an `OAuthFlowError`, or an MCP error that says unauthorized or authentication. A third-party hosted server getting a 401 keeps the 4.3a "couldn't start" message. The result is kept with the plan in Redis. After that the row stays unticked, the vendor isn't asked again, and `/api/runs` refuses to approve it.
  - **Fallback recommendation**: when the planner gives no valid pick, the server a planner node already uses for that capability is recommended; if there is none, the top-ranked one. A valid pick with no reason keeps the pick. Default reasons are only ever true: "Ranked first: official", "Ranked first: best match" (its match beats the next), "Ranked first: most stars" (equal match), "The plan uses it for this step", or "The planner's pick". A reason that calls a third-party server official is replaced by the default.
  - **Pre-Flight, when the lead can't be used** (blocked by policy, or a sign-in is needed): its alternatives start expanded under "Can't use the recommended server — N other servers do this". None is ticked for you.
- 2026-12-22 (after a live test): an official server must be the searched service's own. Its domain's name has to equal the search word (`com.slack/...` for "slack"). A company hosting a server for another service on its own domain (`ai.waystation/slack` on waystation.ai) is third-party: it goes through the 4.3c GitHub bar, and its stale repository failed that bar.
