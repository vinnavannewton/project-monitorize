"""Configuration failures block setup; extra policy diagnostics do not."""
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class ConfigurationOutcomes(unittest.TestCase):
    def check(self, query='yes'):
        function = runpy.run_path(str(ROOT/'packaging/common/monitorize-system-setup'))['enable_firewall']
        commands = []
        scope = SimpleNamespace(snapshot=lambda *a: {'running': True},
                                choose_zones=lambda *a: ['home'], evidence=lambda *a: {},
                                PORTS=('50084/tcp',))
        def diagnose(*args):
            raise RuntimeError('IPv4 filter/INPUT: Tailscale source restriction needs a client test')
        def run(command):
            commands.append(command)
            return query if any(a.startswith('--query-port=') for a in command) else ''
        evidence = {}
        with patch.dict(function.__globals__, firewall_scope_module=lambda: scope,
                        firewall_policy_module=lambda: SimpleNamespace(verify_firewalld=diagnose),
                        command_path=lambda *paths: paths[0] if 'firewall-cmd' in paths[0] else None,
                        run=run):
            message = function(['home'], evidence=evidence)
        return message, evidence, commands

    def test_policy_diagnostic_is_saved_without_claiming_connectivity(self):
        message, evidence, commands = self.check()
        self.assertIn('Connection verification needs a Moonlight test', message)
        self.assertIn('Tailscale', evidence['policy_diagnostic'])
        self.assertFalse(evidence['connectivity_verified'])
        self.assertEqual(sum(any(a.startswith('--add-port=') for a in c) for c in commands), 2)
        self.assertFalse(any('--reload' in c for c in commands))

    def test_failed_native_readback_still_fails_setup(self):
        with self.assertRaisesRegex(RuntimeError, 'Could not verify Monitorize port'):
            self.check(query='no')

    def test_auto_zones_configures_all_active_zones_in_native_and_flatpak_helpers(self):
        import subprocess
        from monitorize.platform import firewall_scope

        def fake_cmd_result(command):
            if '--get-active-zones' in command:
                return subprocess.CompletedProcess(
                    command, 0, 'public\n  interfaces: eth0\ndocker\n  interfaces: docker0\n', '')
            return subprocess.CompletedProcess(command, 0, '', '')

        # Native helper
        native_ns = runpy.run_path(str(ROOT / 'packaging/common/monitorize-system-setup'))
        native_fn = native_ns['enable_firewall']
        native_cmds = []
        native_evidence = {}
        def native_run(command):
            native_cmds.append(command)
            return 'yes' if any(a.startswith('--query-port=') for a in command) else ''
        with patch.dict(native_fn.__globals__,
                        firewall_scope_module=lambda: firewall_scope,
                        firewall_policy_module=lambda: SimpleNamespace(verify_firewalld=lambda *a: None),
                        command_path=lambda *paths: paths[0] if 'firewall-cmd' in paths[0] else None,
                        command_result=fake_cmd_result,
                        run=native_run):
            message = native_fn(None, None, evidence=native_evidence, auto_zones=True)
        self.assertIn('docker, public', message)
        self.assertEqual(native_evidence['zones'], ['docker', 'public'])
        self.assertEqual(native_evidence['observed_zones'], ['docker', 'public'])
        self.assertTrue(native_evidence['firewalld_running'])

        # Flatpak host helper
        flatpak_ns = runpy.run_path(str(ROOT / 'packaging/flatpak/monitorize-flatpak-host-setup'))
        flatpak_fn = flatpak_ns['enable_firewall']
        flatpak_cmds = []
        flatpak_evidence = {}
        def flatpak_run(command):
            flatpak_cmds.append(command)
            return 'yes' if any(a.startswith('--query-port=') for a in command) else ''
        def fake_load_asset(_assets_dir, name):
            if name == 'firewall_scope':
                return firewall_scope
            return SimpleNamespace(verify_firewalld=lambda *a: None)
        with patch.dict(flatpak_fn.__globals__,
                        load_asset_module=fake_load_asset,
                        command_path=lambda *paths: paths[0] if 'firewall-cmd' in paths[0] else None,
                        command_result=fake_cmd_result,
                        run=flatpak_run):
            fp_message = flatpak_fn(ROOT, None, None, evidence=flatpak_evidence, auto_zones=True)
        self.assertIn('docker, public', fp_message)
        self.assertEqual(flatpak_evidence['zones'], ['docker', 'public'])
        self.assertEqual(flatpak_evidence['observed_zones'], ['docker', 'public'])
        self.assertTrue(flatpak_evidence['firewalld_running'])

        # Both helper CLIs reject invalid --firewall-auto-zones combinations
        import sys
        for script, prefix in (
            (ROOT / 'packaging/common/monitorize-system-setup', []),
            (ROOT / 'packaging/flatpak/monitorize-flatpak-host-setup', ['--assets-dir', str(ROOT)]),
        ):
            for bad_args in (
                ['--firewall-auto-zones'],
                ['--firewall', '--firewall-auto-zones', '--firewall-zone', 'public'],
                ['--firewall', '--firewall-auto-zones', '--firewall-context', 'a' * 64],
            ):
                res = subprocess.run([sys.executable, str(script), *prefix, *bad_args],
                                     capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 2, f'{script.name} {bad_args}: {res.stdout}{res.stderr}')
