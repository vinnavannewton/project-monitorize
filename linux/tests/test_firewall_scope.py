"""Network consent, stale authorization, and read-only drift detection."""
import subprocess
import unittest
from unittest.mock import patch

from monitorize.platform import firewall_scope as scope
from monitorize.platform import system_setup


class FirewallScopeTests(unittest.TestCase):
    def test_inactive_daemon_can_finish_its_ten_second_connection_retry(self):
        def run(command, **kwargs):
            if kwargs['timeout'] <= 10.42:
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return subprocess.CompletedProcess(command, 252, '',
                'Waiting on dbus connection...\nnot running\n')
        with patch.object(scope.subprocess, 'run', side_effect=run) as process:
            current = scope.snapshot('/usr/bin/firewall-cmd')
        self.assertFalse(current['running'])
        self.assertEqual(current['zones'], [])
        self.assertEqual(process.call_count, 1)

    def test_longer_state_deadline_does_not_hide_probe_failures(self):
        command = ['/usr/bin/firewall-cmd', '--get-active-zones']
        with patch.object(scope.subprocess, 'run',
                          side_effect=subprocess.TimeoutExpired(command, 15)):
            with self.assertRaises(subprocess.TimeoutExpired):
                scope.snapshot(command[0])
        with patch.object(scope.subprocess, 'run', return_value=
                          subprocess.CompletedProcess(command, 1, '', 'Access denied')):
            with self.assertRaisesRegex(RuntimeError, 'Access denied'):
                scope.snapshot(command[0])

    def test_other_firewall_queries_keep_the_short_deadline(self):
        command = ['/usr/bin/firewall-cmd', '--get-default-zone']
        with patch.object(scope.subprocess, 'run', return_value=
                          subprocess.CompletedProcess(command, 0, '', '')) as process:
            scope.execute(command)
        self.assertEqual(process.call_args.kwargs['timeout'], 5)

    def test_client_sends_explicit_scope_as_separate_arguments(self):
        with patch.object(system_setup, 'setup_helper_command', side_effect=lambda args:(args,None)):
            command, error = system_setup.system_setup_command(False, True, request_id='a' * 32,
                firewall_zones=['home'], firewall_context='b' * 64)
            self.assertIsNone(error)
            self.assertIn('--firewall-zone', command)
            self.assertEqual(command[command.index('--firewall-zone')+1], 'home')
            self.assertEqual(command[command.index('--firewall-context')+1], 'b' * 64)
            for zones in (['home; touch /tmp/unsafe'], ['--trusted']):
                command, error = system_setup.system_setup_command(False, True, firewall_zones=zones)
                self.assertIsNone(command)
                self.assertFalse(error['success'])

    def inspect(self, active='home\n  interfaces: wlan0\ndocker\n  interfaces: docker0\n'):
        def run(command):
            text = active if '--get-active-zones' in command else 'public' if '--get-default-zone' in command else 'running'
            return subprocess.CompletedProcess(command, 0, text, '')
        return scope.snapshot('firewall-cmd', run)

    def test_multiple_networks_need_explicit_consent(self):
        current = self.inspect()
        with self.assertRaisesRegex(RuntimeError, 'Choose'):
            scope.choose_zones(current)
        self.assertEqual(scope.choose_zones(current, ['home']), ['home'])
        with self.assertRaises(ValueError):
            scope.choose_zones(current, [])
        with self.assertRaises(ValueError):
            scope.choose_zones(current, ['unseen'])
        single = self.inspect('home\n  interfaces: wlan0\n')
        with self.assertRaisesRegex(RuntimeError, 'Choose'):
            scope.choose_zones(single, None, single['fingerprint'])

    def test_authorization_rejects_network_change_even_with_same_zone_name(self):
        before = self.inspect('home\n  interfaces: wlan0\n')
        after = self.inspect('home\n  interfaces: enp1s0\n')
        with self.assertRaisesRegex(RuntimeError, 'changed during authorization'):
            scope.choose_zones(after, ['home'], before['fingerprint'])

    def test_no_active_interfaces_uses_the_default_zone(self):
        current = self.inspect('')
        self.assertEqual(scope.choose_zones(current), ['public'])
        self.assertTrue(current['zones'][0]['default'])

    def test_new_zone_prompts_but_previously_declined_zone_does_not(self):
        current = self.inspect()
        saved = scope.evidence(current, ['home'])
        calls = []
        def run(command):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, ' '.join(scope.PORTS), '')
        self.assertTrue(scope.assess(current, saved, 'firewall-cmd', run)['scope_current'])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all('--zone=home' in command and '--list-ports' in command for command in calls))
        changed = self.inspect('home\n  interfaces: wlan0\ndocker\n  interfaces: docker0\nwork\n  interfaces: eth0\n')
        self.assertTrue(scope.assess(changed, saved)['needs_attention'])
        self.assertIn('work', scope.assess(changed, saved)['message'])

    def test_missing_runtime_or_persistent_ports_invalidates_success(self):
        current = self.inspect('home\n  interfaces: wlan0\n')
        saved = scope.evidence(current, ['home'])
        for missing in (False, True):
            def run(command):
                text = '' if ('--permanent' in command) == missing else ' '.join(scope.PORTS)
                return subprocess.CompletedProcess(command, 0, text, '')
            self.assertFalse(scope.assess(current, saved, 'firewall-cmd', run)['scope_current'])

    def test_merged_ranges_count_as_coverage_and_mdns_is_required(self):
        self.assertTrue(scope.covers_ports(['50000-52000/tcp', '50000-52000/udp', '5353/udp']))
        self.assertFalse(scope.covers_ports([port for port in scope.PORTS if port != '5353/udp']))

    def test_manager_change_and_old_receipts_require_review(self):
        current = self.inspect()
        self.assertTrue(scope.assess(current, {})['needs_attention'])
        saved = scope.evidence(current, ['home'])
        self.assertTrue(scope.assess(scope.snapshot(None), saved)['needs_attention'])
        self.assertFalse(scope.assess(current, None)['needs_attention'])

    def test_discovery_failure_is_not_readiness(self):
        with patch.object(scope, 'snapshot', side_effect=RuntimeError('Access denied')):
            result = scope.discover()
        self.assertFalse(result['available'])
        self.assertFalse(result['scope_current'])
        self.assertTrue(result['needs_attention'])

    def test_latest_receipt_overrides_historical_success(self):
        saved = scope.evidence(self.inspect(), ['home'])
        receipt = dict(history={'firewall': dict(state='succeeded', evidence=saved)}, actions={})
        with patch('monitorize.platform.setup_state.read_receipt', return_value=receipt):
            self.assertEqual(scope.saved_scope(), saved)
            receipt['actions']['firewall'] = dict(state='failed')
            self.assertEqual(scope.saved_scope(), {})
            receipt['actions']['firewall'] = dict(state='started')
            self.assertEqual(scope.saved_scope(), {})

    def test_snapshot_probes_active_zones_without_calling_state(self):
        calls = []
        def run(command):
            calls.append(command)
            if '--state' in command:
                raise AssertionError('--state triggers auth_admin_keep on openSUSE Tumbleweed')
            if '--get-active-zones' in command:
                return subprocess.CompletedProcess(command, 0, 'public\n  interfaces: eth0\n', '')
            raise AssertionError(f'Unexpected command: {command}')
        current = scope.snapshot('/usr/bin/firewall-cmd', run)
        self.assertTrue(current['running'])
        self.assertEqual([z['name'] for z in current['zones']], ['public'])
        self.assertEqual(calls, [['/usr/bin/firewall-cmd', '--get-active-zones']])

    def test_unprivileged_discover_never_calls_state_or_list_ports(self):
        """Simulate openSUSE Tumbleweed server Polkit where --state and --list-ports prompt."""
        saved = scope.evidence(self.inspect('public\n  interfaces: eth0\n'), ['public'])
        calls = []
        def fake_run(command, **_kwargs):
            calls.append(command)
            if any('pkcheck' in str(part) for part in command):
                return subprocess.CompletedProcess(command, 0, '', '')
            if '--state' in command or '--list-ports' in command or '--permanent' in command:
                return subprocess.CompletedProcess(command, 1, '', 'Authorization failed')
            if '--get-active-zones' in command:
                return subprocess.CompletedProcess(command, 0, 'public\n  interfaces: eth0\n', '')
            return subprocess.CompletedProcess(command, 1, '', 'Unexpected command')

        def fake_which(name):
            return '/usr/bin/' + name if name in ('firewall-cmd', 'pkcheck') else None

        with patch.object(scope, '_is_flatpak', return_value=False), \
             patch.object(scope.os, 'geteuid', return_value=1000), \
             patch.object(scope.shutil, 'which', side_effect=fake_which), \
             patch.object(scope.subprocess, 'run', side_effect=fake_run), \
             patch.object(scope, 'saved_scope', return_value=saved):
            result = scope.discover()

        self.assertTrue(result['available'])
        self.assertFalse(result['polkit_restricted'])
        self.assertTrue(result['running'])
        self.assertTrue(result['scope_current'])
        self.assertFalse(result['needs_attention'])
        self.assertEqual(len(calls), 2)
        self.assertIn('pkcheck', calls[0][2])
        self.assertNotIn('--allow-user-interaction', ' '.join(calls[0]))
        self.assertEqual(calls[1], ['/usr/bin/firewall-cmd', '--get-active-zones'])

        # New zone introduction is still detected without --list-ports
        def fake_run_new_zone(command, **_kwargs):
            if any('pkcheck' in str(part) for part in command):
                return subprocess.CompletedProcess(command, 0, '', '')
            if '--get-active-zones' in command:
                return subprocess.CompletedProcess(
                    command, 0, 'public\n  interfaces: eth0\nwork\n  interfaces: wlan0\n', '')
            return subprocess.CompletedProcess(command, 1, '', 'Authorization failed')

        with patch.object(scope, '_is_flatpak', return_value=False), \
             patch.object(scope.os, 'geteuid', return_value=1000), \
             patch.object(scope.shutil, 'which', side_effect=fake_which), \
             patch.object(scope.subprocess, 'run', side_effect=fake_run_new_zone), \
             patch.object(scope, 'saved_scope', return_value=saved):
            drifted = scope.discover()

        self.assertTrue(drifted['available'])
        self.assertFalse(drifted['scope_current'])
        self.assertTrue(drifted['needs_attention'])
        self.assertIn('work', drifted['message'])

    def test_flatpak_discover_never_calls_state_or_list_ports_even_if_uid_zero(self):
        saved = scope.evidence(self.inspect('public\n  interfaces: eth0\n'), ['public'])
        calls = []
        def fake_run(command, **_kwargs):
            calls.append(command)
            if 'command -v firewall-cmd' in command:
                return subprocess.CompletedProcess(command, 0, '/usr/bin/firewall-cmd\n', '')
            if any('pkcheck' in str(part) for part in command):
                return subprocess.CompletedProcess(command, 0, '', '')
            if '--state' in command or '--list-ports' in command or '--permanent' in command:
                raise AssertionError(f'Privileged firewall-cmd query invoked from Flatpak: {command}')
            if command[-1] == '--get-active-zones':
                return subprocess.CompletedProcess(command, 0, 'public\n  interfaces: eth0\n', '')
            return subprocess.CompletedProcess(command, 1, '', 'Unexpected command')

        with patch.object(scope, '_is_flatpak', return_value=True), \
             patch.object(scope.os, 'geteuid', return_value=0), \
             patch.object(scope.shutil, 'which', return_value='/usr/bin/flatpak-spawn'), \
             patch.object(scope.subprocess, 'run', side_effect=fake_run), \
             patch.object(scope, 'saved_scope', return_value=saved):
            result = scope.discover()

        self.assertTrue(result['available'])
        self.assertFalse(result['polkit_restricted'])
        self.assertTrue(result['scope_current'])
        self.assertFalse(result['needs_attention'])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][:3], ['/usr/bin/flatpak-spawn', '--host', '--directory=/'])
        self.assertIn('pkcheck', calls[1][5])
        self.assertEqual(calls[2][-2:], ['/usr/bin/firewall-cmd', '--get-active-zones'])

    def test_root_discover_still_verifies_port_rules(self):
        saved = scope.evidence(self.inspect('public\n  interfaces: eth0\n'), ['public'])
        calls = []
        def fake_run(command, **_kwargs):
            calls.append(command)
            if '--get-active-zones' in command:
                return subprocess.CompletedProcess(command, 0, 'public\n  interfaces: eth0\n', '')
            if '--list-ports' in command:
                return subprocess.CompletedProcess(command, 0, '', '')
            return subprocess.CompletedProcess(command, 1, '', 'Unexpected')

        with patch.object(scope, '_is_flatpak', return_value=False), \
             patch.object(scope.os, 'geteuid', return_value=0), \
             patch.object(scope.shutil, 'which', return_value='/usr/bin/firewall-cmd'), \
             patch.object(scope.subprocess, 'run', side_effect=fake_run), \
             patch.object(scope, 'saved_scope', return_value=saved):
            result = scope.discover()

        self.assertTrue(result['available'])
        self.assertFalse(result['scope_current'])
        self.assertTrue(result['needs_attention'])
        self.assertTrue(any('--list-ports' in cmd for cmd in calls))

    def test_polkit_exit_253_raises_clean_authorization_error_without_dbus_traceback(self):
        raw_stderr = (
            'ERROR:dbus.proxies:Introspect error on :1.18:/org/fedoraproject/FirewallD1: '
            'dbus.exceptions.DBusException: org.fedoraproject.FirewallD1.NotAuthorizedException: '
            'Not Authorized(polkit): org.fedoraproject.FirewallD1.info\n'
            'Authorization failed. Make sure polkit agent is running or run the application as superuser.\n'
        )
        command = ['/usr/bin/firewall-cmd', '--get-active-zones']
        with patch.object(scope.subprocess, 'run',
                          return_value=subprocess.CompletedProcess(command, 253, '', raw_stderr)):
            with self.assertRaises(scope.AuthorizationError) as ctx:
                scope.snapshot(command[0])
        self.assertEqual(str(ctx.exception), scope.AUTHORIZATION_DENIED_MESSAGE)
        self.assertNotIn('ERROR:dbus.proxies', str(ctx.exception))
        self.assertNotIn('DBusException', str(ctx.exception))

        # Also applies when --get-default-zone is denied via output()
        def run_default_denied(cmd):
            if '--get-active-zones' in cmd:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            return subprocess.CompletedProcess(cmd, 253, '', raw_stderr)

        with self.assertRaises(scope.AuthorizationError) as ctx2:
            scope.snapshot('/usr/bin/firewall-cmd', run_default_denied)
        self.assertEqual(str(ctx2.exception), scope.AUTHORIZATION_DENIED_MESSAGE)

    def test_discover_polkit_exit_253_without_saved_receipt_surfaces_clean_message(self):
        raw_stderr = (
            'ERROR:dbus.proxies:Introspect error on :1.18:/org/fedoraproject/FirewallD1: '
            'dbus.exceptions.DBusException: org.fedoraproject.FirewallD1.NotAuthorizedException: '
            'Not Authorized(polkit): org.fedoraproject.FirewallD1.info\n'
            'Authorization failed. Make sure polkit agent is running or run the application as superuser.\n'
        )
        for saved in (None, {}):
            with patch.object(scope, '_is_flatpak', return_value=False), \
                 patch.object(scope.shutil, 'which', return_value='/usr/bin/firewall-cmd'), \
                 patch.object(scope.subprocess, 'run',
                              return_value=subprocess.CompletedProcess(['/usr/bin/firewall-cmd', '--get-active-zones'],
                                                                       253, '', raw_stderr)), \
                 patch.object(scope, 'saved_scope', return_value=saved):
                result = scope.discover()
            self.assertFalse(result['available'])
            self.assertFalse(result['running'])
            self.assertEqual(result['zones'], [])
            self.assertTrue(result['needs_attention'])
            self.assertFalse(result['scope_current'])
            self.assertEqual(result['message'], scope.AUTHORIZATION_DENIED_MESSAGE)
            self.assertNotIn('ERROR:dbus.proxies', result['message'])

    def test_discover_polkit_exit_253_with_valid_saved_receipt_suppresses_false_attention(self):
        saved = scope.evidence(self.inspect('public\n  interfaces: eth0\n'), ['public'])
        raw_stderr = (
            'ERROR:dbus.proxies:Introspect error on :1.18:/org/fedoraproject/FirewallD1: '
            'dbus.exceptions.DBusException: org.fedoraproject.FirewallD1.NotAuthorizedException: '
            'Not Authorized(polkit): org.fedoraproject.FirewallD1.info\n'
            'Authorization failed. Make sure polkit agent is running or run the application as superuser.\n'
        )
        with patch.object(scope, '_is_flatpak', return_value=False), \
             patch.object(scope.shutil, 'which', return_value='/usr/bin/firewall-cmd'), \
             patch.object(scope.subprocess, 'run',
                          return_value=subprocess.CompletedProcess(['/usr/bin/firewall-cmd', '--get-active-zones'],
                                                                   253, '', raw_stderr)), \
             patch.object(scope, 'saved_scope', return_value=saved):
            result = scope.discover()

        self.assertFalse(result['available'])
        self.assertFalse(result['running'])
        self.assertEqual(result['zones'], [])
        self.assertFalse(result['needs_attention'])
        self.assertIsNone(result['scope_current'])
        self.assertEqual(result['message'], scope.AUTHORIZATION_DENIED_MESSAGE)
        self.assertNotIn('ERROR:dbus.proxies', result['message'])

        # Corrupt/unreadable receipt falls back safely to needs_attention=True
        with patch.object(scope, '_is_flatpak', return_value=False), \
             patch.object(scope.shutil, 'which', return_value='/usr/bin/firewall-cmd'), \
             patch.object(scope.subprocess, 'run',
                          return_value=subprocess.CompletedProcess(['/usr/bin/firewall-cmd', '--get-active-zones'],
                                                                   253, '', raw_stderr)), \
             patch.object(scope, 'saved_scope', side_effect=OSError('unreadable')):
            fallback = scope.discover()
        self.assertFalse(fallback['available'])
        self.assertTrue(fallback['polkit_restricted'])
        self.assertTrue(fallback['needs_attention'])
        self.assertFalse(fallback['scope_current'])
        self.assertEqual(fallback['message'], scope.AUTHORIZATION_DENIED_MESSAGE)

    def test_pkcheck_preflight_blocks_firewall_cmd_on_native_auth_required(self):
        saved = scope.evidence(self.inspect('public\n  interfaces: eth0\n'), ['public'])
        for code in (1, 2):
            calls = []
            def fake_run(command, **_kwargs):
                calls.append(command)
                if any('firewall-cmd' in str(part) for part in command):
                    raise AssertionError('firewall-cmd must not run when pkcheck denies/requires auth')
                return subprocess.CompletedProcess(command, code, '', 'Authorization requires authentication')

            def fake_which(name):
                return '/usr/bin/' + name if name in ('firewall-cmd', 'pkcheck') else None

            with patch.object(scope, '_is_flatpak', return_value=False), \
                 patch.object(scope.os, 'geteuid', return_value=1000), \
                 patch.object(scope.shutil, 'which', side_effect=fake_which), \
                 patch.object(scope.subprocess, 'run', side_effect=fake_run), \
                 patch.object(scope, 'saved_scope', return_value=None):
                first_run = scope.discover()

            self.assertFalse(first_run['available'])
            self.assertTrue(first_run['polkit_restricted'])
            self.assertTrue(first_run['needs_attention'])
            self.assertFalse(first_run['scope_current'])
            self.assertEqual(first_run['message'], scope.AUTHORIZATION_DENIED_MESSAGE)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:2], ['/bin/sh', '-c'])
            self.assertIn('exec pkcheck --action-id "$1" --process "$$"', calls[0][2])
            self.assertNotIn('--allow-user-interaction', calls[0][2])
            self.assertEqual(calls[0][-1], scope.FIREWALLD_INFO_ACTION)

            with patch.object(scope, '_is_flatpak', return_value=False), \
                 patch.object(scope.os, 'geteuid', return_value=1000), \
                 patch.object(scope.shutil, 'which', side_effect=fake_which), \
                 patch.object(scope.subprocess, 'run', side_effect=fake_run), \
                 patch.object(scope, 'saved_scope', return_value=saved):
                verified = scope.discover()

            self.assertFalse(verified['available'])
            self.assertTrue(verified['polkit_restricted'])
            self.assertFalse(verified['needs_attention'])
            self.assertIsNone(verified['scope_current'])

    def test_pkcheck_preflight_blocks_firewall_cmd_in_flatpak_host_namespace(self):
        calls = []
        def fake_run(command, **_kwargs):
            calls.append(command)
            if 'command -v firewall-cmd' in command:
                return subprocess.CompletedProcess(command, 0, '/usr/bin/firewall-cmd\n', '')
            if any('--get-active-zones' in str(part) for part in command):
                raise AssertionError('firewall-cmd must not run when host pkcheck requires auth')
            return subprocess.CompletedProcess(command, 2, '', 'Authorization requires authentication')

        with patch.object(scope, '_is_flatpak', return_value=True), \
             patch.object(scope.shutil, 'which', return_value='/usr/bin/flatpak-spawn'), \
             patch.object(scope.subprocess, 'run', side_effect=fake_run), \
             patch.object(scope, 'saved_scope', return_value=None):
            result = scope.discover()

        self.assertFalse(result['available'])
        self.assertTrue(result['polkit_restricted'])
        self.assertTrue(result['needs_attention'])
        self.assertFalse(result['scope_current'])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][:5], ['/usr/bin/flatpak-spawn', '--host', '--directory=/', '/bin/sh', '-c'])
        self.assertIn('exec pkcheck --action-id "$1" --process "$$"', calls[1][5])
        self.assertNotIn('--allow-user-interaction', calls[1][5])
        self.assertEqual(calls[1][-1], scope.FIREWALLD_INFO_ACTION)

    def test_pkcheck_preflight_skipped_when_pkcheck_not_installed(self):
        calls = []
        def fake_run(command, **_kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, 'public\n  interfaces: eth0\n', '')

        def fake_which(name):
            return '/usr/bin/firewall-cmd' if name == 'firewall-cmd' else None

        with patch.object(scope, '_is_flatpak', return_value=False), \
             patch.object(scope.os, 'geteuid', return_value=1000), \
             patch.object(scope.shutil, 'which', side_effect=fake_which), \
             patch.object(scope.subprocess, 'run', side_effect=fake_run), \
             patch.object(scope, 'saved_scope', return_value=None):
            result = scope.discover()

        self.assertTrue(result['available'])
        self.assertFalse(result['polkit_restricted'])
        self.assertEqual(calls, [['/usr/bin/firewall-cmd', '--get-active-zones']])

    def test_choose_zones_auto_mode_and_system_setup_command_auto_zones(self):
        multi = self.inspect('home\n  interfaces: wlan0\ndocker\n  interfaces: docker0\n')
        self.assertEqual(scope.choose_zones(multi, auto=True), ['docker', 'home'])
        self.assertEqual(scope.choose_zones(scope.snapshot(None), auto=True), [])
        with self.assertRaisesRegex(RuntimeError, 'Choose'):
            scope.choose_zones(multi, auto=False)

        with patch.object(system_setup, 'setup_helper_command', side_effect=lambda args: (args, None)):
            command, error = system_setup.system_setup_command(
                False, True, request_id='a' * 32, firewall_auto_zones=True)
            self.assertIsNone(error)
            self.assertIn('--firewall-auto-zones', command)
            self.assertNotIn('--firewall-zone', command)
            self.assertNotIn('--firewall-context', command)

            for bad in (
                dict(enable_input=True, enable_firewall=False, firewall_auto_zones=True),
                dict(enable_input=False, enable_firewall=True, firewall_zones=['home'], firewall_auto_zones=True),
                dict(enable_input=False, enable_firewall=True, firewall_context='b' * 64, firewall_auto_zones=True),
            ):
                command, error = system_setup.system_setup_command(**bad)
                self.assertIsNone(command)
                self.assertFalse(error['success'])

        self.assertTrue(system_setup._is_flatpak_supported_arguments(
            ['--firewall', '--firewall-auto-zones', '--request-id', 'a' * 32]
        ))

    def test_setup_helper_command_rejects_outdated_helper_without_auto_zones(self):
        import stat
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / 'monitorize-system-setup'
            helper.write_text('SYSTEM_RECOVERY_PROTOCOL = 1\nFIRST_RUN_SETUP_PROTOCOL = 2\nFIREWALL_SCOPE_PROTOCOL = 1\n')
            helper.chmod(0o755)
            for mod in ('setup_state.py', 'input_access.py', 'firewall_scope.py', 'firewall_policy.py', 'system_recovery.py'):
                p = Path(tmp) / mod
                p.write_text('# stub\n')
                p.chmod(0o644)
            fake_stat = lambda p, follow_symlinks=True: type('S', (), {
                'st_uid': 0, 'st_mode': stat.S_IFREG | (0o755 if p == helper else 0o644), 'st_nlink': 1,
            })()
            args = ['--firewall', '--firewall-auto-zones', '--request-id', 'a' * 32]
            with patch.object(system_setup, '_is_flatpak', return_value=False), \
                 patch.object(system_setup, 'HELPER', helper), \
                 patch.object(Path, 'stat', fake_stat), \
                 patch.object(Path, 'lstat', fake_stat), \
                 patch.object(system_setup.os, 'access', return_value=True), \
                 patch.object(system_setup.shutil, 'which', return_value='/usr/bin/pkexec'), \
                 patch.object(system_setup, 'source_bootstrap_command', return_value=None):
                cmd, err = system_setup.setup_helper_command(args)
                self.assertIsNone(cmd)
                self.assertEqual(err['code'], 'prerequisite_missing')

                helper.write_text(helper.read_text() + "'--firewall-auto-zones'\n")
                cmd2, err2 = system_setup.setup_helper_command(args)
                self.assertIsNone(err2)
                self.assertEqual(cmd2, ['/usr/bin/pkexec', '--disable-internal-agent', str(helper), *args])


if __name__ == '__main__':
    unittest.main()
