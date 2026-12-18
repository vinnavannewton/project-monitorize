import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock,patch
from monitorize.platform import flatpak_remote_login
from monitorize.platform import sunshine_service as service
from monitorize.platform.remote_login_identity import identity_paths


class ManagedSunshineTests(unittest.TestCase):
    def test_managed_start_uses_engine_owner_and_explicit_identity_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            paths=identity_paths(Path(directory));owner=Mock();owner.process=Mock(pid=4321)
            owner.process.poll.return_value=None
            with patch.object(service,'is_sunshine_running',return_value=False), \
                 patch.object(service,'get_sunshine_candidates',return_value=[['/fixed/engine','/fixed/config']]), \
                 patch.object(service,'get_sunshine_config_dir',return_value=directory), \
                 patch.object(service,'get_sunshine_assets_dir',return_value=None), \
                 patch.object(service,'ensure_sunshine_tray_disabled'), \
                 patch.object(service,'set_sunshine_pipewire_node'), \
                 patch('monitorize.remote_login.engine.EngineOwner',return_value=owner), \
                 patch.object(service.time,'sleep'):
                try:
                    ok,_=service.start_sunshine(managed_identity=paths)
                    self.assertTrue(ok)
                    argv,env=owner.start.call_args.args
                    self.assertIn('file_state='+str(paths.state),argv)
                    self.assertIn('cert='+str(paths.cert),argv)
                    self.assertIs(service._SUNSHINE_ENGINE_OWNERS[1],owner)
                    service.stop_sunshine(1)
                    owner.stop.assert_called_once()
                    self.assertNotIn(1,service._SUNSHINE_ENGINE_OWNERS)
                finally:
                    service._SUNSHINE_PROCESSES.clear();service._SUNSHINE_PROCESS=None
                    service._SUNSHINE_ENGINE_OWNERS.clear()

    def test_failed_stop_never_drops_owner_or_reports_success(self):
        owner=Mock();owner.stop.side_effect=TimeoutError('fixture');owner.process=Mock()
        service._SUNSHINE_ENGINE_OWNERS[1]=owner
        service._SUNSHINE_PROCESSES[1]=owner.process
        try:
            ok,message=service.stop_sunshine(1)
            self.assertFalse(ok);self.assertIn('exit',message)
            self.assertIs(service._SUNSHINE_ENGINE_OWNERS[1],owner)
        finally:
            service._SUNSHINE_ENGINE_OWNERS.clear();service._SUNSHINE_PROCESSES.clear()

class ManualIdentityTests(unittest.TestCase):
    def test_flatpak_compositor_waits_for_gate_and_uses_managed_pairing(self):
        status = dict(profile_variant='flatpak', enabled=True, enrollment_enabled=True,
                      desktop_backend='compositor')
        gate = 'monitorize.platform.remote_login_identity.compositor_desktop_ready'
        with patch.object(flatpak_remote_login,'in_flatpak',return_value=True), \
             patch.object(flatpak_remote_login,'enrollment',return_value=status), \
             patch(gate,return_value=False) as ready:
            with self.assertRaisesRegex(RuntimeError,'release the login-screen stream'):
                service._enrolled_manual_identity(1)
            ready.return_value = True
            directory = Path('/var/lib/monitorize/remote-login') / str(os.getuid())
            self.assertEqual(service._enrolled_manual_identity(1), identity_paths(directory))
            ready.assert_called_with('flatpak')

    def test_flatpak_allows_ordinary_identity_with_disabled_legacy_native_enrollment(self):
        with patch.object(flatpak_remote_login, 'in_flatpak', return_value=True), \
             patch.object(flatpak_remote_login, 'enrollment', return_value={'success': False}), \
             patch.object(flatpak_remote_login, 'host_command', return_value=['flatpak-spawn', '--host']), \
             patch.object(Path, 'exists', return_value=True), \
             patch.object(flatpak_remote_login.subprocess, 'run') as probe:
            probe.return_value.stdout = '{"profile_variant":"native","enrollment_enabled":false}'
            self.assertIsNone(service._enrolled_manual_identity(1))
            probe.return_value.stdout = '{"profile_variant":"native","enrollment_enabled":true}'
            with self.assertRaisesRegex(RuntimeError, 'native Monitorize'):
                service._enrolled_manual_identity(1)
            probe.side_effect = subprocess.CalledProcessError(1, ['flatpak-spawn'])
            with self.assertRaisesRegex(RuntimeError, 'verify ownership'):
                service._enrolled_manual_identity(1)

    def test_flatpak_invalid_enrollment_does_not_start_manual_sunshine(self):
        with patch.object(flatpak_remote_login, 'in_flatpak', return_value=True), \
             patch.object(flatpak_remote_login, 'enrollment', return_value={'reason': 'invalid_enrollment'}):
            with self.assertRaisesRegex(RuntimeError, 'verify ownership'):
                service._enrolled_manual_identity(1)

    def test_disabled_feature_keeps_authoritative_pairing_identity(self):
        from types import SimpleNamespace
        from monitorize.remote_login import settings
        record=SimpleNamespace(uid=os.getuid(),enabled=False,directory=Path('/private/managed'))
        with patch('monitorize.platform.remote_login_identity.desktop_fallback_allowed',return_value=False),patch.object(settings.SETTINGS.__class__,'exists',return_value=True),patch.object(settings,'read_settings',return_value=record):
            paths=service._enrolled_manual_identity(1)
            self.assertEqual(paths.state,Path('/private/managed/identity/sunshine_state.json'))
            self.assertIsNone(service._enrolled_manual_identity(2))
            record.enabled=True
            with self.assertRaisesRegex(RuntimeError,'owns instance 1'):service._enrolled_manual_identity(1)
