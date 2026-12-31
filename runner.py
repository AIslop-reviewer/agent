#!/usr/bin/env python3
import json
import os
import pathlib
import re
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import reviewer  # noqa: E402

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


def parse_cli(argv, default_repo=""):
    dry_run = False
    force = False
    positional = []
    for arg in argv:
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--force":
            force = True
        else:
            positional.append(arg)
    repo, pr_num = parse_target(positional, default_repo=default_repo)
    return repo, pr_num, dry_run, force


def parse_target(argv, default_repo=""):
    usage = (
        "Usage: runner.py [--dry-run] [--force] <owner/repo> <pr_number> | "
        "runner.py [--dry-run] [--force] https://github.com/<owner>/<repo>/pull/<pr_number>"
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


def gh(*args, stdin_text=None):
    return subprocess.run(
        ["gh", *args],
        input=stdin_text,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    ).stdout


def api(path, *args, json_body=None):
    if json_body is not None:
        out = gh("api", path, *args, "--input", "-", stdin_text=json.dumps(json_body))
    else:
        out = gh("api", path, *args)
    return json.loads(out) if out.strip() else {}


def api_paginated(path):
    pages = json.loads(gh("api", path, "--paginate", "--slurp"))
    return [item for page in pages for item in page]


def update_issue_comment(repo, cid, body):
    api(f"repos/{repo}/issues/comments/{cid}", "-X", "PATCH", json_body={"body": body})


def create_issue_comment(repo, pr_number, body):
    return api(f"repos/{repo}/issues/{pr_number}/comments", "-X", "POST", json_body={"body": body})


def update_pull_comment(repo, cid, body):
    api(f"repos/{repo}/pulls/comments/{cid}", "-X", "PATCH", json_body={"body": body})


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


def classify_error(err, text=""):
    if isinstance(err, reviewer.ProviderLimitError):
        return "provider_limit"
    if isinstance(err, reviewer.ProviderTimeoutError):
        return "timeout"
    combined = f"{err}\n{text}"
    if limit_error(combined):
        return "provider_limit"
    if re.search(r"(?i)(EmptyTruncatedResponseError|finish_reason\s+'?length'?)", combined):
        return "output_truncated"
    if re.search(r"(?i)(timed\s*out|timeout|readtimeout)", combined):
        return "timeout"
    if re.search(
        r"(?i)(context_length_exceeded|maximum context length|input is too long|too many tokens)",
        combined,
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
    detail,
    attempt,
    max_attempts,
):
    headlines = {
        "provider_limit": "Model provider rate, quota, or plan limit reached. Review is incomplete.",
        "output_truncated": "Model hit its output token limit before completing the review. Review is incomplete.",
        "timeout": "Repo-aware review timed out before completing.",
        "context_length": "PR context exceeded the model context limit. Review is incomplete.",
        "review_failed": "Repo-aware reviewer could not complete this review.",
    }
    headline = headlines.get(category, headlines["review_failed"])
    reason_text = detail or "No additional error detail was reported."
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
            f"- **Elapsed:** {elapsed:.1f}s",
            f"- {status_line}",
        ]
    )


