"""Session actions resolve a verified graphical logind subject."""
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from monitorize.platform import session_recovery


class SessionRecoveryTests(unittest.TestCase):
    def test_flatpak_logout_calls_host_only_with_verified_display(self):
        with patch.object(session_recovery, 'FLATPAK_INFO', Mock(is_file=Mock(return_value=True))), \
             patch('monitorize.desktop.controller_launcher.require_local_graphical_session',
                   return_value='93') as session, \
             patch.object(session_recovery.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(session_recovery.end_session('logout')['success'])
        host = ['flatpak-spawn', '--host', '--directory=/']
        session.assert_called_once_with(host=host)
        self.assertEqual(run.call_args.args[0], [*host, '/usr/bin/loginctl', 'terminate-session', '--', '93'])

    def test_flatpak_failure_to_verify_display_does_not_log_out(self):
        with patch.object(session_recovery, 'FLATPAK_INFO', Mock(is_file=Mock(return_value=True))), \
             patch('monitorize.desktop.controller_launcher.require_local_graphical_session',
                   side_effect=RuntimeError('No active local graphical session')), \
             patch.object(session_recovery.subprocess, 'run') as run:
            result = session_recovery.end_session('logout')
        self.assertFalse(result['success'])
        self.assertIn('No active local graphical session', result['message'])
        run.assert_not_called()

    def test_user_manager_uses_verified_session_without_environment_id(self):
        manager = Mock()
        dbus = Mock()
        dbus.Interface.return_value = manager
        with patch.dict(os.environ, {}, clear=True), \
             patch.dict(sys.modules, dbus=dbus), \
             patch.object(session_recovery, 'login_session', return_value='93'):
            self.assertTrue(session_recovery.end_session('logout')['success'])
        manager.TerminateSession.assert_called_once_with('93')

    def test_forged_environment_cannot_choose_another_session(self):
        manager = Mock()
        dbus = Mock()
        dbus.Interface.return_value = manager
        with patch.dict(os.environ, XDG_SESSION_ID='foreign'), \
             patch.dict(sys.modules, dbus=dbus), \
             patch.object(session_recovery, 'login_session', return_value='93'):
            self.assertTrue(session_recovery.end_session('logout')['success'])
        manager.TerminateSession.assert_called_once_with('93')

    def test_no_verified_session_cannot_log_out_a_different_user(self):
        manager = Mock()
        dbus = Mock()
        dbus.Interface.return_value = manager
        with patch.dict(sys.modules, dbus=dbus), \
             patch.object(session_recovery, 'login_session', return_value=None):
            self.assertFalse(session_recovery.end_session('logout')['success'])
        manager.TerminateSession.assert_not_called()
