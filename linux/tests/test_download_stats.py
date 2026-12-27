"""Unit tests for combined Monitorize + Monitorize-VKMS download stats aggregator."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("update_download_stats", ROOT / "scripts/update-download-stats.py")
assert SPEC is not None and SPEC.loader is not None
stats = importlib.util.module_from_spec(SPEC)
sys.modules["update_download_stats"] = stats
SPEC.loader.exec_module(stats)


class DownloadStatsTests(unittest.TestCase):
    def test_format_badge_count(self) -> None:
        self.assertEqual(stats.format_badge_count(0), "0")
        self.assertEqual(stats.format_badge_count(999), "999")
        self.assertEqual(stats.format_badge_count(1000), "1k")
        self.assertEqual(stats.format_badge_count(1450), "1.4k")
        self.assertEqual(stats.format_badge_count(1_250_000), "1.2M")

    def test_classify_repo_paths_counts_packages_and_flatpak_superblocks_only(self) -> None:
        self.assertEqual(
            stats.classify_repo_path("/arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst"),
            ("repo_arch", "monitorize"),
        )
        self.assertEqual(
            stats.classify_repo_path("/arch/x86_64/monitorize-vkms-1.8-1-any.pkg.tar.zst"),
            ("repo_arch", "monitorize-vkms"),
        )
        self.assertIsNone(stats.classify_repo_path("/arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst.sig"))
        self.assertEqual(
            stats.classify_repo_path("/rpm/fedora-45/x86_64/packages/monitorize-vkms-1.8-1-fedora.noarch.rpm"),
            ("repo_fedora", "monitorize-vkms"),
        )
        self.assertEqual(
            stats.classify_repo_path("/rpm/opensuse-tumbleweed/x86_64/packages/monitorize-0.42-2-opensuse-tumbleweed-x86_64.rpm"),
            ("repo_tumbleweed", "monitorize"),
        )
        self.assertEqual(
            stats.classify_repo_path("/apt/ubuntu-26.04/pool/main/m/monitorize/monitorize-0.42-ubuntu-26.04-amd64.deb"),
            ("repo_apt", "monitorize"),
        )
        self.assertEqual(
            stats.classify_repo_path("/flatpak/repo/deltas/ab/cdef1234/superblock"),
            ("repo_flatpak", "monitorize"),
        )
        self.assertIsNone(stats.classify_repo_path("/flatpak/repo/objects/ab/123456.filez"))
        self.assertIsNone(stats.classify_repo_path("/rpm/fedora-45/x86_64/repodata/repomd.xml"))

    def test_update_stats_accumulates_github_and_cloudflare_without_double_counting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            state_file = out / "state.json"
            state_file.write_text(json.dumps({
                "schema_version": 1,
                "cloudflare_days": {
                    "2026-11-01": {
                        "repo_arch": 10, "repo_fedora": 5, "repo_tumbleweed": 2,
                        "repo_apt": 8, "repo_flatpak": 15, "repo_monitorize": 30, "repo_vkms": 10,
                    },
                },
            }), encoding="utf-8")

            def fake_gh(repo: str, token=None) -> int:
                return 100 if "project-monitorize" in repo else 50

            def fake_cf(zone_id: str, api_token: str, day_utc: datetime) -> dict[str, int]:
                if day_utc.strftime("%Y-%m-%d") == "2026-12-27":
                    return {
                        "repo_arch": 3, "repo_fedora": 2, "repo_tumbleweed": 1,
                        "repo_apt": 4, "repo_flatpak": 5, "repo_monitorize": 10, "repo_vkms": 5,
                    }
                return {
                    "repo_arch": 0, "repo_fedora": 0, "repo_tumbleweed": 0,
                    "repo_apt": 0, "repo_flatpak": 0, "repo_monitorize": 0, "repo_vkms": 0,
                }

            with (
                mock.patch.object(stats, "fetch_github_release_downloads", side_effect=fake_gh),
                mock.patch.object(stats, "fetch_cloudflare_day_counts", side_effect=fake_cf),
            ):
                breakdown = stats.update_stats(
                    state_file,
                    out,
                    cf_zone_id="zone123",
                    cf_api_token="tok",
                    lookback_days=2,
                    now_utc=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
                )

            # 100 (gh mon) + 50 (gh vkms) + 40 (old cf day) + 15 (new cf day) = 205
            self.assertEqual(breakdown["total"], 205)
            self.assertEqual(breakdown["repo_total"], 55)
            self.assertEqual(breakdown["cloudflare_analytics_status"], "ok")
            badge = json.loads((out / "downloads.json").read_text(encoding="utf-8"))
            self.assertEqual(badge["message"], "205")
            self.assertEqual(badge["label"], "Downloads")


if __name__ == "__main__":
    unittest.main()
