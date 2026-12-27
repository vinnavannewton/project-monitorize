"""Exercise bundled Flatpak boot install replacing a disabled native enrollment."""
import contextlib
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from monitorize.remote_login import capability, enrollment, live_setup, settings

ROOT = Path(__file__).resolve().parents[2]


class BundledBootInstallTests(unittest.TestCase):
    def run_install(self, record, *, engine_error=None, desktop_backend='compositor'):
        spec = importlib.util.spec_from_file_location('test_bootstrap_install', ROOT / 'packaging/flatpak/remote-login-bootstrap.py')
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            setup = base / 'setup.json'
            setup.write_text('{}')
            entry, receipt = base / 'entry', base / 'receipt'
            installer = SimpleNamespace(install=Mock(return_value='backup'), rollback=Mock())
            deployer = SimpleNamespace(validate_bundle=Mock(), package_owner=Mock(return_value=False), Installer=Mock(return_value=installer))
            loader = SimpleNamespace(exec_module=lambda module: None)
            def unpack(_assets, stage, _checksum):
                target = stage / bootstrap.RECEIPT.relative_to('/')
                target.parent.mkdir(parents=True)
            enable_mock = Mock(return_value={'success': True, 'configured': True, 'profile_variant': 'flatpak'})
            enable_live_mock = Mock(return_value={'success': True, 'configured': True, 'profile_variant': 'flatpak'})
            with contextlib.ExitStack() as stack:
                for obj, attr, value in [
                    (bootstrap.os, 'geteuid', lambda: 0), (bootstrap, 'host_prerequisites', lambda: None),
                    (bootstrap, 'digest', lambda _: 'a'*64), (bootstrap, 'unpack', unpack),
                    (bootstrap, 'capability', lambda: {'supported': True, 'manager': 'greetd.service'}),
                    (bootstrap, 'SETUP', setup), (bootstrap, 'ENTRY', entry), (bootstrap, 'RECEIPT', receipt),
                    (bootstrap.importlib.util, 'spec_from_file_location', lambda *a: SimpleNamespace(loader=loader)),
                    (bootstrap.importlib.util, 'module_from_spec', lambda _: deployer),
                    (enrollment, '_no_engines', Mock()), (enrollment, '_groups', Mock(return_value=[988])),
                    (enrollment, 'enable', enable_mock), (live_setup, 'enable_live', enable_live_mock),
                    (settings, 'read_settings', lambda: record), (live_setup, 'setup_lock', contextlib.nullcontext),
                    (capability, 'engine_launch_error', lambda _: engine_error),
                ]:
                    stack.enter_context(patch.object(obj, attr, value))
                stack.enter_context(patch.object(sys, 'path', list(sys.path)))
                try:
                    result = bootstrap.install(base, 1000, desktop_backend=desktop_backend)
                    return result, installer, enable_live_mock if desktop_backend == 'vkms' else enable_mock
                except Exception as exc:
                    return exc, installer, enable_live_mock if desktop_backend == 'vkms' else enable_mock

    def test_replaces_disabled_native_enrollment_in_one_step(self):
        for virtual in (False, True):
            record = SimpleNamespace(uid=1000, profile_variant='native', enabled=False, create_login_virtual_display=virtual)
            result, installer, enable = self.run_install(record)
            self.assertTrue(result['success'])
            self.assertEqual(result['action'], 'enable-compositor-flatpak')
            enable.assert_called_once_with(1000, profile_variant='flatpak', desktop_backend='compositor')
            installer.install.assert_called_once()
            installer.rollback.assert_not_called()

    def test_rejects_other_owner_enabled_or_flatpak_virtual_display(self):
        cases = [
            {'uid': 1001, 'profile_variant': 'native', 'enabled': False, 'create_login_virtual_display': False},
            {'uid': 1000, 'profile_variant': 'native', 'enabled': True, 'create_login_virtual_display': False},
            {'uid': 1000, 'profile_variant': 'flatpak', 'enabled': False, 'create_login_virtual_display': True},
        ]
        for values in cases:
            result, installer, enable = self.run_install(SimpleNamespace(**values))
            self.assertIsInstance(result, PermissionError)
            installer.install.assert_not_called()
            enable.assert_not_called()

    def test_failed_engine_validation_rolls_back(self):
        record = SimpleNamespace(uid=1000, profile_variant='native', enabled=False, create_login_virtual_display=False)
        result, installer, enable = self.run_install(record, engine_error='bad engine')
        self.assertIsInstance(result, RuntimeError)
        installer.rollback.assert_called_once_with('backup', failed_install=True)
        enable.assert_not_called()

    def test_vkms_bundled_boot_install_enables_live_flatpak(self):
        record = SimpleNamespace(uid=1000, profile_variant='flatpak', enabled=False, create_login_virtual_display=True)
        result, installer, enable_live = self.run_install(record, desktop_backend='vkms')
        self.assertTrue(result['success'])
        self.assertEqual(result['action'], 'enable-live-flatpak')
        enable_live.assert_called_once_with(1000, profile_variant='flatpak')
        installer.install.assert_called_once()
        installer.rollback.assert_not_called()

    def test_flatpak_cli_tty_polkit_and_vkms_authorization(self):
        from monitorize.platform import flatpak_remote_login, host_setup, system_setup

        recorded = []
        fake_tty = Mock()
        fake_tty.fileno.return_value = 99
        fake_tty.__enter__ = Mock(return_value=fake_tty)
        fake_tty.__exit__ = Mock(return_value=False)

        def fake_run(cmd, **kwargs):
            recorded.append((cmd, kwargs))
            return SimpleNamespace(returncode=0, stdout='{"success": true, "message": "ok"}', stderr='')

        with (
            patch('builtins.open', return_value=fake_tty),
            patch.object(flatpak_remote_login, '_boot_bundle_entry', return_value='/host/app/remote-login-bootstrap.py'),
            patch.object(flatpak_remote_login, 'host_command', return_value=['/usr/bin/flatpak-spawn', '--host', '--directory=/']),
            patch('monitorize.platform.host_setup.subprocess.run', side_effect=fake_run),
            patch.object(system_setup, '_is_flatpak', return_value=True),
            patch.object(system_setup, 'vkms_authorization_command', return_value=(
                ['/usr/bin/flatpak-spawn', '--host', '--directory=/', 'pkexec', '--disable-internal-agent',
                 '/usr/libexec/monitorize-vkms/monitorize-vkms-authorization', 'enable'], None
            )),
        ):
            res = host_setup.apply_vkms(True)
        self.assertTrue(res['success'])
        self.assertEqual(len(recorded), 1)
        cmd, kwargs = recorded[0]
        self.assertNotIn('--disable-internal-agent', cmd)
        self.assertIn('--watch-bus', cmd)
        self.assertIn('setup-relay', cmd)
        self.assertIn('/usr/libexec/monitorize-vkms/monitorize-vkms-authorization', cmd)
        self.assertIs(kwargs['stdin'], fake_tty)

    def test_bootstrap_relay_validates_only_fixed_helpers(self):
        spec = importlib.util.spec_from_file_location('test_bootstrap_relay', ROOT / 'packaging/flatpak/remote-login-bootstrap.py')
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        host_script = str(bootstrap.ASSETS / 'monitorize-flatpak-host-setup')
        cmd = bootstrap._validated_relay_command(['/usr/bin/python3', '-I', host_script, '--assets-dir', str(bootstrap.ASSETS), '--kms-bridge'])
        self.assertEqual(cmd[0], '/usr/bin/pkexec')
        cmd2 = bootstrap._validated_relay_command(['/usr/libexec/monitorize-vkms/monitorize-vkms-authorization', 'enable'])
        self.assertEqual(cmd2, ['/usr/bin/pkexec', '/usr/libexec/monitorize-vkms/monitorize-vkms-authorization', 'enable'])
        with self.assertRaises(ValueError):
            bootstrap._validated_relay_command(['/bin/sh', '-c', 'id'])
