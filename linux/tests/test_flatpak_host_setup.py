"""Tests for local/self-hosted Flatpak host setup, VKMS bridging, and zero-copy KMS bridge."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import io
import json
import os
import socket
import struct
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from monitorize.desktop.streaming_controller import _sunshine_capture_method
from monitorize.platform import firewall_scope, setup_state, sunshine_service, system_setup, vkms_management

ROOT = Path(__file__).resolve().parents[2]


class FlatpakManifestParityTests(unittest.TestCase):
    def test_manifest_synced_to_project_version_and_host_setup_assets(self):
        manifest = (ROOT / "packaging/flatpak/com.vinnavan.monitorize.yml").read_text(encoding="utf-8")
        project_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        self.assertIn('runtime-version: "25.08"', manifest)
        self.assertIn("org.freedesktop.Sdk.Extension.node24", manifest)
        self.assertIn("/app/lib/python3.13/site-packages/PyQt6/Qt6/plugins", manifest)
        self.assertIn("/app/lib/python3.13/site-packages/PyQt6/Qt6/qml", manifest)
        self.assertIn("--talk-name=org.kde.StatusNotifierWatcher", manifest)
        self.assertIn("--talk-name=org.freedesktop.Flatpak", manifest)
        self.assertIn("boost-1.92.0-cmake.tar.xz", manifest)
        self.assertIn("9bed76128d4e46755dbe818487788c6fceb6f72b378f4daa49b7e1e600d9088d", manifest)
        self.assertIn("name: wlr-randr", manifest)
        self.assertIn("name: pygobject", manifest)
        self.assertIn("pygobject-3.54.5.tar.gz", manifest)
        self.assertIn("pyqt6_sip-13.13.1-cp313-cp313", manifest)
        self.assertIn(f'BUILD_VERSION: "{project_version}"', manifest)
        self.assertIn("monitorize-flatpak-host-setup", manifest)
        self.assertIn("linux/native/kms_bridge/build.sh", manifest)
        self.assertNotIn("sunshine-flatpak-ffmpeg9-nvenc-preset.patch", manifest)
        self.assertNotIn("sunshine-mirror-selection.patch", manifest)
        self.assertNotIn("sunshine-flatpak-portal.patch", manifest)

    def test_node_sources_json_matches_sunshine_package_lock(self):
        sources = json.loads((ROOT / "packaging/flatpak/sunshine-node-sources.json").read_text(encoding="utf-8"))
        lock = json.loads((ROOT / "external/sunshine/package-lock.json").read_text(encoding="utf-8"))
        source_urls = {entry["url"] for entry in sources if entry.get("type") == "file"}
        for meta in lock.get("packages", {}).values():
            url = meta.get("resolved")
            if not url or not meta.get("integrity"):
                continue
            os_list = meta.get("os")
            if os_list and "linux" not in os_list:
                continue
            libc_list = meta.get("libc")
            if libc_list and "glibc" not in libc_list:
                continue
            cpu_list = meta.get("cpu")
            if cpu_list and not any(c in ("x64", "arm64", "arm", "ia32") for c in cpu_list):
                continue
            self.assertIn(url, source_urls)


class FlatpakHostSetupCommandTests(unittest.TestCase):
    def test_external_host_support_preserves_original_installer_guidance(self):
        from monitorize.platform import flatpak_remote_login as client
        external = dict(reason='host_support_external', message='Use the original installer.')
        with patch.object(client, '_boot_bundle_entry', return_value='/bundle/bootstrap.py'), \
             patch.object(client, '_invoke', side_effect=[dict(available=False, success=True), external]):
            status = client.setup_status()
        self.assertEqual(status['reason'], 'host_support_external')
        self.assertEqual(status['live_message'], external['message'])
        self.assertFalse(status['available'])

    def test_clean_flatpak_installs_bundled_boot_support_in_one_authorized_call(self):
        from monitorize.platform import flatpak_remote_login

        choice = dict(success=True, available=True, live_available=True, supported=True,
                      install_bundled=True, requested_desktop_backend='compositor')
        missing = dict(success=False, message=flatpak_remote_login.INSTALL_MESSAGE)
        with patch.object(flatpak_remote_login, '_boot_bundle_entry', return_value='/bundle/bootstrap.py'), \
             patch.object(flatpak_remote_login, '_invoke', side_effect=[missing, missing, choice]) as invoke:
            status = flatpak_remote_login.setup_status(desktop_backend='compositor')
            self.assertTrue(status['install_bundled'])
            self.assertEqual(invoke.call_args.kwargs['entry'], '/bundle/bootstrap.py')
        result = subprocess.CompletedProcess([], 0, json.dumps(dict(success=True,
            action='enable-compositor-flatpak', reboot_required=True)), '')
        with patch.object(system_setup, '_is_flatpak', return_value=True), \
             patch.object(system_setup, 'remote_login_setup_status', return_value=status), \
             patch.object(system_setup, 'prepare_current_remote_login_profile'), \
             patch.object(system_setup, 'flatpak_setup_command',
                          return_value=(['authorized-bundle'], None)) as command, \
             patch.object(system_setup, 'run_authorized', return_value=result) as authorize:
            self.assertTrue(system_setup.apply_remote_login_setup(True)['success'])
            command.assert_called_once_with(['--install-boot-support'])
            authorize.assert_called_once()

    def test_clean_flatpak_uses_bundled_controller_until_host_entry_exists(self):
        from monitorize.platform import flatpak_remote_login

        with tempfile.TemporaryDirectory() as temporary:
            info = Path(temporary) / '.flatpak-info'
            info.write_text('[Application]\nname=com.vinnavan.monitorize\n[Instance]\narch=x86_64\nbranch=master\n')
            missing = dict(success=False, message=flatpak_remote_login.INSTALL_MESSAGE)
            with patch.object(flatpak_remote_login, 'INFO', info), \
                 patch.object(flatpak_remote_login, '_boot_bundle_entry', return_value='/bundle/bootstrap.py'), \
                 patch.object(flatpak_remote_login, '_invoke', side_effect=[missing, {'success':True}]) as invoke:
                self.assertTrue(flatpak_remote_login.controller_request('enable')['success'])
                self.assertEqual(invoke.call_args.args, ('setup-controller','enable','x86_64','master'))
                self.assertEqual(invoke.call_args.kwargs['entry'], '/bundle/bootstrap.py')

    def test_boot_archive_rejects_corruption_and_path_traversal(self):
        path = ROOT / 'packaging/flatpak/remote-login-bootstrap.py'
        spec = importlib.util.spec_from_file_location('flatpak_bootstrap_test', path)
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        with tempfile.TemporaryDirectory() as temporary:
            assets = Path(temporary)
            target = assets / 'stage'
            target.mkdir()
            archive = assets / 'remote-login.tar.gz'
            with tarfile.open(archive, 'w:gz') as payload:
                member = tarfile.TarInfo('../outside')
                member.size = 3
                payload.addfile(member, io.BytesIO(b'bad'))
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                bootstrap.unpack(assets, target, '0' * 64)
            checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, 'archive member'):
                bootstrap.unpack(assets, target, checksum)
            self.assertFalse((assets / 'outside').exists())

    def test_app_path_resolution_and_pkexec_command_construction(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = Path(tmp) / ".flatpak-info"
            info.write_text(
                "[Application]\nname=com.vinnavan.monitorize\n\n"
                "[Instance]\napp-path=/var/lib/flatpak/app/com.vinnavan.monitorize/x86_64/master/abc123/files\n",
                encoding="utf-8",
            )
            fake_app = Path(tmp) / "app"
            script = fake_app / "share/monitorize/flatpak-host-setup/monitorize-flatpak-host-setup"
            script.parent.mkdir(parents=True)
            script.write_text("#!/usr/bin/python3\n", encoding="utf-8")

            with patch.object(system_setup, "FLATPAK_INFO", info), \
                 patch.object(system_setup, "flatpak_host_setup_paths", return_value=(
                     "/var/lib/flatpak/app/com.vinnavan.monitorize/x86_64/master/abc123/files/share/monitorize/flatpak-host-setup/monitorize-flatpak-host-setup",
                     "/var/lib/flatpak/app/com.vinnavan.monitorize/x86_64/master/abc123/files/share/monitorize/flatpak-host-setup",
                 )), \
                 patch.object(system_setup.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
                 patch.object(system_setup, "_flatpak_host_command_available", return_value=True):
                self.assertEqual(
                    system_setup._flatpak_app_path(),
                    "/var/lib/flatpak/app/com.vinnavan.monitorize/x86_64/master/abc123/files",
                )
                cmd, err = system_setup.system_setup_command(
                    True, True, enable_kms_bridge=True, request_id="a" * 32
                )
                self.assertIsNone(err)
                self.assertEqual(cmd[:6], [
                    "/usr/bin/flatpak-spawn",
                    "--host",
                    "--directory=/",
                    "pkexec",
                    "--disable-internal-agent",
                    "/usr/bin/python3",
                ])
                self.assertIn("--assets-dir", cmd)
                self.assertIn("--input", cmd)
                self.assertIn("--firewall", cmd)
                self.assertIn("--kms-bridge", cmd)
                self.assertIn("a" * 32, cmd)

    def test_missing_host_pkexec_returns_copyable_terminal_command(self):
        with patch.object(system_setup, "_is_flatpak", return_value=True), \
             patch.object(system_setup, "flatpak_host_setup_paths", return_value=(
                 "/host/files/share/monitorize/flatpak-host-setup/monitorize-flatpak-host-setup",
                 "/host/files/share/monitorize/flatpak-host-setup",
             )), \
             patch.object(system_setup.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(system_setup, "_flatpak_host_command_available", return_value=False):
            cmd, err = system_setup.flatpak_setup_command(["--input"])
        self.assertIsNone(cmd)
        self.assertFalse(err["success"])
        self.assertIn("pkexec", err["terminal_command"])
        self.assertIn("--input", err["terminal_command"])

    def test_flatpak_remote_login_reports_required_host_support(self):
        with patch.object(system_setup, "_is_flatpak", return_value=True), \
             patch("monitorize.platform.flatpak_remote_login.shutil.which", return_value=None):
            status = system_setup.remote_login_setup_status()
        self.assertFalse(status["available"])
        self.assertFalse(status["live_available"])
        self.assertFalse(status["enabled"])
        self.assertEqual(status["reason"], "host_support_missing")
        self.assertIn("host support", status["message"].lower())
        self.assertIn("flatpak", status["message"].lower())

    def test_input_status_queries_host_group_membership_inside_flatpak(self):
        def fake_run(cmd, **_kwargs):
            self.assertIn("grp.getgrnam('monitorize-input')", cmd[-1])
            self.assertIn("os.stat('/dev/uinput')", cmd[-1])
            compile(cmd[-1], '<host-input>', 'exec')
            return subprocess.CompletedProcess(cmd, 0, "[988, false, true]", "")

        # Sandbox /dev/uinput reports bwrap overflowgid 65534; host probe must be used.
        fake_stat = MagicMock(st_mode=0o020660, st_gid=65534)
        with patch.object(system_setup, "_is_flatpak", return_value=True), \
             patch.object(system_setup.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(system_setup.subprocess, "run", side_effect=fake_run) as probe, \
             patch.object(system_setup.os, "stat", return_value=fake_stat), \
             patch.object(system_setup.os, "access", return_value=False):
            status = system_setup._input_status()
        probe.assert_called_once()
        self.assertTrue(status["input_configured"])
        self.assertFalse(status["input_ready"])
        self.assertTrue(status["logout_required"])
        self.assertIn("Log out", status["input_message"])

    def test_remote_login_bootstrap_rejects_immutable_host_before_auth(self):
        import importlib.util
        bootstrap_path = Path(__file__).resolve().parents[2] / "packaging/flatpak/remote-login-bootstrap.py"
        spec = importlib.util.spec_from_file_location("remote_login_bootstrap_test", bootstrap_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fake_vfs = MagicMock(f_flag=os.ST_RDONLY)
        with patch.object(mod, "ASSETS", MagicMock(__truediv__=lambda _s, _n: MagicMock(is_file=lambda: True))), \
             patch.object(mod, "host_prerequisites"), \
             patch("monitorize.remote_login.setup_status.enrollment", return_value={}), \
             patch.object(mod, "ENTRY", MagicMock(exists=lambda: False)), \
             patch.object(mod.os, "statvfs", return_value=fake_vfs):
            res = mod.status()
        self.assertFalse(res["available"])
        self.assertFalse(res["supported"])
        self.assertEqual(res["reason"], "immutable_host")
        self.assertIn("immutable", res["message"].lower())

    def test_setup_state_accepts_kms_bridge_action(self):
        receipt = setup_state.new_receipt(os.getuid(), ["input", "firewall", "kms_bridge"], "b" * 32)
        self.assertIn("kms_bridge", receipt["actions"])

    def test_setup_state_process_alive_uses_host_namespace_in_flatpak(self):
        identity = {"pid": 999999, "start": 12345, "boot": "0" * 36}
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(setup_state.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(setup_state.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(setup_state.subprocess, "run", side_effect=fake_run):
            self.assertTrue(setup_state.process_alive(identity))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:4], ["/usr/bin/flatpak-spawn", "--host", "--directory=/", "python3"])

        with patch.object(setup_state.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(setup_state.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(setup_state.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")):
            self.assertFalse(setup_state.process_alive(identity))

        with patch.object(setup_state.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(setup_state.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(setup_state.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, "", "")):
            self.assertIsNone(setup_state.process_alive(identity))

    def test_setup_state_process_alive_local_namespace_for_sandbox_pending_request(self):
        local_identity = setup_state.process_identity()
        with patch.object(setup_state.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(setup_state.subprocess, "run", side_effect=AssertionError("should not spawn host probe")):
            self.assertTrue(
                setup_state.process_alive(local_identity, owners=(0, os.getuid()), host=False)
            )

        with tempfile.TemporaryDirectory() as tmp:
            config_file = os.path.join(tmp, "monitorize.ini")
            from monitorize.config import settings as config_settings

            with patch.object(config_settings, "CONFIG_FILE", config_file), \
                 patch.object(system_setup, "_is_flatpak", return_value=True), \
                 patch.object(system_setup, "setup_helper_command", return_value=(["flatpak-spawn"], None)), \
                 patch.object(system_setup, "_input_status", return_value={
                     "input_ready": False,
                     "input_configured": False,
                     "logout_required": False,
                     "input_message": "",
                 }), \
                 patch.object(setup_state.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
                 patch.object(setup_state, "read_receipt", return_value=None), \
                 patch.object(setup_state.subprocess, "run", side_effect=AssertionError("should not spawn host probe")), \
                 patch.object(sunshine_service, "get_flatpak_kms_bridge_status", return_value={
                     "binary": "", "code": "missing_bridge", "ready": False, "message": "Missing",
                 }):
                self.assertTrue(system_setup.track_setup_request("f" * 32, pid=os.getpid()))
                status = system_setup.get_system_setup_status()
            self.assertTrue(status["busy"])
            self.assertFalse(status["interrupted"])
            self.assertEqual(status["pending_request_id"], "f" * 32)


class FlatpakFirewallScopeAndVkmsTests(unittest.TestCase):
    def test_firewall_scope_wraps_commands_with_flatpak_spawn(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if "command -v firewall-cmd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "/usr/bin/firewall-cmd\n", "")
            if cmd[-1] == "--state":
                return subprocess.CompletedProcess(cmd, 0, "running\n", "")
            if cmd[-1] == "--get-active-zones":
                return subprocess.CompletedProcess(cmd, 0, "FedoraWorkstation\n  interfaces: wlan0\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(firewall_scope, "_is_flatpak", return_value=True), \
             patch.object(firewall_scope.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(firewall_scope.subprocess, "run", side_effect=fake_run), \
             patch.object(firewall_scope, "saved_scope", return_value=None):
            result = firewall_scope.discover()

        self.assertTrue(result["available"])
        self.assertTrue(result["running"])
        self.assertEqual([z["name"] for z in result["zones"]], ["FedoraWorkstation"])
        self.assertTrue(all(cmd[:3] == ["/usr/bin/flatpak-spawn", "--host", "--directory=/"] for cmd in calls))

    def test_vkms_verify_uses_flatpak_spawn_on_host(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if "python3" in cmd or "/usr/bin/python3" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({
                        "installed": True,
                        "executable": "/usr/bin/monitorize-vkms",
                        "version": "0.14.0",
                        "reboot": "",
                        "host_activation": True,
                    }),
                    "",
                )
            if cmd[-2:] == ["verify", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({
                        "schema_version": 1,
                        "installed": True,
                        "state": "working",
                        "message": "Verified — working",
                        "checks": [{"name": "Module", "status": "PASS", "detail": "loaded"}],
                    }),
                    "",
                )
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

        with patch.object(vkms_management, "_is_flatpak", return_value=True), \
             patch.object(vkms_management.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(vkms_management.subprocess, "run", side_effect=fake_run):
            status = vkms_management.verify()

        self.assertTrue(status["installed"])
        self.assertEqual(status["state"], "working")
        self.assertEqual(status["version"], "0.14.0")
        self.assertTrue(all(cmd[:3] == ["/usr/bin/flatpak-spawn", "--host", "--directory=/"] for cmd in calls))
        for cmd in calls:
            self.assertEqual(cmd[3:10], ['/usr/bin/env', '-u', 'PYTHONPATH', '-u', 'PYTHONHOME', '-u', 'VIRTUAL_ENV'])

    def test_vkms_verify_preserves_installed_true_on_flatpak_error(self):
        meta = json.dumps({
            "installed": True,
            "executable": "",
            "version": "0.14.0",
            "reboot": "",
            "host_activation": False,
        })
        with patch.object(vkms_management, "_is_flatpak", return_value=True), \
             patch.object(vkms_management.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(vkms_management.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, meta, "")):
            status = vkms_management.verify()
        self.assertTrue(status["installed"])
        self.assertEqual(status["state"], "could_not_verify")

    def test_vkms_git_and_source_checks_use_flatpak_spawn(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if "git" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "main\n", "")
            if "-c" in cmd and str(vkms_management.SOURCE_RECORD) in cmd:
                return subprocess.CompletedProcess(cmd, 0, "/opt/monitorize-vkms", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(vkms_management, "_is_flatpak", return_value=True), \
             patch.object(vkms_management.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(vkms_management.subprocess, "run", side_effect=fake_run):
            checkout = vkms_management.source_checkout()
            branch = vkms_management.git(checkout, "branch", "--show-current")
            matched = vkms_management.installed_source_matches(checkout)

        self.assertEqual(checkout, Path("/opt/monitorize-vkms"))
        self.assertEqual(branch, "main")
        self.assertTrue(matched)
        self.assertTrue(all(cmd[:3] == ["/usr/bin/flatpak-spawn", "--host", "--directory=/"] for cmd in calls))
        git_calls = [cmd for cmd in calls if "git" in cmd]
        self.assertEqual(len(git_calls), 1)
        self.assertIn("--env=GIT_TERMINAL_PROMPT=0", git_calls[0])


class FlatpakKmsBridgeStatusAndCaptureTests(unittest.TestCase):
    def test_bridge_status_variants(self):
        expected_hash = "c" * 64
        cases = [
            ("null", "missing_bridge", False),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o750, "cap_ok": False, "cap_err": "", "sha256": expected_hash}),
                "missing_capability",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o750, "cap_ok": True, "cap_err": "", "sha256": "d" * 64}),
                "outdated_bridge",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 1000, "mode": 0o750, "executable": True, "cap_ok": True, "cap_err": "", "sha256": expected_hash}),
                "unsafe_bridge",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o755, "executable": True, "cap_ok": True, "cap_err": "", "sha256": expected_hash}),
                "unsafe_bridge",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o750, "executable": False, "cap_ok": True, "cap_err": "", "sha256": expected_hash}),
                "logout_required",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o750,
                            "executable": True, "cap_ok": True, "runtime_ready": False, "session_group_pending": True,
                            "sha256": expected_hash}),
                "logout_required",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o750, "executable": True, "cap_ok": True, "runtime_ready": False, "sha256": expected_hash}),
                "check_failed",
                False,
            ),
            (
                json.dumps({"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "uid": 0, "mode": 0o750, "executable": True, "cap_ok": True, "cap_err": "", "sha256": expected_hash}),
                "ready",
                True,
            ),
        ]
        for stdout, expected_code, expected_ready in cases:
            with self.subTest(expected_code=expected_code), \
                 patch.object(sunshine_service.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
                 patch.object(sunshine_service, "_bundled_flatpak_kms_bridge_sha256", return_value=expected_hash), \
                 patch.object(sunshine_service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout, "")):
                status = sunshine_service.get_flatpak_kms_bridge_status()
            self.assertEqual(status["code"], expected_code)
            self.assertEqual(status["ready"], expected_ready)

    def test_capture_method_selects_kms_in_flatpak_only_when_bridge_ready(self):
        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}, clear=False):
            for desktop in ("gnome", "hyprland", "sway", "niri"):
                self.assertEqual(
                    _sunshine_capture_method(desktop, vkms=True, flatpak=True, kms_bridge_ready=True),
                    "kms",
                )
                self.assertEqual(
                    _sunshine_capture_method(desktop, vkms=True, flatpak=True, kms_bridge_ready=False),
                    "portal",
                )
            self.assertEqual(
                _sunshine_capture_method("gnome", vkms=True, pipewire_node=42, flatpak=True, kms_bridge_ready=False),
                "pipewire_node",
            )

    def test_capture_method_skips_host_bridge_probe_when_not_needed(self):
        from monitorize.desktop import streaming_controller

        with patch.object(streaming_controller.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(streaming_controller, "find_flatpak_kms_bridge", side_effect=AssertionError("unexpected host probe")):
            with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}, clear=False):
                self.assertEqual(_sunshine_capture_method("kde", vkms=False), "portal")
                self.assertEqual(_sunshine_capture_method("gnome", vkms=False), "portal")
                self.assertEqual(_sunshine_capture_method("cosmic", vkms=True), "portal")
            with patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11"}, clear=False):
                self.assertEqual(_sunshine_capture_method("gnome", vkms=True), "x11")

    def test_kms_authorization_uses_flatpak_kms_bridge_command(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop.kms_authorization import KmsAuthorization

        app = QCoreApplication.instance() or QCoreApplication([])
        _ = app
        auth = KmsAuthorization()
        launched = []
        done = []

        class FakeQProcess:
            class ProcessError:
                FailedToStart = 0

            def __init__(self, parent=None):
                self._finished_cb = None

            class _Sig:
                def __init__(self):
                    self.cbs = []
                def connect(self, cb):
                    self.cbs.append(cb)

            def __new__(cls, *args, **kwargs):
                obj = super().__new__(cls)
                obj.finished = cls._Sig()
                obj.errorOccurred = cls._Sig()
                return obj

            def start(self, program, arguments):
                launched.append([program, *arguments])
                req_id = arguments[arguments.index("--request-id") + 1]
                self._stdout = json.dumps({
                    "protocol": 2,
                    "request_id": req_id,
                    "success": True,
                    "message": "KMS capture bridge installed.",
                }).encode()
                self._stderr = b""
                for cb in self.finished.cbs:
                    cb(0, 0)

            def readAllStandardOutput(self):
                return self._stdout

            def readAllStandardError(self):
                return self._stderr

            def deleteLater(self):
                pass

        statuses = iter([
            {"binary": "", "code": "missing_bridge", "ready": False, "message": "Bridge missing"},
            {"binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge", "code": "ready", "ready": True, "message": "Ready"},
        ])
        bundle = {
            "streaming_backend": "sunshine",
            "primary": {"display_type": "Extend", "virtual_display_creator": "native", "sunshine_capture": "kms"},
            "second": {"enabled": False},
        }
        with patch("monitorize.desktop.kms_authorization.os.path.isfile", return_value=True), \
             patch("monitorize.desktop.kms_authorization.get_sunshine_kms_setup_status", side_effect=lambda *_: next(statuses)), \
             patch("monitorize.desktop.kms_authorization.flatpak_kms_bridge_setup_command", return_value=(
                 ["/usr/bin/flatpak-spawn", "--host", "--directory=/", "pkexec", "--disable-internal-agent",
                  "/usr/bin/python3", "-I", "/host/setup", "--assets-dir", "/host", "--kms-bridge", "--request-id", "e" * 32],
                 None,
             )), \
             patch("monitorize.desktop.kms_authorization.QProcess", FakeQProcess):
            immediate = auth.ensure(bundle, "gnome", False, lambda ok, msg, inst: done.append((ok, msg, inst)))

        self.assertFalse(immediate)
        self.assertEqual(len(launched), 1)
        self.assertIn("--kms-bridge", launched[0])
        self.assertEqual(done, [(True, "", 1)])

    def test_kms_authorization_non_interactive_flatpak_message(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop.kms_authorization import KmsAuthorization

        _ = QCoreApplication.instance() or QCoreApplication([])
        auth = KmsAuthorization()
        done = []
        bundle = {
            "streaming_backend": "sunshine",
            "primary": {"display_type": "Extend", "virtual_display_creator": "native", "sunshine_capture": "kms"},
            "second": {"enabled": False},
        }
        with patch("monitorize.desktop.kms_authorization.os.path.isfile", return_value=True), \
             patch("monitorize.desktop.kms_authorization.get_sunshine_kms_setup_status", return_value={
                 "binary": "", "code": "missing_bridge", "ready": False, "message": "Bridge missing",
             }), \
             patch("monitorize.desktop.kms_authorization.flatpak_kms_bridge_setup_command", return_value=(["flatpak-spawn"], None)):
            immediate = auth.ensure(bundle, "gnome", False, lambda ok, msg, inst: done.append((ok, msg, inst)), interactive=False)
        self.assertFalse(immediate)
        self.assertEqual(len(done), 1)
        self.assertFalse(done[0][0])
        self.assertNotIn("monitorize setup", done[0][1])
        self.assertIn("KMS capture bridge", done[0][1])

    def test_start_sunshine_injects_kms_bridge_env_in_flatpak(self):
        captured_env = {}

        class FakeProc:
            pid = 12345
            def poll(self):
                return None

        def fake_popen(cmd, env=None, **_kwargs):
            captured_env.update(env or {})
            return FakeProc()

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=False), \
                 patch.object(sunshine_service.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info" or os.path.exists(p)), \
                 patch.object(sunshine_service, "_enrolled_manual_identity", return_value=None), \
                 patch.object(sunshine_service, "is_sunshine_running", return_value=False), \
                 patch.object(sunshine_service, "get_sunshine_candidates", return_value=[["/app/bin/sunshine"]]), \
                 patch.object(sunshine_service, "get_saved_sunshine_config", return_value={"capture": "kms"}), \
                 patch.object(sunshine_service, "find_flatpak_kms_bridge", return_value="/usr/local/libexec/monitorize/monitorize-kms-bridge"), \
                 patch.object(sunshine_service.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(sunshine_service.time, "sleep"):
                ok, _ = sunshine_service.start_sunshine(1)
                sunshine_service._SUNSHINE_PROCESSES.pop(1, None)
                sunshine_service._SUNSHINE_PROCESS = None

        self.assertTrue(ok)
        self.assertEqual(
            captured_env.get("MONITORIZE_KMS_BRIDGE_CMD"),
            "/usr/local/libexec/monitorize/monitorize-kms-bridge",
        )

    def test_kms_setup_error_is_empty_when_flatpak_bridge_is_ready(self):
        ready_status = {
            "binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge",
            "code": "ready",
            "ready": True,
            "message": "KMS capture bridge is ready (/usr/local/libexec/monitorize/monitorize-kms-bridge).",
        }
        missing_status = {
            "binary": "",
            "code": "missing_bridge",
            "ready": False,
            "message": "KMS capture in Flatpak requires installing the host monitorize-kms-bridge helper.",
        }
        with patch.object(sunshine_service.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"):
            with patch.object(sunshine_service, "get_flatpak_kms_bridge_status", return_value=ready_status):
                self.assertEqual(sunshine_service.get_sunshine_kms_setup_error(1), "")
            with patch.object(sunshine_service, "get_flatpak_kms_bridge_status", return_value=missing_status):
                self.assertEqual(
                    sunshine_service.get_sunshine_kms_setup_error(1),
                    missing_status["message"],
                )

    def test_streaming_controller_gnome_vkms_flatpak_respects_bridge_readiness(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop import streaming_controller
        from monitorize.desktop.streaming_controller import StreamingController

        _ = QCoreApplication.instance() or QCoreApplication([])
        controller = StreamingController("gnome")
        controller.virtual_display_creator = "vkms"
        controller.capture = "auto"

        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}, clear=False), \
             patch.object(streaming_controller, "QProcess") as process_cls, \
             patch.object(streaming_controller.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(controller, "_connect_gnome_display_config_signal"):
            with patch.object(
                streaming_controller,
                "find_flatpak_kms_bridge",
                return_value="/usr/local/libexec/monitorize/monitorize-kms-bridge",
            ):
                controller._start_display_process("primary", 1920, 1080, 60, 1)
                env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "kms")

            with patch.object(streaming_controller, "find_flatpak_kms_bridge", return_value=None):
                controller._start_display_process("primary", 1920, 1080, 60, 2)
                env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "pipewire_node")

            controller.third_capture = "auto"
            with patch.object(
                streaming_controller,
                "find_flatpak_kms_bridge",
                return_value="/usr/local/libexec/monitorize/monitorize-kms-bridge",
            ):
                controller._start_display_process("additional", 1920, 1080, 60, 21)
                env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "kms")

            with patch.object(streaming_controller, "find_flatpak_kms_bridge", return_value=None):
                controller._start_display_process("additional", 1920, 1080, 60, 22)
                env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "pipewire_node")

            controller.capture = "portal"
            with patch.object(
                streaming_controller,
                "find_flatpak_kms_bridge",
                return_value="/usr/local/libexec/monitorize/monitorize-kms-bridge",
            ):
                controller._start_display_process("primary", 1920, 1080, 60, 3)
                env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "portal")

        controller.capture = "auto"
        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11"}, clear=False), \
             patch.object(streaming_controller, "QProcess") as process_cls, \
             patch.object(streaming_controller.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(streaming_controller, "find_flatpak_kms_bridge", return_value=None), \
             patch.object(controller, "_connect_gnome_display_config_signal"):
            controller._start_display_process("primary", 1920, 1080, 60, 4)
            env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
            self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "x11")

    def test_client_display_runtime_gnome_vkms_flatpak_respects_bridge_readiness(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop import client_display_runtime, streaming_controller
        from monitorize.desktop.client_display_runtime import ClientDisplayRuntime, ClientSlot

        _ = QCoreApplication.instance() or QCoreApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = ClientDisplayRuntime(runtime_dir=tmp)
            slot = ClientSlot(
                1,
                {
                    "de": "gnome",
                    "virtual_display_creator": "vkms",
                    "capture": "auto",
                    "display_behavior": "extend",
                },
            )
            slot.requested = (1920, 1080, 60)

            with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}, clear=False), \
                 patch.object(client_display_runtime, "QProcess") as process_cls, \
                 patch.object(client_display_runtime, "QTimer"), \
                 patch.object(client_display_runtime.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
                 patch.object(streaming_controller.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"):
                with patch.object(
                    streaming_controller,
                    "find_flatpak_kms_bridge",
                    return_value="/usr/local/libexec/monitorize/monitorize-kms-bridge",
                ):
                    runtime._prepare(slot)
                    env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                    self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "kms")

                with patch.object(streaming_controller, "find_flatpak_kms_bridge", return_value=None):
                    runtime._prepare(slot)
                    env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                    self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "pipewire_node")

                slot.config["capture"] = "portal"
                with patch.object(
                    streaming_controller,
                    "find_flatpak_kms_bridge",
                    return_value="/usr/local/libexec/monitorize/monitorize-kms-bridge",
                ):
                    runtime._prepare(slot)
                    env = process_cls.return_value.setProcessEnvironment.call_args.args[0]
                    self.assertEqual(env.value("MONITORIZE_VKMS_CAPTURE"), "portal")

    def test_start_sunshine_restarts_when_stale_kms_bridge_env_is_removed(self):
        import builtins
        import io

        bridge_path = "/usr/local/libexec/monitorize/monitorize-kms-bridge"
        real_open = builtins.open

        class FakeProc:
            def __init__(self, pid):
                self.pid = pid

            def poll(self):
                return None

        def run_case(proc_environ: bytes, saved_capture: str, host_env: dict[str, str] | None = None):
            launched_env: list[dict[str, str]] = []
            running_proc = FakeProc(424242)
            stopped_calls: list[tuple] = []

            def fake_open(path, mode="r", *args, **kwargs):
                if path == "/proc/424242/environ" and "b" in mode:
                    return io.BytesIO(proc_environ)
                return real_open(path, mode, *args, **kwargs)

            def fake_stop(instance=1, **kwargs):
                stopped_calls.append((instance, kwargs))
                return True, "stopped"

            def fake_popen(cmd, env=None, **_kwargs):
                launched_env.append(dict(env or {}))
                return FakeProc(535353)

            with tempfile.TemporaryDirectory() as tmp:
                env_patch = {"XDG_CONFIG_HOME": tmp}
                if host_env:
                    env_patch.update(host_env)
                orig_procs = dict(sunshine_service._SUNSHINE_PROCESSES)
                orig_proc = sunshine_service._SUNSHINE_PROCESS
                orig_nodes = dict(sunshine_service._SUNSHINE_PIPEWIRE_NODES)
                try:
                    sunshine_service._SUNSHINE_PROCESSES[1] = running_proc
                    sunshine_service._SUNSHINE_PROCESS = running_proc
                    sunshine_service._SUNSHINE_PIPEWIRE_NODES.pop(1, None)
                    with patch.dict(os.environ, env_patch, clear=False) as patched_env:
                        for key in ("MONITORIZE_KMS_BRIDGE_CMD", "CUDA_VISIBLE_DEVICES"):
                            if not host_env or key not in host_env:
                                patched_env.pop(key, None)
                        with patch.object(builtins, "open", side_effect=fake_open), \
                             patch.object(
                                 sunshine_service.os.path,
                                 "isfile",
                                 side_effect=lambda p: p == "/.flatpak-info" or os.path.exists(p),
                             ), \
                             patch.object(sunshine_service, "_enrolled_manual_identity", return_value=None), \
                             patch.object(sunshine_service, "is_sunshine_running", return_value=True), \
                             patch.object(sunshine_service, "stop_sunshine", side_effect=fake_stop), \
                             patch.object(sunshine_service, "get_sunshine_candidates", return_value=[["/app/bin/sunshine"]]), \
                             patch.object(sunshine_service, "get_saved_sunshine_config", return_value={"capture": saved_capture}), \
                             patch.object(sunshine_service, "find_flatpak_kms_bridge", return_value=bridge_path), \
                             patch.object(sunshine_service.subprocess, "Popen", side_effect=fake_popen), \
                             patch.object(sunshine_service.time, "sleep"):
                            ok, msg = sunshine_service.start_sunshine(1)
                finally:
                    sunshine_service._SUNSHINE_PROCESSES.clear()
                    sunshine_service._SUNSHINE_PROCESSES.update(orig_procs)
                    sunshine_service._SUNSHINE_PROCESS = orig_proc
                    sunshine_service._SUNSHINE_PIPEWIRE_NODES.clear()
                    sunshine_service._SUNSHINE_PIPEWIRE_NODES.update(orig_nodes)
            return ok, msg, stopped_calls, launched_env

        # Switching from kms -> portal must restart Sunshine and drop stale MONITORIZE_KMS_BRIDGE_CMD.
        ok, _, stopped, launched = run_case(
            f"HOME=/tmp\0MONITORIZE_KMS_BRIDGE_CMD={bridge_path}\0".encode(),
            saved_capture="portal",
        )
        self.assertTrue(ok)
        self.assertEqual(len(stopped), 1)
        self.assertEqual(len(launched), 1)
        self.assertNotIn("MONITORIZE_KMS_BRIDGE_CMD", launched[0])

        # Already running without MONITORIZE_KMS_BRIDGE_CMD on portal must not restart.
        ok, _, stopped, launched = run_case(b"HOME=/tmp\0", saved_capture="portal")
        self.assertTrue(ok)
        self.assertEqual(stopped, [])
        self.assertEqual(launched, [])

        # Automatic GPU selection must also discard the prior process override.
        ok, _, stopped, launched = run_case(
            b"HOME=/tmp\0CUDA_VISIBLE_DEVICES=GPU-00000000-0000-1111-0000-000000000000\0",
            saved_capture="portal",
        )
        self.assertTrue(ok)
        self.assertEqual(len(stopped), 1)
        self.assertNotIn("CUDA_VISIBLE_DEVICES", launched[0])

        # Already running with matching MONITORIZE_KMS_BRIDGE_CMD on kms must not restart.
        ok, _, stopped, launched = run_case(
            f"HOME=/tmp\0MONITORIZE_KMS_BRIDGE_CMD={bridge_path}\0".encode(),
            saved_capture="kms",
        )
        self.assertTrue(ok)
        self.assertEqual(stopped, [])
        self.assertEqual(launched, [])

        # Explicitly inherited MONITORIZE_KMS_BRIDGE_CMD matching running proc must not restart.
        ok, _, stopped, launched = run_case(
            f"HOME=/tmp\0MONITORIZE_KMS_BRIDGE_CMD={bridge_path}\0".encode(),
            saved_capture="portal",
            host_env={"MONITORIZE_KMS_BRIDGE_CMD": bridge_path},
        )
        self.assertTrue(ok)
        self.assertEqual(stopped, [])
        self.assertEqual(launched, [])

    def test_start_sunshine_restart_preserves_output_name_and_updates_bridge_env(self):
        import builtins
        import io

        bridge_path = "/usr/local/libexec/monitorize/monitorize-kms-bridge"
        real_open = builtins.open

        class FakeProc:
            def __init__(self, pid):
                self.pid = pid
                self._exit = None

            def poll(self):
                return self._exit

            def terminate(self):
                self._exit = 0

            def wait(self, timeout=None):
                self._exit = 0
                return 0

        for label, proc_environ, target_capture, expect_bridge in (
            (
                "kms_to_portal",
                f"HOME=/tmp\0MONITORIZE_KMS_BRIDGE_CMD={bridge_path}\0".encode(),
                "portal",
                False,
            ),
            (
                "portal_to_kms",
                b"HOME=/tmp\0",
                "kms",
                True,
            ),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                launched_env: list[dict[str, str]] = []
                running_proc = FakeProc(424242)

                def fake_open(path, mode="r", *args, **kwargs):
                    if path == "/proc/424242/environ" and "b" in mode:
                        return io.BytesIO(proc_environ)
                    return real_open(path, mode, *args, **kwargs)

                def fake_popen(cmd, env=None, **_kwargs):
                    launched_env.append(dict(env or {}))
                    return FakeProc(535353)

                orig_procs = dict(sunshine_service._SUNSHINE_PROCESSES)
                orig_proc = sunshine_service._SUNSHINE_PROCESS
                orig_nodes = dict(sunshine_service._SUNSHINE_PIPEWIRE_NODES)
                try:
                    sunshine_service._SUNSHINE_PROCESSES[1] = running_proc
                    sunshine_service._SUNSHINE_PROCESS = running_proc
                    sunshine_service._SUNSHINE_PIPEWIRE_NODES.pop(1, None)
                    with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=False) as patched_env:
                        patched_env.pop("MONITORIZE_KMS_BRIDGE_CMD", None)
                        ok_sync, _ = sunshine_service.sync_sunshine_stream_config(
                            "Virtual-1", "Auto", "Auto", True, instance=1, capture=target_capture
                        )
                        self.assertTrue(ok_sync)
                        with patch.object(builtins, "open", side_effect=fake_open), \
                             patch.object(
                                 sunshine_service.os.path,
                                 "isfile",
                                 side_effect=lambda p: p == "/.flatpak-info" or os.path.exists(p),
                             ), \
                             patch.object(sunshine_service, "_enrolled_manual_identity", return_value=None), \
                             patch.object(sunshine_service, "is_sunshine_running", return_value=True), \
                             patch.object(sunshine_service, "get_sunshine_candidates", return_value=[["/app/bin/sunshine"]]), \
                             patch.object(sunshine_service, "find_flatpak_kms_bridge", return_value=bridge_path), \
                             patch.object(sunshine_service.subprocess, "Popen", side_effect=fake_popen), \
                             patch.object(sunshine_service.time, "sleep"):
                            ok, _ = sunshine_service.start_sunshine(1)
                        saved_after = sunshine_service.get_saved_sunshine_config(1)
                finally:
                    sunshine_service._SUNSHINE_PROCESSES.clear()
                    sunshine_service._SUNSHINE_PROCESSES.update(orig_procs)
                    sunshine_service._SUNSHINE_PROCESS = orig_proc
                    sunshine_service._SUNSHINE_PIPEWIRE_NODES.clear()
                    sunshine_service._SUNSHINE_PIPEWIRE_NODES.update(orig_nodes)

                self.assertTrue(ok)
                self.assertEqual(len(launched_env), 1)
                self.assertEqual(saved_after.get("output_name"), "Virtual-1")
                if expect_bridge:
                    self.assertEqual(launched_env[0].get("MONITORIZE_KMS_BRIDGE_CMD"), bridge_path)
                else:
                    self.assertNotIn("MONITORIZE_KMS_BRIDGE_CMD", launched_env[0])


class KmsBridgeWireProtocolTests(unittest.TestCase):
    REQ_FMT = "<IIII"
    RESP_FMT = "<iIIIQ4I4I4III"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.binary = Path(cls._tmp.name) / "monitorize-kms-bridge"
        build = subprocess.run(
            [str(ROOT / "linux/native/kms_bridge/build.sh"), str(cls.binary)],
            capture_output=True,
            text=True,
            check=False,
        )
        if build.returncode != 0:
            raise AssertionError(f"Failed to build monitorize-kms-bridge: {build.stdout}\n{build.stderr}")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_version_flag(self):
        res = subprocess.run([str(self.binary), "--version"], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "monitorize-kms-bridge 1")

    def test_seqpacket_validation_errors_and_clean_eof_shutdown(self):
        self.assertEqual(struct.calcsize(self.REQ_FMT), 16)
        self.assertEqual(struct.calcsize(self.RESP_FMT), 80)

        parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            os.set_inheritable(child_sock.fileno(), True)
            proc = subprocess.Popen(
                [str(self.binary), "--fd", str(child_sock.fileno())],
                pass_fds=(child_sock.fileno(),),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            child_sock.close()

            def roundtrip(payload: bytes):
                parent_sock.send(payload)
                raw = parent_sock.recv(4096)
                self.assertEqual(len(raw), 80)
                return struct.unpack(self.RESP_FMT, raw)

            # Unsupported protocol version -> -EPROTONOSUPPORT
            resp = roundtrip(struct.pack(self.REQ_FMT, 99, 0, 1, 0))
            self.assertEqual(resp[0], -errno.EPROTONOSUPPORT)

            # Out-of-range card minor -> -EINVAL
            resp = roundtrip(struct.pack(self.REQ_FMT, 1, 999, 1, 0))
            self.assertEqual(resp[0], -errno.EINVAL)

            # Zero fb_id -> -EINVAL
            resp = roundtrip(struct.pack(self.REQ_FMT, 1, 0, 0, 0))
            self.assertEqual(resp[0], -errno.EINVAL)

            resp = roundtrip(struct.pack(self.REQ_FMT, 1, 0, 1, 2))
            self.assertEqual(resp[0], -errno.EINVAL)

            # Malformed truncated packet -> -EMSGSIZE
            resp = roundtrip(b"\x01\x02\x03")
            self.assertEqual(resp[0], -errno.EMSGSIZE)

            # Close client peer -> bridge exits cleanly with 0
            parent_sock.close()
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
        finally:
            try:
                parent_sock.close()
            except OSError:
                pass
            try:
                child_sock.close()
            except OSError:
                pass

    def test_host_setup_script_rejects_invalid_args_and_non_root(self):
        script = ROOT / "packaging/flatpak/monitorize-flatpak-host-setup"
        bad_id = subprocess.run(
            ["python3", str(script), "--input", "--request-id", "not-hex"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_id.returncode, 2)

        non_root = subprocess.run(
            ["python3", str(script), "--input"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(non_root.returncode, 1)
        payload = json.loads(non_root.stdout)
        self.assertFalse(payload["success"])
        self.assertIn("root privileges", payload["message"].lower())

    def test_flatpak_setup_can_authorize_only_the_installed_host_vkms_helper(self):
        import runpy
        self.assertTrue(system_setup._is_flatpak_supported_arguments(['--input', '--unattended-vkms']))
        host = runpy.run_path(str(ROOT / "packaging/flatpak/monitorize-flatpak-host-setup"))
        authorize = host['authorize_vkms']
        response = json.dumps(dict(success=True, unattended_enabled=True, message='Enabled'))
        with patch.dict(authorize.__globals__, ensure_root_directory=MagicMock(return_value=True),
                        run=MagicMock(return_value=response)), patch.object(Path, 'exists', return_value=True), \
             patch.object(Path, 'lstat', return_value=os.stat_result((0o100755, 1, 1, 1, 0, 0, 0, 0, 0, 0))):
            self.assertEqual(authorize(), 'Enabled')
            authorize.__globals__['run'].assert_called_once_with([
                '/usr/bin/python3', '-I', '/usr/libexec/monitorize-vkms/monitorize-vkms-authorization', 'enable'])
        execute = MagicMock()
        with patch.dict(authorize.__globals__, ensure_root_directory=MagicMock(return_value=False),
                        run=execute), self.assertRaises(RuntimeError):
            authorize()
        execute.assert_not_called()

    def _host_helper(self):
        import importlib.machinery
        script = ROOT / "packaging/flatpak/monitorize-flatpak-host-setup"
        loader = importlib.machinery.SourceFileLoader("flatpak_enrollment_test", str(script))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        return module

    def test_bridge_acl_failure_is_reported_before_publication(self):
        helper = self._host_helper()
        with patch.object(helper, 'command_path', return_value=None):
            self.assertFalse(helper._grant_user_rx_acl(Path('/test'), 1200))
        with patch.object(helper, 'command_path', return_value='/usr/bin/setfacl'), \
             patch.object(helper, 'command_result', return_value=subprocess.CompletedProcess([], 1, '', 'unsupported')):
            with self.assertRaisesRegex(RuntimeError, 'ACL support.*unsupported'):
                helper._grant_user_rx_acl(Path('/test'), 1200)

    def test_flatpak_cleanup_preserves_other_acl_entries_and_does_not_change_mask(self):
        from types import SimpleNamespace
        helper = self._host_helper()
        bridge = Path('/var/lib/monitorize/bin/monitorize-kms-bridge')
        with (patch.object(helper, 'ensure_root_directory', return_value=True),
              patch.object(Path, 'exists', return_value=True),
              patch.object(Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_mode=0o100750, st_nlink=1)),
              patch.object(os, 'getxattr', return_value=b'acl'),
              patch.object(helper, 'command_path', side_effect=lambda *choices: choices[0]),
              patch.object(helper, 'run', side_effect=['user:1200:r-x\nuser:1201:r-x\n', '', 'user:1201:r-x\n']) as run):
            helper._drop_named_acl(bridge, 1200)
            helper._drop_named_acl(bridge, 1200)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args_list[1].args[0], ['/usr/bin/setfacl', '-n', '-x', 'u:1200', '--', str(bridge)])

    def test_flatpak_grant_record_write_failure_reverts_only_new_group(self):
        from types import SimpleNamespace
        helper = self._host_helper()
        user = SimpleNamespace(pw_uid=1000)
        group = SimpleNamespace(gr_gid=1001)
        with (patch.object(helper.pwd, 'getpwnam', return_value=user),
              patch.object(helper, '_enrollment', return_value={'monitorize-kms': 990}),
              patch.object(helper, 'ensure_group_membership', return_value=(group, user, True)),
              patch.object(helper, 'write_root_file', side_effect=OSError('read-only')),
              patch.object(helper, '_remove_membership') as revoke):
            with self.assertRaisesRegex(OSError, 'read-only'):
                helper._enroll_host_user('alice', 'monitorize-input')
            revoke.assert_called_once_with('alice', 'monitorize-input')

    def test_flatpak_cleanup_removes_only_recorded_membership_and_named_acl(self):
        from types import SimpleNamespace
        helper = self._host_helper()
        account = SimpleNamespace(pw_name='alice', pw_uid=1200, pw_gid=1111)
        group = SimpleNamespace(gr_gid=990, gr_mem=['alice', 'bob'])
        groups = {'monitorize-input': group}
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(helper, 'RECEIPT_DIR', Path(directory)),
              patch.object(helper.pwd, 'getpwnam', return_value=account),
              patch.object(helper.grp, 'getgrnam', side_effect=groups.__getitem__),
              patch.object(helper, 'ensure_root_directory', return_value=True),
              patch.object(helper, 'ensure_group_membership', return_value=(group, account, True)) as enroll,
              patch.object(helper, 'write_root_file', side_effect=lambda path, data, **kw: path.write_bytes(data)),
              patch.object(helper, '_drop_named_acl') as revoke,
              patch.object(helper, 'command_path', return_value='/usr/bin/gpasswd'),
              patch.object(helper, 'run', side_effect=lambda command: group.gr_mem.remove(command[2])) as execute):
            helper._enroll_host_user('alice', 'monitorize-input')
            record = helper._membership_record(1200)
            meta = record.lstat()
            def trusted(path):
                info = meta if path == record else original(path)
                if path == record:
                    return SimpleNamespace(st_uid=0, st_mode=0o100600, st_nlink=1, st_size=info.st_size)
                return info
            original = Path.lstat
            with patch.object(Path, 'lstat', trusted):
                enroll.return_value = (SimpleNamespace(gr_gid=991), account, False)
                helper._enroll_host_user('alice', 'monitorize-kms')
                with self.assertRaises(ValueError):
                    helper.remove_host_setup('someone-else')
                group.gr_gid = 999
                with self.assertRaisesRegex(RuntimeError, 'identity'):
                    helper.remove_host_setup('alice')
                execute.assert_not_called()
                group.gr_gid = 990
                self.assertTrue(helper.remove_host_setup('alice')['success'])
                self.assertTrue(helper.remove_host_setup('alice')['success'])
            self.assertEqual(group.gr_mem, ['bob'])
            execute.assert_called_once_with(['/usr/bin/gpasswd', '-d', 'alice', 'monitorize-input'])
            revoke.assert_called_once_with(Path('/dev/uinput'), 1200)
            self.assertFalse(record.exists())

    def test_flatpak_host_cleanup_rejects_symlinked_record(self):
        from types import SimpleNamespace
        helper = self._host_helper()
        with (tempfile.TemporaryDirectory() as directory, patch.object(helper, 'RECEIPT_DIR', Path(directory)),
              patch.object(helper, 'ensure_root_directory', return_value=True),
              patch.object(helper.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=1200)),
              patch.object(helper, 'run') as execute):
            original = Path(directory) / 'other'
            original.write_text('preserved')
            helper._membership_record(1200).symlink_to(original)
            with self.assertRaisesRegex(ValueError, 'Unsafe'):
                helper.remove_host_setup('alice')
            execute.assert_not_called()
            self.assertEqual(original.read_text(), 'preserved')

    def test_host_setup_install_kms_bridge_requires_sha256_file(self):
        import importlib.machinery
        import importlib.util

        script = ROOT / "packaging/flatpak/monitorize-flatpak-host-setup"
        loader = importlib.machinery.SourceFileLoader("monitorize_flatpak_host_setup_test", str(script))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp)
            (assets / "monitorize-kms-bridge").write_bytes(b"\x7fELF" + b"\x00" * 64)
            with self.assertRaises(FileNotFoundError):
                mod.install_kms_bridge("alice", assets)

    def test_build_sh_manifest_rewrite_skips_host_artifacts_and_disables_cuda(self):
        build_sh = (ROOT / "packaging/flatpak/build.sh").read_text(encoding="utf-8")
        self.assertIn("- node_modules", build_sh)
        self.assertIn("- build", build_sh)
        self.assertIn("- .git", build_sh)
        self.assertIn("from gi.repository import GLib, Gio", build_sh)
        self.assertIn("--require-static", (ROOT / "packaging/flatpak/com.vinnavan.monitorize.yml").read_text(encoding="utf-8"))

    def test_kmsgrab_short_circuits_zero_fb_id_before_bridge_ipc(self):
        kmsgrab = (ROOT / "external/sunshine/src/platform/linux/kmsgrab.cpp").read_text(encoding="utf-8")
        marker = "fb_t fb(plane_t::pointer plane, bool is_cursor = false)"
        idx = kmsgrab.index(marker)
        snippet = kmsgrab[idx:idx + 600]
        self.assertIn("if (!plane || plane->fb_id == 0)", snippet)
        self.assertLess(
            snippet.index("if (!plane || plane->fb_id == 0)"),
            snippet.index("kms_bridge_client::instance().get_fb"),
        )

    def test_host_setup_e2e_modes_receipt_and_stale_cleanup(self):
        import grp
        import hashlib
        import importlib.machinery
        import importlib.util
        import io
        import pwd
        import stat
        import sys
        from contextlib import redirect_stdout
        from types import SimpleNamespace

        script = ROOT / "packaging/flatpak/monitorize-flatpak-host-setup"
        loader = importlib.machinery.SourceFileLoader("monitorize_flatpak_host_setup_e2e_ut", str(script))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        me = pwd.getpwuid(os.getuid())
        fake_group = grp.struct_group(("monitorize-input", "x", me.pw_gid, [me.pw_name]))
        fake_user = pwd.struct_passwd((me.pw_name, "x", me.pw_uid, me.pw_gid, "", me.pw_dir, me.pw_shell))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            assets = tmp_path / "assets"
            assets.mkdir()
            bridge_bytes = self.binary.read_bytes()
            bridge_sha = hashlib.sha256(bridge_bytes).hexdigest()
            (assets / "monitorize-kms-bridge").write_bytes(bridge_bytes)
            (assets / "monitorize-kms-bridge.sha256").write_text(f"{bridge_sha}  monitorize-kms-bridge\n", encoding="utf-8")
            for src, dst_name in (
                (ROOT / "linux/monitorize/platform/input_access.py", "input_access.py"),
                (ROOT / "linux/monitorize/platform/firewall_scope.py", "firewall_scope.py"),
                (ROOT / "linux/monitorize/platform/firewall_policy.py", "firewall_policy.py"),
                (ROOT / "linux/monitorize/platform/setup_state.py", "setup_state.py"),
                (ROOT / "packaging/common/system_recovery.py", "system_recovery.py"),
                (ROOT / "packaging/fedora/70-monitorize-uinput.rules", "70-monitorize-uinput.rules"),
                (ROOT / "packaging/deb/common/monitorize.ufw.profile", "monitorize.ufw.profile"),
            ):
                (assets / dst_name).write_bytes(src.read_bytes())

            dest = tmp_path / "host"
            libexec1 = dest / "usr/local/libexec/monitorize"
            libexec2 = dest / "var/lib/monitorize/bin"
            etc_udev = dest / "etc/udev/rules.d"
            etc_mod = dest / "etc/modules-load.d"
            etc_ufw = dest / "etc/ufw/applications.d"
            receipt_dir = dest / "var/lib/monitorize/setup"
            lock_file = dest / "run/monitorize-system-setup.lock"
            for directory in (libexec1, libexec2, etc_udev, etc_mod, etc_ufw, receipt_dir, lock_file.parent):
                directory.mkdir(parents=True, exist_ok=True)

            stale_bin = libexec2 / "monitorize-kms-bridge"
            stale_sha = libexec2 / "monitorize-kms-bridge.sha256"
            stale_bin.write_bytes(b"stale")
            stale_sha.write_text("stale\n", encoding="utf-8")

            granted_caps: list[Path] = []
            granted_acls: list[tuple[Path, int]] = []
            firewall_mode = {"mode": "firewalld"}

            def test_write_root_file(path: Path, data: bytes, *, mode: int = 0o644, gid: int = 0, prepare=None):
                path = Path(path)
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink():
                    raise ValueError(f"Refusing to overwrite symlink: {path}")
                staged = path.with_suffix(".staged")
                staged.write_bytes(data)
                os.chmod(staged, mode)
                if prepare:
                    prepare(staged)
                staged.replace(path)

            def fake_command_path(*candidates):
                for candidate in candidates:
                    if Path(candidate).name in ("groupadd", "usermod", "modprobe", "udevadm", "firewall-cmd", "ufw", "nft", "setfacl"):
                        return candidate
                return None

            def fake_command_result(cmd):
                exe = Path(cmd[0]).name
                if exe == "firewall-cmd":
                    if firewall_mode["mode"] != "firewalld":
                        return subprocess.CompletedProcess(cmd, 252, "", "not running\n")
                    if "--state" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "running\n", "")
                    if "--get-active-zones" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "FedoraWorkstation\n  interfaces: wlan0\n", "")
                    if "--get-default-zone" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "FedoraWorkstation\n", "")
                    if any(arg.startswith("--query-port=") for arg in cmd):
                        return subprocess.CompletedProcess(cmd, 0, "yes\n", "")
                    return subprocess.CompletedProcess(cmd, 0, "success\n", "")
                if exe == "ufw":
                    if firewall_mode["mode"] == "ufw":
                        if cmd[1:] == ["status"]:
                            return subprocess.CompletedProcess(cmd, 0, "Status: active\n\nMonitorize                 ALLOW       Anywhere\n", "")
                        return subprocess.CompletedProcess(cmd, 0, "Rules updated\n", "")
                    return subprocess.CompletedProcess(cmd, 0, "Status: inactive\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            orig_load = mod.load_asset_module
            real_open = os.open
            real_stat = Path.stat

            (assets / "boot_stage_probe.py").write_text("value = 1\n")

            def run_helper(argv):
                def fake_open(path, flags, *args, **kwargs):
                    if str(path) == "/run/monitorize-system-setup.lock":
                        return real_open(str(lock_file), flags, *args, **kwargs)
                    if str(path) == "/dev/uinput":
                        return real_open(os.devnull, os.O_WRONLY)
                    return real_open(path, flags, *args, **kwargs)

                def fake_stat(self_path, *args, **kwargs):
                    if str(self_path) == "/dev/uinput":
                        return SimpleNamespace(st_mode=stat.S_IFCHR | 0o660, st_gid=fake_group.gr_gid)
                    return real_stat(self_path, *args, **kwargs)

                def patched_load(adir, name):
                    if name == "remote-login-bootstrap":
                        def install(adir, uid, *, desktop_backend="compositor", configure_input=None):
                            spec = importlib.util.spec_from_file_location("boot_stage_probe", adir / "boot_stage_probe.py")
                            module = importlib.util.module_from_spec(spec)
                            spec.loader.exec_module(module)
                            self.assertEqual(module.value, 1)
                            self.assertFalse((adir / "__pycache__").exists())
                            return {"success": True, "action": "install-boot-support", "desktop_backend": desktop_backend}
                        return SimpleNamespace(install=install)
                    loaded = orig_load(adir, name)
                    if name == "input_access":
                        loaded.grant_device_access = lambda uid=None, *, flatpak=False: True
                        loaded.device_group_ready = lambda node, gid: True
                    elif name == "setup_state":
                        loaded.RECEIPTS = receipt_dir
                        loaded.read_receipt = lambda uid, **kw: None
                    elif name == "firewall_policy":
                        loaded.verify_firewalld = lambda *a, **kw: None
                        loaded.verify_ufw = lambda *a, **kw: None
                    elif name == "system_recovery":
                        loaded.start_networkmanager = lambda run: {"success": True, "message": "NetworkManager is active."}
                    return loaded

                buf = io.StringIO()
                with ExitStack() as stack:
                    for override in (
                        patch.object(mod, "HOST_LIBEXEC_CANDIDATES", (libexec1, libexec2)),
                        patch.object(mod, "UDEV_UINPUT_RULE_TARGET", etc_udev / "70-monitorize-uinput.rules"),
                        patch.object(mod, "UDEV_ACL_RULE_TARGET", etc_udev / "99-monitorize-input-access.rules"),
                        patch.object(mod, "MODULES_LOAD_TARGET", etc_mod / "monitorize.conf"),
                        patch.object(mod, "UFW_PROFILE_TARGET", etc_ufw / "monitorize"),
                        patch.object(mod, "RECEIPT_DIR", receipt_dir),
                        patch.object(mod, "write_root_file", side_effect=test_write_root_file),
                        patch.object(mod, "ensure_root_directory", side_effect=lambda path: path.is_dir()),
                        patch.object(mod, "choose_host_libexec_dir", return_value=libexec1),
                        patch.object(mod, "ensure_group_membership", return_value=(fake_group, fake_user, False)),
                        patch.object(mod, "_grant_cap_sys_admin_permitted", side_effect=lambda p: granted_caps.append(Path(p))),
                        patch.object(mod, "_grant_user_rx_acl", side_effect=lambda p, uid: granted_acls.append((Path(p), uid))),
                        patch.object(mod, "command_path", side_effect=fake_command_path),
                        patch.object(mod, "command_result", side_effect=fake_command_result),
                        patch.object(mod, "load_asset_module", side_effect=patched_load),
                        patch.object(mod.os, "geteuid", return_value=0),
                        patch.object(mod.os, "open", side_effect=fake_open),
                        patch.object(Path, "stat", fake_stat),
                        patch.dict(os.environ, {"PKEXEC_UID": str(me.pw_uid)}, clear=False),
                        patch.object(sys, "dont_write_bytecode", False),
                        patch.object(sys, "argv", ["monitorize-flatpak-host-setup", "--assets-dir", str(assets), *argv]),
                        redirect_stdout(buf),
                    ):
                        stack.enter_context(override)
                    rc = mod.main()
                return rc, buf.getvalue()

            rc, out = run_helper(["--install-boot-support"])
            self.assertEqual(rc, 0, out)
            self.assertEqual(json.loads(out)["desktop_backend"], "compositor")
            rc, out = run_helper(["--install-boot-support", "--boot-backend", "vkms"])
            self.assertEqual(rc, 0, out)
            self.assertEqual(json.loads(out)["desktop_backend"], "vkms")
            req_id = "0123456789abcdef0123456789abcdef"
            rc, out = run_helper(["--input", "--firewall", "--firewall-zone", "FedoraWorkstation", "--kms-bridge", "--request-id", req_id])
            self.assertEqual(rc, 0, out)
            parsed = system_setup.parse_system_setup_result(rc, out, "", expected_request_id=req_id)
            self.assertTrue(parsed["success"])
            self.assertEqual(set(parsed["actions"].keys()), {"input", "firewall", "kms_bridge"})
            self.assertEqual((libexec1 / "monitorize-kms-bridge").read_bytes(), bridge_bytes)
            self.assertFalse(stale_bin.exists())
            self.assertFalse(stale_sha.exists())
            self.assertEqual(granted_caps, [libexec1 / "monitorize-kms-bridge.staged"])
            self.assertEqual(granted_acls, [(libexec1 / "monitorize-kms-bridge.staged", me.pw_uid)])
            receipt = setup_state.validate_receipt(json.loads((receipt_dir / f"{me.pw_uid}.json").read_text(encoding="utf-8")), me.pw_uid)
            self.assertEqual(receipt["phase"], "finished")
            self.assertEqual(receipt["request_id"], req_id)

            rc, out = run_helper(["--recover-networkmanager"])
            self.assertEqual(rc, 0, out)
            self.assertEqual(json.loads(out), {"success": True, "message": "NetworkManager is active."})

            # UFW-active path writes profile and verifies rule
            firewall_mode["mode"] = "ufw"
            rc, out = run_helper(["--firewall", "--request-id", "c" * 32])
            self.assertEqual(rc, 0, out)
            self.assertTrue((etc_ufw / "monitorize").is_file())
            self.assertIn("ufw", json.loads(out)["message"].lower())

            # Checksum mismatch fails cleanly
            (assets / "monitorize-kms-bridge.sha256").write_text("0" * 64 + "  monitorize-kms-bridge\n", encoding="utf-8")
            rc, out = run_helper(["--kms-bridge", "--request-id", "d" * 32])
            self.assertEqual(rc, 1)
            self.assertIn("checksum verification failed", json.loads(out)["message"].lower())

            # --remove-kms-bridge removes installed bridge and is idempotent when absent
            rc, out = run_helper(["--remove-kms-bridge"])
            self.assertEqual(rc, 0)
            self.assertFalse((libexec1 / "monitorize-kms-bridge").exists())
            rc, out = run_helper(["--remove-kms-bridge"])
            self.assertEqual(rc, 0)
            self.assertIn("not installed", json.loads(out)["message"].lower())

    def test_client_display_runtime_launch_injects_kms_bridge_env_in_flatpak(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop import client_display_runtime, streaming_controller
        from monitorize.desktop.client_display_runtime import ClientDisplayRuntime, ClientSlot

        _ = QCoreApplication.instance() or QCoreApplication([])
        bridge_path = "/usr/local/libexec/monitorize/monitorize-kms-bridge"

        with tempfile.TemporaryDirectory() as tmp:
            runtime = ClientDisplayRuntime(runtime_dir=tmp)
            started_calls: list[dict] = []

            def fake_start_sunshine(instance=1, extra_environment=None, **_kwargs):
                started_calls.append(dict(extra_environment or {}))
                return True, "started"

            for label, cfg, expect_bridge in (
                (
                    "explicit_kms",
                    {"de": "kde", "virtual_display_creator": "vkms", "capture": "kms", "display_behavior": "extend"},
                    True,
                ),
                (
                    "auto_vkms_gnome_with_bridge",
                    {"de": "gnome", "virtual_display_creator": "vkms", "capture": "auto", "display_behavior": "extend"},
                    True,
                ),
                (
                    "portal_no_bridge",
                    {"de": "kde", "virtual_display_creator": "native", "capture": "portal", "display_behavior": "extend"},
                    False,
                ),
            ):
                with self.subTest(case=label):
                    started_calls.clear()
                    slot = ClientSlot(1, cfg)
                    vkms_client = MagicMock()
                    with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}, clear=False) as env_patch:
                        env_patch.pop("MONITORIZE_KMS_BRIDGE_CMD", None)
                        with patch.object(client_display_runtime.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info" or os.path.exists(p)), \
                             patch.object(streaming_controller.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info" or os.path.exists(p)), \
                             patch.object(streaming_controller, "find_flatpak_kms_bridge", return_value=bridge_path), \
                             patch.object(sunshine_service, "find_flatpak_kms_bridge", return_value=bridge_path), \
                             patch.object(sunshine_service, "get_sunshine_kms_setup_error", return_value=""), \
                             patch("monitorize.platform.monitorize_vkms_dbus.MonitorizeVkmsClient", return_value=vkms_client), \
                             patch.object(client_display_runtime, "supports_control_protocol", return_value=True), \
                             patch.object(runtime, "_claim_instance", return_value=True), \
                             patch.object(runtime, "_gpu", return_value=("", {})), \
                             patch.object(client_display_runtime, "sync_sunshine_stream_config", return_value=(True, "ok")), \
                             patch.object(client_display_runtime, "save_sunshine_config", return_value=(True, "ok")), \
                             patch.object(runtime, "_mark_log_start"), \
                             patch.object(runtime, "_startup_complete"), \
                             patch.object(client_display_runtime, "start_sunshine", side_effect=fake_start_sunshine):
                            ok = runtime._launch(slot)
                    self.assertTrue(ok, slot.error)
                    self.assertEqual(len(started_calls), 1)
                    if expect_bridge:
                        self.assertEqual(started_calls[0].get("MONITORIZE_KMS_BRIDGE_CMD"), bridge_path)
                    else:
                        self.assertNotIn("MONITORIZE_KMS_BRIDGE_CMD", started_calls[0])

    def test_setup_state_flatpak_receipt_reader_rejects_symlinks_and_directories(self):
        real_run = subprocess.run

        def run_as_host(cmd, **kwargs):
            # Strip ['flatpak-spawn', '--host', '--directory=/'] and run the embedded probe directly.
            return real_run(cmd[3:], **kwargs)

        uid = os.getuid()
        safe_base = Path.home() / ".cache"
        safe_base.mkdir(parents=True, exist_ok=True)
        # Ensure all ancestors of test directory pass 0o022 check when possible.
        with tempfile.TemporaryDirectory(dir=safe_base) as tmp:
            receipt_dir = Path(tmp) / "receipts"
            receipt_dir.mkdir(mode=0o755)
            # Check if ancestors are group/world writable (e.g. sandboxed /tmp HOME); skip only the valid-read assertion if so.
            ancestors_safe = all(
                not (p.lstat().st_mode & 0o022) and p.lstat().st_uid in (0, uid)
                for p in (receipt_dir, *receipt_dir.parents)
            )
            if not ancestors_safe:
                self.skipTest("Test HOME ancestors are group/world-writable in this environment")

            with patch.object(setup_state.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
                 patch.object(setup_state.subprocess, "run", side_effect=run_as_host):
                # Missing receipt -> None
                self.assertIsNone(setup_state._read_host_receipt_flatpak(uid, directory=receipt_dir, owner_uid=uid))

                # Symlink receipt -> ValueError (not silently None!)
                target = receipt_dir / "real.json"
                target.write_text("{}", encoding="utf-8")
                os.chmod(target, 0o644)
                link = receipt_dir / f"{uid}.json"
                link.symlink_to(target)
                with self.assertRaises(ValueError):
                    setup_state._read_host_receipt_flatpak(uid, directory=receipt_dir, owner_uid=uid)
                link.unlink()

                # Directory at receipt path -> ValueError
                link.mkdir(mode=0o755)
                with self.assertRaises(ValueError):
                    setup_state._read_host_receipt_flatpak(uid, directory=receipt_dir, owner_uid=uid)
                link.rmdir()

                # Valid receipt -> parsed and validated
                receipt = setup_state.new_receipt(uid, ["kms_bridge"], "a" * 32)
                receipt["actions"]["kms_bridge"] = {"state": "succeeded", "success": True, "message": "Installed."}
                receipt["phase"] = "finished"
                link.write_text(json.dumps(receipt), encoding="utf-8")
                os.chmod(link, 0o644)
                loaded = setup_state._read_host_receipt_flatpak(uid, directory=receipt_dir, owner_uid=uid)
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["request_id"], "a" * 32)

    def test_system_setup_status_exposes_kms_bridge_code_for_outdated_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_file = os.path.join(tmp, "monitorize.ini")
            from monitorize.config import settings as config_settings

            outdated = {
                "binary": "/usr/local/libexec/monitorize/monitorize-kms-bridge",
                "code": "outdated_bridge",
                "ready": False,
                "message": "The host monitorize-kms-bridge helper does not match this Flatpak version. Re-authorize KMS bridge setup to update it.",
            }
            with patch.object(config_settings, "CONFIG_FILE", config_file), \
                 patch.object(system_setup, "_is_flatpak", return_value=True), \
                 patch.object(system_setup, "setup_helper_command", return_value=(["flatpak-spawn"], None)), \
                 patch.object(system_setup, "_input_status", return_value={
                     "input_ready": True,
                     "input_configured": True,
                     "logout_required": False,
                     "input_message": "Ready.",
                 }), \
                 patch.object(setup_state, "read_receipt", return_value=None), \
                 patch.object(sunshine_service, "get_flatpak_kms_bridge_status", return_value=outdated):
                status = system_setup.get_system_setup_status()
            self.assertTrue(status["is_flatpak"])
            self.assertFalse(status["kms_bridge_ready"])
            self.assertEqual(status["kms_bridge_code"], "outdated_bridge")
            self.assertIn("does not match", status["kms_bridge_message"])


class NvidiaMismatchDiagnosticTests(unittest.TestCase):
    def test_native_nvml_driver_mismatch_message(self):
        from monitorize.platform import gpu_discovery

        with patch("os.path.isfile", return_value=False), \
             patch.object(gpu_discovery, "_run", return_value="Failed to initialize NVML: Driver/library version mismatch\nNVML library version: 620.85\n"):
            message = gpu_discovery.diagnose_nvidia_encoder_failure("NVIDIA", "MONITORIZE_CODEC_PROBE_FAILED")
        self.assertIn("driver/library version mismatch", message.lower())
        self.assertIn("reboot", message.lower())

    def test_flatpak_nvml_driver_mismatch_mentions_flatpak_update(self):
        from monitorize.platform import gpu_discovery

        with patch("os.path.isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch("shutil.which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(gpu_discovery, "_run", return_value="Failed to initialize NVML: Driver/library version mismatch\n"):
            message = gpu_discovery.diagnose_nvidia_encoder_failure("NVIDIA", "MONITORIZE_CODEC_PROBE_FAILED")
        self.assertIn("driver/library version mismatch", message.lower())
        self.assertIn("flatpak update", message.lower())

    def test_flatpak_gl_extension_version_mismatch_detected(self):
        from monitorize.platform import gpu_discovery

        with patch("os.path.isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch("shutil.which", return_value="/usr/bin/flatpak-spawn"), \
             patch.object(gpu_discovery, "_run", return_value="620.85.02\n"), \
             patch.object(gpu_discovery, "_flatpak_nvidia_encode_versions", return_value=["620.73.04"]):
            message = gpu_discovery.diagnose_nvidia_encoder_failure("NVIDIA", "MONITORIZE_CODEC_PROBE_FAILED")
        self.assertIn("620.85.02", message)
        self.assertIn("620.73.04", message)
        self.assertIn("flatpak update", message.lower())

    def test_client_display_runtime_surfaces_nvidia_mismatch(self):
        from types import SimpleNamespace
        from monitorize.desktop.client_display_runtime import ClientDisplayRuntime
        from monitorize.platform import gpu_discovery

        runtime = ClientDisplayRuntime.__new__(ClientDisplayRuntime)
        slot = SimpleNamespace(
            instance=1,
            manual=False,
            log_offset=0,
            log_identity=(),
            permanent_failure=False,
            config={"encoder": "NVIDIA", "codec": "AV1"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "sunshine.log").write_text(
                "Error: [h264_nvenc] OpenEncodeSessionEx failed: unsupported device (2)\n"
                "Fatal: MONITORIZE_CODEC_PROBE_FAILED: selected encoder/codec unavailable\n",
                encoding="utf-8",
            )
            with patch("monitorize.desktop.client_display_runtime.get_sunshine_config_dir", return_value=tmp), \
                 patch.object(gpu_discovery, "diagnose_nvidia_encoder_failure", return_value="NVIDIA driver/library version mismatch detected."):
                state, message = runtime._startup_status(slot)
        self.assertEqual(state, "failed")
        self.assertTrue(slot.permanent_failure)
        self.assertIn("driver/library version mismatch", message.lower())

    def test_kde_extend_reenables_physical_display_after_stale_kwin_virtual_only(self):
        from monitorize.desktop.remote_layout import RemoteLayout
        from monitorize.platform.session_layout import KdeLayout

        class FakeKdeBackend:
            def __init__(self, outs):
                self._outs = outs
                self.applied = []

            def outputs(self):
                return self._outs

            active = staticmethod(KdeLayout.active)

            def apply(self, settings):
                self.applied.append(list(settings))

        # Stale KWin config disabled eDP-1 when Virtual-1 hotplugged in Extend mode.
        stale = FakeKdeBackend([
            {"name": "eDP-1", "connected": True, "enabled": False, "priority": 2},
            {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 1},
        ])
        with patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}):
            layout = RemoteLayout(backend=stale)
            layout.update("extend", True, "Virtual-1")
            # Second poll with same target does not spam kscreen-doctor.
            layout.update("extend", True, "Virtual-1")
        self.assertEqual(
            stale.applied,
            [["output.eDP-1.enable", "output.eDP-1.priority.1", "output.Virtual-1.priority.2"]],
        )

        # Healthy Extend (eDP-1 already enabled) makes no layout changes.
        healthy = FakeKdeBackend([
            {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1},
            {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2},
        ])
        with patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}):
            layout = RemoteLayout(backend=healthy)
            layout.update("extend", True, "Virtual-1")
        self.assertEqual(healthy.applied, [])

    def test_backend_coerces_unsupported_imported_display_behavior_in_flatpak(self):
        from PyQt6.QtGui import QGuiApplication
        from monitorize.desktop.backend import MonitorizeBackend

        _app = QGuiApplication.instance() or QGuiApplication([])
        with patch("os.path.isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch("monitorize.desktop.backend.load_general_settings", return_value={
                 "minimize_to_tray": True,
                 "sunshine_web_settings_enabled": False,
                 "client_listen_on_open": False,
                 "client_restart_on_crash": False,
                 "streaming_backend": "sunshine",
                 "display_behavior": "virtual_only",
                 "theme_mode": "system",
                 "use_system_accent": False,
             }):
            backend = MonitorizeBackend("kde")
            try:
                self.assertEqual(backend.configuration_state.applied["display_behavior"], "extend")
                self.assertEqual(backend.configuration_state.draft["display_behavior"], "extend")
            finally:
                backend.close()

    def test_flatpak_claim_instance_ignores_stale_pid2_lockfile(self):
        import uuid
        from PyQt6.QtCore import QCoreApplication
        from PyQt6.QtNetwork import QLocalServer
        from monitorize.desktop import main_window as module

        app = QCoreApplication.instance() or QCoreApplication([])
        name = "monitorize-" + uuid.uuid4().hex[:8]
        with tempfile.TemporaryDirectory() as d:
            app_runtime = Path(d, "app", "com.vinnavan.monitorize")
            app_runtime.mkdir(parents=True)
            info = Path(d, ".flatpak-info")
            info.touch()
            # Simulate a stale QLockFile left behind by a previous Flatpak PID 2 crash.
            Path(app_runtime, "monitorize-app.lock").write_text("2\npython3.13\nhost\n", encoding="utf-8")
            with patch("monitorize.desktop.flatpak_runtime.FLATPAK_INFO", info), \
                 patch.object(module, "INSTANCE_SERVER", name), \
                 patch.object(module.QStandardPaths, "writableLocation", return_value=d), \
                 patch.object(module.app_log, "write"):
                server, lock = module._claim_instance(app, b"show")
                try:
                    self.assertIsNotNone(server)
                    self.assertIsNotNone(lock)
                    self.assertEqual(server.fullServerName(), str(app_runtime / name))
                    # While held, a second launch is still blocked.
                    second, other = module._claim_instance(app, b"show")
                    self.assertIsNone(second)
                    self.assertIsNone(other)
                finally:
                    if server is not None:
                        server.close()
                        server.deleteLater()
                    if lock is not None:
                        lock.unlock()
                    QLocalServer.removeServer(str(app_runtime / name))

    def test_client_display_runtime_start_slot_allowed_in_flatpak_and_kde_vkms_auto_kms(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop.client_display_runtime import ClientDisplayRuntime
        from monitorize.desktop.streaming_controller import _sunshine_capture_method

        _app = QCoreApplication.instance() or QCoreApplication([])
        self.assertEqual(
            _sunshine_capture_method("kde", vkms=True, flatpak=True, kms_bridge_ready=True),
            "kms",
        )
        self.assertEqual(
            _sunshine_capture_method("kde", vkms=True, flatpak=True, kms_bridge_ready=False),
            "portal",
        )
        self.assertEqual(
            _sunshine_capture_method("kde", vkms=True, flatpak=False),
            "kwin",
        )

        with tempfile.TemporaryDirectory() as tmp:
            runtime = ClientDisplayRuntime(runtime_dir=tmp)
            try:
                with patch("os.path.isfile", side_effect=lambda p: p == "/.flatpak-info"), \
                     patch("monitorize.desktop.client_display_runtime.supports_control_protocol", return_value=True), \
                     patch.object(runtime, "_claim_instance", return_value=True), \
                     patch.object(runtime, "_check_capture_setup", return_value=True), \
                     patch.object(runtime, "_launch", return_value=True):
                    ok = runtime.start_slot(1, {
                        "de": "kde",
                        "virtual_display_creator": "native",
                        "display_behavior": "extend",
                        "capture": "auto",
                    })
                self.assertTrue(ok, runtime.error)
            finally:
                runtime.stop()

    def test_vkms_backend_reenables_physical_display_before_remove_and_retries_last_active(self):
        import io
        from contextlib import redirect_stdout
        from monitorize.platform import session_layout, vkms_backend

        calls = []

        class FakeVkmsClient:
            def require_ready(self):
                pass

            def require_managed_backend(self, _de):
                pass

            def create_display(self, width, height, fps, **_kwargs):
                return {
                    "created": True,
                    "name": "Virtual-1",
                    "width": width,
                    "height": height,
                    "fps": fps,
                    "generation": "gen1",
                    "card": "card2",
                }

            def remove_display(self, slot, gen):
                calls.append(("remove", slot, gen))
                if len([c for c in calls if c[0] == "remove"]) == 1:
                    raise RuntimeError("VKMS helper error: Refusing to disable the last active KWin output")
                return {"success": True}

            def close(self):
                pass

        def fake_ensure(_backend, names, *, wait_seconds=0.0):
            calls.append(("ensure_physical", tuple(names), wait_seconds))
            return True

        buf = io.StringIO()
        with patch.object(vkms_backend, "MonitorizeVkmsClient", return_value=FakeVkmsClient()), \
             patch.object(session_layout, "ensure_kde_extend_physical_enabled", side_effect=fake_ensure), \
             patch.object(vkms_backend.select, "select", return_value=([vkms_backend.sys.stdin], [], [])), \
             patch.object(vkms_backend.sys, "stdin", io.StringIO("quit\n")), \
             patch.dict(os.environ, {"MONITORIZE_DISPLAY_BEHAVIOR": "extend", "XDG_SESSION_TYPE": "wayland"}), \
             redirect_stdout(buf):
            rc = vkms_backend.run_vkms_headless("primary", 1920, 1200, 60.0, "kde")
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn(("ensure_physical", ("Virtual-1",), 1.0), calls)
        self.assertIn(("ensure_physical", ("Virtual-1",), 1.5), calls)
        self.assertEqual(len([c for c in calls if c[0] == "remove"]), 2)
        self.assertIn('"cleanup_complete": true', buf.getvalue())

    def test_ensure_kde_extend_restores_primary_priority_when_virtual_stole_priority_one(self):
        from monitorize.platform.session_layout import ensure_kde_extend_physical_enabled

        class FakeBackend:
            def __init__(self, states):
                self._states = list(states)
                self.applied = []

            def outputs(self):
                return self._states.pop(0) if len(self._states) > 1 else self._states[0]

            def apply(self, commands):
                self.applied.append(list(commands))

            @staticmethod
            def active(output):
                return output.get("connected") is True and output.get("enabled") is True

        # Case 1: Physical enabled as secondary (priority 2), virtual took primary (priority 1)
        backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 2},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 1},
            ],
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2},
            ],
        ])
        changed = ensure_kde_extend_physical_enabled(backend, ["Virtual-1"], wait_seconds=0.5)
        self.assertTrue(changed)
        self.assertEqual(backend.applied, [["output.eDP-1.priority.1", "output.Virtual-1.priority.2"]])

        # Case 2: Duplicate priority 1 on both outputs
        dup_backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 1},
            ],
        ])
        self.assertTrue(ensure_kde_extend_physical_enabled(dup_backend, ["Virtual-1"]))
        self.assertEqual(dup_backend.applied, [["output.eDP-1.priority.1", "output.Virtual-1.priority.2"]])

        # Case 3: Physical already primary (priority 1), virtual secondary (priority 2) -> no-op
        healthy_backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2},
            ],
        ])
        self.assertFalse(ensure_kde_extend_physical_enabled(healthy_backend, ["Virtual-1"]))
        self.assertEqual(healthy_backend.applied, [])

        # Case 4: Enabling disabled physical display initially leaves virtual at priority 1 -> re-applies priority
        delayed_backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": False, "priority": 2},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 1},
            ],
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 2},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 1},
            ],
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2},
            ],
        ])
        self.assertTrue(ensure_kde_extend_physical_enabled(delayed_backend, ["Virtual-1"], wait_seconds=0.5))
        self.assertEqual(
            delayed_backend.applied,
            [
                ["output.eDP-1.enable", "output.eDP-1.priority.1", "output.Virtual-1.priority.2"],
                ["output.eDP-1.priority.1", "output.Virtual-1.priority.2"],
            ],
        )

    def test_portal_topology_repair_restores_physical_primary_priority(self):
        from monitorize.platform import kde_virtual_monitor

        physical = {
            "id": 1, "name": "eDP-1", "connected": True, "enabled": True, "priority": 2,
            "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600}, "scale": 1.75,
            "replicationSource": 0, "uuid": "uuid-1",
        }
        portal = {
            "id": 8, "name": "Virtual-virtual-xdp-kde-monitorize", "connected": True, "enabled": True, "priority": 1,
            "pos": {"x": 1463, "y": 0}, "size": {"width": 1920, "height": 1080}, "scale": 1,
            "replicationSource": 0, "uuid": "uuid-8",
        }
        repaired_portal = dict(portal, priority=2)
        with patch.object(kde_virtual_monitor, "_run_kscreen", return_value="") as run_kscreen, \
             patch.object(kde_virtual_monitor, "kde_outputs", return_value=[dict(physical, priority=1), repaired_portal]):
            ok, _details, _msg = kde_virtual_monitor.repair_kde_extended_topology(
                portal, [physical, portal], attempts=1, delay=0
            )
        self.assertTrue(ok)
        run_kscreen.assert_called_once_with(
            "output.8.mirror.none",
            "output.1.priority.1",
            "output.8.priority.2",
        )

    def test_load_display_behavior_explains_flatpak_extend_only(self):
        from monitorize.desktop.backend import MonitorizeBackend
        from monitorize.platform import session_layout

        dummy = type(
            "DummyBackend",
            (),
            {
                "streaming": type("S", (), {"de": "kde"})(),
                "configuration_state": type("C", (), {"draft": {"display_behavior": "extend"}})(),
            },
        )()
        session_layout._reset_flatpak_host_layout_cache()
        try:
            with patch("os.path.isfile", side_effect=lambda p: p == "/.flatpak-info"), \
                 patch.object(session_layout.shutil, "which", return_value=None):
                result = MonitorizeBackend.loadDisplayBehavior(dummy)
        finally:
            session_layout._reset_flatpak_host_layout_cache()
        self.assertEqual(result["modes"], ["extend"])
        self.assertFalse(result["supported"])
        self.assertIn("host display layout recovery", result["reason"])


class FlatpakHostGuardianTests(unittest.TestCase):
    def setUp(self):
        from monitorize.platform import session_layout
        session_layout._reset_flatpak_host_layout_cache()
        self.addCleanup(session_layout._reset_flatpak_host_layout_cache)

    def test_flatpak_layout_modes_enable_all_supported_desktops_when_host_probe_succeeds(self):
        from monitorize.platform import session_layout

        base_caps = {
            "python3": True,
            "kscreen-doctor": True,
            "hyprctl": True,
            "niri": True,
            "xrandr": True,
            "gdbus": True,
            "busctl": True,
            "dbus_py": False,
            "xdg_session_type": "wayland",
            "xdg_session_id": "3",
            "wayland_display": "wayland-1",
            "display": ":0",
            "niri_socket": "/run/user/1000/niri.sock",
            "hyprland_sig": "sig",
        }
        with patch("os.path.isfile", side_effect=lambda p: p == "/.flatpak-info"), \
             patch.object(session_layout, "flatpak_host_layout_capabilities", return_value=base_caps):
            with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}, clear=True):
                self.assertEqual(session_layout.layout_modes("kde"), ("extend", "primary", "virtual_only"))
                self.assertEqual(session_layout.layout_modes("gnome"), ("extend", "primary", "virtual_only"))
                self.assertEqual(session_layout.layout_modes("hyprland"), ("extend", "primary", "virtual_only"))
                self.assertEqual(session_layout.layout_modes("niri"), ("extend", "virtual_only"))
            with patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}, clear=True):
                self.assertEqual(session_layout.layout_modes("x11"), ("extend", "virtual_only"))

    def test_gdbus_gvariant_parser_and_adapter_handle_mutter_display_config(self):
        from monitorize.platform.gnome_layout import GnomeLayout, _GdbusDisplayConfig, _parse_gvariant_text

        state_text = (
            "(uint32 7, "
            "[(('eDP-1', 'BOE', 'Panel', '1'), "
            "[('2560x1600@60', 2560, 1600, 60.0, 1.0, [1.0, 1.25], {'is-current': <true>, 'is-preferred': <true>})], "
            "{'width-mm': <int32 344>, 'height-mm': <int32 215>}), "
            "(('Virtual-1', 'VKMS', 'Virt', '2'), "
            "[('1920x1080@60', 1920, 1080, 60.0, 1.0, [1.0], {'is-current': <true>, 'is-preferred': <true>})], @a{sv} {})], "
            "[(0, 0, 1.25, uint32 0, true, [('eDP-1', 'BOE', 'Panel', '1')], @a{sv} {}), "
            "(2048, 0, 1.0, uint32 0, false, [('Virtual-1', 'VKMS', 'Virt', '2')], @a{sv} {})], "
            "{'layout-mode': <uint32 1>, 'supports-changing-layout-mode': <true>})"
        )
        parsed = _parse_gvariant_text(state_text)
        self.assertEqual(parsed[0], 7)
        self.assertEqual(parsed[1][0][0][0], "eDP-1")
        self.assertEqual(parsed[3]["layout-mode"], 1)

        calls = []
        state_holder = [state_text]

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            method = cmd[cmd.index("--method") + 1]
            if method.endswith(".GetCurrentState"):
                return subprocess.CompletedProcess(cmd, 0, state_holder[0] + "\n", "")
            if method.endswith(".Get"):
                return subprocess.CompletedProcess(cmd, 0, "(<true>,)\n", "")
            if method.endswith(".ApplyMonitorsConfig"):
                # Simulate Virtual-1 becoming primary and eDP-1 disabled
                state_holder[0] = (
                    "(uint32 8, "
                    "[(('eDP-1', 'BOE', 'Panel', '1'), "
                    "[('2560x1600@60', 2560, 1600, 60.0, 1.0, [1.0, 1.25], {'is-current': <true>, 'is-preferred': <true>})], "
                    "{'width-mm': <int32 344>, 'height-mm': <int32 215>}), "
                    "(('Virtual-1', 'VKMS', 'Virt', '2'), "
                    "[('1920x1080@60', 1920, 1080, 60.0, 1.0, [1.0], {'is-current': <true>, 'is-preferred': <true>})], @a{sv} {})], "
                    "[(0, 0, 1.0, uint32 0, true, [('Virtual-1', 'VKMS', 'Virt', '2')], @a{sv} {})], "
                    "{'layout-mode': <uint32 1>, 'supports-changing-layout-mode': <true>})"
                )
                return subprocess.CompletedProcess(cmd, 0, "()\n", "")
            raise AssertionError(f"Unexpected gdbus call: {cmd}")

        with patch("monitorize.platform.gnome_layout.subprocess.run", side_effect=fake_run):
            layout = GnomeLayout(_GdbusDisplayConfig())
            outputs = layout.outputs()
            snap = layout.snapshot(outputs, ("Virtual-1",))
            layout.policy("virtual_only", snap, {1: "Virtual-1"})
        apply_calls = [c for c in calls if c[c.index("--method") + 1].endswith(".ApplyMonitorsConfig")]
        self.assertEqual(len(apply_calls), 1)
        self.assertIn("'Virtual-1'", " ".join(apply_calls[0]))

    def test_stage_host_guardian_runtime_copies_stdlib_modules_with_private_permissions(self):
        import stat
        from monitorize.streaming.recovery_guardian import HOST_GUARDIAN_MODULES, stage_host_guardian_runtime

        with tempfile.TemporaryDirectory() as tmp:
            staged = stage_host_guardian_runtime(tmp)
            self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o700)
            for subdir, filename in HOST_GUARDIAN_MODULES:
                target = staged / "monitorize" / subdir / filename
                self.assertTrue(target.is_file(), f"Missing staged module: {target}")
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            # Idempotent second pass
            self.assertEqual(stage_host_guardian_runtime(tmp), staged)

    def test_host_guardian_restores_physical_display_and_cleans_vkms_on_watch_socket_eof(self):
        import asyncio
        import threading
        import time
        from monitorize.platform.session_layout import LayoutTransaction
        from monitorize.streaming.recovery_guardian import Guardian, _frame

        events = []

        class FakeKdeBackend:
            def __init__(self):
                self.state = [
                    {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1, "pos": {"x": 0, "y": 0}},
                ]

            def outputs(self):
                return [dict(o) for o in self.state]

            @staticmethod
            def active(output):
                return output.get("connected") is True and output.get("enabled") is True

            def policy(self, mode, snapshot, targets):
                events.append(("policy", mode, dict(targets)))
                for o in self.state:
                    if o["name"] == "eDP-1":
                        o["enabled"] = False
                        o["priority"] = 2
                    elif o["name"] in targets.values():
                        o["priority"] = 1

            def restore(self, snapshot, owned):
                events.append(("restore", list(owned)))
                for o in self.state:
                    if o["name"] == "eDP-1":
                        o["enabled"] = True
                        o["priority"] = 1
                    elif o["name"] in owned:
                        o["priority"] = 2

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="mhg-") as tmp:
            sock_path = os.path.join(tmp, "s")
            journal_path = Path(tmp) / "journal.json"
            token = "test-host-token"
            backend = FakeKdeBackend()
            tx = LayoutTransaction(backend, journal_path, "virtual_only")
            guardian = Guardian(sock_path, token, "virtual_only", 0, tx, watch_mode=True)

            def fake_destroy_vkms(vkms_slot, vkms_gen):
                events.append(("destroy_vkms", vkms_slot, vkms_gen))
                return True

            def run_server():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(guardian.run())
                finally:
                    loop.close()

            with patch("monitorize.streaming.recovery_guardian._destroy_host_vkms_display", side_effect=fake_destroy_vkms):
                thread = threading.Thread(target=run_server, daemon=True)
                thread.start()
                deadline = time.monotonic() + 3
                while not os.path.exists(sock_path) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(os.path.exists(sock_path))

                def send(op, **kwargs):
                    with socket.socket(socket.AF_UNIX) as s:
                        s.settimeout(5)
                        s.connect(sock_path)
                        s.sendall(_frame(dict(token=token, operation=op, **kwargs)))
                        return json.loads(s.recv(4096))

                watch_sock = socket.socket(socket.AF_UNIX)
                watch_sock.settimeout(5)
                watch_sock.connect(sock_path)
                watch_sock.sendall(_frame(dict(token=token, operation="watch")))
                self.assertTrue(json.loads(watch_sock.recv(4096))["ok"])

                self.assertTrue(send("reserve", slot=1)["ok"])
                backend.state.append({"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2, "pos": {"x": 1463, "y": 0}})
                self.assertTrue(send("ready", slot=1, name="Virtual-1", vkms_slot="mon1", vkms_generation="gen-crash")["ok"])
                self.assertTrue(send("stream", slot=1, active=True)["ok"])
                self.assertFalse(backend.state[0]["enabled"])
                self.assertTrue(journal_path.exists())

                # Simulate hard SIGKILL / flatpak kill: watch socket closes abruptly!
                watch_sock.close()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "Host guardian did not exit after watch EOF recovery")

        self.assertTrue(backend.state[0]["enabled"])
        self.assertEqual(backend.state[0]["priority"], 1)
        self.assertFalse(journal_path.exists())
        # Verify restore ran BEFORE VKMS display destruction
        restore_idx = next(i for i, e in enumerate(events) if e[0] == "restore")
        destroy_idx = next(i for i, e in enumerate(events) if e[0] == "destroy_vkms")
        self.assertLess(restore_idx, destroy_idx)
        self.assertIn(("destroy_vkms", "mon1", "gen-crash"), events)

    def test_kde_extend_guard_repairs_partial_overlap_and_mirroring(self):
        from monitorize.platform.session_layout import ensure_kde_extend_physical_enabled

        class FakeBackend:
            def __init__(self, states):
                self._states = list(states)
                self._idx = 0
                self.applied = []

            def outputs(self):
                state = self._states[min(self._idx, len(self._states) - 1)]
                self._idx += 1
                return [dict(item) for item in state]

            def apply(self, settings):
                self.applied.append(list(settings))

            @staticmethod
            def active(output):
                return bool(output.get("connected")) and bool(output.get("enabled"))

        # Exact kwinoutputconfig.json bug: eDP-1 at (0,0) 1463x915, Virtual-1 at (0,229) 1920x1200.
        # Priorities are already 1 and 2, yet Virtual-1 overlaps eDP-1 so it visually mirrors!
        overlap_backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1,
                 "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
                 "scale": 1.75, "rotation": 1, "replicationSource": 0},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2,
                 "pos": {"x": 0, "y": 229}, "size": {"width": 1920, "height": 1200},
                 "scale": 1.0, "rotation": 1, "replicationSource": 0},
            ],
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1,
                 "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
                 "scale": 1.75, "rotation": 1, "replicationSource": 0},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2,
                 "pos": {"x": 1463, "y": 0}, "size": {"width": 1920, "height": 1200},
                 "scale": 1.0, "rotation": 1, "replicationSource": 0},
            ],
        ])
        self.assertTrue(ensure_kde_extend_physical_enabled(overlap_backend, ["Virtual-1"], wait_seconds=0.5))
        self.assertEqual(overlap_backend.applied, [["output.Virtual-1.position.1463,0"]])

        # Explicit replicationSource mirroring even when positioned separately
        mirror_backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1,
                 "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
                 "scale": 1.75, "rotation": 1, "replicationSource": 0},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2,
                 "pos": {"x": 1463, "y": 0}, "size": {"width": 1920, "height": 1200},
                 "scale": 1.0, "rotation": 1, "replicationSource": 1},
            ],
        ])
        self.assertTrue(ensure_kde_extend_physical_enabled(mirror_backend, ["Virtual-1"]))
        self.assertEqual(
            mirror_backend.applied,
            [["output.Virtual-1.mirror.none", "output.Virtual-1.position.1463,0"]],
        )

        # Already clean extended layout -> no-op
        clean_backend = FakeBackend([
            [
                {"name": "eDP-1", "connected": True, "enabled": True, "priority": 1,
                 "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
                 "scale": 1.75, "rotation": 1, "replicationSource": 0},
                {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2,
                 "pos": {"x": 1463, "y": 0}, "size": {"width": 1920, "height": 1200},
                 "scale": 1.0, "rotation": 1, "replicationSource": 0},
            ],
        ])
        self.assertFalse(ensure_kde_extend_physical_enabled(clean_backend, ["Virtual-1"]))
        self.assertEqual(clean_backend.applied, [])

    def test_kde_extend_guard_handles_dual_virtual_and_rotated_physical(self):
        from monitorize.platform.session_layout import ensure_kde_extend_physical_enabled

        class FakeBackend:
            def __init__(self, state):
                self._state = state
                self.applied = []

            def outputs(self):
                return [dict(item) for item in self._state]

            def apply(self, settings):
                self.applied.append(list(settings))

            @staticmethod
            def active(output):
                return bool(output.get("connected")) and bool(output.get("enabled"))

        # Rotated 90-deg physical (2560x1600 unrotated mode -> 1600x2560 @ scale 2.0 = 800x1280)
        # plus two virtual outputs overlapping it and each other
        backend = FakeBackend([
            {"name": "DP-1", "connected": True, "enabled": True, "priority": 1,
             "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
             "currentModeId": "1", "modes": [{"id": "1", "size": {"width": 2560, "height": 1600}}],
             "scale": 2.0, "rotation": 2, "replicationSource": 0},
            {"name": "Virtual-1", "connected": True, "enabled": True, "priority": 2,
             "pos": {"x": 0, "y": 100}, "size": {"width": 1920, "height": 1080},
             "scale": 1.0, "rotation": 1, "replicationSource": 0},
            {"name": "Virtual-2", "connected": True, "enabled": True, "priority": 3,
             "pos": {"x": 800, "y": 0}, "size": {"width": 1280, "height": 720},
             "scale": 1.0, "rotation": 1, "replicationSource": 0},
        ])
        self.assertTrue(ensure_kde_extend_physical_enabled(backend, ["Virtual-1", "Virtual-2"]))
        self.assertEqual(
            backend.applied,
            [["output.Virtual-1.position.800,0", "output.Virtual-2.position.2720,0"]],
        )

    def test_kde_layout_restore_and_primary_prevent_overlap_poisoning(self):
        from monitorize.platform.session_layout import KdeLayout, output_identity

        class RecordingKde(KdeLayout):
            def __init__(self, state):
                self.state = state
                self.applied = []

            def outputs(self):
                return [dict(item) for item in self.state]

            def apply(self, settings):
                self.applied.append(list(settings))
                by_name = {o["name"]: o for o in self.state}
                for cmd in settings:
                    parts = cmd.split(".")
                    out = by_name[parts[1]]
                    if parts[2] == "enable":
                        out["enabled"] = True
                    elif parts[2] == "disable":
                        out["enabled"] = False
                    elif parts[2] == "priority":
                        out["priority"] = int(parts[3])
                    elif parts[2] == "position":
                        x, y = parts[3].split(",")
                        out["pos"] = {"x": int(x), "y": int(y)}
                    elif parts[2] == "mirror" and parts[3] == "none":
                        out["replicationSource"] = 0

        edp = {
            "name": "eDP-1", "connected": True, "enabled": False, "priority": 0,
            "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
            "scale": 1.75, "rotation": 1, "replicationSource": 0,
        }
        virt = {
            "name": "Virtual-1", "connected": True, "enabled": True, "priority": 1,
            "pos": {"x": 0, "y": 0}, "size": {"width": 1920, "height": 1200},
            "scale": 1.0, "rotation": 1, "replicationSource": 0,
        }
        kde = RecordingKde([dict(edp), dict(virt)])
        snapshot = [{
            "name": "eDP-1", "enabled": True, "priority": 1,
            "pos": {"x": 0, "y": 0}, "identity": output_identity(edp),
        }]
        kde.restore(snapshot, ["Virtual-1"])
        self.assertIn("output.Virtual-1.position.1463,0", kde.applied[0])

        # Also check policy('primary', ...) when Virtual-1 overlaps eDP-1
        kde_primary = RecordingKde([
            dict(edp, enabled=True, priority=1),
            dict(virt, pos={"x": 0, "y": 229}, priority=2, replicationSource=1),
        ])
        kde_primary.policy("primary", snapshot, {1: "Virtual-1"})
        self.assertIn("output.Virtual-1.mirror.none", kde_primary.applied[0])
        self.assertIn("output.Virtual-1.position.1463,0", kde_primary.applied[0])

    def test_kde_portal_extension_position_detects_partial_2d_overlap(self):
        from monitorize.platform import kde_virtual_monitor

        physical = {
            "id": 1, "name": "eDP-1", "connected": True, "enabled": True, "priority": 1,
            "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
            "scale": 1.75, "rotation": 1, "replicationSource": 0,
        }
        overlapping_portal = {
            "id": 8, "name": "Virtual-virtual-xdp-kde-monitorize", "connected": True, "enabled": True, "priority": 2,
            "pos": {"x": 0, "y": 229}, "size": {"width": 1280, "height": 720},
            "scale": 1.0, "rotation": 1, "replicationSource": 0,
        }
        self.assertEqual(
            kde_virtual_monitor._extension_position(overlapping_portal, [physical, overlapping_portal]),
            (1463, 0),
        )
        non_overlapping_portal = dict(overlapping_portal, pos={"x": 1463, "y": 0})
        self.assertIsNone(
            kde_virtual_monitor._extension_position(non_overlapping_portal, [physical, non_overlapping_portal])
        )

    def test_kde_policy_primary_reenables_disabled_physical_display(self):
        from monitorize.platform.session_layout import KdeLayout, output_identity

        class RecordingKde(KdeLayout):
            def __init__(self, state):
                self.state = state
                self.applied = []

            def outputs(self):
                return [dict(item) for item in self.state]

            def apply(self, settings):
                self.applied.append(list(settings))
                by_name = {o["name"]: o for o in self.state}
                for cmd in settings:
                    parts = cmd.split(".")
                    out = by_name[parts[1]]
                    if parts[2] == "enable":
                        out["enabled"] = True
                    elif parts[2] == "priority":
                        out["priority"] = int(parts[3])
                    elif parts[2] == "position":
                        x, y = parts[3].split(",")
                        out["pos"] = {"x": int(x), "y": int(y)}

        edp = {
            "name": "eDP-1", "connected": True, "enabled": False, "priority": 0,
            "pos": {"x": 0, "y": 0}, "size": {"width": 2560, "height": 1600},
            "scale": 1.75, "rotation": 1, "replicationSource": 0,
        }
        virt = {
            "name": "Virtual-1", "connected": True, "enabled": True, "priority": 1,
            "pos": {"x": 0, "y": 0}, "size": {"width": 1920, "height": 1200},
            "scale": 1.0, "rotation": 1, "replicationSource": 0,
        }
        snapshot = [{
            "name": "eDP-1", "enabled": True, "priority": 1,
            "pos": {"x": 0, "y": 0}, "identity": output_identity(edp),
        }]
        kde = RecordingKde([dict(edp), dict(virt)])
        kde.policy("primary", snapshot, {1: "Virtual-1"})
        self.assertIn("output.eDP-1.enable", kde.applied[0])
        self.assertIn("output.Virtual-1.position.1463,0", kde.applied[0])

    def test_kde_reposition_handles_negative_x_and_nonzero_y_anchors(self):
        from monitorize.platform.session_layout import _kde_unmirror_and_reposition_commands
        from monitorize.platform import kde_virtual_monitor

        phys = {
            "id": 1, "name": "HDMI-1", "connected": True, "enabled": True, "priority": 1,
            "pos": {"x": -1920, "y": 300}, "size": {"width": 1000, "height": 800},
            "scale": 1.0, "rotation": 1, "replicationSource": 0,
        }
        virt = {
            "id": 2, "name": "Virtual-1", "connected": True, "enabled": True, "priority": 2,
            "pos": {"x": -1500, "y": 400}, "size": {"width": 1280, "height": 720},
            "scale": 1.0, "rotation": 1, "replicationSource": 0,
        }
        cmds = _kde_unmirror_and_reposition_commands([phys], [virt])
        self.assertEqual(cmds, ["output.Virtual-1.position.-920,300"])
        self.assertEqual(
            kde_virtual_monitor._extension_position(virt, [phys, virt]),
            (-920, 300),
        )

    def test_host_guardian_client_recreates_removed_socket_directory_on_restart(self):
        from monitorize.streaming import recovery_guardian

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(recovery_guardian.os.path, "isfile", side_effect=lambda p: p == "/.flatpak-info"), \
                 patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp, "FLATPAK_ID": "com.vinnavan.monitorize"}):
                client = recovery_guardian.GuardianClient("virtual_only", "kde", tmp)
                self.assertEqual(client.directory.parent, Path(tmp) / "app" / "com.vinnavan.monitorize")
                # Simulate previous host guardian exiting and removing its g-* dir.
                client.directory.rmdir()
                self.assertFalse(client.directory.exists())

                def fake_spawn(cmd, **_kwargs):
                    # Verify directory was recreated before serve-host starts.
                    self.assertTrue(client.directory.is_dir())
                    Path(client.path).touch()
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with patch.object(recovery_guardian, "layout_supported", return_value=True), \
                     patch.object(recovery_guardian.shutil, "which", return_value="/usr/bin/flatpak-spawn"), \
                     patch.object(recovery_guardian, "recovery_paths", return_value=(Path(tmp), "abc")), \
                     patch.object(recovery_guardian, "stage_host_guardian_runtime", return_value=Path(tmp)), \
                     patch.object(recovery_guardian.subprocess, "run", side_effect=fake_spawn), \
                     patch.object(client, "_connect_watch"):
                    client.start()

    def test_client_display_runtime_stop_slot_retires_guardian_when_empty(self):
        from PyQt6.QtCore import QCoreApplication
        from monitorize.desktop import client_display_runtime
        from monitorize.desktop.client_display_runtime import ClientDisplayRuntime, ClientSlot

        _ = QCoreApplication.instance() or QCoreApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = ClientDisplayRuntime(runtime_dir=tmp)
            fake_guardian = MagicMock()
            runtime.guardian = fake_guardian
            runtime.slots[1] = ClientSlot(1, {"de": "kde", "display_behavior": "virtual_only"})
            with patch.object(client_display_runtime, "stop_sunshine"):
                runtime.stop_slot(1)
            fake_guardian.retire.assert_called_once()
            self.assertIsNone(runtime.guardian)

    def test_flatpak_manifest_includes_native_touch_pen_dbus_permissions(self):
        repo_root = Path(__file__).resolve().parents[2]
        manifest = (repo_root / "packaging" / "flatpak" / "com.vinnavan.monitorize.yml").read_text(encoding="utf-8")
        self.assertIn("--talk-name=org.kde.KWin", manifest)
        self.assertIn("--talk-name=org.gnome.Mutter.InputMapping", manifest)


if __name__ == "__main__":
    unittest.main()
