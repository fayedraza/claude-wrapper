---
title: 'Story 4.3c: Registry search that finds the right servers, and only well-established ones'
type: 'bugfix'
created: '2026-12-22'
status: 'done'
review_loop_iteration: 0
baseline_commit: '6fc34caa003dc989fc996cd59e1cf80702865075'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** For a Pokémon card app, the registry search offered only little-known geolocation and payment servers, and no Pokémon server. The official MCP Registry matches a search word against server names, so a multi-word keyword like "pokemon cards" (the very example in our planner prompt) returns nothing. And any server that is found is offered, however obscure.

**Approach:**
- Search with single words, and rank results by how well they match.
- Offer only well-established servers: a public GitHub repository with at least 100 stars, updated in the last 6 months, not archived, with a licence (developer decision, 2026-12-22).
- Show those signals in Pre-Flight. Servers below the bar are never offered, and Pre-Flight says so.

## Boundaries & Constraints

**Always:**
- **Keywords:**
  - The planner prompt asks for single-word keywords (e.g. "pokemon", "geolocation", "payments") and no longer uses a multi-word example.
  - Server-side, every keyword is split into words. Words under 3 characters and common stopwords are dropped; the rest are deduped. At most 8 searches.
  - Only these words are sent to the registry, as before.
- **Ranking:**
  - Each candidate is scored by how many of the original keyword's words appear in its name or description (case-insensitive), then by GitHub stars.
  - At most 5 per keyword and 10 overall, as before, taken after the trust gate.
- **Trust gate:**
  - **Checked:** for each candidate whose repository URL is a `https://github.com/<owner>/<repo>` URL, read `https://api.github.com/repos/<owner>/<repo>`. Only the owner and repo name are sent; unauthenticated, with a 5 s timeout and all checks within the search's overall budget.
  - **Cached:** 24 hours per repo, in memory and in Redis.
  - **The bar:** `stargazers_count >= 100`, `pushed_at` within 183 days, `archived == false`, `license` present.
  - **The publisher owns the repository** (developer decision after review, 2026-12-22): the server's registry name is `io.github.<owner>/...` and <owner> equals the GitHub repository's owner, case-insensitive. Any other namespace, or a mismatch, is not offered, and GitHub is not asked about it; it counts as not well-established in the notes.
  - **Not offered:**
    - candidates with no GitHub repository, or with a hosted remote and no repository;
    - candidates below the bar;
    - candidates whose check failed or was rate-limited (counted as "couldn't check").
  - **Monorepos:** when the repository URL has a subfolder (a monorepo), the repo's own signals apply, and Pre-Flight says "part of <owner/repo>".
- **Pre-Flight:**
  - each found server's row adds "★ <stars> · updated <relative time> · <licence> · github.com/<owner>/<repo>";
  - per keyword, notes say "Found N servers for <word>, none well-established enough" or "Couldn't check N servers for <word> (GitHub didn't answer)";
  - the planner's second pass only ever sees servers that passed.
- **No change elsewhere:** the 4.3a flow (tick to list, key prompt, keep) is unchanged for servers that pass.

**Ask First:** A GitHub token, or any other trust source. Changing the bar.

**Never:**
- Offering a server that didn't pass.
- Sending anything but owner/repo names to GitHub, and anything but single words to the registry.
- Treating the registry's own listing order as trust.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Multi-word keyword | planner says "pokemon cards" | searches `pokemon` (and `cards`); Pokémon servers ranked first | N/A |
| Popular server | ≥100★, pushed last month, MIT | offered; row shows ★ and updated | N/A |
| Small server | 4★ | not offered; "Found N servers for pokemon, none well-established enough" when none pass | N/A |
| Stale server | 500★, last push 2 years ago | not offered | N/A |
| Archived | archived repo | not offered | N/A |
| No licence | no licence field | not offered | N/A |
| No repo | hosted-only remote | not offered | N/A |
| GitHub down / rate-limited | 403 or timeout | not offered; "Couldn't check N servers…" | N/A |
| Cache | same repo within 24 h | no second GitHub call | N/A |
| Monorepo | URL with `/tree/main/servers/x` | owner/repo signals; "part of owner/repo" | N/A |
| Privacy | intent with names and files | registry gets single words only; GitHub gets owner/repo only | N/A |

</frozen-after-approval>

## Code Map

- `backend/dynamic_tools/registry.py`: search (keywords → words), filtering, a new ranking and trust-gate step, notes. Reuse the injectable httpx client (tests use `httpx.MockTransport`; the autouse fixture already blocks the real registry, and should block api.github.com too).
- New `backend/dynamic_tools/trust.py`: the GitHub repo check, the bar, and the cache (memory plus Redis, 24 h).
- `backend/brain/meta_planner/models.py`: the `missing_capabilities` description (single words, new examples); `ServerSummary` gains trust info (stars, pushed_at, license, repo slug, monorepo flag).
- `backend/brain/meta_planner/decompose.py`: the system prompt's keyword example; the found-servers section shows only passed servers.
- `backend/brain/meta_planner/preflight.py` + `frontend/components/preflight/PreflightChecklist.tsx`: the trust line and the new notes; `lib/preflight-api.ts` types.
- Tests: `tests/dynamic_tools/test_mcp_registry.py`, `tests/api/test_registry_planning.py`, `tests/brain/meta_planner/test_decompose_found.py`; e2e `tests/e2e/preflight.spec.ts`.

## Tasks & Acceptance

**Execution:**
- [x] `registry.py` + `trust.py` -- word splitting, ranking, the trust gate, cache, notes.
- [x] Planner prompt and model description -- single-word keywords.
- [x] Pre-Flight backend and frontend -- trust line and notes.
- [x] Tests -- every matrix row; GitHub and registry mocked; privacy of both requests.

**Acceptance Criteria:**
- Given a task needing Pokémon card data, when I plan, then the search uses "pokemon", and Pre-Flight offers only well-established Pokémon servers, each showing its stars, last update and licence.
- Given only obscure servers match, when I plan, then none are offered, and Pre-Flight says none were well-established enough.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass

## Spec Change Log

- 2026-12-22, after review: a registry listing names its own repository, so a copycat could borrow a popular repository's stars (e.g. `io.github.evil/pokemon` pointing into `modelcontextprotocol/servers`). The developer decided the owner must match: added "The publisher owns the repository" to the trust gate in the frozen section. KEEP: the bar, single-word search, ranking, caching, notes and the Pre-Flight trust line.

- 2026-12-22 (developer decision, after a live test): the owner rule also accepts a two-label domain namespace whose name is the repository owner (`com.stripe/mcp` with `github.com/stripe/...`); the registry verifies the domain and GitHub the owner. Longer namespaces (subdomains such as `app.vercel.<x>`) still claim no owner. The planner is also asked to add a well-known service's name next to a generic word (e.g. "stripe" next to "payments"), because the registry matches server names and "payments" never finds a server named `stripe`.
