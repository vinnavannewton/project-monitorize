"""Repair authorization, untrusted inputs and lifecycle failure boundaries."""
from contextlib import nullcontext
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from monitorize.platform import remote_login_repair as client

ROOT = Path(__file__).resolve().parents[2]


def helper():
    spec = importlib.util.spec_from_file_location('repair_fixture', ROOT / 'packaging/remote-login/repair.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.helper = helper()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_snapshot_rejects_symlinks_nonregular_files_and_writable_inputs(self):
        source = self.root / 'source'
        source.write_text('data')
        target = self.root / 'copy'
        link = self.root / 'link'
        link.symlink_to(source)
        with self.assertRaises(OSError):
            self.helper.snapshot_file(link, target, os.getuid())
        source.chmod(0o666)
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            self.helper.snapshot_file(source, target, os.getuid())
        self.assertFalse(target.exists())
        fifo = self.root / 'fifo'
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            self.helper.snapshot_file(fifo, target, os.getuid())

    def test_snapshot_is_private_and_bounded(self):
        source = self.root / 'source'
        source.write_bytes(b'abc')
        target = self.root / 'copy'
        self.assertEqual(self.helper.snapshot_file(source, target, os.getuid()), 3)
        self.assertEqual(target.read_bytes(), b'abc')
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        with self.assertRaises(ValueError):
            self.helper.snapshot_file(source, self.root / 'small', os.getuid(), limit=2)

    def test_source_stage_cannot_touch_host_or_follow_directory_symlinks(self):
        stage = self.root / 'stage'
        stage.mkdir()
        (stage / 'link').symlink_to(self.root, target_is_directory=True)
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.helper.snapshot_stage(stage, self.root / 'copy', os.getuid(), deployer)
        (stage / 'link').unlink()
        (stage / 'host.py').write_text('untrusted')
        deployer.allowed.return_value = True
        deployer.HOST_FILES = {'host.py'}
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            self.helper.snapshot_stage(stage, self.root / 'copy', os.getuid(), deployer)
        deployer.validate_bundle.assert_not_called()

    def test_complete_bundle_survives_snapshot_and_transaction_without_changing_enrollment(self):
        from linux.tests.test_remote_login_deployment import DeploymentTests
        fixture = DeploymentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.complete_bundle()
        # Host support is already installed independently of the app stage.
        for source in list(fixture.stage.rglob('*')):
            if not source.is_file():
                continue
            relative = source.relative_to(fixture.stage).as_posix()
            if relative in fixture.module.HOST_FILES or relative.startswith('usr/lib/monitorize-vkms/'):
                target = fixture.root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
        settings = fixture.root / 'etc/monitorize/remote-login.json'
        settings.parent.mkdir(parents=True)
        original = json.dumps({'enabled': True, 'uid': os.getuid(), 'pairing': 'fixture'})
        settings.write_text(original)
        validate = fixture.module.validate_bundle
        with patch.object(fixture.module, 'validate_bundle', wraps=validate), \
             patch.object(fixture.module, 'package_owner', return_value=None):
            snapshot = self.helper.snapshot_stage(fixture.stage, self.root / 'snapshot', os.getuid(), fixture.module)
            backup = fixture.installer.install(snapshot)
        self.assertTrue((backup / 'manifest.json').is_file())
        self.assertEqual(settings.read_text(), original)
        self.assertEqual((fixture.root / fixture.module.ENGINE).read_bytes(), (fixture.stage / fixture.module.ENGINE).read_bytes())
        repair = fixture.root / 'usr/libexec/monitorize/remote-login/repair.py'
        self.assertEqual(stat.S_IMODE(repair.stat().st_mode), 0o755)

    def test_source_repair_refuses_package_owned_files_before_pausing(self):
        stage = self.root / 'stage'
        stage.mkdir()
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        deployer.Installer.return_value.assert_unmanaged.side_effect = ValueError('package owned')
        with patch.object(self.helper, 'guard') as guard:
            with self.assertRaisesRegex(ValueError, 'package owned'):
                self.helper.repair_source(stage, deployer)
        guard.assert_not_called()
        deployer.Installer.return_value.install.assert_not_called()

    def test_source_failure_resumes_existing_services(self):
        stage = self.root / 'stage'
        stage.mkdir()
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        deployer.Installer.return_value.install.side_effect = RuntimeError('rolled back')
        with patch.object(self.helper, 'guard') as guard, patch.object(self.helper, 'run', return_value='loaded'), \
             patch.object(self.helper, 'setup_lock', return_value=nullcontext()):
            with self.assertRaisesRegex(RuntimeError, 'rolled back'):
                self.helper.repair_source(stage, deployer)
        self.assertEqual([call.args for call in guard.call_args_list], [('--prepare', 'upgrade'), ('--resume',)])

    def test_first_source_setup_rolls_back_files_if_enrollment_fails(self):
        stage = self.root / 'stage'
        stage.mkdir()
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install', 'rollback'])
        installer = deployer.Installer.return_value
        with patch.object(self.helper, 'run', return_value='not-found'), \
             patch.object(self.helper, 'setup_lock', return_value=nullcontext()), \
             patch.object(self.helper.Path, 'exists', return_value=False), \
             patch.object(self.helper, 'enroll_source', side_effect=RuntimeError('input setup failed')):
            with self.assertRaisesRegex(RuntimeError, 'input setup failed'):
                self.helper.repair_source(stage, deployer, enroll_uid=1000)
        installer.rollback.assert_called_once_with(installer.install.return_value, failed_install=True)

    def test_first_source_setup_configures_input_before_enrollment(self):
        from monitorize.remote_login import enrollment

        with patch.object(enrollment, '_no_engines'), \
             patch.object(enrollment, '_groups', side_effect=RuntimeError('uinput missing')), \
             patch.object(enrollment, 'enable', return_value={'success': True}) as enable, \
             patch.object(self.helper, 'run', return_value='{"success": true}') as run, \
             patch('sys.path', []):
            result = self.helper.enroll_source(1000)
        run.assert_called_once_with([sys.executable, '-I', '/usr/libexec/monitorize/monitorize-system-setup', '--input'])
        enable.assert_called_once_with(1000, desktop_backend='compositor')
        self.assertEqual(result, {'success': True, 'action': 'enable-compositor'})

    def test_failed_rollback_leaves_services_paused(self):
        stage = self.root / 'stage'
        stage.mkdir()
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        error = RuntimeError('rollback needs attention; backup retained')
        error.rollback_failed = True
        deployer.Installer.return_value.install.side_effect = error
        with patch.object(self.helper, 'guard') as guard, patch.object(self.helper, 'run', return_value='loaded'), \
             patch.object(self.helper, 'setup_lock', return_value=nullcontext()):
            with self.assertRaisesRegex(RuntimeError, 'Services remain paused'):
                self.helper.repair_source(stage, deployer)
        guard.assert_called_once_with('--prepare', 'upgrade')

    def test_individually_owned_asset_is_not_replaced_by_source_repair(self):
        stage = self.root / 'stage'
        stage.mkdir()
        (stage / 'asset').write_text('source')
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        deployer.package_owner.return_value = 'another-package'
        with patch.object(self.helper, 'guard') as guard:
            with self.assertRaisesRegex(ValueError, 'belongs to a package'):
                self.helper.repair_source(stage, deployer)
        guard.assert_not_called()

    def test_connected_client_rejection_does_not_install_or_force_disconnect(self):
        stage = self.root / 'stage'
        stage.mkdir()
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        with patch.object(self.helper, 'guard', side_effect=RuntimeError('client connected')) as guard:
            with self.assertRaisesRegex(RuntimeError, 'client connected'):
                self.helper.repair_source(stage, deployer)
        guard.assert_called_once_with('--prepare', 'upgrade')
        deployer.Installer.return_value.install.assert_not_called()

    def test_success_returns_backup_and_resumes(self):
        stage = self.root / 'stage'
        stage.mkdir()
        deployer = Mock()
        deployer.Installer.return_value = Mock(spec=['assert_unmanaged', 'install'])
        deployer.Installer.return_value.install.return_value = '/var/lib/monitorize/backup'
        with patch.object(self.helper, 'guard') as guard, patch.object(self.helper, 'run', return_value='loaded'), \
             patch.object(self.helper, 'setup_lock', return_value=nullcontext()):
            result = self.helper.repair_source(stage, deployer)
        self.assertTrue(result['success'])
        self.assertEqual(result['backup'], '/var/lib/monitorize/backup')
        self.assertEqual(guard.call_args.args, ('--resume',))

    def test_privileged_helper_rejects_removed_native_package_actions(self):
        import io
        for kind in ('pacman', 'deb', 'rpm'):
            with self.subTest(kind=kind), patch('sys.argv', ['repair', '--kind', kind, '--input', '/tmp/package']), \
                 patch('sys.stderr', new=io.StringIO()), patch.object(self.helper, 'run') as run:
                with self.assertRaises(SystemExit) as error:
                    self.helper.main()
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_package_managed_install_cannot_launch_a_repair_or_reinstall(self):
        with patch.object(client, 'repair_options', return_value={'repair_kind': '', 'repair_message': 'Package managed'}), \
             patch.object(client.subprocess, 'run') as run:
            result = client.repair_remote_login()
        self.assertFalse(result['success'])
        run.assert_not_called()

    def test_rpm_ownership_is_found_when_debian_tools_are_also_installed(self):
        def query(command, **kwargs):
            return subprocess.CompletedProcess(command, 0 if command[0] == '/usr/bin/rpm' else 1, '', '')
        with patch.object(client.Path, 'is_file', return_value=True), \
             patch.object(client.subprocess, 'run', side_effect=query):
            self.assertEqual(client.owning_package_manager(Path('/usr/libexec/monitorize/sunshine')), 'rpm')

    def test_owning_package_manager_uses_subprocess_without_polkit_retry(self):
        with patch.object(client.Path, 'is_file', return_value=True), \
             patch.object(client, 'run_authorized') as authorize, \
             patch.object(client.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 127, '', 'failed')) as run:
            with self.assertRaises(ValueError):
                client.owning_package_manager(Path('/usr/libexec/monitorize/sunshine'))
        authorize.assert_not_called()
        run.assert_called_once()

    def test_package_owned_assets_have_no_graphical_reinstall_action(self):
        with patch.object(client, 'owning_package_manager', return_value='pacman'), \
             patch.object(client.Path, 'exists', return_value=True), \
             patch.object(client.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch('monitorize.remote_login.capability.source_engine_update_error', return_value='mismatch'):
            result = client.repair_options(repository=ROOT)
        self.assertEqual(result['repair_kind'], '')
        self.assertTrue(result['repair_needed'])

    def test_source_unowned_install_supports_bootstrapping_without_installed_helper(self):
        with patch.object(client, 'owning_package_manager', return_value=''), \
             patch.object(client.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch('monitorize.remote_login.capability.source_engine_update_error', return_value='mismatch'):
            result = client.repair_options(repository=ROOT)
        self.assertEqual(result['repair_kind'], 'source')

    def test_source_repair_stages_selected_engine_and_uses_polkit_without_terminal(self):
        repository = self.root / 'repository'
        (repository / 'scripts').mkdir(parents=True)
        (repository / 'scripts/stage-remote-login.py').symlink_to(ROOT / 'scripts/stage-remote-login.py')
        binary = repository / 'external/sunshine/build/sunshine'
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b'\x7fELF MONITORIZE_CONTROL_PROTOCOL=1 MONITORIZE_STRICT_KMS_OUTPUT_MISSING')
        assets = repository / 'assets'
        (assets / 'web').mkdir(parents=True)
        (assets / 'web/index.html').write_text('web')
        absent = self.root / 'absent-helper'
        seen = []
        def launch(command, **kwargs):
            stage = Path(command[command.index('--input') + 1])
            seen.append(stage)
            self.assertEqual((stage / 'usr/libexec/monitorize/sunshine').read_bytes(), binary.read_bytes())
            self.assertTrue((stage / 'usr/libexec/monitorize/remote-login/repair.py').is_file())
            self.assertEqual(command[:4], ['/usr/bin/pkexec', '--disable-internal-agent', '/usr/bin/python3', '-I'])
            self.assertEqual(command[command.index('--kind') + 1], 'source')
            return subprocess.CompletedProcess(command, 0, json.dumps({'success': True, 'message': 'Repaired'}), '')
        external = self.root / 'external-sunshine'
        external.write_bytes(b'outside checkout')
        installer = repository / 'linux/scripts/install.sh'
        installer.parent.mkdir(parents=True)
        installer.touch()
        with patch.object(client, 'HELPER', absent), \
             patch.object(client, 'repair_options', return_value={'repair_kind': 'source'}), \
             patch.object(client.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch('monitorize.platform.sunshine_service.get_sunshine_candidates', return_value=[[str(external)], [str(binary)]]), \
             patch('monitorize.platform.sunshine_service._sunshine_bundles', return_value=[(str(external), str(assets)), (str(binary), str(assets))]), \
             patch('monitorize.remote_login.capability.engine_launch_error', return_value=''), \
             patch.object(client.subprocess, 'run', side_effect=launch):
            from monitorize.remote_login.capability import source_engine_update_error
            warning = source_engine_update_error(repository=repository, installed=external)
            self.assertIn(str(binary), warning)
            result = client.repair_remote_login(repository=repository)
        self.assertTrue(result['success'])
        self.assertFalse(seen[0].exists())

    def test_source_repair_preserves_external_bundle_and_rejects_escaping_symlinks(self):
        repository = self.root / 'checkout'
        repository.mkdir()
        outside = self.root / 'outside'
        outside.write_bytes(b'outside')
        (repository / 'sunshine').symlink_to(outside)
        with patch.object(client, 'repair_options', return_value={'repair_kind': 'source'}), \
             patch.object(client.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch.object(client, 'run_authorized') as execute:
            result = client.repair_remote_login(repository=repository, bundle=(repository / 'sunshine', repository))
            self.assertFalse(result['success'])
            self.assertIn('External engines', result['message'])
            execute.assert_not_called()
            self.assertEqual(outside.read_bytes(), b'outside')

    def test_failed_preparation_cancels_only_its_own_new_receipt(self):
        with patch.object(self.helper.Path, 'exists', side_effect=[False, True]), \
             patch.object(self.helper, 'guard', side_effect=[RuntimeError('pause failed'), None]) as guard:
            with self.assertRaisesRegex(RuntimeError, 'pause failed'):
                self.helper.prepare_upgrade()
        self.assertEqual([call.args for call in guard.call_args_list], [('--prepare', 'upgrade'), ('--resume',)])

    def test_missing_polkit_disables_repair_with_explanation(self):
        with patch.object(client, 'owning_package_manager', return_value=''), \
             patch.object(client.shutil, 'which', return_value=None), \
             patch('monitorize.remote_login.capability.source_engine_update_error', return_value=''):
            self.assertFalse(client.repair_options(repository=ROOT)['repair_kind'])


if __name__ == '__main__':
    unittest.main()
