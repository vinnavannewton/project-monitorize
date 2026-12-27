#!/usr/bin/env python3
"""Aggregate Monitorize + Monitorize-VKMS downloads across GitHub Releases and repo.vinnavan.com."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

GITHUB_REPOS = (
    ("github_monitorize", "vinnavannewton/project-monitorize"),
    ("github_vkms", "vinnavannewton/monitorize-vkms"),
)

IGNORED_ASSET_SUFFIXES = (
    ".sig",
    ".asc",
    ".sha256",
    ".sha256sum",
    ".sha512",
    ".md5",
    ".txt",
    ".json",
)

IGNORED_ASSET_NAMES = frozenset({"SHA256SUMS", "SHA512SUMS", "MD5SUMS"})

REPO_HOST = "repo.vinnavan.com"

CLOUDFLARE_GRAPHQL_QUERY = """
query RepoDownloads($zoneTag: string!, $host: string!, $start: Time!, $end: Time!) {
  viewer {
    zones(filter: { zoneTag: $zoneTag }) {
      httpRequestsAdaptiveGroups(
        limit: 5000
        filter: {
          datetime_geq: $start
          datetime_lt: $end
          clientRequestHTTPHost: $host
          edgeResponseStatus: 200
          requestSource: "eyeball"
        }
      ) {
        count
        dimensions {
          clientRequestPath
        }
      }
    }
  }
}
"""


def format_count(n: int) -> str:
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        val = n / 1000.0
        return f"{val:.1f}k".rstrip("0").rstrip(".") + ("k" if "." not in f"{val:.1f}".rstrip("0").rstrip(".") else "")
    val = n / 1_000_000.0
    s = f"{val:.1f}".rstrip("0").rstrip(".")
    return f"{s}M"


def format_badge_count(n: int) -> str:
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        s = f"{n / 1000.0:.1f}".rstrip("0").rstrip(".")
        return f"{s}k"
    s = f"{n / 1_000_000.0:.1f}".rstrip("0").rstrip(".")
    return f"{s}M"


def is_counted_github_asset(name: str) -> bool:
    if not name or name in IGNORED_ASSET_NAMES:
        return False
    lower = name.lower()
    return not any(lower.endswith(suffix) for suffix in IGNORED_ASSET_SUFFIXES)


def classify_repo_path(path: str) -> tuple[str, str] | None:
    """Return (channel, family) for downloadable package/Flatpak paths on repo.vinnavan.com."""
    clean = path.split("?", 1)[0]
    filename = clean.rsplit("/", 1)[-1]
    if not filename:
        return None
    lower = filename.lower()
    if any(lower.endswith(s) for s in (".sig", ".asc", ".sha256")):
        return None

    family = "monitorize-vkms" if lower.startswith("monitorize-vkms") else "monitorize"

    if clean.startswith("/arch/") and lower.endswith(".pkg.tar.zst"):
        return ("repo_arch", family)
    if clean.startswith("/rpm/fedora-") and "/packages/" in clean and lower.endswith(".rpm"):
        return ("repo_fedora", family)
    if clean.startswith("/rpm/opensuse-tumbleweed/") and "/packages/" in clean and lower.endswith(".rpm"):
        return ("repo_tumbleweed", family)
    if clean.startswith("/apt/") and "/pool/" in clean and lower.endswith(".deb"):
        return ("repo_apt", family)
    if clean.startswith("/flatpak/repo/deltas/") and filename == "superblock":
        return ("repo_flatpak", "monitorize")
    return None


def _http_json(url: str, *, headers: dict[str, str], payload: dict | None = None, timeout: int = 30):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_github_release_downloads(repo: str, token: str | None = None) -> int:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "monitorize-download-stats/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    total = 0
    page = 1
    while True:
        url = f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
        releases = _http_json(url, headers=headers)
        if not isinstance(releases, list) or not releases:
            break
        for rel in releases:
            for asset in rel.get("assets", []):
                if is_counted_github_asset(asset.get("name", "")):
                    total += int(asset.get("download_count", 0))
        if len(releases) < 100:
            break
        page += 1
    return total


def fetch_cloudflare_day_counts(
    zone_id: str,
    api_token: str,
    day_utc: datetime,
) -> dict[str, int]:
    start = day_utc.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "User-Agent": "monitorize-download-stats/1.0",
    }
    payload = {
        "query": CLOUDFLARE_GRAPHQL_QUERY,
        "variables": {
            "zoneTag": zone_id,
            "host": REPO_HOST,
            "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    body = _http_json("https://api.cloudflare.com/client/v4/graphql", headers=headers, payload=payload)
    if body.get("errors"):
        raise RuntimeError(f"Cloudflare GraphQL error: {body['errors']}")
    zones = ((body.get("data") or {}).get("viewer") or {}).get("zones") or []
    counts = {
        "repo_arch": 0,
        "repo_fedora": 0,
        "repo_tumbleweed": 0,
        "repo_apt": 0,
        "repo_flatpak": 0,
        "repo_monitorize": 0,
        "repo_vkms": 0,
    }
    if not zones:
        return counts
    for group in zones[0].get("httpRequestsAdaptiveGroups") or []:
        path = (group.get("dimensions") or {}).get("clientRequestPath", "")
        classified = classify_repo_path(path)
        if classified is None:
            continue
        channel, family = classified
        n = int(group.get("count", 0))
        counts[channel] += n
        if family == "monitorize-vkms":
            counts["repo_vkms"] += n
        else:
            counts["repo_monitorize"] += n
    return counts


def update_stats(
    state_path: Path,
    out_dir: Path,
    *,
    github_token: str | None = None,
    cf_zone_id: str | None = None,
    cf_api_token: str | None = None,
    lookback_days: int = 7,
    now_utc: datetime | None = None,
) -> dict:
    now = now_utc or datetime.now(timezone.utc)
    state: dict = {"schema_version": 1, "cloudflare_days": {}}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("cloudflare_days"), dict):
                state = loaded
        except (OSError, ValueError):
            pass

    gh_totals: dict[str, int] = {}
    for key, repo in GITHUB_REPOS:
        gh_totals[key] = fetch_github_release_downloads(repo, token=github_token)

    cf_status = "not_configured"
    cf_days: dict[str, dict[str, int]] = dict(state.get("cloudflare_days", {}))
    if cf_zone_id and cf_api_token:
        # On first run with empty state, backfill up to 28 days (Cloudflare Free retains ~31 days)
        days_to_query = 28 if not cf_days else max(2, lookback_days)
        try:
            for offset in range(days_to_query):
                day = (now - timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
                day_key = day.strftime("%Y-%m-%d")
                cf_days[day_key] = fetch_cloudflare_day_counts(cf_zone_id, cf_api_token, day)
            cf_status = "ok"
        except Exception as exc:
            cf_status = f"error: {exc}"
            print(f"Warning: Cloudflare Analytics query failed ({exc}); keeping prior repo counts.", file=sys.stderr)

    repo_totals = {
        "repo_arch": 0,
        "repo_fedora": 0,
        "repo_tumbleweed": 0,
        "repo_apt": 0,
        "repo_flatpak": 0,
        "repo_monitorize": 0,
        "repo_vkms": 0,
    }
    for day_counts in cf_days.values():
        for k in repo_totals:
            repo_totals[k] += int(day_counts.get(k, 0))

    repo_grand_total = (
        repo_totals["repo_arch"]
        + repo_totals["repo_fedora"]
        + repo_totals["repo_tumbleweed"]
        + repo_totals["repo_apt"]
        + repo_totals["repo_flatpak"]
    )
    grand_total = gh_totals["github_monitorize"] + gh_totals["github_vkms"] + repo_grand_total

    state["cloudflare_days"] = dict(sorted(cf_days.items()))
    state["updated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    breakdown = {
        "schema_version": 1,
        "updated_at": state["updated_at"],
        "total": grand_total,
        "github_monitorize": gh_totals["github_monitorize"],
        "github_vkms": gh_totals["github_vkms"],
        "repo_total": repo_grand_total,
        **repo_totals,
        "cloudflare_analytics_status": cf_status,
    }

    badge = {
        "schemaVersion": 1,
        "label": "Downloads",
        "message": format_badge_count(grand_total),
        "color": "brightgreen",
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    (out_dir / "breakdown.json").write_text(json.dumps(breakdown, indent=2) + "\n", encoding="utf-8")
    (out_dir / "downloads.json").write_text(json.dumps(badge, indent=2) + "\n", encoding="utf-8")
    return breakdown


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-file", type=Path, default=Path("state.json"))
    parser.add_argument("--out-dir", type=Path, default=Path("."))
    parser.add_argument("--lookback-days", type=int, default=7)
    args = parser.parse_args()

    breakdown = update_stats(
        args.state_file,
        args.out_dir,
        github_token=os.environ.get("GITHUB_TOKEN") or None,
        cf_zone_id=os.environ.get("CLOUDFLARE_ZONE_ID") or None,
        cf_api_token=os.environ.get("CLOUDFLARE_ANALYTICS_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN") or None,
        lookback_days=args.lookback_days,
    )
    print(json.dumps(breakdown, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
