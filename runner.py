#!/usr/bin/env python3
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PR_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?$"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STATUS_MARKER_PREFIX = "<!-- pr-agent-status"


def _valid_repo(repo):
    if not repo or not REPO_RE.match(repo):
        return False
    owner, name = repo.split("/", 1)
    return owner not in (".", "..") and name not in (".", "..")


def parse_target(argv, default_repo=""):
    usage = (
        "Usage: runner.py <owner/repo> <pr_number> | "
        "runner.py https://github.com/<owner>/<repo>/pull/<pr_number>"
    )
    if len(argv) == 2:
        repo, pr_raw = argv[0].strip(), argv[1].strip()
    elif len(argv) == 1:
        arg = argv[0].strip()
        match = PR_URL_RE.match(arg)
        if match:
            repo, pr_raw = match.group(1), match.group(2)
        elif default_repo and arg.isdigit():
            repo, pr_raw = default_repo.strip(), arg
        else:
            raise ValueError(usage)
    else:
        raise ValueError(usage)

    if not _valid_repo(repo):
        raise ValueError(f"Invalid repository '{repo}'. {usage}")
    if not pr_raw.isdigit() or int(pr_raw) < 1:
        raise ValueError(f"Invalid pull request number '{pr_raw}'. {usage}")
    return repo, int(pr_raw)


def parse_list_env(raw, default):
    if raw is None:
        return list(default)
    raw = raw.strip()
    if not raw:
        return []
    if raw.startswith("["):
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            raise ValueError("Expected JSON list for list env var")
        return [str(item).strip() for item in parsed if str(item).strip()]
    return [item.strip() for item in raw.split(",") if item.strip()]


def find_status_comment(comments, bot_login):
    bot_lower = (bot_login or "").lower()
    matches = [
        c
        for c in comments
        if c.get("user", {}).get("login", "").lower() == bot_lower
        and STATUS_MARKER_PREFIX in (c.get("body") or "")
    ]
    return matches[-1] if matches else None


def already_reviewed_sha(comment_body, sha):
    body = comment_body or ""
    return "Review complete" in body and (
        f"<!-- pr-agent-sha:{sha} -->" in body
        or f"<!-- pr-agent-status:{sha} -->" in body
    )


def _resolve_pr_agent_python(pr_agent_bin):
    p = pathlib.Path(pr_agent_bin)
    if p.exists():
        try:
            first_line = p.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            if first_line.startswith("#!"):
                shebang = first_line[2:].strip()
                if shebang.startswith("/usr/bin/env "):
                    env_cmd = shebang[len("/usr/bin/env "):].strip().split()[0]
                    found = shutil.which(env_cmd)
                    if found:
                        return found
                elif shebang:
                    return shebang.split()[0]
        except Exception:
            pass
    sibling = p.resolve().parent / "python3"
    if sibling.exists():
        return str(sibling)
    return sys.executable


def build_pr_agent_command(pr_agent_bin, pr_url, effort):
    if (effort or "").strip().lower() == "off":
        py = _resolve_pr_agent_python(pr_agent_bin)
        shim = (
            "import sys, litellm, pr_agent.algo.ai_handlers.litellm_ai_handler as h\n"
            "_orig = h.acompletion\n"
            "async def _w(*a, **kw):\n"
            "    kw['reasoning_effort'] = 'off'\n"
            "    ap = list(kw.get('allowed_openai_params') or [])\n"
            "    if 'reasoning_effort' not in ap: ap.append('reasoning_effort')\n"
            "    kw['allowed_openai_params'] = ap\n"
            "    return await _orig(*a, **kw)\n"
            "h.acompletion = _w; litellm.acompletion = _w\n"
            "from pr_agent.cli import run; sys.exit(run())"
        )
        return [py, "-c", shim, f"--pr_url={pr_url}", "review"]
    return [pr_agent_bin, f"--pr_url={pr_url}", "review"]


