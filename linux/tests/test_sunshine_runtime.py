import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

from monitorize.platform import sunshine_service as service


class SunshineRuntimeTest(unittest.TestCase):
    def setUp(self):
        # Unit launch tests must not acquire this developer host's enrolled identity.
        identity=patch.object(service,'_enrolled_manual_identity',return_value=None)
        identity.start();self.addCleanup(identity.stop)

    def test_legacy_profiles_migrate_ports_without_changing_pairing_or_encoder(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            for instance, old_port, port in ((1, 47989, 50089), (2, 49089, 51089)):
                directory = Path(service.get_sunshine_config_dir(instance))
                directory.mkdir(parents=True)
                config = directory / 'sunshine.conf'
                config.write_text(f'port = {old_port}\nencoder = nvenc\n')
                identity = directory / 'sunshine_state.json'
                identity.write_text('saved-pairing')
                service.ensure_sunshine_tray_disabled(instance)
                self.assertIn(f'port = {port}\n', config.read_text())
                self.assertIn('encoder = nvenc\n', config.read_text())
                self.assertEqual(identity.read_text(), 'saved-pairing')
                self.assertEqual(service.get_sunshine_https_port(instance), port + 1)

    def test_replacement_refuses_to_launch_when_old_engine_stop_fails(self):
        service._SUNSHINE_SETTINGS_INSTANCES.add(1)
        with patch.object(service,'_enrolled_manual_identity',return_value=None), \
             patch.object(service,'is_sunshine_running',return_value=True), \
             patch.object(service,'stop_sunshine',return_value=(False,'Old engine still alive')), \
             patch.object(service.subprocess,'Popen') as spawn:
            self.assertEqual(service.start_sunshine(),(False,'Old engine still alive'))
            spawn.assert_not_called()

    def test_unconfirmed_stop_retains_process_for_retry_exit_barrier(self):
        proc=MagicMock();proc.poll.return_value=None
        proc.terminate.side_effect=PermissionError('fixture')
        with patch.dict(service._SUNSHINE_PROCESSES,{1:proc},clear=True), \
             patch.dict(service._SUNSHINE_ENGINE_OWNERS,{},clear=True), \
             patch.object(service,'_SUNSHINE_PROCESS',proc), \
             patch.object(service,'set_sunshine_pipewire_node') as clear_node, \
             patch.object(service,'clear_sunshine_output_name') as clear_output:
            result=service.stop_sunshine(1)
            self.assertFalse(result[0])
            self.assertTrue(service.is_sunshine_running(1))
            self.assertIs(service._SUNSHINE_PROCESSES[1],proc)
            clear_node.assert_not_called();clear_output.assert_not_called()
            import subprocess
            proc.terminate.side_effect=None
            proc.wait.side_effect=subprocess.TimeoutExpired('sunshine',2)
            proc.kill.side_effect=PermissionError('fixture')
            self.assertFalse(service.stop_sunshine(1)[0])
            self.assertTrue(service.is_sunshine_running(1))
            proc.poll.return_value=0
            self.assertTrue(service.stop_sunshine(1)[0])
            self.assertFalse(service.is_sunshine_running(1))

    def test_listener_capability_check_finds_compatible_bundled_fallback(self):
        from monitorize.desktop.client_display_runtime import supports_control_protocol
        with tempfile.TemporaryDirectory() as tmp:
            old, current = Path(tmp) / 'old', Path(tmp) / 'current'
            old.write_bytes(b'old')
            current.write_bytes(b'MONITORIZE_CONTROL_PROTOCOL=1 MONITORIZE_LAYOUT_RECOVERY=1 MONITORIZE_CODEC_NEGOTIATION=1')
            with patch('monitorize.desktop.client_display_runtime.get_sunshine_candidates',
                       return_value=[[str(old)], [str(current)]]):
                self.assertTrue(supports_control_protocol())
                self.assertTrue(supports_control_protocol(marker=b'MONITORIZE_LAYOUT_RECOVERY=1'))

    def test_managed_listener_never_falls_back_to_old_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            current, old = Path(tmp) / "current", Path(tmp) / "old"
            current.write_bytes(b"ELF-MONITORIZE_CONTROL_PROTOCOL=1 MONITORIZE_CODEC_NEGOTIATION=1")
            old.write_bytes(b"ELF-old-engine")
            candidates = [[str(current), "config"], [str(old), "config"]]
            with (patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}),
                  patch.object(service, "is_sunshine_running", return_value=False),
                  patch.object(service, "get_sunshine_candidates", return_value=candidates),
                  patch.object(service, "ensure_sunshine_tray_disabled"),
                  patch.object(service, "set_sunshine_pipewire_node"),
                  patch.object(service, "get_sunshine_config_dir", return_value=tmp),
                  patch.object(service.subprocess, "Popen", side_effect=OSError("test launch failure")) as spawn):
                for environment in ({"MONITORIZE_CONTROL_SOCKET": "/private/control.sock"}, {"MONITORIZE_REQUIRE_EXACT_OUTPUT": "1"}, {"MONITORIZE_REQUIRE_CODEC_NEGOTIATION": "1"}):
                    spawn.reset_mock()
                    ok, message = service.start_sunshine(extra_environment=environment)
                    self.assertFalse(ok)
                    self.assertEqual([call.args[0][0] for call in spawn.call_args_list], [str(current)])
                    self.assertNotIn(str(old), message)

    def test_nix_sunshine_requires_binary_and_assets_from_same_store_output(self):
        binary = "/nix/store/abc-monitorize-sunshine/bin/sunshine"
        assets = "/nix/store/abc-monitorize-sunshine/assets"
        self.assertEqual(
            service._nix_store_sunshine_bundle(binary, assets),
            (binary, assets),
        )
        self.assertIsNone(service._nix_store_sunshine_bundle(binary, ""))
        self.assertIsNone(
            service._nix_store_sunshine_bundle(
                binary, "/nix/store/other-monitorize-sunshine/assets"
            )
        )
        self.assertIsNone(
            service._nix_store_sunshine_bundle("/usr/bin/sunshine", assets)
        )

        with patch.dict(
            os.environ,
            {
                "MONITORIZE_SUNSHINE_BIN": binary,
                "MONITORIZE_SUNSHINE_ASSETS_DIR": assets,
            },
            clear=False,
        ):
            self.assertEqual(service._sunshine_bundles()[0], (binary, assets))

    def test_reset_config_restores_managed_defaults_and_keeps_pairing(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            for instance in (1, 2):
                directory = Path(service.get_sunshine_config_dir(instance))
                directory.mkdir(parents=True)
                (directory / "sunshine.conf").write_text("encoder = software\nupnp = enabled\n")
                (directory / "apps.json").write_text('{"apps": [{"name": "Custom"}]}')
                (directory / "credentials").write_text("pairing-data")
                ok, _ = service.reset_sunshine_config(instance)
                self.assertTrue(ok)
                config = (directory / "sunshine.conf").read_text()
                self.assertNotIn("encoder", config)
                self.assertNotIn("upnp = enabled", config)
                self.assertIn(f"port = {service.get_sunshine_port(instance)}", config)
                self.assertEqual(
                    json.loads((directory / "apps.json").read_text()),
                    service.DEFAULT_SUNSHINE_APPS,
                )
                self.assertEqual((directory / "credentials").read_text(), "pairing-data")

    def test_capture_failure_survives_successful_encoder_probe(self):
        process = MagicMock()
        process.poll.return_value = None
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                service, "get_sunshine_config_dir", return_value=tmp), patch.object(
                service, "get_sunshine_process", return_value=process):
            log = Path(tmp) / "sunshine.log"
            prefix = "Info: Sunshine version: test\n"
            error = "Info: [pipewire] PipeWire stream error 'no target node available'\n"
            ready = "Info: Found H.264 encoder: libx264 [software]\nInfo: Configuration UI available at [https://localhost:50090]\n"
            log.write_text(prefix + error)
            self.assertEqual(service.get_sunshine_startup_status(), ("pending", ""))
            log.write_text(prefix + error + ready + "Error: Failed to create client: Daemon not running\n")
            self.assertEqual(service.get_sunshine_startup_status()[0], "failed")
            self.assertFalse(service.check_sunshine_health()[0])
            self.assertIn("no target node", service.check_sunshine_health()[2])
            log.write_text(prefix + error + "Info: [pipewire] PipeWire stream state: paused -> streaming\n" + ready)
            self.assertEqual(service.get_sunshine_startup_status(), ("ready", ""))
            service._SUNSHINE_PREVIOUS_LOG_HEADERS[1] = prefix.strip()
            self.assertEqual(service.get_sunshine_startup_status(), ("pending", ""))
            service._SUNSHINE_PREVIOUS_LOG_HEADERS.clear()
            self.assertTrue(service.check_sunshine_health()[0])
            log.write_text(prefix + error + ready + prefix)
            self.assertEqual(service.get_sunshine_startup_status(), ("pending", ""))
            log.write_text(prefix + ready + "Error: Failed to create client: Daemon not running\n")
            self.assertEqual(service.get_sunshine_startup_status(), ("ready", ""))

    def test_kms_preflight_requires_capability_on_bundled_binary(self):
        with (
            patch.object(service, "find_sunshine_command", return_value=["/tmp/monitorize-sunshine"]),
            patch.object(service.shutil, "which", return_value="/usr/sbin/getcap"),
            patch.object(service.subprocess, "run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = ""
            self.assertIn("sudo setcap", service.get_sunshine_kms_setup_error())
            run.return_value.stdout = "/tmp/monitorize-sunshine cap_sys_admin=p"
            self.assertEqual(service.get_sunshine_kms_setup_error(), "")
        run.assert_called_with(
            ["getcap", "--", "/tmp/monitorize-sunshine"],
            executable="/usr/sbin/getcap", capture_output=True, text=True,
            timeout=3, check=False,
        )
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_x11_capture_log_confirms_target_and_detects_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "sunshine.log"
            log.write_text("[old] Warning: Couldn't get info for requested display [Virtual-1-1]\n")
            offset = log.stat().st_size
            with patch.object(service, "get_sunshine_config_dir", return_value=tmp):
                self.assertEqual(service.get_sunshine_x11_capture_status(1, "Virtual-1-1", offset), "pending")
                log.write_text(log.read_text() + "Info: Streaming display: Virtual-1-1 with res 2340x1080\n")
                self.assertEqual(service.get_sunshine_x11_capture_status(1, "Virtual-1-1", offset), "matched")
                log.write_text(log.read_text() + "Warning: Couldn't get info for requested display [Virtual-1-1]\n")
                self.assertEqual(service.get_sunshine_x11_capture_status(1, "Virtual-1-1", offset), "fallback")
    def test_live_process_with_failed_video_is_unhealthy(self):
        process = MagicMock()
        process.poll.return_value = None
        with (patch.object(service, "get_sunshine_process", return_value=process),
              patch.object(service, "get_sunshine_last_error", return_value="Error: Video failed to find working encoder")):
            alive, code, error = service.check_sunshine_health(1)
        self.assertFalse(alive)
        self.assertIsNone(code)
        self.assertIn("Video failed", error)

    def test_encoder_probe_errors_do_not_fail_health(self):
        process = MagicMock()
        process.poll.return_value = None
        with tempfile.TemporaryDirectory() as tmp:
            with (patch.object(service, "get_sunshine_process", return_value=process),
                  patch.object(service, "get_sunshine_config_dir", return_value=tmp),
                  patch.object(service, "get_sunshine_last_error", return_value="Error: Encoder nvenc failed"),
                  patch.object(service, "sunshine_port_conflict", return_value="")):
                self.assertEqual(service.check_sunshine_health(1), (True, None, ""))

    def tearDown(self):
        service._SUNSHINE_PREVIOUS_LOG_HEADERS.clear()
        service._SUNSHINE_PROCESS = None
        service._SUNSHINE_PROCESSES.clear()
        service._SUNSHINE_SETTINGS_INSTANCES.clear()
        service._SUNSHINE_PIPEWIRE_NODES.clear()
        service._SUNSHINE_PIPEWIRE_OFFSETS.clear()
        service._SUNSHINE_PIPEWIRE_DIMS.clear()

    def test_settings_launch_is_local_and_normal_start_replaces_it(self):
        settings_process = MagicMock()
        settings_process.poll.return_value = None
        def exited(*args,**kwargs):
            settings_process.poll.return_value=0
            return 0
        settings_process.wait.side_effect=exited
        normal_process = MagicMock()
        normal_process.poll.return_value = None
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}),
            patch.object(service, "get_sunshine_candidates", return_value=[["/tmp/sunshine", tmp + "/sunshine.conf"]]),
            patch.object(service, "get_sunshine_assets_dir", return_value=None),
            patch.object(service.time, "sleep"),
            patch.object(service.subprocess, "Popen", side_effect=[settings_process, normal_process]) as popen,
        ):
            self.assertTrue(service.start_sunshine(settings_only=True)[0])
            command = popen.call_args.args[0]
            self.assertIn("bind_address=127.0.0.1", command)
            self.assertIn("address_family=ipv4", command)
            self.assertIn("upnp=disabled", command)
            self.assertNotIn("bind_address", Path(service.get_sunshine_config_path()).read_text())
            self.assertTrue(service.start_sunshine(settings_only=True)[0])
            self.assertEqual(popen.call_count, 1)
            config_path = Path(service.get_sunshine_config_path())
            with config_path.open("a") as config:
                config.write("output_name = Virtual-1\nsw_preset = faster\n")
            self.assertTrue(service.start_sunshine()[0])
            self.assertIn("output_name = Virtual-1", config_path.read_text())
            self.assertIn("sw_preset = faster", config_path.read_text())
            settings_process.terminate.assert_called_once()
            settings_process.wait.assert_called_once()
            self.assertNotIn("bind_address=127.0.0.1", popen.call_args.args[0])
            self.assertNotIn(1, service._SUNSHINE_SETTINGS_INSTANCES)
            self.assertTrue(service.start_sunshine(settings_only=True)[0])
            self.assertEqual(popen.call_count, 2)
            normal_process.terminate.assert_not_called()

    def test_settings_readiness_accepts_authentication_and_ignores_video_errors(self):
        with patch.object(service.http.client, "HTTPSConnection") as https:
            connection = https.return_value
            connection.getresponse.return_value.status = 401
            self.assertTrue(service.sunshine_web_ready(2))
            self.assertEqual(https.call_args.args, ("127.0.0.1", 51090))
            connection.close.assert_called_once()
            connection.request.side_effect = ConnectionRefusedError
            self.assertFalse(service.sunshine_web_ready(2))

    def test_arbitrary_binary_and_assets_are_not_adopted(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "sunshine"
            assets = Path(tmp) / "assets"
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            assets.mkdir()

            with (
                patch.dict(os.environ, {
                    "MONITORIZE_SUNSHINE_BIN": str(binary),
                    "MONITORIZE_SUNSHINE_ASSETS_DIR": str(assets),
                }, clear=False),
                patch.object(service, "get_sunshine_config_path", return_value="/tmp/sunshine.conf"),
            ):
                self.assertNotIn([str(binary), "/tmp/sunshine.conf"], service.get_sunshine_candidates())
                self.assertIsNone(service.get_sunshine_assets_dir(str(binary)))

    def test_unmanaged_service_is_not_running_monitorize(self):
        with patch.object(service.socket, "create_connection") as connect:
            self.assertFalse(service.is_sunshine_running())
            connect.assert_not_called()

    def test_clear_restore_tokens_only_removes_monitorize_managed_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / "config"
            managed_dirs = [
                config_home / "monitorize" / "sunshine-1",
                config_home / "monitorize" / "sunshine-2",
                config_home / "monitorize" / "sunshine-profile-1" / "sunshine",
                config_home / "monitorize" / "sunshine-profile-2" / "sunshine",
                config_home / "monitorize" / "sunshine",
            ]
            token_paths = []
            for directory in managed_dirs:
                directory.mkdir(parents=True, exist_ok=True)
                for filename in service.PORTAL_RESTORE_TOKEN_FILES:
                    path = directory / filename
                    path.write_text("token")
                    token_paths.append(path)
            personal = config_home / "sunshine" / "portal_token"
            personal.parent.mkdir(parents=True)
            personal.write_text("personal-token")

            with patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": str(config_home)},
                clear=True,
            ):
                removed, errors = service.clear_sunshine_portal_restore_tokens()

            self.assertEqual(removed, len(token_paths))
            self.assertEqual(errors, [])
            self.assertTrue(all(not path.exists() for path in token_paths))
            self.assertEqual(personal.read_text(), "personal-token")

    def test_sync_persists_explicit_capture_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "sunshine.conf"
            config_path.write_text("capture = kwin\n")
            with (
                patch.object(service, "get_sunshine_config_path", return_value=str(config_path)),
                patch.object(service, "is_sunshine_running", return_value=False),
            ):
                ok, _ = service.sync_sunshine_stream_config(
                    "Virtual-Monitorize-1", instance=1,
                    adapter_name="/dev/dri/renderD129",
                    capture="wlr",
                )

            self.assertTrue(ok)
            self.assertIn("capture = wlr\n", config_path.read_text())
            self.assertIn("adapter_name = /dev/dri/renderD129\n", config_path.read_text())

    def test_sync_persists_vulkan_encoder(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "sunshine.conf"
            with (
                patch.object(service, "get_sunshine_config_path", return_value=str(config_path)),
                patch.object(service, "is_sunshine_running", return_value=False),
            ):
                ok, _ = service.sync_sunshine_stream_config("", encoder="Vulkan")

            self.assertTrue(ok)
            self.assertIn("encoder = vulkan\n", config_path.read_text())

    def test_reads_only_new_strict_selection_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "sunshine.log"
            log_path.write_text("old MONITORIZE_STRICT_SELECTION_FAILED\n")
            offset = log_path.stat().st_size
            log_path.write_text(
                log_path.read_text() + "new MONITORIZE_STRICT_CODEC_REJECTED\n"
            )
            with patch.object(service, "get_sunshine_config_dir", return_value=tmp):
                self.assertEqual(
                    service.get_sunshine_strict_selection_error(offset=offset),
                    "new MONITORIZE_STRICT_CODEC_REJECTED",
                )

    def test_start_passes_assets_and_rejects_immediate_exit(self):
        alive = MagicMock()
        alive.poll.return_value = None

        with (
            patch.object(service, "ensure_sunshine_tray_disabled"),
            patch.object(service, "is_sunshine_running", return_value=False),
            patch.object(service, "get_sunshine_config_dir", return_value="/tmp/config"),
            patch.object(service, "get_sunshine_candidates", return_value=[["/tmp/sunshine", "/tmp/config/sunshine.conf"]]),
            patch.object(service, "get_sunshine_assets_dir", return_value="/tmp/assets"),
            patch.object(service.time, "sleep"),
            patch.object(service.subprocess, "Popen", return_value=alive) as popen,
        ):
            ok, _ = service.start_sunshine()
            self.assertTrue(ok)
            self.assertEqual(popen.call_args.kwargs["env"]["SUNSHINE_ASSETS_DIR"], "/tmp/assets")

        service._SUNSHINE_PROCESS = None
        service._SUNSHINE_PROCESSES.clear()
        exited = MagicMock()
        exited.poll.return_value = 7
        with (
            patch.object(service, "ensure_sunshine_tray_disabled"),
            patch.object(service, "is_sunshine_running", return_value=False),
            patch.object(service, "get_sunshine_config_dir", return_value="/tmp/config"),
            patch.object(service, "get_sunshine_candidates", return_value=[["/tmp/sunshine", "/tmp/config/sunshine.conf"]]),
            patch.object(service, "get_sunshine_assets_dir", return_value="/tmp/assets"),
            patch.object(service, "get_sunshine_last_error", return_value="encoder unavailable"),
            patch.object(service.time, "sleep"),
            patch.object(service.subprocess, "Popen", return_value=exited),
        ):
            ok, message = service.start_sunshine()
            self.assertFalse(ok)
            self.assertIn("code 7", message)
            self.assertIn("encoder unavailable", message)

    def test_start_passes_selected_nvidia_device_environment(self):
        alive = MagicMock()
        alive.poll.return_value = None
        with (
            patch.object(service, "ensure_sunshine_tray_disabled"),
            patch.object(service, "is_sunshine_running", return_value=False),
            patch.object(service, "get_sunshine_config_dir", return_value="/tmp/config"),
            patch.object(service, "get_sunshine_candidates", return_value=[["/tmp/sunshine"]]),
            patch.object(service, "get_sunshine_assets_dir", return_value=None),
            patch.object(service.time, "sleep"),
            patch.object(service.subprocess, "Popen", return_value=alive) as popen,
        ):
            ok, _ = service.start_sunshine(
                extra_environment={"CUDA_VISIBLE_DEVICES": "1"}
            )

        self.assertTrue(ok)
        self.assertEqual(
            popen.call_args.kwargs["env"]["CUDA_VISIBLE_DEVICES"], "1"
        )

    def test_start_restarts_managed_process_when_pipewire_node_changes(self):
        running = MagicMock(pid=123)
        launched = MagicMock()
        launched.poll.return_value = None
        service._SUNSHINE_PROCESSES[1] = running

        with (
            patch.object(service, "ensure_sunshine_tray_disabled"),
            patch.object(service, "is_sunshine_running", return_value=True),
            patch("builtins.open", mock_open(read_data=b"SUNSHINE_PIPEWIRE_NODE=42\0")),
            patch.object(service, "stop_sunshine", return_value=(True, "Stopped")) as stop,
            patch.object(service, "get_sunshine_config_dir", return_value="/tmp/config"),
            patch.object(service, "get_sunshine_candidates", return_value=[["/tmp/sunshine", "/tmp/config/sunshine.conf"]]),
            patch.object(service, "get_sunshine_assets_dir", return_value=None),
            patch.object(service.time, "sleep"),
            patch.object(service.subprocess, "Popen", return_value=launched) as popen,
        ):
            ok, _ = service.start_sunshine(pipewire_node=84)

        self.assertTrue(ok)
        stop.assert_called_once_with(1, clear_pipewire_node=False, clear_output_name=False)
        self.assertEqual(popen.call_args.kwargs["env"]["SUNSHINE_PIPEWIRE_NODE"], "84")

    def test_start_restarts_managed_process_to_clear_pipewire_node(self):
        running = MagicMock(pid=123)
        launched = MagicMock()
        launched.poll.return_value = None
        service._SUNSHINE_PROCESSES[1] = running
        service.set_sunshine_pipewire_node(42)

        with (
            patch.object(service, "ensure_sunshine_tray_disabled"),
            patch.object(service, "is_sunshine_running", return_value=True),
            patch("builtins.open", mock_open(read_data=b"SUNSHINE_PIPEWIRE_NODE=42\0")),
            patch.object(service, "stop_sunshine", return_value=(True, "Stopped")) as stop,
            patch.object(service, "get_sunshine_config_dir", return_value="/tmp/config"),
            patch.object(service, "get_sunshine_candidates", return_value=[["/tmp/sunshine", "/tmp/config/sunshine.conf"]]),
            patch.object(service, "get_sunshine_assets_dir", return_value=None),
            patch.object(service.time, "sleep"),
            patch.object(service.subprocess, "Popen", return_value=launched) as popen,
        ):
            ok, _ = service.start_sunshine()

        self.assertTrue(ok)
        stop.assert_called_once_with(1, clear_pipewire_node=False, clear_output_name=False)
        self.assertNotIn("SUNSHINE_PIPEWIRE_NODE", popen.call_args.kwargs["env"])

    def test_start_does_not_restart_untracked_sunshine(self):
        with (
            patch.object(service, "ensure_sunshine_tray_disabled"),
            patch.object(service, "is_sunshine_running", return_value=True),
            patch.object(service, "stop_sunshine", return_value=(True, "Stopped")) as stop,
            patch.object(service.subprocess, "Popen") as popen,
        ):
            ok, _ = service.start_sunshine(pipewire_node=84)

        self.assertTrue(ok)
        stop.assert_not_called()
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
