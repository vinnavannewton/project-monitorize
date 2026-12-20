import json
import os
import subprocess
import runpy
import unittest
import xml.etree.ElementTree as ElementTree
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from monitorize.platform import system_setup


ROOT = Path(__file__).resolve().parents[2]


class SystemSetupTest(unittest.TestCase):
    def test_flatpak_transfer_restores_missing_host_before_switch(self):
        restore = SimpleNamespace(returncode=0, stdout=json.dumps({'success': True, 'action': 'restore-boot-support'}), stderr='')
        switch = SimpleNamespace(returncode=0, stdout=json.dumps({'success': True, 'action': 'switch-profile-flatpak', 'profile_variant': 'flatpak'}), stderr='')
        with patch.object(system_setup, 'remote_login_setup_status', return_value={'switch_profile_available': True}), \
             patch.object(system_setup, '_is_flatpak', return_value=True), \
             patch.object(system_setup, 'prepare_current_remote_login_profile'), \
             patch('monitorize.platform.sunshine_service.get_sunshine_config_path', return_value='/missing-config'), \
             patch('monitorize.platform.sunshine_service.ensure_sunshine_tray_disabled'), \
             patch('monitorize.platform.flatpak_remote_login.installed_entry_exists', return_value=False), \
             patch.object(system_setup, 'flatpak_setup_command', return_value=(['restore'], None)), \
             patch.object(system_setup, '_remote_login_command', return_value=['switch']), \
             patch.object(system_setup, 'run_authorized', side_effect=[restore, switch]) as authorized:
            self.assertTrue(system_setup.switch_remote_login_profile()['success'])
            self.assertEqual([call.args[0] for call in authorized.call_args_list], [['restore'], ['switch']])

    def test_flatpak_transfer_stops_when_restore_fails(self):
        failure = SimpleNamespace(returncode=1, stdout=json.dumps({'success': False, 'message': 'restore failed'}), stderr='')
        with patch.object(system_setup, 'remote_login_setup_status', return_value={'switch_profile_available': True}), \
             patch.object(system_setup, '_is_flatpak', return_value=True), \
             patch.object(system_setup, 'prepare_current_remote_login_profile'), \
             patch('monitorize.platform.sunshine_service.get_sunshine_config_path', return_value='/missing-config'), \
             patch('monitorize.platform.sunshine_service.ensure_sunshine_tray_disabled'), \
             patch('monitorize.platform.flatpak_remote_login.installed_entry_exists', return_value=False), \
             patch.object(system_setup, 'flatpak_setup_command', return_value=(['restore'], None)), \
             patch.object(system_setup, '_remote_login_command') as switch, \
             patch.object(system_setup, 'run_authorized', return_value=failure):
            self.assertFalse(system_setup.switch_remote_login_profile()['success'])
            switch.assert_not_called()

    def test_profile_repair_tightens_only_enrollment_inputs(self):
        from monitorize.platform.remote_login_identity import _read_private, source_fingerprint

        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / 'sunshine-1'
            credentials = profile / 'credentials'
            credentials.mkdir(parents=True)
            for path in (profile, credentials):
                path.chmod(0o775)
            inputs = [profile / 'sunshine.conf', profile / 'sunshine_state.json',
                      credentials / 'cacert.pem', credentials / 'cakey.pem']
            unrelated = profile / 'apps.json'
            for path in (*inputs, unrelated):
                path.write_text('fixture')
                path.chmod(0o664)
            inputs[-1].chmod(0o600)

            system_setup._prepare_remote_login_profile(profile, os.getuid())
            self.assertEqual([path.stat().st_mode & 0o777 for path in inputs],
                             [0o644, 0o644, 0o644, 0o600])
            self.assertEqual([path.stat().st_mode & 0o777 for path in (profile, credentials)],
                             [0o755, 0o755])
            self.assertEqual(unrelated.stat().st_mode & 0o777, 0o664)
            self.assertEqual(_read_private(inputs[0], os.getuid()), b'fixture')
            self.assertEqual(len(source_fingerprint(profile, os.getuid())), 3)

    def test_profile_repair_refuses_linked_identity_files(self):
        for link_type in ('symlink', 'hardlink'):
            with self.subTest(link_type=link_type), tempfile.TemporaryDirectory() as directory:
                profile = Path(directory) / 'sunshine-1'
                profile.mkdir()
                original = Path(directory) / 'other.json'
                original.write_text('fixture')
                original.chmod(0o664)
                state = profile / 'sunshine_state.json'
                if link_type == 'symlink':
                    state.symlink_to(original)
                else:
                    os.link(original, state)
                with self.assertRaises((OSError, ValueError)):
                    system_setup._prepare_remote_login_profile(profile, os.getuid())
                self.assertEqual(original.stat().st_mode & 0o777, 0o664)

    def remote_status(self,host,*,matching=True,source=True,manager_current=True):
        capability=dict(supported=True,manager='gdm.service',compositor='gnome',validated=False,message='Supported')
        with tempfile.TemporaryDirectory() as directory, \
             patch('monitorize.remote_login.settings.SETTINGS',Path(directory)/'absent'), \
             patch('monitorize.remote_login.display_managers.manager_capabilities',return_value=capability), \
             patch('monitorize.platform.remote_login_host.host_readiness',return_value=host), \
             patch.object(Path,'read_bytes',autospec=True,side_effect=lambda path: b'old' if not matching and str(path).startswith('/usr/lib/monitorize-remote-login/') else b'current'), \
             patch.object(Path,'read_text',return_value='GDM_WAYLAND_PROTOCOL = 1' if manager_current else ''), \
             patch.object(system_setup,'__file__',str(ROOT/'linux/monitorize/platform/system_setup.py') if source else '/usr/lib/python3/site-packages/monitorize/platform/system_setup.py'):
            return system_setup.remote_login_setup_status()

    def test_host_failure_is_not_hidden_by_a_missing_display_manager_module(self):
        host=dict(available=False,reason='host_incompatible',protocols={},message='VERSION and manifest disagree')
        result=self.remote_status(host,manager_current=False)
        self.assertEqual(result['message'],host['message'])
        self.assertFalse(result['available'])

    def test_source_and_native_missing_assets_have_matching_repair_instructions(self):
        host=dict(available=False,reason='missing_assets',protocols={},message='Missing')
        self.assertIn('Repair remote login',self.remote_status(host)['message'])
        self.assertIn('native package',self.remote_status(host,source=False)['message'])

    def test_app_and_privileged_checker_mismatch_is_caught_before_authorization(self):
        host=dict(available=True,reason='ready',protocols={},message='Ready')
        self.assertTrue(self.remote_status(host)['available'])
        result=self.remote_status(host,matching=False)
        self.assertFalse(result['available'])
        self.assertEqual(result['reason'],'service_update_required')
        self.assertIn('different compatibility checks',result['message'])
        self.assertIn('Repair remote login',result['message'])

    def test_flatpak_readiness_uses_installed_profile_and_controller_protocols(self):
        from monitorize.remote_login import setup_status
        from monitorize.platform.remote_login_host import _constant

        sources = {
            setup_status.HELPER: ROOT / 'packaging/common/monitorize-system-setup',
            setup_status.ENTRY: ROOT / 'packaging/remote-login/entry.py',
        }
        ready = dict(available=True, reason='ready', protocols={}, message='Ready')
        capability = dict(supported=True, manager='plasmalogin.service', compositor='kwin',
                          validated=True, message='Supported')
        with patch('monitorize.platform.remote_login_host.host_readiness', return_value=ready), \
             patch('monitorize.remote_login.display_managers.manager_capabilities', return_value=capability), \
             patch.object(Path, 'read_bytes', return_value=b'matching'), \
             patch.object(setup_status, 'enrollment', return_value={'enabled': False}), \
             patch.object(setup_status, '_installed_protocol',
                          side_effect=lambda path, key: _constant(sources[path].read_text(), key)):
            status = setup_status.status()
        self.assertTrue(status['available'])
        self.assertTrue(status['live_available'])
        self.assertTrue(status['flatpak_profile_supported'])

    def test_polkit_dismissal_is_explicitly_cancelled(self):
        result=system_setup.parse_system_setup_result(126,'','')
        self.assertFalse(result['success']);self.assertTrue(result['cancelled'])
        self.assertFalse(system_setup.parse_system_setup_result(127,'','Denied').get('cancelled',False))

    def test_malformed_success_cannot_claim_setup_completed(self):
        self.assertFalse(system_setup.parse_system_setup_result(0,'{"success":"false"}','')['success'])

    def test_startup_authorization_is_not_killed_by_a_gui_process_timeout(self):
        with patch.object(system_setup,'remote_login_setup_status',return_value={'available':False}), \
             patch.object(system_setup.shutil,'which',return_value='/usr/bin/pkexec'), \
             patch.object(system_setup.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'{"success":true,"action":"disable"}','')) as run:
            self.assertTrue(system_setup.apply_remote_login_setup(False)['success'])
        self.assertNotIn('timeout',run.call_args.kwargs)

    def test_helper_action_mismatch_does_not_claim_disable_success(self):
        with patch.object(system_setup,'remote_login_setup_status',return_value={'available':False}), \
             patch.object(system_setup.shutil,'which',return_value='/usr/bin/pkexec'), \
             patch.object(system_setup.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'{"success":true,"action":"enable-live"}','')):
            result=system_setup.apply_remote_login_setup(False)
        self.assertFalse(result['success']);self.assertTrue(result['outcome_unknown'])

    def test_recovery_of_pending_disable_dispatches_disable_without_resume_first(self):
        with patch.object(system_setup,'remote_login_setup_status',return_value={'recovery_available':True}), \
             patch.object(system_setup.shutil,'which',return_value='/usr/bin/pkexec'), \
             patch.object(system_setup.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'{"success":true,"action":"recover-disable","configured":false}','')) as run:
            result=system_setup.apply_remote_login_recovery(True)
        self.assertEqual(run.call_args.args[0][-1],'recover-disable')
        self.assertTrue(result['request_completed'])
        self.assertIs(result['configured'],False)

    def test_old_helper_cannot_receive_unknown_maintenance_action(self):
        with patch.object(system_setup,'remote_login_setup_status',return_value={'recovery_available':False}), \
             patch.object(system_setup.subprocess,'run') as run:
            self.assertFalse(system_setup.apply_remote_login_recovery()['success'])
        run.assert_not_called()

    def test_no_global_reload_or_runtime_service_edit_query(self):
        helper = (ROOT/'packaging/common/monitorize-system-setup').read_text()
        self.assertNotIn("[firewall_cmd, '--reload']", helper)
        self.assertNotIn("'--get-ports'", helper)

    def test_missing_agent_error_explains_how_to_restore_the_prompt(self):
        for detail in (
            "No authentication agent found.",
            "Error creating textual authentication agent: Error opening current controlling terminal",
        ):
            with self.subTest(detail=detail):
                result = system_setup.parse_system_setup_result(127, "", detail)
                self.assertFalse(result["success"])
                self.assertIn("Could not open", result["message"])
                self.assertIn("Install and start a Polkit authentication agent", result["message"])

    def test_denial_adds_conditional_agent_hint_but_cancellation_and_other_errors_do_not(self):
        result = system_setup.parse_system_setup_result(127, "", "Not authorized")
        self.assertIn("If no password dialog appeared", result["message"])
        for detail in ("Authorization was cancelled.", "Firewall setup failed."):
            self.assertEqual(system_setup.parse_system_setup_result(1, "", detail)["message"], detail)

    @patch.object(system_setup, "get_system_setup_status", return_value={"available": True, "input_ready": False})
    @patch.object(system_setup.shutil, "which", return_value="/usr/bin/pkexec")
    @patch.object(system_setup.subprocess, "run")
    def test_selected_actions_are_sent_to_the_packaged_polkit_helper(self, run, _which, _status):
        run.return_value = subprocess.CompletedProcess(
            [], 0, json.dumps({"success": True, "message": "Configured", "logout_required": True}), ""
        )

        with patch.object(system_setup,"setup_helper_command",return_value=(["/usr/bin/pkexec",str(system_setup.HELPER),"--input","--firewall"],None)):
            result = system_setup.apply_system_setup(True, True)

        self.assertTrue(result["success"])
        self.assertTrue(result["logout_required"])
        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/pkexec", str(system_setup.HELPER), "--input", "--firewall"],
        )

    @patch.object(system_setup, "get_system_setup_status", return_value={"available": True, "input_ready": False})
    def test_rejects_empty_setup_selection(self, _status):
        result = system_setup.apply_system_setup(False, False)
        self.assertFalse(result["success"])
        self.assertIn("Select at least one", result["message"])

    def test_packaged_helper_and_policy_are_restricted(self):
        helper = (ROOT / "packaging/common/monitorize-system-setup").read_text()
        policy = (ROOT / "packaging/common/io.github.vinnavannewton.monitorize.system-setup.policy").read_text()
        self.assertIn('"PKEXEC_UID"', helper)
        self.assertIn('"--input"', helper)
        self.assertIn('"--firewall"', helper)
        self.assertNotIn("shell=True", helper)
        self.assertIn("logout_required, message = enable_input(username)", helper)
        self.assertIn("io.github.vinnavannewton.monitorize.system-setup", policy)
        self.assertIn("/usr/libexec/monitorize/monitorize-system-setup", policy)
        ElementTree.fromstring(policy)

    def test_setup_page_defaults_both_actions_to_checked(self):
        page = (ROOT / "linux/monitorize/qml/SystemSetupPage.qml").read_text()
        self.assertIn("Enable touch and input", page)
        self.assertIn("Allow Moonlight through the firewall", page)
        self.assertIn("property bool inputRequested: true", page)
        self.assertIn("property bool firewallRequested: true", page)
        self.assertIn("property bool kmsBridgeRequested: false", page)
        self.assertIn("Authorize and finish setup", page)
        self.assertIn('statusSucceeded = result["success"] === true', page)
        self.assertIn("signal setupCompleted()", page)
        self.assertIn("signal cancellationRequested()", page)


if __name__ == "__main__":
    unittest.main()