def build_pr_agent_env(
    *,
    api_key,
    gh_token,
    model,
    api_base,
    custom_provider,
    force_streaming_substrings,
    effort,
    reasoning_models,
    max_tokens,
    max_output_tokens,
    large_pr_chunking,
    max_chunks,
    min_finding_confidence,
    ai_timeout,
    base_env=None,
):
    env = dict(base_env if base_env is not None else os.environ)
    env.update(
        {
            "OPENAI__KEY": api_key,
            "GITHUB__USER_TOKEN": gh_token,
            "CONFIG__MODEL": model,
            "CONFIG__CUSTOM_MODEL_MAX_TOKENS": str(max_tokens),
            "CONFIG__FALLBACK_MODELS": "[]",
            "CONFIG__USE_REPO_SETTINGS_FILE": "false",
            "CONFIG__USE_GLOBAL_SETTINGS_FILE": "false",
            "CONFIG__PERSISTENT_INLINE_COMMENTS": "true",
            "CONFIG__PUBLISH_OUTPUT_PROGRESS": "false",
            "CONFIG__AI_TIMEOUT": str(ai_timeout),
            "CONFIG__RETRY_SAME_MODEL_ON_TIMEOUT": "false",
            "PR_REVIEWER__ENABLE_REVIEW_LABELS_SECURITY": "false",
            "PR_REVIEWER__ENABLE_REVIEW_LABELS_EFFORT": "false",
            "PR_REVIEWER__ENABLE_LARGE_PR_CHUNKING": str(large_pr_chunking).lower(),
            "PR_REVIEWER__MAX_NUMBER_OF_CALLS": str(max_chunks),
            "PR_REVIEWER__PUBLISH_ERROR_DETAILS": "true",
            "PR_REVIEWER__PUBLISH_REVIEW_FAILURE_COMMENT": "false",
            "PR_REVIEWER__FINAL_UPDATE_MESSAGE": "false",
            "PR_REVIEWER__MIN_FINDING_CONFIDENCE": str(min_finding_confidence),
        }
    )
    if max_output_tokens and str(max_output_tokens).strip() not in ("0", ""):
        env["CONFIG__MAX_OUTPUT_TOKENS"] = str(max_output_tokens).strip()
    if api_base:
        env["OPENAI__API_BASE"] = api_base
    if custom_provider:
        env["LITELLM__CUSTOM_LLM_PROVIDER"] = custom_provider
    # "off" is injected via the acompletion shim because PR-Agent's ReasoningEffort enum omits it.
    if effort and effort.strip().lower() != "off":
        env["CONFIG__REASONING_EFFORT"] = effort
        if reasoning_models:
            env["CONFIG__ADDITIONAL_REASONING_EFFORT_MODELS"] = json.dumps(reasoning_models)
    if force_streaming_substrings and custom_provider:
        env["LITELLM__FORCE_STREAMING_CUSTOM_LLM_PROVIDER"] = custom_provider
        env["LITELLM__FORCE_STREAMING_API_BASE_SUBSTRINGS"] = json.dumps(
            force_streaming_substrings
        )
    return env


