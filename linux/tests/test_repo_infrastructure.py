"""Unit tests for custom repository builder, atomic R2 publisher, guarded auto-heal, and workflows."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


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
            (incoming / "monitorize-0.42-fedora-45-x86_64.rpm").write_bytes(b"unsigned-copy")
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
            by_name = {p.name: p for p in selected}
            self.assertEqual(by_name["monitorize-0.42-fedora-45-x86_64.rpm"].read_bytes(), b"v42")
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

    def test_paths_overlap_detects_identical_and_nested_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "nested"
            sibling = root / "other"
            sub.mkdir()
            sibling.mkdir()
            self.assertTrue(build_repo.paths_overlap(root, root))
            self.assertTrue(build_repo.paths_overlap(root, sub))
            self.assertTrue(build_repo.paths_overlap(sub, root))
            self.assertFalse(build_repo.paths_overlap(sub, sibling))

    def test_ensure_ostree_skeleton_restores_empty_dirs_dropped_by_r2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "flatpak/repo"
            repo_dir.mkdir(parents=True)
            (repo_dir / "config").write_text("[core]\nmode=archive-z2\n", encoding="utf-8")
            build_repo.ensure_ostree_skeleton(repo_dir)
            for rel in ("extensions", "objects", "refs/heads", "refs/mirrors", "refs/remotes", "state", "tmp/cache"):
                self.assertTrue((repo_dir / rel).is_dir(), f"Missing OSTree directory: {rel}")

    def test_tumbleweed_bump_revision_increments_spec_release_and_changelog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "pyproject.toml",
                "packaging/revisions.json",
                "packaging/tumbleweed/monitorize.spec",
                "packaging/tumbleweed/monitorize.changes",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dst)

            revs = json.loads((root / "packaging/revisions.json").read_text())
            before_ver = revs["version"]
            before_rev = int(revs["targets"]["tumbleweed"]["revision"])
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/bump-revision.py"),
                    "tumbleweed",
                    "--reason",
                    "Auto-heal rebuild after ABI change",
                    "--root",
                    str(root),
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            spec = (root / "packaging/tumbleweed/monitorize.spec").read_text(encoding="utf-8")
            self.assertRegex(spec, rf"(?m)^Release:\s+{before_rev + 1}$")
            self.assertIn(f"- {before_ver}-{before_rev + 1}\n- Package revision {before_rev + 1}: Auto-heal rebuild", spec)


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

    def test_skips_unchanged_mutable_files_unless_forced_and_respects_preserve_prefix(self) -> None:
        cfg = build_repo.load_config(ROOT / "packaging/repo/config.json")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_bytes(b"<html>same</html>")
            (root / "arch/x86_64").mkdir(parents=True)
            (root / "arch/x86_64/monitorize.db").write_bytes(b"new-db")

            remote = {
                "index.html": publish_r2.md5_hex(root / "index.html"),
                "arch/x86_64/monitorize.db": "old-etag",
                "arch/x86_64/obsolete.pkg.tar.zst": "deadbeef",
                "flatpak/repo/objects/ab/123.filez": "keepme",
                "rpm/fedora-45/monitorize.repo": "keepme2",
            }
            imm, mut, dels = publish_r2.build_publish_plan(
                root,
                cfg,
                remote_etags=remote,
                preserve_prefixes=["flatpak/", "rpm/fedora-45/"],
            )
            self.assertEqual(imm, [])
            self.assertEqual([m.rel_path for m in mut], ["arch/x86_64/monitorize.db"])
            self.assertEqual(dels, ["arch/x86_64/obsolete.pkg.tar.zst"])

            # force_mutable=True includes unchanged index.html
            _, mut_forced, _ = publish_r2.build_publish_plan(
                root, cfg, remote_etags=remote, force_mutable=True, preserve_prefixes=["flatpak/"]
            )
            self.assertIn("index.html", [m.rel_path for m in mut_forced])

    def test_execute_publish_orders_phases_tiers_preserves_prefixes_and_detects_delete_errors(self) -> None:
        cfg = build_repo.load_config(ROOT / "packaging/repo/config.json")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            files = {
                "arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst": b"pkg",
                "arch/x86_64/monitorize.db.tar.gz": b"dbtar",
                "arch/x86_64/monitorize.db": b"db",
                "arch/x86_64/monitorize.db.sig": b"dbsig",
            }
            for rel, payload in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(payload)

            events: list[tuple[str, str]] = []
            lock = threading.Lock()

            class FakePaginator:
                def __init__(self, objs: dict[str, str]):
                    self._objs = objs

                def paginate(self, Bucket, Prefix=""):
                    items = [
                        {"Key": k, "ETag": f'"{v}"'}
                        for k, v in sorted(self._objs.items())
                        if k.startswith(Prefix)
                    ]
                    return [{"Contents": items}]

            class FakeS3Client:
                def __init__(self, objs: dict[str, str], delete_errors=None):
                    self.objs = dict(objs)
                    self.delete_errors = delete_errors or []

                def get_paginator(self, name):
                    assert name == "list_objects_v2"
                    return FakePaginator(self.objs)

                def upload_file(self, filename, bucket, key, ExtraArgs=None, Config=None):
                    with lock:
                        events.append(("put", key))
                    self.objs[key] = publish_r2.md5_hex(Path(filename))

                def download_file(self, bucket, key, filename):
                    Path(filename).write_bytes(f"remote:{key}".encode("utf-8"))

                def delete_objects(self, Bucket, Delete):
                    for obj in Delete["Objects"]:
                        with lock:
                            events.append(("del", obj["Key"]))
                    return {"Errors": list(self.delete_errors)}

            fake = FakeS3Client({
                "arch/x86_64/old.pkg.tar.zst": "old",
                "flatpak/repo/summary": "keep-fp",
            })

            # Test prefix-scoped concurrent pull
            pull_dir = Path(tmp) / "pulled"
            pulled = publish_r2.download_existing_state(fake, "monitorize-repo", pull_dir, prefixes=["arch/x86_64/"], workers=4)
            self.assertEqual(pulled, 1)
            self.assertTrue((pull_dir / "arch/x86_64/old.pkg.tar.zst").is_file())
            self.assertFalse((pull_dir / "flatpak/repo/summary").exists())

            # Test atomic phased publish
            publish_r2.execute_publish(
                fake,
                "monitorize-repo",
                root,
                cfg,
                workers=4,
                no_purge=True,
                preserve_prefixes=["flatpak/"],
            )
            keys_order = [k for _, k in events]
            self.assertLess(
                keys_order.index("arch/x86_64/monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst"),
                keys_order.index("arch/x86_64/monitorize.db.tar.gz"),
            )
            self.assertLess(
                keys_order.index("arch/x86_64/monitorize.db.tar.gz"),
                keys_order.index("arch/x86_64/monitorize.db"),
            )
            self.assertLess(
                keys_order.index("arch/x86_64/monitorize.db"),
                keys_order.index("arch/x86_64/monitorize.db.sig"),
            )
            self.assertLess(
                keys_order.index("arch/x86_64/monitorize.db.sig"),
                keys_order.index("arch/x86_64/old.pkg.tar.zst"),
            )
            self.assertNotIn(("del", "flatpak/repo/summary"), events)

            # Test delete_objects partial Errors raises RuntimeError
            failing = FakeS3Client(
                {"arch/x86_64/old.pkg.tar.zst": "old"},
                delete_errors=[{"Key": "arch/x86_64/old.pkg.tar.zst", "Code": "AccessDenied"}],
            )
            with self.assertRaisesRegex(RuntimeError, "delete_objects reported 1 error"):
                publish_r2.execute_publish(failing, "monitorize-repo", root, cfg, workers=2, no_purge=True)

    def test_purge_cloudflare_cache_surfaces_http_error_body(self) -> None:
        item = publish_r2.UploadItem(
            rel_path="index.html",
            local_path=Path("index.html"),
            phase="mutable",
            cache_control="public, max-age=300, must-revalidate",
            content_type="text/html; charset=utf-8",
            md5_hex="abc",
            size=10,
        )
        err = urllib.error.HTTPError(
            "https://api.cloudflare.com/client/v4/zones/z/purge_cache",
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"success":false,"errors":[{"message":"bad token"}]}'),
        )
        with mock.patch.dict(os.environ, {"CLOUDFLARE_ZONE_ID": "zone1", "CLOUDFLARE_API_TOKEN": "tok1"}):
            with mock.patch("urllib.request.urlopen", side_effect=err):
                with self.assertRaisesRegex(RuntimeError, "HTTP 403.*bad token"):
                    publish_r2.purge_cloudflare_cache("https://repo.vinnavan.com", [item])


class GuardedAutoHealPolicyTest(unittest.TestCase):
    def _make_result(self, target: str, **overrides) -> dict:
        current_ver = json.loads((ROOT / "packaging/revisions.json").read_text())["version"]
        base = {
            "target": target,
            "release_tag": f"monitorize-v{current_ver}",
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

    def test_sanitizes_newlines_in_diagnostic_for_changelog_safety(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        plan = auto_heal.plan_auto_heal(
            [self._make_result("arch", diagnostic="line1\n  line2\tline3")],
            repo_root=ROOT,
            now=now,
            history_lookup=lambda _r, _t, _v: [],
        )
        self.assertEqual(len(plan["eligible"]), 1)
        self.assertNotIn("\n", plan["eligible"][0]["diagnostic"])
        self.assertIn("line1 line2 line3", plan["eligible"][0]["diagnostic"])


class RepoWorkflowsContractTest(unittest.TestCase):
    def test_repo_publish_workflow_guards_live_r2_and_supports_dry_run(self) -> None:
        wf = (ROOT / ".github/workflows/repo-publish.yml").read_text(encoding="utf-8")
        self.assertIn("MONITORIZE_R2_ENABLED", wf)
        self.assertIn("packaging/repo/build-repo.py", wf)
        self.assertIn("packaging/repo/publish-r2.py", wf)
        self.assertIn("--dry-run", wf)
        self.assertIn("github.event_name != 'workflow_dispatch' || inputs.include_flatpak", wf)
        self.assertIn("--skip-flatpak", wf)
        self.assertIn("--preserve-prefix", wf)
        self.assertIn("vinnavannewton/monitorize-vkms", wf)
        self.assertIn("flatpak.yml", wf)

    def test_desktop_compatibility_has_rolling_6h_and_12h_schedules_retry_and_auto_heal_gate(self) -> None:
        wf = (ROOT / ".github/workflows/desktop-compatibility.yml").read_text(encoding="utf-8")
        self.assertIn("17 */6 * * *", wf)
        self.assertIn("23 */12 * * *", wf)
        self.assertIn("--rolling-only", wf)
        self.assertIn("confirmed_abi_failure", wf)
        self.assertIn("MONITORIZE_AUTO_HEAL_ENABLED", wf)
        self.assertIn("MONITORIZE_AUTO_HEAL_TOKEN", wf)
        self.assertIn("monitorize-autoheal-", wf)
        self.assertIn("-f \"include_flatpak=false\"", wf)
        self.assertIn("scripts/compat-auto-heal.py", wf)
        self.assertIn("me@vinnavan.com", wf)

    def test_readme_has_no_flathub_coming_soon_and_links_wiki_guides(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("flathub-coming-soon", readme)
        self.assertIn("Immutable-and-Other-Distros-installation", readme)


if __name__ == "__main__":
    unittest.main()
