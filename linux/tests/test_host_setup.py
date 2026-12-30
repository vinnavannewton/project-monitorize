import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from monitorize.platform import host_setup, system_setup


ROOT = Path(__file__).resolve().parents[2]


class HostSetupTest(unittest.TestCase):
    def setUp(self):
        host = patch.object(host_setup, '_host_only', return_value=None)
        host.start()
        self.addCleanup(host.stop)

    def test_setup_scopes_firewall_to_the_selected_network_snapshot(self):
        zones = [{'name': 'home'}, {'name': 'public'}]
        scope = {'available': True, 'running': True, 'zones': zones, 'fingerprint': 'f' * 64}
        helper = str(system_setup.HELPER)
        receipt = {'success': True, 'actions': {'firewall': {'success': True}}}
        with patch.object(host_setup.firewall_scope, 'discover', return_value=scope), \
             patch.object(system_setup, 'setup_helper_command', side_effect=lambda arguments: (
                 ['/usr/bin/pkexec', '--disable-internal-agent', helper, *arguments], None
             )), patch.object(host_setup, '_run_installed', return_value=receipt) as run, \
             patch('monitorize.config.settings.save_general_settings') as save:
            missing = host_setup.apply_setup(firewall=True)
            self.assertFalse(missing['success'])
            run.assert_not_called()
            self.assertEqual(host_setup.apply_setup(firewall=True, firewall_zones=['home']), receipt)
            command = run.call_args.args[1]
            self.assertEqual(command[:5], ['--firewall', '--firewall-zone', 'home', '--firewall-context', 'f' * 64])
            self.assertEqual(command[-1], run.call_args.kwargs['request_id'])
            save.assert_called_once_with(system_setup_decided=True)

    def test_setup_allows_polkit_restricted_firewall_with_auto_or_explicit_zones(self):
        scope = {'available': False, 'polkit_restricted': True, 'running': False, 'zones': [], 'fingerprint': '',
                 'message': 'Restricted by Polkit'}
        helper = str(system_setup.HELPER)
        receipt = {'success': True, 'actions': {'firewall': {'success': True}}}
        with patch.object(host_setup.firewall_scope, 'discover', return_value=scope), \
             patch.object(system_setup, 'setup_helper_command', side_effect=lambda arguments: (
                 ['/usr/bin/pkexec', '--disable-internal-agent', helper, *arguments], None
             )), patch.object(host_setup, '_run_installed', return_value=receipt) as run, \
             patch('monitorize.config.settings.save_general_settings'):
            self.assertEqual(host_setup.apply_setup(firewall=True), receipt)
            command = run.call_args.args[1]
            self.assertEqual(command[:2], ['--firewall', '--firewall-auto-zones'])
            self.assertNotIn('--firewall-zone', command)
            self.assertNotIn('--firewall-context', command)

            self.assertEqual(host_setup.apply_setup(firewall=True, firewall_zones=['public']), receipt)
            explicit_cmd = run.call_args.args[1]
            self.assertEqual(explicit_cmd[:3], ['--firewall', '--firewall-zone', 'public'])
            self.assertNotIn('--firewall-auto-zones', explicit_cmd)
            self.assertNotIn('--firewall-context', explicit_cmd)

            run.reset_mock()
            empty = host_setup.apply_setup(firewall=True, firewall_zones=[])
            self.assertFalse(empty['success'])
            self.assertIn('Select at least one', empty['message'])
            run.assert_not_called()

    def test_terminal_runner_preserves_setup_receipts_and_enables_the_text_agent(self):
        request = 'a' * 32
        receipt = {'protocol': 2, 'request_id': request, 'success': True}
        completed = subprocess.CompletedProcess([], 0, json.dumps(receipt), '')
        with patch.object(host_setup, '_read'), patch.object(host_setup.os, 'access', return_value=True), \
             patch.object(host_setup.subprocess, 'run', return_value=completed) as run:
            response = host_setup._run_installed(system_setup.HELPER, ['--input', '--request-id', request],
                                                 request_id=request)
        self.assertEqual(response, receipt)
        self.assertEqual(run.call_args.args[0], [
            '/usr/bin/pkexec', str(system_setup.HELPER), '--input', '--request-id', request,
        ])

    def test_terminal_runner_requires_a_trusted_terminal_capability_for_boot(self):
        with patch.object(host_setup, '_read'), patch.object(host_setup.os, 'access', return_value=True), \
             patch.object(host_setup, '_terminal_protocol', return_value=False), \
             patch.object(host_setup.subprocess, 'run') as run:
            result = host_setup._boot_request('disable')
        self.assertFalse(result['success'])
        self.assertIn('terminal setup support', result['message'])
        run.assert_not_called()

    def test_setup_never_executes_a_checkout_bootstrap(self):
        fallback = ['/usr/bin/pkexec', '/usr/bin/python3', '-I', '/tmp/source-maintenance.py', 'bootstrap']
        with patch.object(system_setup, 'system_setup_command', return_value=(fallback, None)), \
             patch.object(host_setup, '_run_installed') as run:
            result = host_setup.apply_setup(input_access=True)
        self.assertFalse(result['success'])
        run.assert_not_called()

    def test_flatpak_setup_authorizes_input_and_kms_together(self):
        def flatpak_command(arguments):
            return ['flatpak-spawn', '--host', 'pkexec', *arguments], None

        with patch.object(system_setup, '_is_flatpak', return_value=True), \
             patch.object(system_setup, 'flatpak_setup_command', side_effect=flatpak_command), \
             patch.object(host_setup, '_run_flatpak_setup', return_value={'success': True}) as run, \
             patch.object(host_setup, '_run_installed') as installed, \
             patch('monitorize.config.settings.save_general_settings'):
            result = host_setup.apply_setup(input_access=True, kms_binary=True)
        self.assertTrue(result['success'])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][3:6], ['--input', '--kms-bridge', '--request-id'])
        installed.assert_not_called()

    def test_flatpak_network_recovery_uses_only_its_fixed_action(self):
        with patch.object(system_setup, '_is_flatpak', return_value=True), \
             patch.object(system_setup, 'flatpak_setup_command', return_value=(['flatpak-helper'], None)) as command:
            self.assertEqual(system_setup.setup_helper_command(['--recover-networkmanager']), (['flatpak-helper'], None))
            self.assertIsNone(system_setup.setup_helper_command(['--recover-networkmanager', '--input'])[0])
        command.assert_called_once_with(['--recover-networkmanager'])

    def test_boot_controller_repairs_profile_before_enabling_controller(self):
        from monitorize.desktop import remote_login_controller
        from monitorize.platform import sunshine_service

        with patch.object(sunshine_service, 'get_sunshine_config_path', return_value=__file__), \
             patch.object(system_setup, 'prepare_current_remote_login_profile',
                          side_effect=ValueError('Unsafe profile')), \
             patch.object(remote_login_controller, 'configure') as configure:
            with self.assertRaisesRegex(ValueError, 'Unsafe profile'):
                host_setup._prepare_boot_controller()
        configure.assert_not_called()

    def test_boot_requires_a_matching_acknowledgement(self):
        with patch.object(host_setup, '_run_installed', return_value={'success': True, 'action': 'enable'}) as run:
            result = host_setup._boot_request('disable')
        run.assert_called_once_with(system_setup.HELPER, ['--remote-login', 'disable'], terminal=True)
        self.assertFalse(result['success'])
        self.assertTrue(result['outcome_unknown'])

    def test_failed_enrollment_restores_the_desktop_controller(self):
        readiness = {'available': True, 'supported': True, 'enabled': False, 'live_available': True}
        snapshot = object()
        with patch.object(system_setup, 'remote_login_setup_status', return_value=readiness), \
             patch.object(host_setup, '_terminal_protocol', return_value=True), \
             patch.object(host_setup, '_has_graphical_session', return_value=True), \
             patch.object(host_setup, '_prepare_boot_controller', return_value=snapshot), \
             patch.object(host_setup, '_boot_request', return_value={'success': False, 'cancelled': True}) as request, \
             patch('monitorize.desktop.remote_login_controller.restore_controller_snapshot') as restore:
            result = host_setup.apply_boot('enable')
        self.assertTrue(result['cancelled'])
        request.assert_called_once_with('enable-live', None)
        restore.assert_called_once_with(snapshot)

    def test_enrolls_for_next_boot_without_a_graphical_session(self):
        readiness = {'available': True, 'supported': True, 'enabled': False, 'live_available': False}
        result = {'success': True, 'reboot_required': True}
        with patch.object(system_setup, 'remote_login_setup_status', return_value=readiness), \
             patch.object(host_setup, '_terminal_protocol', return_value=True), \
             patch.object(host_setup, '_has_graphical_session', return_value=False), \
             patch.object(host_setup, '_prepare_boot_controller'), \
             patch.object(host_setup, '_boot_request', return_value=result) as request:
            response = host_setup.apply_boot('enable')
        request.assert_called_once_with('enable', None)
        self.assertTrue(response['configured'])
        self.assertTrue(response['reboot_required'])

    def test_terminal_authorization_selects_action_specific_policy(self):
        completed = subprocess.CompletedProcess([], 0, '{"success":true}', '')
        with patch.object(host_setup, '_read'), patch.object(host_setup.os, 'access', return_value=True), \
             patch.object(host_setup, '_terminal_protocol', return_value=True), \
             patch.object(host_setup.subprocess, 'run', return_value=completed) as run:
            result = host_setup._run_installed(system_setup.HELPER, ['--remote-login', 'disable'], terminal=True)
        self.assertTrue(result['success'])
        self.assertEqual(run.call_args.args[0], [
            '/usr/bin/pkexec', str(system_setup.HELPER), '--remote-login', 'disable',
        ])

    def test_terminal_cannot_wrap_or_reorder_restricted_setup_actions(self):
        import sys
        from monitorize.remote_login.terminal import _authorized_command
        from monitorize.platform.flatpak_remote_login import authorized_command
        expected = ['/usr/bin/pkexec', str(system_setup.HELPER), '--remote-login', 'disable']
        self.assertEqual(_authorized_command(['disable']), expected)
        with patch('monitorize.platform.flatpak_remote_login.host_command', return_value=['host']):
            self.assertEqual(authorized_command('disable', terminal=True), ['host', *expected])

        helper = ROOT / 'packaging/common/monitorize-system-setup'
        for arguments in (['--terminal', '--remote-login', 'disable'],
                          ['--kms-device', '1', '--kms-binary', '/fake', '--kms-inode', '2'],
                          ['--remote-login=disable'], ['--remote-log', 'disable']):
            with self.subTest(arguments=arguments):
                result = subprocess.run([sys.executable, '-I', str(helper), *arguments],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('error:', result.stderr)

    def test_flatpak_non_tty_fallback_disables_internal_pkexec_agent(self):
        from monitorize.platform import flatpak_remote_login

        completed = subprocess.CompletedProcess([], 0, '{"success": true}', '')
        with patch('monitorize.platform.flatpak_remote_login.open', side_effect=OSError('No tty'), create=True), \
             patch.object(flatpak_remote_login, 'host_command', return_value=['flatpak-spawn', '--host', '--directory=/']), \
             patch('monitorize.platform.polkit_agent.run_authorized', return_value=completed) as run:
            result = flatpak_remote_login.run_terminal_authorized('disable')
        self.assertIs(result, completed)
        command = run.call_args.args[0]
        self.assertIn('--disable-internal-agent', command)
        self.assertEqual(command, [
            'flatpak-spawn', '--host', '--directory=/', '/usr/bin/pkexec',
            '--disable-internal-agent', flatpak_remote_login.HELPER, '--remote-login', 'disable',
        ])

    def test_successful_boot_timeout_updates_desktop_saved_timeout(self):
        with patch.object(host_setup, '_terminal_protocol', return_value=True), \
             patch.object(host_setup, '_boot_request', return_value={'success': True}) as request, \
             patch('monitorize.config.settings.save_display_idle_timeout') as save:
            self.assertTrue(host_setup.apply_boot('timeout', seconds=30)['success'])
        request.assert_called_once_with('timeout', 30)
        save.assert_called_once_with(30)

    def test_terminal_policy_is_explicit_and_requires_admin_authentication(self):
        policy = ElementTree.parse(ROOT / 'packaging/common' / host_setup._POLICY.name)
        actions = {action.attrib['id'].split('.')[-1]: action for action in policy.findall('action')}
        terminal = actions['terminal-setup']
        for name in ('allow_any', 'allow_inactive', 'allow_active'):
            self.assertEqual(terminal.findtext('defaults/' + name), 'auth_admin')
        self.assertEqual(terminal.findtext("annotate[@key='org.freedesktop.policykit.exec.argv1']"), '--terminal')
        self.assertEqual(terminal.findtext("annotate[@key='org.freedesktop.policykit.exec.path']"),
                         str(host_setup._TERMINAL_ENTRY))
        self.assertEqual(actions['remote-login-setup'].findtext('defaults/allow_any'), 'no')

    def test_apply_boot_wifi_without_tty_still_runs_for_piped_password_stdin(self):
        with patch.object(host_setup, '_host_only', return_value=None), \
             patch.object(host_setup, '_has_controlling_tty', return_value=False), \
             patch.object(system_setup, '_is_flatpak', return_value=False), \
             patch('monitorize.platform.networkmanager_boot_wifi.WifiOperations.configure',
                   return_value={'success': True, 'uuid': 'u1'}) as configure:
            result = host_setup.apply_boot_wifi('u1', '2', 'pw')
        self.assertTrue(result['success'])
        configure.assert_called_once_with('u1', '2', 'pw')

    def test_host_cli_boot_wifi_status_marks_nm_error_as_unsuccessful(self):
        from types import SimpleNamespace
        from monitorize import host_cli
        args = SimpleNamespace(action='status', profile=None, password_stdin=False)
        with patch('monitorize.platform.host_setup.boot_wifi_status',
                   return_value={'profiles': [], 'status': {'code': 'unavailable', 'message': 'NM down'}}):
            result = host_cli._boot_wifi(args)
        self.assertFalse(result['success'])


if __name__ == '__main__':
    unittest.main()
