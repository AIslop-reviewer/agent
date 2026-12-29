# AIslop Reviewer Agent

Self-hosted GitHub webhook receiver and PR-Agent runner for automated pull request code reviews on `dyaskur/planetlogi`.

## Files

- `webhook.py` — HTTP receiver (`127.0.0.1:18997/github-webhook`) with HMAC-SHA256 verification, SQLite queue (`queue.db`), per-PR pending deduplication, retry-deprioritized scheduling, and up to 4 attempts per job.
- `runner.py` — Runs PR-Agent against a given PR number using the Command Code provider (`openai/deepseek/deepseek-v4.1-flash`) and manages persistent status comments (`<!-- pr-agent-status:<sha> -->`). Reports rate/quota/model-plan limits explicitly in the PR comment.
- `deploy/pr-reviewer-webhook.service` — systemd unit for running `webhook.py` continuously.
- `deploy/nginx-pr-reviewer.conf` — Nginx reverse-proxy configuration for `/github-webhook`.

## Runtime prerequisites (not committed)

- `~/.local/share/pr-reviewer/webhook-secret` — GitHub webhook HMAC secret
- `~/.commandcode/auth.json` — Command Code API key (`{"apiKey": "..."}`)
- `~/.local/share/pr-agent-venv/` — Python virtualenv with `pr-agent` installed
- Authenticated `gh` CLI account with permission to comment on target PRs

## Manual trigger

```bash
/usr/bin/python3 ~/.local/share/pr-reviewer/runner.py <PR_NUMBER>
```
