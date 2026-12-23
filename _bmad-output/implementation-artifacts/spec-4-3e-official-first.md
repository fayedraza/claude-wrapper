---
title: 'Story 4.3e: Plan with official servers first, from a built-in list and the registry'
type: 'feature'
created: '2026-12-22'
status: 'done'
review_loop_iteration: 0
baseline_commit: '50b459c'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-3d-official-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3c-trusted-registry-search.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** For "post to Slack" the app offered a year-old community server, because Slack's own hosted server (`https://mcp.slack.com/mcp`) isn't in the public MCP Registry. Companies' own servers are often missing from the registry, and community servers are uneven in quality and upkeep.

**Approach (developer decisions, 2026-12-22):** for every capability a task needs from an outside service:
1. **Your own servers first:** one already configured in Claude Code that covers it is used, as today.
2. **You named a service** ("add notes to Notion"): use that service's official MCP server. If it has none, a custom FastMCP server will be built for its API (Story 4.4).
3. **You named no service** ("save my notes somewhere"): the planner lists the services that could do the job, prefers one that has an official MCP server, and otherwise picks the best-fitting service for a custom FastMCP server (4.4).
4. **Community servers are never offered**: only official servers or our own FastMCP.
5. **Every server comes with a reason** shown in Pre-Flight.

