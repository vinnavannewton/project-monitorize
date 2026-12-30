"""VKMS Settings adapter tests never fetch the network or run privileged commands."""
import json
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from monitorize.platform import update_versions as versions, vkms_management as m


class VkmsManagementTests(unittest.TestCase):
    def completed(self, code=0, value=None, stderr=''):
        return subprocess.CompletedProcess([], code, json.dumps(value or {}), stderr)

    def test_new_verifier_and_installed_version_are_used_outside_app_venv(self):
        value = dict(schema_version=1, state='working', installed=True, checks=[])
        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', return_value=self.completed(value=value)) as run, \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=True), read_text=Mock(return_value='1.0\n'))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))):
            result = m.verify()
        self.assertEqual(result['state'], 'working')
        self.assertEqual(result['version'], '1.0')
        self.assertEqual(run.call_args.args[0], ['/usr/bin/monitorize-vkms', 'verify', '--json'])

    def test_verify_detects_package_managed_vs_source_managed(self):
        value = dict(schema_version=1, state='working', installed=True, checks=[])
        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', return_value=self.completed(value=value)), \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=True), read_text=Mock(return_value='1.6\n'))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))), \
             patch.object(m, 'SOURCE_RECORD', Mock(is_file=Mock(return_value=False))), \
             patch.object(m, '_is_package_owned', return_value=True):
            result = m.verify()
        self.assertTrue(result['package_managed'])
        self.assertEqual(result['install_method'], 'package')
        self.assertIn('package manager', result['package_managed_notice'])

        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', return_value=self.completed(value=value)), \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=True), read_text=Mock(return_value='1.6\n'))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))), \
             patch.object(m, 'SOURCE_RECORD', Mock(is_file=Mock(return_value=True))):
            result = m.verify()
        self.assertFalse(result['package_managed'])
        self.assertEqual(result['install_method'], 'source')
        self.assertEqual(result['package_managed_notice'], '')

    def test_old_cli_uses_read_only_json_diagnostics(self):
        legacy = dict(success=True, all_passed=True, checks=[])
        pretty = subprocess.CompletedProcess([], 0, json.dumps(legacy, indent=2), '')
        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', side_effect=[self.completed(2, stderr="invalid choice: 'verify'"), pretty, subprocess.CompletedProcess([], 0, 'active', ''), subprocess.CompletedProcess([], 0, m.os.uname().release, '')]) as run, \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=False))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))):
            self.assertEqual(m.verify()['state'], 'working')
        self.assertEqual(run.call_args_list[1].args[0], ['/usr/bin/monitorize-vkms', 'doctor', '--json'])

    def test_timeout_and_malformed_response_are_not_absence(self):
        for effect in (subprocess.TimeoutExpired('verify', 20), self.completed(value={'state': 'working'})):
            with self.subTest(effect=effect), patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
                 patch.object(m.subprocess, 'run', side_effect=effect if isinstance(effect, Exception) else None,
                              return_value=effect if not isinstance(effect, Exception) else None):
                value = m.verify()
                self.assertTrue(value['installed'])
                self.assertEqual(value['state'], 'could_not_verify')

    def test_update_preparation_does_not_install_and_binds_exact_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'monitorize_vkms').mkdir()
            (root / 'monitorize_vkms/managed_install.py').write_text('fixture')
            responses = [str(root), next(iter(m.OFFICIAL_REMOTES)), 'main', '', 'b' * 40, '', '0', '', 'a' * 40]
            with patch.object(m, 'source_checkout', return_value=root), patch.object(m, 'git', side_effect=responses) as git, \
                 patch.object(m.os, 'geteuid', return_value=1000), patch.object(m.subprocess, 'Popen') as process:
                value = m.prepare_update()
                process.assert_not_called()
            self.assertEqual(value['revision'], 'a' * 40)
            self.assertFalse(value['up_to_date'])
            self.assertIn(('fetch', 'origin', 'main'), [c.args[1:] for c in git.call_args_list])

    def test_dirty_source_is_preserved_without_fetch(self):
        root = Path('/fixture')
        responses = [str(root), next(iter(m.OFFICIAL_REMOTES)), 'main', ' M install.sh']
        with patch.object(m, 'source_checkout', return_value=root), patch.object(m, 'git', side_effect=responses) as git, \
             patch.object(m.os, 'geteuid', return_value=1000):
            with self.assertRaisesRegex(ValueError, 'local changes'):
                m.prepare_update()
        self.assertFalse(any('fetch' in c.args for c in git.call_args_list))

    def test_install_has_no_timeout_and_reports_authorization_cancellation(self):
        process = Mock(stdout=iter(['authentication cancelled\n']))
        process.wait.return_value = 126
        with patch.object(m.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch.object(m.subprocess, 'Popen', return_value=process) as spawn:
            result = m.install_update(dict(checkout='/fixture with spaces', revision='a' * 40))
        self.assertTrue(result['cancelled'])
        self.assertNotIn('timeout', spawn.call_args.kwargs)
        self.assertIn('/fixture with spaces/monitorize_vkms/managed_install.py', spawn.call_args.args[0])

    def test_install_missing_result_is_unknown_and_not_replayed(self):
        process = Mock(stdout=iter(['installer interrupted\n']))
        process.wait.return_value = 1
        with patch.object(m.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch.object(m.subprocess, 'Popen', return_value=process) as spawn:
            result = m.install_update(dict(checkout='/fixture', revision='a' * 40))
        self.assertTrue(result['outcome_unknown'])
        self.assertEqual(spawn.call_count, 1)

    def test_started_installer_is_never_replayed_even_after_log_truncation(self):
        process = Mock(stdout=iter(['{"management_started": true}\n', 'x' * 70000,
                                   'No authentication agent found\n']))
        process.wait.return_value = 127
        with patch.object(m.shutil, 'which', return_value='/usr/bin/pkexec'), \
             patch.object(m.subprocess, 'Popen', return_value=process) as spawn, \
             patch('monitorize.platform.polkit_agent.start_agent') as agent:
            result = m.install_update(dict(checkout='/fixture', revision='a' * 40))
        self.assertTrue(result['outcome_unknown'])
        self.assertEqual(spawn.call_count, 1)
        agent.assert_not_called()

    def test_reinstall_uses_current_revision_without_network_or_merge(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'monitorize_vkms').mkdir()
            (root / 'monitorize_vkms/managed_install.py').write_text('fixture')
            responses = [str(root), next(iter(m.OFFICIAL_REMOTES)), 'main', '', 'b' * 40]
            with patch.object(m, 'source_checkout', return_value=root), \
                 patch.object(m, 'git', side_effect=responses) as git, \
                 patch.object(m.os, 'geteuid', return_value=1000):
                value = m.prepare_update(reinstall=True)
            self.assertEqual(value['revision'], 'b' * 40)
            commands = [call.args[1] for call in git.call_args_list]
            self.assertNotIn('fetch', commands)
            self.assertNotIn('merge', commands)

    def test_update_marks_unchanged_remote_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'monitorize_vkms').mkdir()
            (root / 'monitorize_vkms/managed_install.py').write_text('fixture')
            responses = [str(root), next(iter(m.OFFICIAL_REMOTES)), 'main', '', 'a' * 40,
                         '', '0', '', 'a' * 40]
            with patch.object(m, 'source_checkout', return_value=root), \
                 patch.object(m, 'git', side_effect=responses), \
                 patch.object(m, 'installed_source_matches', return_value=True), \
                 patch.object(m.os, 'geteuid', return_value=1000):
                self.assertTrue(m.prepare_update()['up_to_date'])

    def test_expired_recovery_uses_fixed_polkit_action_and_bound_revision(self):
        process=Mock(stdout=iter(['{"success":true}\n']))
        process.wait.return_value=0
        with patch.object(m.shutil,'which',return_value='/usr/bin/pkexec'), \
             patch.object(m.subprocess,'Popen',return_value=process) as spawn:
            result=m.install_update(dict(checkout='/fixture with spaces',revision='a'*40),resume_expired=True)
        self.assertTrue(result['success'])
        command=spawn.call_args.args[0]
        self.assertEqual(command, ['/usr/bin/pkexec','--disable-internal-agent','/usr/bin/python3','-I','-B',
            '/fixture with spaces/monitorize_vkms/managed_install.py','resume-expired','--revision','a'*40])
        self.assertNotIn('shell',spawn.call_args.kwargs)

    def test_verify_surfaces_unprepared_newer_kernel_warning_and_ignores_older(self):
        value = dict(
            schema_version=1,
            state='working',
            installed=True,
            checks=[],
            kernel_builds=[
                {'kernel': '0.0.1-1.fc45.x86_64', 'state': 'build_failed', 'detail': 'old failure'},
                {'kernel': '999.0.0-1.fc45.x86_64', 'state': 'prepared', 'detail': 'ready'},
                {'kernel': '999.0.1-1.fc45.x86_64', 'state': 'waiting_headers', 'detail': 'missing kernel-devel'},
            ],
        )
        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', return_value=self.completed(value=value)), \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=True), read_text=Mock(return_value='1.6\n'))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))):
            result = m.verify()
        self.assertEqual(result['state'], 'working')
        self.assertIn('999.0.1-1.fc45.x86_64', result['unprepared_kernel_warning'])
        self.assertIn('waiting_headers', result['unprepared_kernel_warning'])
        self.assertNotIn('0.0.1-1.fc45.x86_64', result['unprepared_kernel_warning'])

    def test_unprepared_kernel_warning_covers_building_failed_and_clears_when_prepared(self):
        self.assertEqual(
            m._unprepared_kernel_warning(
                [{'kernel': '7.3.10-300.fc45.x86_64', 'state': 'prepared'}],
                running_kernel='7.3.8-300.fc45.x86_64',
            ),
            '',
        )
        building_warning = m._unprepared_kernel_warning(
            [{'kernel': '7.3.10-300.fc45.x86_64', 'state': 'building'}],
            running_kernel='7.3.8-300.fc45.x86_64',
        )
        self.assertIn('still preparing', building_warning)
        self.assertIn('building', building_warning)
        failed_warning = m._unprepared_kernel_warning(
            [{'kernel': '7.3.10-300.fc45.x86_64', 'state': 'build_failed'}],
            running_kernel='7.3.8-300.fc45.x86_64',
        )
        self.assertIn('not ready', failed_warning)
        self.assertIn('build_failed', failed_warning)

    def test_running_kernel_header_detection_covers_present_recognized_and_custom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'etc').mkdir()
            (root / 'etc/os-release').write_text('ID=cachyos\nID_LIKE=arch\n')
            missing_cachyos = m.detect_running_kernel_headers('6.14.2-2-cachyos', root=root, version='1.6')
            self.assertFalse(missing_cachyos['headers_present'])
            self.assertTrue(missing_cachyos['recognized'])
            self.assertEqual(missing_cachyos['install_command'], 'sudo pacman -S --needed linux-cachyos-headers')
            self.assertIn('sudo pacman -S --needed linux-cachyos-headers', missing_cachyos['message'])

            missing_cachyos_lto = m.detect_running_kernel_headers('6.14.2-2-cachyos-bore-lto', root=root, version='1.6')
            self.assertTrue(missing_cachyos_lto['recognized'])
            self.assertEqual(missing_cachyos_lto['install_command'], 'sudo pacman -S --needed linux-cachyos-bore-lto-headers')

            for custom_k in ('7.3.10-custom-local', '7.3.10-arch-custom', '6.14.2-2-cachyos-mycustom'):
                missing_custom = m.detect_running_kernel_headers(custom_k, root=root, version='1.6')
                self.assertFalse(missing_custom['headers_present'])
                self.assertTrue(missing_custom['custom_kernel'])
                self.assertEqual(missing_custom['install_command'], '')
                self.assertIn(custom_k, missing_custom['message'])
                self.assertIn('custom kernel', missing_custom['message'].lower())

            build = root / 'lib/modules/7.3.10-custom-local/build'
            (build / 'include/generated').mkdir(parents=True)
            (build / 'Makefile').write_text('VERSION = 7\n')
            (build / 'include/generated/utsrelease.h').write_text('#define UTS_RELEASE "7.3.10-custom-local"\n')
            present_custom = m.detect_running_kernel_headers('7.3.10-custom-local', root=root, version='1.6')
            self.assertTrue(present_custom['headers_present'])
            self.assertEqual(present_custom['status'], 'ready')

    def test_verify_surfaces_missing_headers_notice_for_running_kernel_and_secure_boot_mok(self):
        missing_info = m._build_kernel_headers_info(
            '7.3.10-custom-local',
            makefile_present=False,
            headers_present=False,
            os_release_text='ID=arch\n',
            version='1.6',
        )
        value = dict(
            schema_version=1,
            state='needs_attention',
            installed=True,
            checks=[{'name': 'Module installed for running kernel', 'status': 'FAIL', 'detail': ''}],
            kernel_builds=[
                {'kernel': '7.3.10-custom-local', 'state': 'waiting_headers', 'detail': missing_info['message']},
                {
                    'kernel': '999.0.1-1.fc45.x86_64',
                    'state': 'needs_attention',
                    'detail': 'Certificate enrollment check failed (exit 0): /var/lib/dkms/mok.pub is not enrolled',
                },
            ],
        )
        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', return_value=self.completed(value=value)), \
             patch.object(m, 'detect_running_kernel_headers', return_value=missing_info), \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=True), read_text=Mock(return_value='1.6\n'))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))):
            result = m.verify()
        self.assertIn('7.3.10-custom-local', result['missing_headers_notice'])
        self.assertIn('custom kernel', result['missing_headers_notice'].lower())
        self.assertIn('not enrolled', result['unprepared_kernel_warning'])

        # Running-kernel Secure Boot MOK failure surfaces directly in secure_boot_notice.
        present_info = m._build_kernel_headers_info(
            '7.3.10-arch1-1',
            makefile_present=True,
            headers_present=True,
            os_release_text='ID=arch\n',
            version='1.6',
        )
        sb_value = dict(
            schema_version=1,
            state='needs_attention',
            installed=True,
            checks=[{'name': 'Module installed for running kernel', 'status': 'FAIL', 'detail': ''}],
            kernel_headers=present_info,
            kernel_builds=[
                {
                    'kernel': '7.3.10-arch1-1',
                    'state': 'needs_attention',
                    'detail': 'Secure Boot: /var/lib/dkms/mok.pub is not enrolled. Run "sudo mokutil --import /var/lib/dkms/mok.pub".',
                },
            ],
        )
        with patch.object(m.shutil, 'which', return_value='/usr/bin/monitorize-vkms'), \
             patch.object(m.subprocess, 'run', return_value=self.completed(value=sb_value)), \
             patch.object(m, 'VERSION', Mock(is_file=Mock(return_value=True), read_text=Mock(return_value='1.6\n'))), \
             patch.object(m, 'REBOOT_RECORD', Mock(is_file=Mock(return_value=False))):
            sb_result = m.verify()
        self.assertEqual(sb_result['missing_headers_notice'], '')
        self.assertIn('sudo mokutil --import /var/lib/dkms/mok.pub', sb_result['secure_boot_notice'])


