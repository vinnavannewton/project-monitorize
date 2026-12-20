import unittest
import os
import socket
import tempfile
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

from monitorize.remote_login.hyprland_context import discover_ipc, discover_socket, query_primary, verify_peer


class GreeterPeerTests(unittest.TestCase):
    def test_greetd_capability_requires_hyprland_tools(self):
        from monitorize.remote_login.display_managers import manager_capabilities
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            link = root / 'etc/systemd/system/display-manager.service'
            link.parent.mkdir(parents=True)
            link.symlink_to('/usr/lib/systemd/system/greetd.service')
            self.assertFalse(manager_capabilities(root)['supported'])
            for name in ('Hyprland', 'hyprctl'):
                path = root / 'usr/bin' / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('')
                path.chmod(0o755)
            capability = manager_capabilities(root)
            self.assertTrue(capability['supported'])
            self.assertEqual(capability['compositor'], 'hyprland')
            self.assertFalse(capability['validated'])

    def test_greetd_rejects_login_virtual_display(self):
        from monitorize.remote_login.enrollment import configure_login_virtual_display
        settings = SimpleNamespace(uid=os.getuid(), enabled=True)
        with patch('monitorize.remote_login.enrollment.read_settings', return_value=settings), \
             patch('monitorize.remote_login.display_managers.manager_capabilities', return_value={'manager': 'greetd.service', 'display_server': 'wayland'}):
            with self.assertRaisesRegex(ValueError, 'existing display'):
                configure_login_virtual_display(os.getuid(), True)

    def test_active_greeter_peer_is_checked(self):
        bus = Mock()
        bus.properties.return_value = dict(Id='42', User=(100, '/user'), Class='greeter',
                                           Active=True, Remote=False, Seat=('seat0', '/seat'), Type='wayland')
        with patch.object(Path, 'resolve', return_value=Path('/usr/bin/Hyprland')), \
             patch('monitorize.remote_login.daemon.require_installed') as trusted:
            self.assertEqual(verify_peer(bus, dict(session='42', greeter_uid=100), 123), Path('/usr/bin/Hyprland'))
            trusted.assert_called_once()

    def test_other_session_is_rejected(self):
        bus = Mock()
        bus.properties.return_value = dict(Id='other', User=(100, '/user'), Class='greeter',
                                           Active=True, Remote=False, Seat=('seat0', '/seat'), Type='wayland')
        with self.assertRaises(PermissionError):
            verify_peer(bus, dict(session='42', greeter_uid=100), 123)

    def test_discovery_rechecks_peer_and_rejects_ambiguity(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            (runtime / 'wayland-1').touch()
            context = dict(session='42', greeter_uid=os.getuid())
            with patch('monitorize.remote_login.gdm_context.socket_owner', return_value=123) as owner, \
                 patch('monitorize.remote_login.hyprland_context.verify_peer') as verify:
                self.assertEqual(discover_socket(Mock(), context, runtime=runtime), (runtime / 'wayland-1', 123))
                self.assertEqual(owner.call_count, 2)
                self.assertEqual(verify.call_count, 2)
                (runtime / 'wayland-2').touch()
                with self.assertRaises(PermissionError):
                    discover_socket(Mock(), context, runtime=runtime)

    def test_discovery_rejects_a_changed_socket_peer(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            (runtime / 'wayland-1').touch()
            context = dict(session='42', greeter_uid=os.getuid())
            with patch('monitorize.remote_login.gdm_context.socket_owner', side_effect=[123, 124]), \
                 patch('monitorize.remote_login.hyprland_context.verify_peer'):
                with self.assertRaisesRegex(PermissionError, 'changed'):
                    discover_socket(Mock(), context, runtime=runtime)

    def test_discovery_rejects_insecure_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            runtime.chmod(0o777)
            with self.assertRaisesRegex(PermissionError, 'unsafe'):
                discover_socket(Mock(), dict(session='42', greeter_uid=os.getuid()), runtime=runtime)

    def test_ipc_peer_must_match_verified_compositor(self):
        with tempfile.TemporaryDirectory() as directory:
            instance = Path(directory) / 'hypr' / 'instance-1'
            instance.mkdir(parents=True)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(str(instance / '.socket.sock'))
            listener.listen(4)
            self.assertEqual(discover_ipc(directory, os.getuid(), os.getpid()), 'instance-1')
            with self.assertRaises(PermissionError):
                discover_ipc(directory, os.getuid(), os.getpid() + 1000000)

    def test_primary_query_rechecks_compositor_and_output(self):
        context = dict(session='42', greeter_uid=100)
        wayland = Path('/run/user/100/wayland-1')
        target = dict(output_name='DP-1', capture='kms', width=1280, height=720, fps=60)
        with patch('monitorize.remote_login.daemon.require_installed'), \
             patch('monitorize.remote_login.hyprland_context.discover_socket', return_value=(wayland, 123)), \
             patch('monitorize.remote_login.hyprland_context.discover_ipc', return_value='instance'), \
             patch('monitorize.remote_login.hyprland_context.pwd.getpwuid', return_value=SimpleNamespace(pw_gid=100, pw_name='greeter', pw_dir='/tmp')), \
             patch('monitorize.remote_login.hyprland_context.os.getgrouplist', return_value=[100]), \
             patch('monitorize.remote_login.hyprland_context.subprocess.run', return_value=SimpleNamespace(stdout='[]')) as run, \
             patch('monitorize.remote_login.login_primary.select_hyprland_primary', return_value=target), \
             patch('monitorize.remote_login.login_primary.verify_drm', return_value=Path('/sys/class/drm/card0-DP-1')):
            check = Mock()
            self.assertEqual(query_primary(Mock(), context, check), target)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(check.call_count, 3)

    def test_primary_query_rejects_compositor_change(self):
        context = dict(session='42', greeter_uid=100)
        wayland = Path('/run/user/100/wayland-1')
        target = dict(output_name='DP-1', capture='kms', width=1280, height=720, fps=60)
        with patch('monitorize.remote_login.daemon.require_installed'), \
             patch('monitorize.remote_login.hyprland_context.discover_socket', side_effect=[(wayland, 123), (wayland, 124)]), \
             patch('monitorize.remote_login.hyprland_context.discover_ipc', return_value='instance'), \
             patch('monitorize.remote_login.hyprland_context.pwd.getpwuid', return_value=SimpleNamespace(pw_gid=100, pw_name='greeter', pw_dir='/tmp')), \
             patch('monitorize.remote_login.hyprland_context.os.getgrouplist', return_value=[100]), \
             patch('monitorize.remote_login.hyprland_context.subprocess.run', return_value=SimpleNamespace(stdout='[]')), \
             patch('monitorize.remote_login.login_primary.select_hyprland_primary', return_value=target), \
             patch('monitorize.remote_login.login_primary.verify_drm', return_value=Path('/sys/class/drm/card0-DP-1')):
            with self.assertRaisesRegex(PermissionError, 'changed'):
                query_primary(Mock(), context, Mock())