Official servers come from a **built-in, reviewed list** (checked first) and from the registry (only a server whose two-label domain namespace is the service's own and that is hosted on that domain, as in 4.3d).

## Boundaries & Constraints

**Always:**
- **Built-in list:** `backend/dynamic_tools/official_servers.json`, loaded and validated at start. If it is invalid, the app fails loudly in tests, and at runtime it logs and uses an empty list.
  - Each entry has:
    - `service` (lower-case word, e.g. "slack") and `aliases` (e.g. "jira" and "confluence" for atlassian);
    - `title` ("Slack");
    - `url` (https, the MCP endpoint) and `transport` ("http" | "sse");
    - `domain` (the company's domain, shown in the label);
    - `signup_url` (https);
    - `auth`: "oauth" (the app can register itself), "oauth-client" (you must create an app and give its client ID), "token" (you paste a personal token), or "none";
    - `verified` (a date).
  - Seed it with the entries in the table below (probed 2026-12-22: each answered an MCP `initialize` with 401 plus `WWW-Authenticate`, or 200 for "none").
  - A test asserts every entry is https, has a unique service, and has no aliases shared between entries.
- **Lookup order per service word:** the list (service or alias, case-insensitive), then the registry's official servers (4.3d rule, including "the domain's name equals the word"). The list wins when both exist.
- **Registry search** now only produces official servers. The 4.3c community path (GitHub stars, owner match, the GitHub API calls and their cache) is removed from search.
  - Delete code and tests that only served it. Keep what official servers still use (the registry client, namespace and host checks, relative time if still used).
  - No GitHub API call remains anywhere.
- **Planner pass 1** returns, per missing capability:
  - `need`: one generic word, e.g. "notes", "messaging";
  - `named_service`: the service word the developer named in the intent, or null;
  - `candidates`: up to 4 services that could do it (`service` word plus a one-line `reason`), best first. When `named_service` is set, it is the only candidate.
  - It replaces `missing_capabilities: list[str]`. Keep the slim reply schema under its size test (6000 chars); shorten descriptions if needed.
- **Server-side sanitising:** service and need words go through the existing keyword sanitiser (single lower-case words, no project details), at most 4 capabilities and 4 candidates each. Only these words are ever looked up (the list locally; the registry with single-word searches as today).
- **Choosing, done by the server, not the model:**
  - Named service: its official server if found; else a "custom" placeholder for that service.
  - No named service: the first candidate with an official server; if none has one, the first candidate gets a "custom" placeholder.
- **"Custom" placeholder until 4.4:** Pre-Flight shows a row "custom: <Title or service> — no official MCP server; a custom FastMCP server will be built for its API (coming in Story 4.4)". It is not tickable, and nothing is attached to an agent for it.
- **Pass 2 / reasons:**
  - The chosen server is offered to pass 2 as today (fenced, untrusted for registry entries).
  - The reason Pre-Flight shows is built by the server from the case:
    - "You asked for <Title>; this is <Title>'s own MCP server."
    - "<Title> fits <need> best and has an official MCP server: <candidate reason>"
    - "<Title> has no official MCP server, so a custom one will be built for its API."
  - The candidate reason is cleaned like 4.3d reasons (no markup, capped at 200, no "official" claims from the model).
- **Alternatives:**
  - For an unnamed need, the other candidates are listed collapsed (reusing 4.3d's "N other services do this"): those with an official server as switchable alternatives (unticked), and those without one as "no official server" lines.
  - For a named service there are no alternatives.
- **Pre-Flight row for a list server:**
  - "official · hosted by <domain>";
  - ticked by default when chosen (4.3d rule);
  - the need line, from `auth`:
    - "Needs a <Title> sign-in" (oauth);
    - "Needs a <Title> app's client ID (you'll be asked during the run)" (oauth-client);
    - "Needs a <Title> token" (token);
  - plus "No account? Sign up at <signup_url>".
- **Until Story 4.3f:** the existing 4.3d "needs sign-in, which this app can't do yet" behaviour stays for oauth, oauth-client and token servers. They show, but are unticked and can't be ticked.
  - Their tools aren't listed before the run. Listing a list server only happens for auth "none".
- **Privacy:** nothing from the intent beyond the sanitised words leaves the machine. No call goes to any company before you approve and the run starts; the only exception is listing an approved "none" server's tools, as 4.3a does.

**Ask First:** adding a list entry that wasn't probed; offering any community server; calling a company endpoint before approval.

**Never:** offer a community server; trust a model-written URL, domain or official claim (only the list and the 4.3d registry rule decide what is official); send intent text, file names or code anywhere.

</frozen-after-approval>

## Seed list (probed 2026-12-22)

Each entry below is service — url — domain — auth:
- slack — https://mcp.slack.com/mcp — slack.com — oauth-client
- notion — https://mcp.notion.com/mcp — notion.com — oauth
- linear — https://mcp.linear.app/mcp — linear.app — oauth
- sentry — https://mcp.sentry.dev/mcp — sentry.io — oauth
- atlassian (aliases jira, confluence) — https://mcp.atlassian.com/v1/mcp — atlassian.com — oauth
- github — https://api.githubcopilot.com/mcp/ — github.com — token
- stripe — https://mcp.stripe.com — stripe.com — oauth-client
- paypal — https://mcp.paypal.com/mcp — paypal.com — oauth
- asana — https://mcp.asana.com/v2/mcp — asana.com — oauth-client
- vercel — https://mcp.vercel.com — vercel.com — oauth
- canva — https://mcp.canva.com/mcp — canva.com — oauth
- figma — https://mcp.figma.com/mcp — figma.com — oauth
- intercom — https://mcp.intercom.com/mcp — intercom.com — oauth
- square — https://mcp.squareup.com/sse (transport sse) — squareup.com — oauth
- webflow — https://mcp.webflow.com/mcp — webflow.com — oauth
- wix — https://mcp.wix.com/mcp — wix.com — oauth
- monday — https://mcp.monday.com/mcp — monday.com — oauth
- box — https://mcp.box.com — box.com — oauth-client
- hubspot — https://mcp.hubspot.com — hubspot.com — oauth-client
- supabase — https://mcp.supabase.com/mcp — supabase.com — oauth
- neon — https://mcp.neon.tech/mcp — neon.tech — oauth
- cloudflare — https://mcp.cloudflare.com/mcp — cloudflare.com — oauth
- airtable — https://mcp.airtable.com/mcp — airtable.com — oauth
- clickup — https://mcp.clickup.com/mcp — clickup.com — oauth
- dropbox — https://mcp.dropbox.com/mcp — dropbox.com — oauth
- plaid — https://mcp.plaid.com/mcp — plaid.com — oauth
- miro — https://mcp.miro.com/ — miro.com — oauth
- close — https://mcp.close.com/mcp — close.com — oauth
- posthog — https://mcp.posthog.com/mcp — posthog.com — oauth
- netlify — https://mcp.netlify.com/mcp — netlify.com — oauth
- prisma — https://mcp.prisma.io/mcp — prisma.io — oauth
- apify — https://mcp.apify.com — apify.com — oauth
- huggingface — https://huggingface.co/mcp — huggingface.co — none

`signup_url` is `https://<domain>`; `verified` is 2026-12-22. "oauth" means the server's sign-in supports dynamic client registration; "oauth-client" means it doesn't. Servers whose metadata couldn't be read are marked oauth, and 4.3f will fall back to asking for a client ID.

## I/O & Edge-Case Matrix

| Case | Input | Result |
|---|---|---|
| Named, on list | intent names Slack; pass 1 `named_service: "slack"` | Slack list row, ticked by default but blocked until 4.3f: "Needs a Slack app's client ID", reason "You asked for Slack; this is Slack's own MCP server." |
| Named via alias | "create a Jira ticket" → `named_service: "jira"` | the atlassian entry |
| Named, only in registry | `com.example/mcp` hosted on mcp.example.com for "example" | the registry official server |
| Named, no official | `named_service: "evernote"` with no list or registry match | "custom" placeholder row, not tickable |
| Unnamed, mixed | `candidates: [evernote, notion, googledocs]` | Notion chosen (the first with an official server), with reason; evernote and googledocs listed as "no official server" |
| Unnamed, none official | all candidates lack one | first candidate's custom placeholder; the others listed |
| Your server covers it | a configured server already covers the need | no lookup (as today) |
| Model claims a URL | candidate reason contains a URL or "official" | cleaned; never changes what is official |
| Community only in registry | `io.github.x/slack-mcp` with 5k stars | never offered; no GitHub call |
| Registry down | timeout | list lookups still work; existing registry-failure note |
| Bad list file | invalid JSON or entry | the test fails; at runtime logged and treated as empty |
| Too many | 6 capabilities, 7 candidates | capped at 4 and 4 |

## Code Map

- `backend/dynamic_tools/official_servers.json` (new) and `backend/dynamic_tools/official_list.py` (new): load, validate and look up by service or alias. It produces the same `ServerSummary` as registry official servers (origin "registry" or a new origin "official-list", your choice, kept consistent with keep-offers and runtime remote specs).
- `backend/dynamic_tools/registry.py`, `trust.py`: search returns official servers only; the GitHub path is removed.
- `backend/brain/meta_planner/models.py` (slim reply: the new capability shape), `decompose.py` (prompt, sanitising, choosing, reasons, placeholders, alternatives), `preflight.py` (rows, need line, sign-up line, placeholder row).
- `backend/gateway/main.py`: wiring and the registry notes.
- `frontend/components/preflight/PreflightChecklist.tsx`, `frontend/lib/preflight-api.ts`: the need line, sign-up link (`rel="noopener noreferrer"`, `target="_blank"`, only https from the list), placeholder row, and the collapsed "no official server" entries.
- Tests: new backend tests for the list and for choosing; update the 4.3a–d tests that relied on community servers or GitHub, deleting those that only tested the removed path; e2e in `tests/e2e/` (new file if needed).

## Tasks & Acceptance

- [x] Built-in list plus loader plus validation test.
- [x] Registry search official-only; the GitHub path removed.
- [x] Planner pass 1 shape, sanitising, choosing, reasons, placeholders.
- [x] Pre-Flight rows (backend and UI) and e2e.

**Acceptance:**
- Given an intent that names Slack, when planning runs, then Pre-Flight shows Slack's own server (mcp.slack.com) with "You asked for Slack; this is Slack's own MCP server." and no community server.
- Given an intent naming no service for note-taking, when the candidates are Evernote, Notion and Google Docs, then Notion's official server is chosen with a reason, and the others show as "no official server".
- Given a named service with no official server, then a custom placeholder row explains that a custom FastMCP server will be built (Story 4.4).

## Verification

- `cd backend && uv run pytest -q`
- `cd backend && uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (run by the lead)

## Spec Change Log

- 2026-12-22, implementation choices (open choices in the spec; the frozen intent is unchanged):
  - **A list server is stored like a registry official server**: origin "registry" (so keep offers, runtime remote specs and found-tools work unchanged), plus `listed`, `service`, `service_title`, `auth` and `signup_url` on `ServerSummary`. Its name is its domain's namespace (`slack.com` is `com.slack/mcp`); its install spec's version is the `verified` date, which Pre-Flight doesn't show as a version. `official` is the list's `domain`.
  - **Registry search**: one word per service, at most 16 words (4 × 4), only words the list doesn't know; per word only the first official server in registry order whose two-label namespace names the word. The 4.3c path is deleted (GitHub client, stars, owner match, cache, `RepoTrust`, `trust_line`, the "none well-established" / "GitHub didn't answer" / "too general" notes, `trust.py` keeps only the official checks). Package parsing and the npx/uvx/docker templates stay, for plans stored before 4.3e; search never offers them. Old stored plans with `trust` fields still load (extra fields are ignored).
  - **Words**: the keyword sanitiser, then spaces and hyphens dropped ("Google Docs" is "googledocs"), 2–40 of `[a-z0-9]`; registry searches also skip words under 3 characters and stopwords. A blank need takes its first candidate's word; a repeated need is dropped.
  - **Titles**: the list's title; otherwise the sanitised service word as it is ("example", "evernote"), never a model- or registry-written name.
  - **Candidate reasons**: markup, URLs and domain-like words removed, capped at 200; a reason that says "official" is dropped, and the line then ends "…has an official MCP server."
  - **Pass 2 sees only the chosen servers** (plus, by word only, the needs with no official server, so it doesn't plan on them). `recommendations` is gone from the reply schema; the alternatives are added server-side as in 4.3d. The reply schema is 5737 characters (the `Node.reason` and `Node.required` descriptions were shortened).
  - **Placeholders and "no official server" lines are stored with the plan** as `DagBlueprint.service_choices` (server-filled, never in the reply schema). Pre-Flight shows placeholders as `custom_servers` rows (a section of their own, no checkbox, nothing attached to an agent) and each chosen row's `without_official` under the collapsed "N other services do this" (alternatives' wording changed from "servers" to "services" too).
  - **Edge cases**: a server chosen for two needs is offered once (the first need's); an official server whose name a configured server already uses isn't chosen (the developer's own wins the name, as before).
  - **Registry search off (Settings)**: the built-in list is still used (it is local); nothing goes to the registry, and the "Registry search is off" note shows only when a word would have needed it. The Settings hint says so. The "nothing matched" note is removed: placeholder rows say it.
  - **Need line**: "a"/"an" by the title's first letter ("Needs an Asana app's client ID…"). Until 4.3f a list server with auth oauth, oauth-client or token shows the 4.3d "Needs a <domain> sign-in, which this app can't do yet" note, can't be ticked, is never contacted (`list_found_tools` answers needs-sign-in without a call) and is refused at `/api/runs`; an auth "none" server (huggingface) is ticked when chosen and listed as in 4.3d.

- 2026-12-22, after review (15 patches; the frozen intent is unchanged):
  1. **Community servers in old plans**: a found server with origin "registry" that is neither listed nor official is shown with "No longer offered: not the service's own server", can't be ticked, is refused by `apply_decisions`, and `registry._build` raises `InvalidInstallSpec` for it (so `server_config`, `config_entry` and the Pre-Flight listing never start it). Test fixtures that stand in for runnable found servers now carry `official="example.com"`.
  2. **List hosts**: an entry's `url` host must be on `domain` or on a reviewed `hosts` entry (`sentry.dev` for Sentry, `githubcopilot.com` for GitHub); `signup_url` must be on `domain`; IP literals and single-label hosts are rejected. A list server's label is "official · <Title>'s server at <url host>".
  3. **Only list servers start ticked**: a registry-only official server is never ticked for you, and is labelled "official · hosted by <domain> — not on the reviewed list".
  4. **No contradictory text until 4.3f**: the need line is "Needs a <Title> sign-in / app's client ID / token" (no "you'll be asked"), and a list server's blocked note is that line plus ", which this app can't do yet" (the found-tools reason too). Pre-Flight shows the need on its own only when the blocked note doesn't already say it. A registry server that asked for a sign-in keeps the 4.3d note.
  5. **Service words**: at most 2 tokens joined, 2–20 characters after joining; anything longer is dropped, never truncated or squashed.
  6. **Need words** stay readable (the keyword sanitiser, spaces and hyphens kept) for display and `capability`; they are never looked up.
  7. **Repeated needs**: deduped on (need, named service), so "Slack and Teams" keeps both; the same unnamed need twice merges its candidates (still at most 4).
  8. **Unchecked words**: `SearchResult.answered` lists the words the registry really answered; `find_servers` may return it (a plain list counts every searchable word as answered). A word not answered (registry off, down, a failed part, or too short to search) gets "Couldn't check whether <Title> has an official MCP server; a custom one will be built for its API (Story 4.4)." and shows as "not checked" in the collapsed list (`OtherService {title, checked}`).
  9. **Covered by your own server**: a need whose candidate's official server has the name of an available configured server gets no choice and no placeholder.
  10. **Named servers always get a row**: when the second pass fails or doesn't use it, the chosen server of a named service is added to the orchestrator as an optional node (`<service>-server`) with its reason. Choices whose server no longer has a row are dropped from `service_choices` (placeholders stay).
  11. **Cut servers**: alternatives are kept only for chosen servers the planner was shown.
  12. **One server for two needs**: alternatives are keyed by the chosen server and merged across its needs; `without_official` is merged across every choice for that server; a server chosen for one need is never another's alternative.
  13. **Keep name**: a listed server's default config name is its service (`huggingface`).
  14. **Text**: derived titles are title-cased ("Example", "Evernote"); the named reason is "You asked for <the word named, title-cased, or the list title for the service itself, e.g. Jira>; this is <Title>'s own MCP server."; a candidate reason left with under 3 words after a link is removed is dropped; only schemes, `www.` and names ending in a known TLD (then a path or the word's end) are stripped, so "Node.js" stays.
  15. **Tests**: a table-driven test over all 33 seed entries (service, url, domain, auth, aliases, hosts); an autouse guard fails any real httpx request to a host other than this machine (MockTransport and local test servers still work); the gateway loads the list at startup and logs an error if none is loaded.