class UpdateVersionsTest(unittest.TestCase):
    def test_desktop_release_ignores_android_drafts_and_prereleases(self):
        def release(tag, **flags):
            return {"tag_name": tag, "published_at": "2026-11-15", **flags}

        entries = [release("monitorize-v0.43", draft=True), release("monitorize-v0.44", prerelease=True),
                   release("android-v9.0"), release("monitorize-v0.9"), release("monitorize-v0.41")]
        with patch.object(versions, "urlopen", return_value=BytesIO(json.dumps(entries).encode())) as fetch:
            latest, url = versions.latest_project_release()
        self.assertEqual(latest, "0.41")
        self.assertEqual(url, f"{versions.PROJECT_URL}/releases/tag/monitorize-v0.41")
        fetch.assert_called_once_with(versions.PROJECT_RELEASES, timeout=4)

    def test_vkms_version_and_update_status(self):
        with patch.object(versions, "urlopen", return_value=BytesIO(b"1.10\n")):
            latest, url = versions.latest_vkms_version()
        self.assertEqual(versions.update_status("1.9", latest, url)["state"], "available")
        self.assertEqual(versions.update_status("1.10.0", latest)["state"], "current")
        self.assertEqual(versions.update_status("1.11", latest)["state"], "unknown")
        self.assertEqual(versions.update_status("1.10", "")["state"], "unknown")