def gh(*args):
    return subprocess.run(
        ["gh", *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    ).stdout


def api(path, *args):
    return json.loads(gh("api", path, *args))


def update_comment(repo, cid, body):
    api(f"repos/{repo}/issues/comments/{cid}", "-X", "PATCH", "-f", f"body={body}")


def limit_error(text):
    return bool(
        re.search(
            r"(?i)(rate.?limit|quota.?exceeded|insufficient.?quota|usage.?limit|"
            r"credit.{0,40}(exhaust|limit|insufficient)|model_not_in_plan|"
            r"http\s*(402|429)|status.?code.?[:= ]+\s*(402|429))",
            text,
        )
    )


def sanitize(text, secrets=()):
    cleaned = ANSI_RE.sub("", text or "")
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"(?i)Bearer\s+\S+", "Bearer [REDACTED]", cleaned)
    cleaned = re.sub(r"\bgh[opusr]_[A-Za-z0-9_]+", "[REDACTED]", cleaned)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[REDACTED]", cleaned)
    cleaned = re.sub(
        r"(?i)(api[_-]?key|token|secret)(\s*[:=]\s*)\S+",
        r"\1\2[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 350:
        cleaned = cleaned[:347] + "..."
    return cleaned


def extract_log_metrics(output):
    text = output or ""
    tokens_match = re.search(r"Tokens:\s*(\d+),\s*total tokens", text)
    tokens = int(tokens_match.group(1)) if tokens_match else None

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    detail = ""
    for pattern in (
        r"Failed to review PR:\s*(.+)",
        r"Error during LLM inference:\s*(.+)",
    ):
        matches = [m.group(1).strip() for ln in lines if (m := re.search(pattern, ln))]
        if matches:
            detail = matches[-1]
            break
    if not detail:
        flagged = [ln for ln in lines if ("ERROR" in ln or "WARNING" in ln)]
        if flagged:
            detail = flagged[-1]
        elif lines:
            detail = lines[-1]
    return tokens, detail


def classify_error(output, timed_out=False):
    text = output or ""
    if limit_error(text):
        return "provider_limit"
    if re.search(r"(?i)(EmptyTruncatedResponseError|finish_reason\s+'?length'?)", text):
        return "output_truncated"
    if timed_out or re.search(
        r"(?i)(apitimeouterror|litellm\.timeout|timed\s*out|readtimeout|timeout\s+value=)",
        text,
    ):
        return "timeout"
    if re.search(
        r"(?i)(context_length_exceeded|maximum context length|input is too long|too many tokens)",
        text,
    ):
        return "context_length"
    return "review_failed"


def format_failure_comment(
    marker,
    category,
    *,
    model,
    effort,
    ai_timeout,
    elapsed,
    tokens,
    detail,
    attempt,
    max_attempts,
):
    headlines = {
        "provider_limit": "Model provider rate, quota, or plan limit reached. Review is incomplete.",
        "output_truncated": "Model hit its output token limit before producing review content. Review is incomplete.",
        "timeout": "PR-Agent review timed out before completing.",
        "context_length": "PR diff exceeded the model context limit. Review is incomplete.",
        "review_failed": "PR-Agent could not complete this review.",
    }
    headline = headlines.get(category, headlines["review_failed"])
    reason_text = detail or "No additional error detail was reported by PR-Agent."
    elapsed_line = f"**Elapsed:** {elapsed:.1f}s"
    if tokens is not None:
        elapsed_line += f" | **Diff tokens:** {tokens:,}"
    if attempt is not None and max_attempts is not None:
        if attempt < max_attempts:
            status_line = (
                f"**Status:** Attempt {attempt}/{max_attempts} — will retry automatically. "
                "Please wait before merging."
            )
        else:
            status_line = (
                f"**Status:** Attempt {attempt}/{max_attempts} — automatic retries exhausted. "
                "Trigger manually or push a new commit to retry."
            )
    else:
        status_line = "**Status:** Manual run — not automatically retried."

    model_meta = f"`ai_timeout={ai_timeout}s`"
    if effort:
        model_meta = f"`reasoning_effort={effort}`, {model_meta}"

    return "\n".join(
        [
            marker,
            headline,
            "",
            f"- **Reason:** {reason_text}",
            f"- **Model:** `{model}` ({model_meta})",
            f"- {elapsed_line}",
            f"- {status_line}",
        ]
    )


def _decode_output(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _load_api_key():
    key = os.environ.get("PR_REVIEWER_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if key:
        return key.strip()
    auth_file = pathlib.Path(
        os.environ.get("PR_REVIEWER_AUTH_FILE", str(pathlib.Path.home() / ".commandcode/auth.json"))
    ).expanduser()
    return json.loads(auth_file.read_text())["apiKey"]


def _resolve_pr_agent_bin():
    configured = os.environ.get("PR_REVIEWER_PR_AGENT_BIN")
    if configured:
        return configured
    default_venv = pathlib.Path.home() / ".local/share/pr-agent-venv/bin/pr-agent"
    if default_venv.exists():
        return str(default_venv)
    found = shutil.which("pr-agent")
    if found:
        return found
    return str(default_venv)


def main():
    default_repo = os.environ.get("PR_REVIEWER_DEFAULT_REPO", "")
    repo, n = parse_target(sys.argv[1:], default_repo=default_repo)

    root = pathlib.Path(
        os.environ.get("PR_REVIEWER_HOME", str(pathlib.Path.home() / ".local/share/pr-reviewer"))
    ).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / f"pr-agent-{repo.replace('/', '__')}-{n}.log"

    model = os.environ.get("PR_REVIEWER_MODEL", "openai/deepseek/deepseek-v4.1-flash")
    api_base = os.environ.get("PR_REVIEWER_API_BASE")
    if api_base is None:
        api_base = "https://api.commandcode.ai/provider/v1"
    custom_provider = os.environ.get("PR_REVIEWER_CUSTOM_LLM_PROVIDER", "openai").strip()
    force_streaming_substrings = parse_list_env(
        os.environ.get("PR_REVIEWER_FORCE_STREAMING_SUBSTRINGS"),
        ["api.commandcode.ai"],
    )
    effort = os.environ.get("PR_REVIEWER_REASONING_EFFORT", "off").strip()
    reasoning_models = parse_list_env(
        os.environ.get("PR_REVIEWER_REASONING_MODELS"),
        ["deepseek/deepseek-v4.1-flash"],
    )
    max_tokens = os.environ.get("PR_REVIEWER_MAX_TOKENS", "60000")
    max_output_tokens = os.environ.get("PR_REVIEWER_MAX_OUTPUT_TOKENS", "16384")
    large_pr_chunking = os.environ.get("PR_REVIEWER_LARGE_PR_CHUNKING", "true")
    max_chunks = os.environ.get("PR_REVIEWER_MAX_CHUNKS", "4")
    min_finding_confidence = os.environ.get("PR_REVIEWER_MIN_FINDING_CONFIDENCE", "8")
    ai_timeout = os.environ.get("PR_REVIEWER_AI_TIMEOUT", "600")
    process_timeout = int(os.environ.get("PR_REVIEWER_PROCESS_TIMEOUT", "1800"))

    attempt_raw = os.environ.get("REVIEW_ATTEMPT")
    max_attempts_raw = os.environ.get("REVIEW_MAX_ATTEMPTS")
    attempt = int(attempt_raw) if attempt_raw and attempt_raw.isdigit() else None
    max_attempts = (
        int(max_attempts_raw) if max_attempts_raw and max_attempts_raw.isdigit() else None
    )

    bot_login = os.environ.get("PR_REVIEWER_BOT_LOGIN", "").strip()
    if not bot_login:
        bot_login = api("user")["login"]

    pr = api(f"repos/{repo}/pulls/{n}")
    if pr["state"] != "open" or pr.get("draft"):
        sys.exit(0)
    sha = pr["head"]["sha"]
    marker = f"<!-- pr-agent-status -->\n<!-- pr-agent-sha:{sha} -->"
    comments = json.loads(
        gh("api", f"repos/{repo}/issues/{n}/comments", "--paginate", "--slurp")
    )
    comments = [c for page in comments for c in page]
    existing = find_status_comment(comments, bot_login)
    if existing and already_reviewed_sha(existing["body"], sha):
        sys.exit(0)

    body = (
        f"{marker}\nPR-Agent review in progress for commit `{sha[:7]}`. "
        "Please wait for the review to complete before merging."
    )
    if existing:
        cid = existing["id"]
        update_comment(repo, cid, body)
    else:
        cid = api(f"repos/{repo}/issues/{n}/comments", "-f", f"body={body}")["id"]

    api_key = ""
    gh_token = ""
    output = ""
    timed_out = False
    forced_detail = ""
    t0 = time.monotonic()
    try:
        api_key = _load_api_key()
        gh_token = gh("auth", "token").strip()
        env = build_pr_agent_env(
            api_key=api_key,
            gh_token=gh_token,
            model=model,
            api_base=api_base,
            custom_provider=custom_provider,
            force_streaming_substrings=force_streaming_substrings,
            effort=effort,
            reasoning_models=reasoning_models,
            max_tokens=max_tokens,
            max_output_tokens=max_output_tokens,
            large_pr_chunking=large_pr_chunking,
            max_chunks=max_chunks,
            min_finding_confidence=min_finding_confidence,
            ai_timeout=ai_timeout,
        )
        cmd = build_pr_agent_command(
            _resolve_pr_agent_bin(),
            f"https://github.com/{repo}/pull/{n}",
            effort,
        )
        try:
            result = subprocess.run(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=process_timeout,
            )
            output = result.stdout or ""
            log_path.write_text(output)
            returncode = result.returncode
        except subprocess.TimeoutExpired as te:
            output = _decode_output(te.stdout)
            log_path.write_text(output)
            timed_out = True
            forced_detail = f"PR-Agent process exceeded {te.timeout}s runner timeout"
            returncode = 1

        elapsed = time.monotonic() - t0
        if returncode:
            category = classify_error(output, timed_out=timed_out)
            raise RuntimeError(category)

        current = api(f"repos/{repo}/pulls/{n}")
        if current["state"] != "open":
            update_comment(repo, cid, marker + "\nPR was closed before review completed.")
            sys.exit(0)
        if current["head"]["sha"] != sha:
            new_sha = current["head"]["sha"][:7]
            update_comment(
                repo,
                cid,
                f"{marker}\nSuperseded by newer commit `{new_sha}`; "
                "a fresh review will run for the latest head.",
            )
            print(f"{repo}#{n} failed: head_changed", file=sys.stderr)
            sys.exit(1)

        meta = f"{elapsed:.1f}s, `{model}`"
        if effort:
            meta += f", `reasoning_effort={effort}`"
        update_comment(
            repo,
            cid,
            f"{marker}\nReview complete for this commit ({meta}). "
            "Please review the PR-Agent findings before merging.",
        )
    except Exception as e:
        elapsed = time.monotonic() - t0
        category = str(e)
        if category not in (
            "provider_limit",
            "output_truncated",
            "timeout",
            "context_length",
            "review_failed",
        ):
            category = classify_error(output + "\n" + category, timed_out=timed_out)
        tokens, extracted = extract_log_metrics(output)
        raw_detail = forced_detail or extracted or str(e)
        detail = sanitize(raw_detail, secrets=(api_key, gh_token))
        msg = format_failure_comment(
            marker,
            category,
            model=model,
            effort=effort,
            ai_timeout=ai_timeout,
            elapsed=elapsed,
            tokens=tokens,
            detail=detail,
            attempt=attempt,
            max_attempts=max_attempts,
        )
        update_comment(repo, cid, msg)
        print(f"{repo}#{n} failed: {category}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
