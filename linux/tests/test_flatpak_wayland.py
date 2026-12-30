import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from monitorize.platform.flatpak_wayland import _HOST_LINK


class DirectWaylandSocketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'wayland-1'
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.source))
        self.addCleanup(self.listener.close)
        self.destination = self.root / 'socket'

    def run_link(self, source=None):
        return subprocess.run([sys.executable, '-I', '-c', _HOST_LINK,
                               str(source or self.source), str(self.destination)],
                              capture_output=True, text=True)

    def test_links_owned_socket_into_private_directory(self):
        self.assertEqual(self.run_link().returncode, 0)
        self.assertTrue(self.destination.is_socket())
        self.assertEqual(self.source.stat().st_ino, self.destination.stat().st_ino)

    def test_rejects_symlink_and_nonprivate_directory(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.source)
        self.assertNotEqual(self.run_link(alias).returncode, 0)
        self.assertFalse(self.destination.exists())
        os.chmod(self.root, 0o755)
        self.assertNotEqual(self.run_link().returncode, 0)
        self.assertFalse(self.destination.exists())

    def test_queries_host_wayland_display_instead_of_sandbox_env(self):
        import json
        from unittest.mock import patch
        from monitorize.platform.flatpak_wayland import DirectWaylandSocket

        calls = []
        app_dir = self.root / 'app' / 'com.vinnavan.monitorize'
        app_dir.mkdir(parents=True)

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({'wayland_display': 'wayland-1', 'xdg_runtime_dir': str(self.root)}),
                    '',
                )
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with patch.dict(os.environ, {'WAYLAND_DISPLAY': 'wayland-0'}), \
             patch('monitorize.platform.flatpak_wayland.subprocess.run', side_effect=fake_run), \
             patch('monitorize.platform.flatpak_wayland.tempfile.mkdtemp', return_value=str(app_dir / 'monitorize-wayland-test')):
            (app_dir / 'monitorize-wayland-test').mkdir()
            sock = DirectWaylandSocket()
            sock.close()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][-2], str(self.root / 'wayland-1'))
        self.assertNotIn('wayland-0', calls[1][-2])


if __name__ == '__main__':
    unittest.main()
