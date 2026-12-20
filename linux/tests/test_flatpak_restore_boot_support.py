"""Exercise disabled-profile host restore without modifying the host."""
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


class RestoreBootSupportTests(unittest.TestCase):
    def run_restore(self, record, *, engine_error=None):
        spec = importlib.util.spec_from_file_location('test_bootstrap_restore', ROOT / 'packaging/flatpak/remote-login-bootstrap.py')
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
            with contextlib.ExitStack() as stack:
                for obj, attr, value in [
                    (bootstrap.os, 'geteuid', lambda: 0), (bootstrap, 'host_prerequisites', lambda: None),
                    (bootstrap, 'digest', lambda _: 'a'*64), (bootstrap, 'unpack', unpack),
                    (bootstrap, 'capability', lambda: {'supported': False}),
                    (bootstrap, 'SETUP', setup), (bootstrap, 'ENTRY', entry), (bootstrap, 'RECEIPT', receipt),
                    (bootstrap.importlib.util, 'spec_from_file_location', lambda *a: SimpleNamespace(loader=loader)),
                    (bootstrap.importlib.util, 'module_from_spec', lambda _: deployer),
                    (enrollment, '_no_engines', Mock()), (enrollment, 'enable', Mock()),
                    (settings, 'read_settings', lambda: record), (live_setup, 'setup_lock', contextlib.nullcontext),
                    (capability, 'engine_launch_error', lambda _: engine_error),
                ]:
                    stack.enter_context(patch.object(obj, attr, value))
                stack.enter_context(patch.object(sys, 'path', list(sys.path)))
                try:
                    result = bootstrap.install(base, 1000, restore_only=True)
                    return result, installer, enrollment.enable
                except Exception as exc:
                    return exc, installer, enrollment.enable

    def test_restores_assets_without_enabling_or_changing_profile(self):
        record = SimpleNamespace(uid=1000, profile_variant='native', enabled=False, create_login_virtual_display=False)
        result, installer, enable = self.run_restore(record)
        self.assertTrue(result['success'])
        self.assertEqual(record.profile_variant, 'native')
        enable.assert_not_called()
        installer.install.assert_called_once()
        installer.rollback.assert_not_called()

    def test_rejects_other_owner_enabled_or_virtual_display(self):
        for changes in ({'uid': 1001}, {'enabled': True}, {'create_login_virtual_display': True}):
            values = dict(uid=1000, profile_variant='native', enabled=False, create_login_virtual_display=False)
            values.update(changes)
            result, installer, enable = self.run_restore(SimpleNamespace(**values))
            self.assertIsInstance(result, PermissionError)
            installer.install.assert_not_called()
            enable.assert_not_called()

    def test_failed_engine_validation_rolls_back(self):
        record = SimpleNamespace(uid=1000, profile_variant='native', enabled=False, create_login_virtual_display=False)
        result, installer, enable = self.run_restore(record, engine_error='bad engine')
        self.assertIsInstance(result, RuntimeError)
        installer.rollback.assert_called_once_with('backup', failed_install=True)
        enable.assert_not_called()
