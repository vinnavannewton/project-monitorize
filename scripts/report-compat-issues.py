#!/usr/bin/env python3
"""Generate compatibility Markdown summaries and manage deduplicated GitHub issues."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def load_results(results_dir: Path) -> list[dict]:
    results = []
    for path in sorted(results_dir.rglob("result.json")):
        try:
            results.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:
            results.append({
                "target": path.parent.name,
                "status": "failed",
                "failure_kind": "infrastructure_failure",
                "failed_step": "parse-report",
                "diagnostic": f"Failed to parse {path.name}: {exc}",
            })
    return results


def render_markdown(results: list[dict], run_url: str = "") -> str:
    lines = [
        "## Distribution Compatibility Report",
        "",
        "| Target | Release | Asset | Status | Classification | Details |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        status = r.get("status", "unknown")
        icon = {"passed": "PASS", "failed": "FAIL", "unavailable": "UNAVAILABLE"}.get(status, status.upper())
        kind = r.get("failure_kind", "none")
        details = r.get("diagnostic") or (r.get("failed_step") or "OK")
        details = str(details).replace("|", "\\|").replace("\n", " ")[:180]
        lines.append(
            f"| `{r.get('target', '?')}` | `{r.get('release_tag', '-')}` | "
            f"`{r.get('asset', '-')}` | **{icon}** | `{kind}` | {details} |"
        )
    lines.extend([
        "",
        "> **Scope notice:** Container-based compatibility checks verify package installation, "
        "shared-library/ABI resolution, embedded Sunshine startup, Python/PyQt6 imports, offscreen QML loading, "
        "file capabilities, and native helper linkage. They do **not** replace GPU hardware encoding, "
        "Moonlight streaming, or live compositor validation.",
    ])
    if run_url:
        lines.append(f"\nWorkflow run: {run_url}")
    return "\n".join(lines) + "\n"


def sync_github_issues(results: list[dict], run_url: str, dry_run: bool = False) -> None:
    repo = os.environ.get("GH_REPO", "")
    if not repo and not dry_run:
        print("GH_REPO not set; skipping GitHub issue synchronization.", file=sys.stderr)
        return

    for r in results:
        target = r.get("target", "unknown")
        status = r.get("status", "unknown")
        kind = r.get("failure_kind", "none")
        marker = f"<!-- monitorize-compat-target: {target} -->"
        title = f"[Compat] Distribution compatibility failure on {target}"

        if status == "failed" and kind == "dependency_abi_failure":
            body = (
                f"{marker}\n"
                f"Automated 12-hour compatibility check detected a **dependency/ABI failure** on `{target}`.\n\n"
                f"- **Release tested:** `{r.get('release_tag', 'unknown')}`\n"
                f"- **Published asset:** `{r.get('asset', 'unknown')}`\n"
                f"- **Failed step:** `{r.get('failed_step', 'unknown')}`\n"
                f"- **Diagnostic:** {r.get('diagnostic', 'See workflow logs')}\n"
                f"- **Workflow run:** {run_url or 'N/A'}\n\n"
                f"### Next steps\n"
                f"1. Inspect the uploaded `compat-logs-{target}` artifact from the workflow run.\n"
                f"2. If a distro library upgrade broke an existing package, bump the package revision "
                f"with `./scripts/bump-revision.py {target} --reason \"...\"` and trigger an independent rebuild.\n"
            )
            if dry_run:
                print(f"[dry-run] Would create/update issue: {title}")
                continue
            existing = subprocess.run(
                ["gh", "issue", "list", "--repo", repo, "--state", "open",
                 "--search", f'"{marker}" in:body', "--json", "number,title"],
                text=True, capture_output=True, check=False,
            )
            issues = json.loads(existing.stdout) if existing.returncode == 0 and existing.stdout.strip() else []
            if issues:
                num = str(issues[0]["number"])
                subprocess.run(
                    ["gh", "issue", "comment", num, "--repo", repo, "--body",
                     f"Compatibility failure still reproducing on `{target}` (`{r.get('release_tag', '?')}`):\n\n"
                     f"- **Failed step:** `{r.get('failed_step', 'unknown')}`\n"
                     f"- **Diagnostic:** {r.get('diagnostic', 'See logs')}\n"
                     f"- **Run:** {run_url}"],
                    check=False,
                )
            else:
                created = subprocess.run(
                    ["gh", "issue", "create", "--repo", repo, "--title", title,
                     "--label", "bug", "--body", body],
                    check=False,
                )
                if created.returncode != 0:
                    subprocess.run(
                        ["gh", "issue", "create", "--repo", repo, "--title", title,
                         "--body", body],
                        check=False,
                    )
        elif status == "passed" and not dry_run:
            existing = subprocess.run(
                ["gh", "issue", "list", "--repo", repo, "--state", "open",
                 "--search", f'"{marker}" in:body', "--json", "number"],
                text=True, capture_output=True, check=False,
            )
            issues = json.loads(existing.stdout) if existing.returncode == 0 and existing.stdout.strip() else []
            for issue in issues:
                num = str(issue["number"])
                subprocess.run(
                    ["gh", "issue", "close", num, "--repo", repo, "--comment",
                     f"Compatibility check for `{target}` (`{r.get('release_tag', '?')}`) is passing again ({run_url}). Closing automatically."],
                    check=False,
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_dir", type=Path, help="Directory containing per-target result.json files.")
    parser.add_argument("--summary-file", type=Path, default=None, help="Write Markdown summary to this path.")
    parser.add_argument("--run-url", default="", help="GitHub Actions workflow run URL.")
    parser.add_argument("--sync-issues", action="store_true", help="Create/update/close deduplicated GitHub issues.")
    parser.add_argument("--dry-run", action="store_true", help="Do not call gh; print intended issue actions.")
    args = parser.parse_args(argv)

    results = load_results(args.results_dir)
    markdown = render_markdown(results, run_url=args.run_url)
    print(markdown)
    if args.summary_file:
        args.summary_file.parent.mkdir(parents=True, exist_ok=True)
        with args.summary_file.open("a", encoding="utf-8") as fh:
            fh.write(markdown)
    if args.sync_issues:
        sync_github_issues(results, run_url=args.run_url, dry_run=args.dry_run)

    # Exit non-zero if any dependency/ABI failure occurred.
    has_dep_failure = any(
        r.get("status") == "failed" and r.get("failure_kind") == "dependency_abi_failure"
        for r in results
    )
    return 1 if has_dep_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
