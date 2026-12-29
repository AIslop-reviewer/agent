# Universal PR Reviewer Agent

Self-hosted, multi-repository GitHub webhook receiver and PR-Agent runner for automated pull request code reviews.

## Features

- **Universal multi-repo:** Accepts validly HMAC-signed `pull_request` webhooks from **any** GitHub repository (optional `PR_REVIEWER_ALLOWED_REPOS` glob allowlist).
- **Parallel workers:** Runs configurable concurrent reviews (`PR_REVIEWER_WORKERS=2`), deduplicating pending jobs per `(repo, pr)` and deprioritizing retries so new PRs are never starved.
- **Large-PR chunking & fast streaming:** Splits oversized diffs into chunks (`PR_REVIEWER_MAX_TOKENS=60000`, `PR_REVIEWER_MAX_OUTPUT_TOKENS=16384`, `PR_REVIEWER_LARGE_PR_CHUNKING=true`, `PR_REVIEWER_MAX_CHUNKS=4`), streams OpenAI-compatible responses, and raises `ai_timeout` to `600s`.
- **Reasoning effort control:** Supports `PR_REVIEWER_REASONING_EFFORT=off` (default — injects `reasoning_effort="off"` via a self-contained `acompletion` shim for OpenAI-compatible gateways where `"none"` is rejected), standard PR-Agent effort values (`low`/`medium`/`high`), or `""` to omit.
- **Low-noise single status comment:** Disables PR-Agent temporary `Preparing review...` progress comments and reuses **one** persistent status comment per PR across commits, retries, errors, and completions.
- **Sanitized failure details:** Reports provider limits, output truncation, timeouts, context-length errors, and generic failures with elapsed time, diff token count, model config, and attempt count — scrubbing API keys and tokens before posting.

## Quick Setup

1. Install `pr-agent` in a virtualenv (default `~/.local/share/pr-agent-venv/bin/pr-agent`) and authenticate `gh` CLI with an account allowed to comment on target PRs.
2. Create a webhook secret at `~/.local/share/pr-reviewer/webhook-secret` (`chmod 600`).
3. Configure your model API key via `PR_REVIEWER_API_KEY`, `OPENAI_API_KEY`, or `PR_REVIEWER_AUTH_FILE` (default `~/.commandcode/auth.json` with `{"apiKey": "..."}`).
4. Copy `deploy/pr-reviewer-webhook.service.example` and `deploy/nginx-pr-reviewer.conf.example` (plus optional `.env.example` -> `~/.config/pr-reviewer/env`), fill in your user/path/domain, and start the service.

## Adding Any Repository

No code changes are needed. In the repository on GitHub:

1. Grant the authenticated `gh` bot account access to comment on PRs.
2. Go to **Settings -> Webhooks -> Add webhook**:
   - **Payload URL:** `https://<your-host>/github-webhook`
   - **Content type:** `application/json`
   - **Secret:** contents of `webhook-secret`
   - **Events:** `Pull requests` (`opened`, `reopened`, `synchronize`, `ready_for_review`)
3. If you use `PR_REVIEWER_ALLOWED_REPOS`, add the repository name or glob (e.g. `my-org/*`).

## Manual Trigger

```bash
./runner.py <owner/repo> <pr_number>
./runner.py https://github.com/<owner>/<repo>/pull/<pr_number>
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PR_REVIEWER_HOME` | `~/.local/share/pr-reviewer` | Runtime directory for logs, default DB, and secret |
| `PR_REVIEWER_SECRET_FILE` | `$PR_REVIEWER_HOME/webhook-secret` | GitHub webhook HMAC-SHA256 secret file |
| `PR_REVIEWER_DB` | `$PR_REVIEWER_HOME/queue.db` | SQLite queue database (auto-migrates legacy schema) |
| `PR_REVIEWER_HOST` | `127.0.0.1` | Bind host for webhook HTTP server |
| `PR_REVIEWER_PORT` | `18997` | Bind port for webhook HTTP server |
| `PR_REVIEWER_WEBHOOK_PATH` | `/github-webhook` | Webhook endpoint path |
| `PR_REVIEWER_WORKERS` | `2` | Number of parallel review worker threads |
| `PR_REVIEWER_MAX_ATTEMPTS` | `4` | Maximum attempts per queued job |
| `PR_REVIEWER_RETRY_DELAY` | `300` | Seconds before retrying a failed job |
| `PR_REVIEWER_ALLOWED_REPOS` | *(empty = all)* | Comma-separated repo glob allowlist (e.g. `org/*,user/repo`) |
| `PR_REVIEWER_RUNNER` | `./runner.py` | Path to `runner.py` invoked by workers |
| `PR_REVIEWER_DEFAULT_REPO` | *(empty)* | Optional default `owner/repo` for single-arg numeric CLI runs |
| `PR_REVIEWER_BOT_LOGIN` | *(auto via `gh api user`)* | GitHub login used to identify the persistent status comment |
| `PR_REVIEWER_PR_AGENT_BIN` | `~/.local/share/pr-agent-venv/bin/pr-agent` | Path to `pr-agent` binary (falls back to `PATH`) |
| `PR_REVIEWER_API_KEY` | *(falls back to `OPENAI_API_KEY` / auth file)* | Model provider API key |
| `PR_REVIEWER_AUTH_FILE` | `~/.commandcode/auth.json` | JSON file containing `{"apiKey": "..."}` |
| `PR_REVIEWER_MODEL` | `openai/deepseek/deepseek-v4.1-flash` | PR-Agent model identifier |
| `PR_REVIEWER_API_BASE` | `https://api.commandcode.ai/provider/v1` | OpenAI-compatible API base URL (set empty to omit) |
| `PR_REVIEWER_CUSTOM_LLM_PROVIDER` | `openai` | LiteLLM custom provider override |
| `PR_REVIEWER_FORCE_STREAMING_SUBSTRINGS` | `api.commandcode.ai` | Force streaming when API base contains any entry |
| `PR_REVIEWER_REASONING_EFFORT` | `off` | `off`, PR-Agent effort (`low`/`medium`/`high`), or `""` |
| `PR_REVIEWER_REASONING_MODELS` | `deepseek/deepseek-v4.1-flash` | Additional reasoning-capable model IDs |
| `PR_REVIEWER_MAX_TOKENS` | `60000` | Model context budget passed to PR-Agent |
| `PR_REVIEWER_MAX_OUTPUT_TOKENS` | `16384` | Output token reserve / cap (`0` omits) |
| `PR_REVIEWER_LARGE_PR_CHUNKING` | `true` | Split large diffs across multiple PR-Agent calls |
| `PR_REVIEWER_MAX_CHUNKS` | `4` | Maximum chunk review calls per PR |
| `PR_REVIEWER_MIN_FINDING_CONFIDENCE` | `8` | Minimum finding confidence (0-10); drops lower-confidence nits |
| `PR_REVIEWER_AI_TIMEOUT` | `600` | Per-request LLM timeout in seconds |
| `PR_REVIEWER_PROCESS_TIMEOUT` | `1800` | Overall runner subprocess timeout in seconds |
