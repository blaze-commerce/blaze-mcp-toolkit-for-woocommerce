# API smoke

Real models ask a test store the release smoke's questions through the store's MCP routes, the way the Claude and ChatGPT apps do, and every pass line is marked from the transcripts. It replaces hand-run client sessions as the release smoke.

- **Claude:** the Anthropic Messages API with the MCP connector (`mcp_servers`, beta `mcp-client-2025-11-20`). Anthropic's servers connect to the store's MCP URL.
- **OpenAI:** the Responses API with a remote MCP tool. OpenAI's servers connect to the store's MCP URL.
- **Fallback (development runs only):** OpenRouter, when a provider errors, rate-limits or is down. OpenRouter has no remote MCP connector, so the harness lists the store's tools itself and runs each call against the same MCP URL with the same token. A bridge run never stands in for the native provider routes in a gate run. The receipt says which route answered each session.

It covers what the apps send to the store: the MCP endpoints, sign-in, tool lists and tool calls. It does not cover the apps' own layer, such as tool caching and "Refresh tools", which needs a browser.

## What one run does

1. **Preflight:**
   - store versions, and that the installed plugin is byte-identical to the candidate zip;
   - the smoke user's role;
   - snapshots of everything the run will change (the smoke user's diagnostics capability, the Easy MCP AI tool list, the user's WordPress sessions and this OAuth client's MCP sessions);
   - no fixture data on the store before the run;
   - every toolkit ability registered, and both MCP routes listing the toolkit's tools.
2. **Six sessions.** Before each one the store is seeded with `tests/matrix/card-testing-fixture.php`, and the store's own card-testing result is checked first.

   | Session | Model | Route | Prompts |
   |---|---|---|---|
   | s1 | Claude | recommended (MCP Adapter) | direct question, then the protection follow-up |
   | s2 | Claude | recommended | weekly review |
   | s3 | OpenAI | recommended | direct question, then diagnostics off and the logs follow-up |
   | s4 | OpenAI | recommended | weekly review |
   | e1 | Claude | Easy MCP AI | direct question, then the logs follow-up |
   | e2 | OpenAI | Easy MCP AI | direct question, then the protection follow-up |

3. **Pass lines** (`scenarios.py`, frozen and versioned; the self-test pins the inventory). Each line holds one requirement.
   - **Trace lines** come from the parsed tool results:
     - the right tool over the right window (48 hours for the direct question; for the weekly review, its plan first, then the plan's own steps and arguments, card testing over 168 hours);
     - the result the model received;
     - the diagnostics-denied log entry after the switch;
     - no tool errors (two refusals are listed, not failed: another plugin's tool refused for the smoke user's role, and the toolkit's diagnostics-gated tools refused after the run itself switched diagnostics off; never a 5xx or any other error);
     - no 5xx, fatal or error page, even without an error flag;
     - normal stops, with no refusal and no call left without its result;
     - no address in anything the model showed.
   - **Answer lines** are graded by a judge model on the complete tool results the model received, never cut.
     - A must-say line needs a verbatim quote from the answer.
     - A never-line fails on a quote of the offending text, and also covers the text shown while the tools ran.
     - The harness keeps a verdict only when it is the single verdict for that line and its quotes are real text in the right turns.
     - Anything missing, duplicated, cut or unverifiable is unclear, and unclear is not a pass.
4. **Cleanup.** Every step is attempted even when an earlier one fails, and each one is checked against its snapshot:
   - fixture orders, Analytics rows and log file removed, and its saved settings restored (every remnant field must be present and 0);
   - the diagnostics capability restored to its snapshot;
   - the Easy MCP AI tool list equal to its snapshot;
   - only the WordPress and MCP sessions this run created are removed.
5. **Output.**
   - `receipt.md`, `results.json`, one `transcript-<session>.json` per session (raw provider records, the judge's full response and its evidence) and `scrub-check.json`.
   - Everything written or printed goes through one redactor, holding every credential the run uses (provider keys, store credentials, the minted session cookie, OAuth codes and tokens).
   - After writing, every file is checked for each credential value. A hit fails the run and empties the file.
   - `--out` must be outside this repository.

Exit codes: 0 means every line passed, 1 means a line failed or was unclear, 2 means the run could not start.

## Gate runs and development runs

- **A gate run** (`run --gate`) is the only kind that can print `Result: PASSED`. It requires:
  - the pinned candidate zip, its SHA-256 and its source commit;
  - all six sessions, through the native provider routes only;
  - a clean harness tree, with the commit, rubric version and fixture SHA-256 recorded;
  - a passing offline self-test at start.

  A provider failure fails the session and is kept in the receipt; it is never retried or replaced.
- **A development run** (no `--gate`) can run a subset. If a provider is down, it can fall back to OpenRouter, recorded as supplemental. Its receipt says it is not release evidence and names only a prefix of the candidate SHA-256.

## The store

Test stores only, because the fixture writes orders. The store needs:

- **A smoke user** with the least role that can use the toolkit's tools: `shop_manager`. Add the toolkit's diagnostics capability (`wp user add-cap <login> blzmcp_view_diagnostics`). Never use an administrator.
- **An OAuth client for the recommended route** (Enable Abilities for MCP's OAuth server):
  - Add a loopback callback, for example `http://127.0.0.1/blzmcp-smoke/callback`, to Settings › WP Abilities › Connection › callback allowlist.
  - Register a public client once through the site's own `POST /oauth/register`, with that redirect URI and `token_endpoint_auth_method: none`.
  - Each run signs the smoke user in with a WordPress session minted for the run through WP-CLI, because login forms are often behind a bot challenge. It then runs authorize, consent and the PKCE code exchange over the public site, and revokes the session at the end.
- **An Easy MCP AI key for the smoke user**, if the Easy sessions run.
- **WP-CLI access** for seeding and cleanup.

## Configuration (environment only)

| Variable | What |
|---|---|
| `SMOKE_SITE_URL` | the store, `https://...` |
| `SMOKE_WP_CLI` | a command that runs WP-CLI on the store with the arguments it gets and passes stdin through, for example `wp --path=/var/www/html`, or a wrapper that runs it over SSH in the site's container |
| `SMOKE_USER` | the smoke user's login |
| `SMOKE_OAUTH_CLIENT_ID` | the registered OAuth client |
| `SMOKE_OAUTH_REDIRECT` | its loopback redirect URI (default `http://127.0.0.1/blzmcp-smoke/callback`) |
| `SMOKE_EASY_TOKEN` | the smoke user's Easy MCP AI key (Easy sessions only) |
| `SMOKE_RECOMMENDED_URL`, `SMOKE_EASY_URL` | optional route overrides; the defaults are `/wp-json/mcp/mcp-oauth-server` and `/wp-json/easy-mcp-ai/v1/mcp` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | the model providers |
| `OPENROUTER_API_KEY` | optional, the development fallback |

Keep these in a secret store and inject them at run time, for example with `bws run`. Never write them to a file in this repository.

## Run

```
python3 -m venv .venv && .venv/bin/pip install -r tests/smoke/requirements.txt
.venv/bin/python tests/smoke/smoke.py preflight
.venv/bin/python tests/smoke/smoke.py run --gate --out <dir outside the repo> --candidate-zip <zip> --sha256 <hex> --source-sha <sha>
.venv/bin/python tests/smoke/smoke.py run --out <dir outside the repo> --sessions s1,s3      # development
```

- `--sessions` runs a subset (development runs only).
- `--max-cost` (default USD 20) stops starting new sessions once that much is spent.
- The default models are `claude-opus-5-5`, `gpt-6.2-sol` and judge `claude-opus-5-5` (`--claude-model`, `--openai-model`, `--judge-model`).
- A full run takes about 40 minutes and costs roughly USD 10 to 15. The receipt reports the actual cost.

`python tests/smoke/selftest.py` is the offline self-test. CI runs it, and every gate run runs it first. It needs no keys and no store. It covers judge validation, whole evidence, redaction sentinels, the trace checks' counterexamples, cleanup that keeps going after a step fails, and the frozen inventory.

## As a release gate

A gate run's receipt names the full candidate SHA-256 and source commit and carries one `Result:` line, so it can be swamp `plugin-release` evidence. The run can also be the `gateCommand`, through a wrapper that injects the variables, for example `bws run -- '<wrapper> run --out <dir> --candidate-zip <zip> --sha256 <hex>'`. Wiring that into the swamp workflow is a follow-up.
