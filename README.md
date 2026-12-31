# Universal Repo-Aware PR Reviewer Agent

Self-hosted, zero-dependency (Python 3 stdlib + `git` + `gh`), multi-repository GitHub webhook receiver and repo-aware code reviewer.

Instead of doing single-shot diff-only reviews, each job checks out the PR branch into an isolated detached git worktree, loads linked GitHub issues, repo guidelines (`AGENTS.md`/`CLAUDE.md`), and existing PR discussion, traces callers and conventions across untouched files using read-only tools, and audits candidate findings through a skeptical verifier pass before posting.

## Features

- **Universal multi-repo:** Accepts validly HMAC-signed `pull_request` webhooks from **any** GitHub repository (optional `PR_REVIEWER_ALLOWED_REPOS` glob allowlist).
- **Zero Python package dependencies:** Uses only Python 3 standard library + `git` + `gh` CLI.
- **Checked-out PR worktree (read-only & safe for public repos):** Maintains a cached blobless bare mirror per repo with `flock` locking and creates an isolated temporary worktree per parallel worker. Strictly read-only tools (`get_diff`, `read_file`, `search_code` via `git grep`, `list_files`, and AST-whitelisted `check_math`)—never executes untrusted PR code.
- **Linked issues & PR memory:** Fetches linked GitHub issues (`ISSUE-N`, `Fixes #N`), reads `AGENTS.md`/`CLAUDE.md`, respects human review replies so it never contradicts intentional decisions, avoids duplicate comments, and appends `✅ Addressed in commit <sha>` to prior findings fixed in later commits.
- **Two-stage anti-slop pipeline:**
  1. **Stage 1 (Investigator):** Multi-turn tool-calling review across the diff and untouched repo files.
  2. **Stage 2 (Skeptical Verifier):** Fresh pass that tries to falsify each candidate finding against actual code, callers, conventions, and math before posting, filtered by `PR_REVIEWER_MIN_FINDING_CONFIDENCE` (default `7`).
- **High-signal, low-noise output:** One persistent **Merge Risk** + status comment per PR (updated in place across commits/retries, with sanitized limit/timeout details on error) plus CodeRabbit-style inline findings (`Major`/`Minor` · category · collapsible `Step by step` trace · collapsible `Prompt to fix issue`).

## Quick Setup

1. Ensure `python3`, `git`, and authenticated `gh` CLI (`gh auth login`) are installed.
2. Create a webhook secret at `~/.local/share/pr-reviewer/webhook-secret` (`chmod 600`).
3. Provide an OpenAI-compatible API key via `PR_REVIEWER_API_KEY`, `OPENAI_API_KEY`, or `PR_REVIEWER_AUTH_FILE` (default `~/.commandcode/auth.json` with `{"apiKey": "..."}`).
4. Copy `deploy/pr-reviewer-webhook.service.example` and `deploy/nginx-pr-reviewer.conf.example` (plus optional `.env.example` -> `~/.config/pr-reviewer/env`), fill in your user/path/domain, and start the service.

## Adding Any Repository

No code changes are needed. In any GitHub repository:

1. Grant the authenticated `gh` bot account read + comment access on PRs.
2. Go to **Settings -> Webhooks -> Add webhook**:
   - **Payload URL:** `https://<your-host>/github-webhook`
   - **Content type:** `application/json`
   - **Secret:** contents of `webhook-secret`
   - **Events:** `Pull requests` (`opened`, `reopened`, `synchronize`, `ready_for_review`)
3. If you use `PR_REVIEWER_ALLOWED_REPOS`, add the repository name or glob (e.g. `my-org/*`).

## Manual Trigger & Dry Run

```bash
# Review and post to GitHub
./runner.py <owner/repo> <pr_number>
./runner.py https://github.com/<owner>/<repo>/pull/<pr_number>

# Dry run (prints summary & inline findings locally without posting to GitHub)
./runner.py --dry-run <owner/repo> <pr_number>

# Force re-review even if the current commit was already reviewed
./runner.py --force <owner/repo> <pr_number>
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PR_REVIEWER_HOME` | `~/.local/share/pr-reviewer` | Runtime directory for logs, bare mirrors, worktrees, DB, and secret |
| `PR_REVIEWER_SECRET_FILE` | `$PR_REVIEWER_HOME/webhook-secret` | GitHub webhook HMAC-SHA256 secret file |
| `PR_REVIEWER_DB` | `$PR_REVIEWER_HOME/queue.db` | SQLite queue database |
| `PR_REVIEWER_HOST` | `127.0.0.1` | Bind host for webhook HTTP server |
| `PR_REVIEWER_PORT` | `18997` | Bind port for webhook HTTP server |
| `PR_REVIEWER_WEBHOOK_PATH` | `/github-webhook` | Webhook endpoint path |
| `PR_REVIEWER_WORKERS` | `2` | Number of parallel review worker threads |
| `PR_REVIEWER_MAX_ATTEMPTS` | `4` | Maximum attempts per queued job |
| `PR_REVIEWER_RETRY_DELAY` | `300` | Seconds before retrying a failed job |
| `PR_REVIEWER_ALLOWED_REPOS` | *(empty = all)* | Comma-separated repo glob allowlist (e.g. `org/*,user/repo`) |
| `PR_REVIEWER_DEFAULT_REPO` | *(empty)* | Optional default `owner/repo` for single-arg numeric CLI runs |
| `PR_REVIEWER_BOT_LOGIN` | *(auto via `gh api user`)* | GitHub login used for persistent status & prior finding tracking |
| `PR_REVIEWER_API_KEY` | *(falls back to `OPENAI_API_KEY` / auth file)* | Model provider API key |
| `PR_REVIEWER_AUTH_FILE` | `~/.commandcode/auth.json` | JSON file containing `{"apiKey": "..."}` |
| `PR_REVIEWER_MODEL` | `deepseek/deepseek-v4.1-flash` | OpenAI-compatible chat model ID |
| `PR_REVIEWER_API_BASE` | `https://api.commandcode.ai/provider/v1` | OpenAI-compatible API base URL |
| `PR_REVIEWER_REASONING_EFFORT` | `low` | Reasoning effort sent to provider (`low`, `medium`, `off`, or `""` to omit) |
| `PR_REVIEWER_AI_TIMEOUT` | `300` | Per-turn LLM streaming socket timeout in seconds |
| `PR_REVIEWER_MAX_OUTPUT_TOKENS` | `32768` | Per-turn max output tokens (reasoning + response); `0` omits the cap |
| `PR_REVIEWER_MAX_TURNS` | `14` | Maximum Stage 1 investigator turns |
| `PR_REVIEWER_VERIFIER_TURNS` | `6` | Maximum Stage 2 skeptical verifier turns (`0` disables Stage 2) |
| `PR_REVIEWER_MIN_FINDING_CONFIDENCE` | `7` | Minimum confidence (`1-10`) required to post a finding |
| `PR_REVIEWER_MAX_FINDINGS` | `5` | Maximum new inline findings posted per review |
| `PR_REVIEWER_APPROVE_ON_CLEAN` | `true` | Submit GitHub `APPROVE` review when 0 findings and 0 open prior findings remain (otherwise `COMMENT`) |
| `PR_REVIEWER_IGNORE_GLOBS` | *(empty)* | Extra comma-separated file globs to skip in diffs |
