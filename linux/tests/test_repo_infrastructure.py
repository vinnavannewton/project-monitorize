"""Unit tests for custom repository builder, atomic R2 publisher, guarded auto-heal, and workflows."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


build_repo = _load_module("monitorize_build_repo", ROOT / "packaging/repo/build-repo.py")
publish_r2 = _load_module("monitorize_publish_r2", ROOT / "packaging/repo/publish-r2.py")
auto_heal = _load_module("monitorize_auto_heal", ROOT / "scripts/compat-auto-heal.py")


class RepoConfigAndHelpersTest(unittest.TestCase):
    def test_config_matches_expected_targets_and_flatpak_metadata(self) -> None:
        cfg = build_repo.load_config(ROOT / "packaging/repo/config.json")
        self.assertEqual(cfg["base_url"], "https://repo.vinnavan.com")
        self.assertEqual(
            set(cfg["targets"].keys()),
            {"arch", "fedora-44", "fedora-45", "tumbleweed", "ubuntu-24.04", "ubuntu-26.04", "debian-trixie"},
        )
        self.assertEqual(cfg["flatpak"]["app_id"], "com.vinnavan.monitorize")
        self.assertEqual(cfg["flatpak"]["branch"], "master")
        self.assertEqual(cfg["retention"]["keep_versions_per_package"], 2)
        self.assertEqual(cfg["auto_heal"]["cooldown_hours"], 24)

    def test_version_sorting_treats_base_release_as_rev1_below_rev2_and_rev10(self) -> None:
        names = [
            "monitorize-0.42-10-archlinux-x86_64.pkg.tar.zst",
            "monitorize-0.42-archlinux-x86_64.pkg.tar.zst",
            "monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst",
            "monitorize-0.41-archlinux-x86_64.pkg.tar.zst",
            "monitorize-0.42.1-archlinux-x86_64.pkg.tar.zst",
        ]
        ordered = sorted(names, key=build_repo.natural_version_key)
        self.assertEqual(
            ordered,
            [
                "monitorize-0.41-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.42-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.42-10-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.42.1-archlinux-x86_64.pkg.tar.zst",
            ],
        )

    def test_prune_package_files_retains_latest_n_per_family_independently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = []
            for name in (
                "monitorize-0.40-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.41-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.42-archlinux-x86_64.pkg.tar.zst",
                "monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst",
                "monitorize-vkms-1.4-1-any.pkg.tar.zst",
                "monitorize-vkms-1.5-1-any.pkg.tar.zst",
                "monitorize-vkms-1.6-1-any.pkg.tar.zst",
            ):
                p = root / name
                p.write_bytes(b"pkg")
                files.append(p)

            kept = build_repo.prune_package_files(files, keep_versions=2)
            self.assertEqual(
                [p.name for p in kept],
                [
                    "monitorize-0.42-archlinux-x86_64.pkg.tar.zst",
                    "monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst",
                    "monitorize-vkms-1.5-1-any.pkg.tar.zst",
                    "monitorize-vkms-1.6-1-any.pkg.tar.zst",
                ],
            )
            with self.assertRaises(ValueError):
                build_repo.prune_package_files(files, keep_versions=0)

    def test_collect_target_packages_merges_existing_pool_and_new_inputs(self) -> None:
        cfg = build_repo.load_config(ROOT / "packaging/repo/config.json")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "existing"
            pool = existing / "rpm/fedora-45/x86_64/packages"
            pool.mkdir(parents=True)
            (pool / "monitorize-0.41-fedora-45-x86_64.rpm").write_bytes(b"old")
            (pool / "monitorize-0.42-fedora-45-x86_64.rpm").write_bytes(b"v42")
            (pool / "monitorize-vkms-1.5-1-fedora.noarch.rpm").write_bytes(b"vkms15")

            incoming = root / "incoming"
            incoming.mkdir()
            (incoming / "monitorize-0.42-2-fedora-45-x86_64.rpm").write_bytes(b"v42r2")
            (incoming / "monitorize-0.42-fedora-44-x86_64.rpm").write_bytes(b"wrong-distro")
            (incoming / "monitorize-vkms-1.6-1-fedora.noarch.rpm").write_bytes(b"vkms16")
            (incoming / "monitorize-vkms-1.6-1-opensuse-tumbleweed.noarch.rpm").write_bytes(b"wrong-vkms")

            selected = build_repo.collect_target_packages(
                "fedora-45",
                cfg["targets"]["fedora-45"],
                [incoming],
                existing,
                keep_versions=2,
            )
            self.assertEqual(
                [p.name for p in selected],
                [
                    "monitorize-0.42-fedora-45-x86_64.rpm",
                    "monitorize-0.42-2-fedora-45-x86_64.rpm",
                    "monitorize-vkms-1.5-1-fedora.noarch.rpm",
                    "monitorize-vkms-1.6-1-fedora.noarch.rpm",
                ],
            )

    def test_dereference_symlinks_replaces_links_with_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "monitorize.db.tar.gz"
            real.write_bytes(b"db-payload")
            link = root / "monitorize.db"
            link.symlink_to(real.name)
            build_repo.dereference_symlinks(root)
            self.assertFalse(link.is_symlink())
            self.assertTrue(link.is_file())
            self.assertEqual(link.read_bytes(), b"db-payload")

    def test_render_repo_and_flatpak_config_files(self) -> None:
        cfg = build_repo.load_config(ROOT / "packaging/repo/config.json")
        rpm_repo = build_repo.render_rpm_repo_file(cfg, "fedora-45", cfg["targets"]["fedora-45"])
        self.assertIn("baseurl=https://repo.vinnavan.com/rpm/fedora-45/x86_64/", rpm_repo)
        self.assertIn("gpgcheck=1", rpm_repo)
        self.assertIn("repo_gpgcheck=1", rpm_repo)
        self.assertIn("gpgkey=https://repo.vinnavan.com/monitorize.asc", rpm_repo)

        tw_repo = build_repo.render_rpm_repo_file(cfg, "tumbleweed", cfg["targets"]["tumbleweed"])
        self.assertIn("autorefresh=1", tw_repo)

        apt_src = build_repo.render_apt_sources_file(cfg, cfg["targets"]["ubuntu-26.04"])
        self.assertIn("Suites: resolute", apt_src)
        self.assertIn("Signed-By: /etc/apt/keyrings/monitorize.gpg", apt_src)

        fp_repo = build_repo.render_flatpakrepo(cfg, "AAAA")
        self.assertIn("Url=https://repo.vinnavan.com/flatpak/repo", fp_repo)
        self.assertIn("GPGKey=AAAA", fp_repo)

        fp_ref = build_repo.render_flatpakref(cfg, "AAAA")
        self.assertIn("Name=com.vinnavan.monitorize", fp_ref)
        self.assertIn("Branch=master", fp_ref)
        self.assertIn("RuntimeRepo=https://dl.flathub.org/repo/flathub.flatpakrepo", fp_ref)


class AtomicR2PublishPlanTest(unittest.TestCase):
    def test_classification_ordering_skip_unchanged_and_prune(self) -> None:
        cfg = build_repo.load_config(ROOT / "packaging/repo/config.json")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = {
                "arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst": b"pkg-arch",
                "arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst.sig": b"sig-arch",
                "arch/x86_64/monitorize.db.tar.gz": b"db-tar",
                "arch/x86_64/monitorize.db": b"db-entry",
                "arch/x86_64/monitorize.db.sig": b"db-sig",
                "rpm/fedora-45/x86_64/packages/monitorize-0.42-fedora-45-x86_64.rpm": b"pkg-rpm",
                "rpm/fedora-45/x86_64/repodata/" + ("a" * 64) + "-primary.xml.gz": b"primary",
                "rpm/fedora-45/x86_64/repodata/repomd.xml": b"<repomd/>",
                "rpm/fedora-45/x86_64/repodata/repomd.xml.asc": b"asc",
                "apt/ubuntu-26.04/pool/main/m/monitorize/monitorize-0.42-ubuntu-26.04-amd64.deb": b"pkg-deb",
                "apt/ubuntu-26.04/dists/resolute/main/binary-amd64/Packages": b"Package: monitorize\n",
                "apt/ubuntu-26.04/dists/resolute/main/binary-amd64/by-hash/SHA256/" + ("b" * 64): b"by-hash",
                "apt/ubuntu-26.04/dists/resolute/InRelease": b"signed",
                "flatpak/repo/objects/ab/123456.filez": b"obj",
                "flatpak/repo/summary": b"sum",
                "flatpak/repo/summary.sig": b"sumsig",
                "index.html": b"<html/>",
            }
            for rel, data in paths.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)

            # Pretend the Arch package already exists unchanged on R2 and an obsolete RPM exists
            arch_md5 = publish_r2.md5_hex(root / "arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst")
            remote = {
                "arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst": arch_md5,
                "rpm/fedora-45/x86_64/packages/monitorize-0.39-fedora-45-x86_64.rpm": "deadbeef",
            }
            imm, mut, dels = publish_r2.build_publish_plan(root, cfg, remote_etags=remote)
            imm_paths = [i.rel_path for i in imm]
            mut_paths = [m.rel_path for m in mut]

            # Unchanged immutable package is skipped
            self.assertNotIn("arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst", imm_paths)
            # New immutable blobs are in Phase 1 with immutable Cache-Control
            self.assertIn("rpm/fedora-45/x86_64/packages/monitorize-0.42-fedora-45-x86_64.rpm", imm_paths)
            self.assertIn("rpm/fedora-45/x86_64/repodata/" + ("a" * 64) + "-primary.xml.gz", imm_paths)
            self.assertIn("apt/ubuntu-26.04/dists/resolute/main/binary-amd64/by-hash/SHA256/" + ("b" * 64), imm_paths)
            self.assertIn("flatpak/repo/objects/ab/123456.filez", imm_paths)
            for item in imm:
                self.assertIn("immutable", item.cache_control)

            # Secondary mutable indexes come BEFORE top-level signed entrypoints
            self.assertLess(
                mut_paths.index("apt/ubuntu-26.04/dists/resolute/main/binary-amd64/Packages"),
                mut_paths.index("apt/ubuntu-26.04/dists/resolute/InRelease"),
            )
            self.assertLess(
                mut_paths.index("arch/x86_64/monitorize.db.tar.gz"),
                mut_paths.index("arch/x86_64/monitorize.db"),
            )
            self.assertLess(
                mut_paths.index("rpm/fedora-45/x86_64/repodata/repomd.xml"),
                mut_paths.index("rpm/fedora-45/x86_64/repodata/repomd.xml.asc"),
            )
            self.assertLess(
                mut_paths.index("flatpak/repo/summary"),
                mut_paths.index("flatpak/repo/summary.sig"),
            )
            for item in mut:
                self.assertIn("must-revalidate", item.cache_control)

            # Obsolete remote file scheduled for Phase 3 delete
            self.assertEqual(dels, ["rpm/fedora-45/x86_64/packages/monitorize-0.39-fedora-45-x86_64.rpm"])


class GuardedAutoHealPolicyTest(unittest.TestCase):
    def _make_result(self, target: str, **overrides) -> dict:
        base = {
            "target": target,
            "release_tag": "monitorize-v0.42",
            "status": "failed",
            "failure_kind": "dependency_abi_failure",
            "confirmed_abi_failure": True,
            "diagnostic": "libfoo.so.1 not found",
        }
        base.update(overrides)
        return base

    def test_requires_confirmed_abi_failure_and_deduplicates_cachyos_to_arch(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        results = [
            self._make_result("arch"),
            self._make_result("cachyos", diagnostic="cachyos ABI mismatch"),
            self._make_result("tumbleweed", confirmed_abi_failure=False),
            self._make_result("fedora-45", failure_kind="infrastructure_failure"),
            self._make_result("ubuntu-26.04", status="passed", failure_kind="none"),
        ]
        plan = auto_heal.plan_auto_heal(
            results,
            repo_root=ROOT,
            now=now,
            history_lookup=lambda _r, _t, _v: [],
        )
        self.assertEqual([e["target"] for e in plan["eligible"]], ["arch"])
        self.assertEqual(plan["eligible"][0]["triggered_by"], ["arch", "cachyos"])
        skip_reasons = {s["target"]: s["reason"] for s in plan["skipped"]}
        self.assertIn("confirmation retry", skip_reasons["tumbleweed"])
        self.assertIn("non-ABI", skip_reasons["fedora-45"])

    def test_enforces_24h_cooldown_and_weekly_cap(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        results = [
            self._make_result("arch"),
            self._make_result("tumbleweed"),
        ]

        def fake_history(_root, target, _ver):
            if target == "arch":
                return [now - timedelta(hours=6)]
            if target == "tumbleweed":
                return [
                    now - timedelta(days=2),
                    now - timedelta(days=4),
                    now - timedelta(days=6),
                ]
            return []

        plan = auto_heal.plan_auto_heal(results, repo_root=ROOT, now=now, history_lookup=fake_history)
        self.assertEqual(plan["eligible"], [])
        reasons = {s["target"]: s["reason"] for s in plan["skipped"]}
        self.assertIn("Cooldown active", reasons["arch"])
        self.assertIn("Weekly cap reached", reasons["tumbleweed"])

    def test_blocks_when_release_tag_does_not_match_current_main_version(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        plan = auto_heal.plan_auto_heal(
            [self._make_result("arch", release_tag="monitorize-v0.41")],
            repo_root=ROOT,
            now=now,
            history_lookup=lambda _r, _t, _v: [],
        )
        self.assertEqual(plan["eligible"], [])
        self.assertIn("does not match current main version", plan["skipped"][0]["reason"])


class RepoWorkflowsContractTest(unittest.TestCase):
    def test_repo_publish_workflow_guards_live_r2_and_supports_dry_run(self) -> None:
        wf = (ROOT / ".github/workflows/repo-publish.yml").read_text(encoding="utf-8")
        self.assertIn("MONITORIZE_R2_ENABLED", wf)
        self.assertIn("packaging/repo/build-repo.py", wf)
        self.assertIn("packaging/repo/publish-r2.py publish", wf)
        self.assertIn("--dry-run", wf)
        self.assertIn("vinnavannewton/monitorize-vkms", wf)
        self.assertIn("flatpak.yml", wf)

    def test_desktop_compatibility_has_rolling_6h_and_12h_schedules_retry_and_auto_heal_gate(self) -> None:
        wf = (ROOT / ".github/workflows/desktop-compatibility.yml").read_text(encoding="utf-8")
        self.assertIn("17 */6 * * *", wf)
        self.assertIn("23 */12 * * *", wf)
        self.assertIn("--rolling-only", wf)
        self.assertIn("confirmed_abi_failure", wf)
        self.assertIn("MONITORIZE_AUTO_HEAL_ENABLED", wf)
        self.assertIn("scripts/compat-auto-heal.py", wf)
        self.assertIn("vinnavannewton@proton.me", wf)

    def test_readme_has_no_flathub_coming_soon_and_no_live_repo_links(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("flathub-coming-soon", readme)
        self.assertNotIn("repo.vinnavan.com", readme)


if __name__ == "__main__":
    unittest.main()
