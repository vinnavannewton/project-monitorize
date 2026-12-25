"""Tests for static Boost linking, ELF/ABI checks, Renovate, independent revisions, compat reporting, and OBS prep."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class StaticBoostAndElfDepsTest(unittest.TestCase):
    def test_native_recipes_enable_static_boost_and_remove_arch_boost_runtime_dep(self) -> None:
        arch_pkgbuild = (ROOT / "packaging/arch/PKGBUILD").read_text()
        self.assertIn("-DBOOST_USE_STATIC=ON -DBUILD_SHARED_LIBS=OFF", arch_pkgbuild)
        self.assertNotIn("-DBOOST_USE_STATIC=OFF", arch_pkgbuild)

        arch_deps = (ROOT / "packaging/arch/dependencies.sh").read_text()
        self.assertNotIn("boost-libs", arch_deps)

        fedora_spec = (ROOT / "packaging/rpm/monitorize.spec").read_text()
        self.assertIn("-DBOOST_USE_STATIC=ON", fedora_spec)
        self.assertIn("-DBUILD_SHARED_LIBS=OFF", fedora_spec)
        self.assertIn("BuildRequires:  boost-static >= 1.89.0", fedora_spec)
        self.assertNotIn("-DBOOST_USE_STATIC=OFF", fedora_spec)

        tw_spec = (ROOT / "packaging/tumbleweed/monitorize.spec").read_text()
        self.assertIn("-DBOOST_USE_STATIC=ON", tw_spec)
        self.assertIn("-DBUILD_SHARED_LIBS=OFF", tw_spec)
        self.assertIn("-DFETCHCONTENT_SOURCE_DIR_BOOST=", tw_spec)
        self.assertNotIn("-DBOOST_USE_STATIC=OFF", tw_spec)

        deb_rules = (ROOT / "packaging/deb/common/rules.mk").read_text()
        self.assertIn("-DBOOST_USE_STATIC=ON", deb_rules)
        self.assertIn("-DBUILD_SHARED_LIBS=OFF", deb_rules)
        self.assertNotIn("-DBOOST_USE_STATIC=OFF", deb_rules)

        # Flatpak and Nix isolation remain preserved.
        flatpak = (ROOT / "packaging/flatpak/com.vinnavan.monitorize.yml").read_text()
        self.assertIn("org.freedesktop.Platform", flatpak)
        nix = (ROOT / "nix/package.nix").read_text()
        self.assertIn("sunshineForBuild", nix)

    def test_check_elf_deps_catches_boost_missing_and_unsafe_rpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            target = root / "sunshine"
            target.write_bytes(b"\x7fELF")

            readelf = fake_bin / "readelf"
            readelf.write_text(
                "#!/bin/sh\n"
                'cat <<EOF\n'
                ' 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]\n'
                ' 0x0000000000000001 (NEEDED) Shared library: [libssl.so.3]\n'
                '${TEST_EXTRA_READELF:-}\n'
                'EOF\n'
            )
            readelf.chmod(0o755)

            ldd = fake_bin / "ldd"
            ldd.write_text(
                "#!/bin/sh\n"
                'cat <<EOF\n'
                '\tlibc.so.6 => /usr/lib/libc.so.6 (0x00007f0000000000)\n'
                '\tlibssl.so.3 => /usr/lib/libssl.so.3 (0x00007f0000100000)\n'
                '${TEST_EXTRA_LDD:-}\n'
                'EOF\n'
            )
            ldd.chmod(0o755)

            base_env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}

            # Clean binary passes
            ok = subprocess.run(
                [sys.executable, str(ROOT / "packaging/common/check-elf-deps.py"), "--json", str(target)],
                env=base_env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            data = json.loads(ok.stdout)
            self.assertTrue(data["ok"])

            # Dynamic Boost fails
            bad_boost = subprocess.run(
                [sys.executable, str(ROOT / "packaging/common/check-elf-deps.py"), "--json", str(target)],
                env={**base_env, "TEST_EXTRA_READELF": " 0x0001 (NEEDED) Shared library: [libboost_log.so.1.92.0]"},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(bad_boost.returncode, 0)
            self.assertIn("libboost_log.so.1.92.0", bad_boost.stdout)

            # Missing shared library fails
            missing = subprocess.run(
                [sys.executable, str(ROOT / "packaging/common/check-elf-deps.py"), "--json", str(target)],
                env={**base_env, "TEST_EXTRA_LDD": "\tlibminiupnpc.so.17 => not found"},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("libminiupnpc.so.17", missing.stdout)

            # Unsafe user-writable RPATH fails
            unsafe_rpath = subprocess.run(
                [sys.executable, str(ROOT / "packaging/common/check-elf-deps.py"), "--json", str(target)],
                env={**base_env, "TEST_EXTRA_READELF": " 0x001d (RUNPATH) Library runpath: [/tmp/evil]"},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(unsafe_rpath.returncode, 0)
            self.assertIn("/tmp/evil", unsafe_rpath.stdout)


class DependencySyncAndRenovateTest(unittest.TestCase):
    def test_sync_dependencies_check_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/sync-dependencies.py"), "--check"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_renovate_config_is_valid_json_and_disables_automerge(self) -> None:
        config = json.loads((ROOT / "renovate.json5").read_text(encoding="utf-8"))
        self.assertFalse(config["automerge"])
        self.assertIn("external/sunshine/**", config["ignorePaths"])
        self.assertTrue(config["git-submodules"]["enabled"])
        self.assertTrue(config["nix"]["enabled"])
        self.assertGreaterEqual(len(config["customManagers"]), 3)


class IndependentPackageRevisionsTest(unittest.TestCase):
    def test_bump_single_target_revision_leaves_other_targets_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "pyproject.toml",
                "packaging/revisions.json",
                "packaging/arch/PKGBUILD",
                "packaging/rpm/monitorize.spec",
                "packaging/tumbleweed/monitorize.spec",
                "packaging/tumbleweed/monitorize.changes",
                "packaging/deb/ubuntu-24.04/debian/changelog",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dst)

            before_fedora = (root / "packaging/rpm/monitorize.spec").read_text()
            before_pyproject = (root / "pyproject.toml").read_text()
            before_revs = json.loads((root / "packaging/revisions.json").read_text())
            before_arch_rev = int(before_revs["targets"]["arch"]["revision"])
            before_fedora_rev = int(before_revs["targets"]["fedora-45"]["revision"])

            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/bump-revision.py"), "arch",
                 "--reason", "Rebuild with static Boost", "--root", str(root)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"pkgrel={before_arch_rev + 1}", (root / "packaging/arch/PKGBUILD").read_text())
            self.assertEqual((root / "packaging/rpm/monitorize.spec").read_text(), before_fedora)
            self.assertEqual((root / "pyproject.toml").read_text(), before_pyproject)

            revs = json.loads((root / "packaging/revisions.json").read_text())
            self.assertEqual(revs["targets"]["arch"]["revision"], before_arch_rev + 1)
            self.assertEqual(revs["targets"]["fedora-45"]["revision"], before_fedora_rev)

            # Revisioned asset name does not collide with initial release name
            rev_name = subprocess.check_output(
                [sys.executable, str(ROOT / "scripts/package-assets.py"), "name", "arch", "0.42", "--revision", "2"],
                text=True,
            ).strip()
            self.assertEqual(rev_name, "monitorize-0.42-2-archlinux-x86_64.pkg.tar.zst")

    def test_revision_workflow_tag_regex_parses_minor_and_patch_versions(self) -> None:
        workflow = (ROOT / ".github/workflows/desktop-package-revision.yml").read_text()
        self.assertIn('expected_revision="${BASH_REMATCH[7]}"', workflow)
        for tag, exp_target, exp_ver, exp_rev in (
            ("monitorize-pkg-arch-v0.42-r2", "arch", "0.42", "2"),
            ("monitorize-pkg-ubuntu-24.04-v0.42.1-r3", "ubuntu-24.04", "0.42.1", "3"),
        ):
            out = subprocess.check_output(
                [
                    "bash", "-c",
                    '[[ "$1" =~ ^monitorize-pkg-([a-z0-9.-]+)-v((0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)(\\.(0|[1-9][0-9]*))?)-r([1-9][0-9]*)$ ]] '
                    '&& printf "%s %s %s" "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[7]}"',
                    "test", tag,
                ],
                text=True,
            )
            self.assertEqual(out, f"{exp_target} {exp_ver} {exp_rev}")


class CompatReportingAndObsValidationTest(unittest.TestCase):
    def test_report_compat_issues_distinguishes_dependency_vs_infra_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "arch").mkdir()
            (root / "arch/result.json").write_text(json.dumps({
                "target": "arch", "release_tag": "monitorize-v0.42",
                "asset": "monitorize-0.42-archlinux-x86_64.pkg.tar.zst",
                "status": "failed", "failure_kind": "dependency_abi_failure",
                "failed_step": "sunshine-startup", "diagnostic": "libboost_log.so.1.92.0 not found",
            }))
            (root / "debian").mkdir()
            (root / "debian/result.json").write_text(json.dumps({
                "target": "debian-trixie", "release_tag": "monitorize-v0.42",
                "asset": "-", "status": "unavailable", "failure_kind": "artifact_unavailable",
                "failed_step": "download-asset", "diagnostic": "No published package asset.",
            }))
            summary = root / "summary.md"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/report-compat-issues.py"),
                 str(root), "--summary-file", str(summary), "--sync-issues", "--dry-run"],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc.returncode, 1)
            text = summary.read_text()
            self.assertIn("UNAVAILABLE", text)
            self.assertIn("libboost_log.so.1.92.0 not found", text)
            self.assertIn("do **not** replace GPU", text)

    def test_obs_validate_script_passes_without_credentials(self) -> None:
        proc = subprocess.run(
            [str(ROOT / "packaging/obs/validate.sh")],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All OBS preparation and validation checks passed.", proc.stdout)


if __name__ == "__main__":
    unittest.main()
