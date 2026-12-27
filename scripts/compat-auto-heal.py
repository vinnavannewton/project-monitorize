#!/usr/bin/env python3
"""Evaluate guarded auto-heal eligibility for distribution compatibility failures.

Enforces anti-loop guardrails before triggering an automated single-distro rebuild:
  1. Failure must be a confirmed `dependency_abi_failure` (reproduced on confirmation retry).
  2. Tested release tag must match the current `pyproject.toml` version on `main`.
  3. Maps derivative compat targets (e.g. `cachyos` -> `arch`) and deduplicates.
  4. Enforces a per-target cooldown window (default 24h) based on recent git tags/commits.
  5. Enforces a per-target 7-day maximum revision cap (default 3/week).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "packaging/repo/config.json"

TARGET_ALIAS_MAP = {
    "cachyos": "arch",
}


def load_compat_results(results_dir: Path) -> list[dict]:
    results: list[dict] = []
    if not results_dir.is_dir():
        return results
    for path in sorted(results_dir.rglob("result.json")):
        try:
            results.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    return results


def recent_revision_timestamps(
    repo_root: Path,
    target: str,
    version: str,
) -> list[datetime]:
    """Collect UTC timestamps of recent package revision tags/auto-heal commits for target."""
    timestamps: list[datetime] = []
    # Check git tags matching manual revision or auto-heal tags for this target
    for tag_pattern in (
        f"refs/tags/monitorize-pkg-{target}-v{version}-r*",
        f"refs/tags/monitorize-autoheal-{target}-v{version}-r*",
    ):
        tag_proc = subprocess.run(
            [
                "git", "-C", str(repo_root), "for-each-ref",
                "--format=%(creatordate:unix)",
                tag_pattern,
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if tag_proc.returncode == 0:
            for line in tag_proc.stdout.splitlines():
                line = line.strip()
                if line.isdigit():
                    timestamps.append(datetime.fromtimestamp(int(line), tz=timezone.utc))

    # Also check git commits mentioning auto-heal or revision bump for this target
    log_proc = subprocess.run(
        [
            "git", "-C", str(repo_root), "log",
            "--since=14 days ago",
            "--format=%ct%x09%s",
            "--", "packaging/revisions.json",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if log_proc.returncode == 0:
        needle = f"({target})"
        alt_needle = f" {target} "
        for line in log_proc.stdout.splitlines():
            parts = line.split("\t", 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            subject = parts[1].lower()
            if needle in subject or alt_needle in f" {subject} ":
                ts = datetime.fromtimestamp(int(parts[0]), tz=timezone.utc)
                timestamps.append(ts)

    # Deduplicate timestamps within 60 seconds (same commit + tag pair)
    timestamps.sort()
    deduped: list[datetime] = []
    for ts in timestamps:
        if not deduped or (ts - deduped[-1]) > timedelta(seconds=60):
            deduped.append(ts)
    return deduped


def plan_auto_heal(
    results: list[dict],
    *,
    repo_root: Path = ROOT,
    config_path: Path = DEFAULT_CONFIG,
    now: datetime | None = None,
    history_lookup=None,
) -> dict:
    """Compute which targets are eligible for guarded auto-heal and why others were skipped."""
    now = now or datetime.now(timezone.utc)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    auto_cfg = config.get("auto_heal", {})
    cooldown_hours = int(auto_cfg.get("cooldown_hours", 24))
    max_per_week = int(auto_cfg.get("max_revisions_per_week", 3))

    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    current_version = pyproject["project"]["version"]
    revisions = json.loads((repo_root / "packaging/revisions.json").read_text(encoding="utf-8"))
    valid_targets = set(revisions.get("targets", {}).keys())

    lookup = history_lookup or recent_revision_timestamps

    # Group confirmed ABI failures by mapped build target
    candidates: dict[str, list[dict]] = {}
    skipped: list[dict] = []

    for r in results:
        raw_target = r.get("target", "unknown")
        status = r.get("status", "unknown")
        kind = r.get("failure_kind", "none")
        confirmed = bool(r.get("confirmed_abi_failure", False))
        release_tag = str(r.get("release_tag", ""))

        if status != "failed":
            continue
        if kind != "dependency_abi_failure":
            skipped.append({
                "target": raw_target,
                "reason": f"Ignored non-ABI failure kind: {kind}",
            })
            continue
        if not confirmed:
            skipped.append({
                "target": raw_target,
                "reason": "Failure was not confirmed by confirmation retry (possible transient mirror flake).",
            })
            continue

        build_target = TARGET_ALIAS_MAP.get(raw_target, raw_target)
        if build_target not in valid_targets:
            skipped.append({
                "target": raw_target,
                "reason": f"Target '{build_target}' is not a native package rebuild target.",
            })
            continue

        expected_tag = f"monitorize-v{current_version}"
        if release_tag != expected_tag:
            skipped.append({
                "target": raw_target,
                "build_target": build_target,
                "reason": f"Release tag '{release_tag}' does not match current main version '{expected_tag}'.",
            })
            continue

        candidates.setdefault(build_target, []).append(r)

    eligible: list[dict] = []
    cooldown_cutoff = now - timedelta(hours=cooldown_hours)
    week_cutoff = now - timedelta(days=7)

    for build_target, failures in sorted(candidates.items()):
        history = lookup(repo_root, build_target, current_version)
        in_cooldown = [ts for ts in history if ts >= cooldown_cutoff]
        in_week = [ts for ts in history if ts >= week_cutoff]

        if in_cooldown:
            last_ts = max(in_cooldown).isoformat()
            skipped.append({
                "target": build_target,
                "reason": f"Cooldown active ({cooldown_hours}h): last revision rebuild for {build_target} was at {last_ts}.",
            })
            continue

        if len(in_week) >= max_per_week:
            skipped.append({
                "target": build_target,
                "reason": f"Weekly cap reached ({len(in_week)}/{max_per_week} rebuilds in 7 days for {build_target}).",
            })
            continue

        current_rev = int(revisions["targets"][build_target]["revision"])
        triggering = sorted({f.get("target", build_target) for f in failures})
        diagnostics = " ".join(
            "; ".join(
                f"{f.get('target', build_target)}: {f.get('diagnostic', f.get('failed_step', 'ABI failure'))}"
                for f in failures
            ).split()
        )[:240]
        eligible.append({
            "target": build_target,
            "version": current_version,
            "current_revision": current_rev,
            "next_revision": current_rev + 1,
            "triggered_by": triggering,
            "diagnostic": diagnostics,
        })

    return {
        "version": current_version,
        "cooldown_hours": cooldown_hours,
        "max_revisions_per_week": max_per_week,
        "eligible": eligible,
        "skipped": skipped,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_dir", type=Path, help="Directory containing compat-logs-*/result.json")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args(argv)

    results = load_compat_results(args.results_dir)
    plan = plan_auto_heal(results, repo_root=args.repo_root.resolve(), config_path=args.config.resolve())
    text = json.dumps(plan, indent=2) + "\n"
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
