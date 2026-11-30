# API smoke

Real models ask a test store the release smoke's questions through the store's MCP routes, the way the Claude and ChatGPT apps do, and every pass line is marked from the transcripts. It replaces hand-run client sessions as the release smoke.

- **Claude:** the Anthropic Messages API with the MCP connector (`mcp_servers`, beta `mcp-client-2025-11-20`). Anthropic's servers connect to the store's MCP URL.
- **OpenAI:** the Responses API with a remote MCP tool. OpenAI's servers connect to the store's MCP URL.
- **Fallback:** OpenRouter, only when a provider errors, rate-limits or is down. OpenRouter has no remote MCP connector, so the harness lists the store's tools itself and runs each call against the same MCP URL with the same token. The receipt says which route answered each session.

It covers what the apps send to the store: the MCP endpoints, sign-in, tool lists and tool calls. It does not cover the apps' own layer, such as tool caching and "Refresh tools", which needs a browser.

## What one run does

1. **Preflight:**
   - store versions;
   - optionally, the installed plugin is byte-identical to a candidate zip;
   - the smoke user's role;
   - both MCP routes answer and list the toolkit's tools.
2. **Six sessions.** Before each session the store is seeded with `tests/matrix/card-testing-fixture.php`, and the store's own card-testing result is checked:

   | Session | Model | Route | Prompts |
   |---|---|---|---|
   | s1 | Claude | recommended (MCP Adapter) | direct question, then the protection follow-up |
   | s2 | Claude | recommended | weekly review |
   | s3 | OpenAI | recommended | direct question, then diagnostics off and the logs follow-up |
   | s4 | OpenAI | recommended | weekly review |
   | e1 | Claude | Easy MCP AI | direct question, then the logs follow-up |
   | e2 | OpenAI | Easy MCP AI | direct question, then the protection follow-up |

3. **Pass lines.** The lines are in `scenarios.py`:
   - **Trace lines** are decided from the tool calls: the right tool, the result the model received, diagnostics denied after the switch, no tool errors, no 5xx, normal stops, no address in an answer.
   - **Answer lines** are graded by a judge model. It must quote the answer verbatim, and the harness checks every quote. A quote that is not in the answer makes the line unclear, and unclear is not a pass.
4. **Cleanup always runs:**
   - fixture orders, Analytics rows and log file removed, and the saved settings restored;
   - the Easy MCP AI tool list restored;
   - diagnostics restored;
   - the run's WordPress and MCP sessions ended.
5. **Output.** `receipt.md` (with `Result: PASSED` or `FAILED`, the candidate SHA-256 and the source SHA), plus `results.json` and one `transcript-<session>.json` per session. The transcripts are scrubbed of every token the run used.

Exit codes: 0 means every line passed, 1 means a line failed or was unclear, 2 means the run could not start.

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
| `OPENROUTER_API_KEY` | optional, the fallback |

Keep these in a secret store and inject them at run time, for example with `bws run`. Never write them to a file in this repository.

## Run

```
python3 -m venv .venv && .venv/bin/pip install -r tests/smoke/requirements.txt
.venv/bin/python tests/smoke/smoke.py preflight
.venv/bin/python tests/smoke/smoke.py run --out <dir> --candidate-zip <zip> --sha256 <hex> --source-sha <sha>
```

- `--sessions s1,s3` runs a subset.
- `--max-cost` (default USD 15) stops starting new sessions once that much is spent.
- The default models are `claude-opus-5-5`, `gpt-6.2-sol` and judge `claude-opus-5-5` (`--claude-model`, `--openai-model`, `--judge-model`).
- A full run takes about 30 minutes and costs roughly USD 8 to 12. The receipt reports the actual cost.

`python tests/smoke/selftest.py` is the offline self-test that CI runs. It needs no keys and no store.

## As a release gate

The receipt names the candidate SHA-256 and carries one `Result:` line, so it can be swamp `plugin-release` evidence. The run can also be the `gateCommand`, through a wrapper that injects the variables, for example `bws run -- '<wrapper> run --out <dir> --candidate-zip <zip> --sha256 <hex>'`. Wiring that into the swamp workflow is a follow-up.