def _load_api_key():
    key = os.environ.get("PR_REVIEWER_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if key:
        return key.strip()
    auth_file = pathlib.Path(
        os.environ.get("PR_REVIEWER_AUTH_FILE", str(pathlib.Path.home() / ".commandcode/auth.json"))
    ).expanduser()
    return json.loads(auth_file.read_text())["apiKey"]


def fetch_linked_issues(repo, pr_title, pr_body, pr_number, log):
    issue_nums = reviewer.extract_linked_issue_numbers(pr_title, pr_body, pr_number=pr_number, limit=3)
    issues = []
    for num in issue_nums:
        try:
            data = api(f"repos/{repo}/issues/{num}")
            if "pull_request" in data:
                continue
            issues.append(
                {
                    "number": num,
                    "title": data.get("title") or "",
                    "body": data.get("body") or "",
                }
            )
            log(f"Loaded linked issue #{num}: {data.get('title', '')[:80]}")
        except Exception as e:
            log(f"Skipping issue #{num}: {e}")
    return issues


def extract_pr_discussion_and_prior_findings(pull_comments, issue_comments, bot_login):
    bot_lower = (bot_login or "").lower()
    prior_bot_findings = []
    human_discussion = []

    for c in pull_comments:
        login = (c.get("user") or {}).get("login") or ""
        body = (c.get("body") or "").strip()
        path = c.get("path") or ""
        line = c.get("line") or c.get("original_line")
        if login.lower() == bot_lower:
            if "✅ Addressed" in body:
                continue
            m = reviewer.FINDING_MARKER_RE.search(body)
            title = ""
            for ln in body.splitlines():
                s = ln.strip()
                if s.startswith("**") and s.endswith("**") and "Major" not in s and "Minor" not in s:
                    title = s.strip("* ")
                    break
            if not title:
                title = (body.splitlines()[0] if body else "")[:100]
            fid = m.group(1) if m else reviewer.make_finding_id(path, title)
            prior_bot_findings.append(
                {
                    "comment_id": c["id"],
                    "finding_id": fid,
                    "path": path,
                    "line": line,
                    "title": title,
                    "body": body,
                }
            )
        elif not login.endswith("[bot]") and body:
            snippet = re.sub(r"\s+", " ", body)[:280]
            human_discussion.append(f"{login} on `{path}:{line or '?'}`: {snippet}")

    for c in issue_comments:
        login = (c.get("user") or {}).get("login") or ""
        body = (c.get("body") or "").strip()
        if login.lower() == bot_lower or login.endswith("[bot]") or not body:
            continue
        snippet = re.sub(r"\s+", " ", body)[:280]
        human_discussion.append(f"{login} (PR comment): {snippet}")

    return prior_bot_findings, human_discussion


def _risk_badge(merge_risk):
    risk = (merge_risk or "Low").strip().title()
    return {"Low": "🔵 Low", "Medium": "🟡 Medium", "High": "🔴 High"}.get(risk, "🔵 Low")


def publish_review_findings(
    repo,
    pr_number,
    sha,
    findings,
    valid_diff_lines,
    log,
    *,
    merge_risk="Low",
    approve_on_clean=True,
    remaining_open_prior=0,
    is_own_pr=False,
):
    anchored = []
    unanchored = []
    for f in findings:
        snapped = reviewer.snap_line_to_diff(f["path"], f.get("line"), valid_diff_lines, tolerance=3)
        if snapped is None:
            unanchored.append(f)
            continue
        anchored.append(
            {
                "path": f["path"],
                "line": snapped,
                "side": "RIGHT",
                "body": reviewer.format_inline_finding(f),
                "_finding": f,
            }
        )

    risk_badge = _risk_badge(merge_risk)
    posted_count = 0
    review_event = "COMMENT"

    if anchored:
        review_body = (
            f"Reviewed commit `{sha[:7]}` — **Merge Risk:** **{risk_badge}** · "
            f"**{len(anchored)}** new inline finding(s)."
        )
        review_payload = {
            "commit_id": sha,
            "event": "COMMENT",
            "body": review_body,
            "comments": [
                {"path": a["path"], "line": a["line"], "side": a["side"], "body": a["body"]}
                for a in anchored
            ],
        }
        try:
            api(f"repos/{repo}/pulls/{pr_number}/reviews", "-X", "POST", json_body=review_payload)
            posted_count = len(anchored)
            log(f"Published {posted_count} inline finding(s) via single PR review (COMMENT).")
        except Exception as e:
            log(f"Batch review post failed ({e}); falling back to per-comment posting...")
            for a in anchored:
                try:
                    api(
                        f"repos/{repo}/pulls/{pr_number}/comments",
                        "-X",
                        "POST",
                        json_body={
                            "commit_id": sha,
                            "path": a["path"],
                            "line": a["line"],
                            "side": a["side"],
                            "body": a["body"],
                        },
                    )
                    posted_count += 1
                except Exception as ce:
                    log(f"Inline post failed for {a['path']}:{a['line']} ({ce}); moving to summary.")
                    unanchored.append(a["_finding"])
            fallback_body = (
                f"Reviewed commit `{sha[:7]}` — **Merge Risk:** **{risk_badge}** · "
                f"**{posted_count}** new inline finding(s)."
            )
            try:
                api(
                    f"repos/{repo}/pulls/{pr_number}/reviews",
                    "-X",
                    "POST",
                    json_body={"commit_id": sha, "event": "COMMENT", "body": fallback_body},
                )
            except Exception as re_err:
                log(f"Fallback summary PR review failed: {re_err}")
    else:
        can_approve = (
            approve_on_clean
            and not unanchored
            and remaining_open_prior == 0
            and not is_own_pr
        )
        if can_approve:
            review_event = "APPROVE"
            review_body = (
                f"Approved commit `{sha[:7]}` — **Merge Risk:** **{risk_badge}** · "
                "**0** findings."
            )
        else:
            review_event = "COMMENT"
            extra = []
            if unanchored:
                extra.append(f"**{len(unanchored)}** finding(s) in summary")
            if remaining_open_prior:
                extra.append(f"**{remaining_open_prior}** open prior finding(s)")
            detail_part = " · ".join(extra) if extra else "**0** new findings"
            review_body = f"Reviewed commit `{sha[:7]}` — **Merge Risk:** **{risk_badge}** · {detail_part}."

        try:
            api(
                f"repos/{repo}/pulls/{pr_number}/reviews",
                "-X",
                "POST",
                json_body={"commit_id": sha, "event": review_event, "body": review_body},
            )
            log(f"Submitted formal PR review ({review_event}).")
        except Exception as e:
            if review_event == "APPROVE":
                log(f"APPROVE review rejected ({e}); falling back to COMMENT review...")
                review_event = "COMMENT"
                api(
                    f"repos/{repo}/pulls/{pr_number}/reviews",
                    "-X",
                    "POST",
                    json_body={
                        "commit_id": sha,
                        "event": "COMMENT",
                        "body": f"Reviewed commit `{sha[:7]}` — **Merge Risk:** **{risk_badge}** · **0** findings.",
                    },
                )
                log("Submitted formal PR review (COMMENT fallback).")
            else:
                log(f"Formal PR review submission failed: {e}")

    return posted_count, unanchored, review_event


def mark_addressed_findings(repo, sha, addressed_ids, prior_bot_findings, log):
    if not addressed_ids:
        return 0
    by_id = {pf["finding_id"]: pf for pf in prior_bot_findings}
    count = 0
    for fid in dict.fromkeys(addressed_ids):
        pf = by_id.get(fid)
        if not pf or "✅ Addressed" in pf["body"]:
            continue
        try:
            update_pull_comment(
                repo,
                pf["comment_id"],
                pf["body"] + f"\n\n✅ Addressed in commit `{sha[:7]}`",
            )
            count += 1
        except Exception as e:
            log(f"Failed to mark finding {fid} addressed: {e}")
    return count


def main():
    default_repo = os.environ.get("PR_REVIEWER_DEFAULT_REPO", "")
    repo, n, dry_run, force = parse_cli(sys.argv[1:], default_repo=default_repo)

    root = pathlib.Path(
        os.environ.get("PR_REVIEWER_HOME", str(pathlib.Path.home() / ".local/share/pr-reviewer"))
    ).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / f"pr-reviewer-{repo.replace('/', '__')}-{n}.log"

    model = reviewer.normalize_model_name(
        os.environ.get("PR_REVIEWER_MODEL", "deepseek/deepseek-v4.1-flash")
    )
    api_base = os.environ.get("PR_REVIEWER_API_BASE")
    if api_base is None:
        api_base = "https://api.commandcode.ai/provider/v1"
    effort = os.environ.get("PR_REVIEWER_REASONING_EFFORT", "low").strip()
    ai_timeout = int(os.environ.get("PR_REVIEWER_AI_TIMEOUT", "300"))
    max_output_tokens = int(os.environ.get("PR_REVIEWER_MAX_OUTPUT_TOKENS", "32768"))
    max_turns = int(os.environ.get("PR_REVIEWER_MAX_TURNS", "14"))
    verifier_turns = int(os.environ.get("PR_REVIEWER_VERIFIER_TURNS", "6"))
    min_confidence = int(os.environ.get("PR_REVIEWER_MIN_FINDING_CONFIDENCE", "8"))
    max_findings = int(os.environ.get("PR_REVIEWER_MAX_FINDINGS", "5"))
    ignore_globs = parse_list_env(os.environ.get("PR_REVIEWER_IGNORE_GLOBS"), [])
    approve_on_clean = os.environ.get("PR_REVIEWER_APPROVE_ON_CLEAN", "true").strip().lower() not in ("0", "false", "no")

    attempt_raw = os.environ.get("REVIEW_ATTEMPT")
    max_attempts_raw = os.environ.get("REVIEW_MAX_ATTEMPTS")
    attempt = int(attempt_raw) if attempt_raw and attempt_raw.isdigit() else None
    max_attempts = (
        int(max_attempts_raw) if max_attempts_raw and max_attempts_raw.isdigit() else None
    )

    log_lines = []

    def log(msg):
        ts = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        line = f"{ts} | {msg}"
        log_lines.append(line)
        if dry_run:
            print(line, flush=True)

    bot_login = os.environ.get("PR_REVIEWER_BOT_LOGIN", "").strip()
    if not bot_login:
        bot_login = api("user")["login"]

    pr = api(f"repos/{repo}/pulls/{n}")
    if not dry_run and (pr["state"] != "open" or pr.get("draft")):
        sys.exit(0)
    sha = pr["head"]["sha"]
    marker = f"<!-- pr-agent-status -->\n<!-- pr-agent-sha:{sha} -->"

    issue_comments = api_paginated(f"repos/{repo}/issues/{n}/comments")
    pull_comments = api_paginated(f"repos/{repo}/pulls/{n}/comments")
    existing = find_status_comment(issue_comments, bot_login)
    if not dry_run and not force and existing and already_reviewed_sha(existing["body"], sha):
        sys.exit(0)

    cid = None
    if not dry_run:
        in_progress_body = (
            f"{marker}\nReview in progress for commit `{sha[:7]}` "
            "(checking out PR branch and verifying repo context). "
            "Please wait for the review to complete before merging."
        )
        if existing:
            cid = existing["id"]
            update_issue_comment(repo, cid, in_progress_body)
        else:
            cid = create_issue_comment(repo, n, in_progress_body)["id"]

    api_key = ""
    gh_token = ""
    t0 = time.monotonic()
    try:
        api_key = _load_api_key()
        gh_token = gh("auth", "token").strip()
        log(f"Starting repo-aware review for {repo}#{n} (head {sha[:7]}, model={model}, effort={effort})")

        linked_issues = fetch_linked_issues(repo, pr.get("title"), pr.get("body"), n, log)
        prior_bot_findings, human_discussion = extract_pr_discussion_and_prior_findings(
            pull_comments, issue_comments, bot_login
        )
        log(
            f"Context: {len(linked_issues)} linked issue(s), "
            f"{len(prior_bot_findings)} open prior finding(s), "
            f"{len(human_discussion)} human note(s)"
        )

        result = reviewer.run_repo_review(
            root_dir=root,
            repo=repo,
            pr=pr,
            gh_token=gh_token,
            bot_login=bot_login,
            api_base=api_base,
            api_key=api_key,
            model=model,
            effort=effort,
            ai_timeout=ai_timeout,
            max_output_tokens=max_output_tokens,
            max_turns=max_turns,
            verifier_turns=verifier_turns,
            min_confidence=min_confidence,
            max_findings=max_findings,
            ignore_globs=ignore_globs,
            linked_issues=linked_issues,
            prior_bot_findings=prior_bot_findings,
            human_discussion=human_discussion,
            log=log,
        )
        elapsed = time.monotonic() - t0
        log(f"Review finished in {elapsed:.1f}s with {len(result['findings'])} verified finding(s)")
        log_path.write_text("\n".join(log_lines) + "\n")

        if dry_run:
            print("\n=== DRY RUN SUMMARY ===")
            summary_body = reviewer.format_summary_comment(
                marker,
                sha=sha,
                merge_risk=result["merge_risk"],
                summary_bullets=result["summary"],
                posted_count=len(result["findings"]),
                unanchored_findings=[],
                addressed_count=len(result["addressed_finding_ids"]),
                inspected_files=result["inspected_files"],
                model=model,
                effort=effort,
                elapsed=elapsed,
            )
            print(summary_body)
            print("\n=== DRY RUN INLINE FINDINGS ===")
            for f in result["findings"]:
                snapped = reviewer.snap_line_to_diff(
                    f["path"], f.get("line"), result["valid_diff_lines"], tolerance=3
                )
                print(f"\n--- {f['path']}:{f.get('line')} (snapped={snapped}) ---")
                print(reviewer.format_inline_finding(f))
            return

        current = api(f"repos/{repo}/pulls/{n}")
        if current["state"] != "open":
            update_issue_comment(repo, cid, marker + "\nPR was closed before review completed.")
            sys.exit(0)
        if current["head"]["sha"] != sha:
            new_sha = current["head"]["sha"][:7]
            update_issue_comment(
                repo,
                cid,
                f"{marker}\nSuperseded by newer commit `{new_sha}`; "
                "a fresh review will run for the latest head.",
            )
            print(f"{repo}#{n} failed: head_changed", file=sys.stderr)
            sys.exit(1)

        addressed_count = mark_addressed_findings(
            repo, sha, result["addressed_finding_ids"], prior_bot_findings, log
        )
        remaining_open_prior = max(0, len(prior_bot_findings) - addressed_count)
        pr_author = ((current.get("user") or {}).get("login") or "").lower()
        posted_count, unanchored, _review_event = publish_review_findings(
            repo,
            n,
            sha,
            result["findings"],
            result["valid_diff_lines"],
            log,
            merge_risk=result["merge_risk"],
            approve_on_clean=approve_on_clean,
            remaining_open_prior=remaining_open_prior,
            is_own_pr=(pr_author == bot_login.lower()),
        )
        summary_body = reviewer.format_summary_comment(
            marker,
            sha=sha,
            merge_risk=result["merge_risk"],
            summary_bullets=result["summary"],
            posted_count=posted_count,
            unanchored_findings=unanchored,
            addressed_count=addressed_count,
            inspected_files=result["inspected_files"],
            model=model,
            effort=effort,
            elapsed=elapsed,
        )
        update_issue_comment(repo, cid, summary_body)
        log_path.write_text("\n".join(log_lines) + "\n")
    except Exception as e:
        elapsed = time.monotonic() - t0
        log(f"ERROR: {e!r}")
        log_path.write_text("\n".join(log_lines) + "\n")
        category = classify_error(e)
        detail = sanitize(str(e), secrets=(api_key, gh_token))
        if dry_run:
            print(f"DRY RUN FAILED ({category}): {detail}", file=sys.stderr)
            sys.exit(1)
        msg = format_failure_comment(
            marker,
            category,
            model=model,
            effort=effort,
            ai_timeout=ai_timeout,
            elapsed=elapsed,
            detail=detail,
            attempt=attempt,
            max_attempts=max_attempts,
        )
        if cid is not None:
            update_issue_comment(repo, cid, msg)
        print(f"{repo}#{n} failed: {category}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
