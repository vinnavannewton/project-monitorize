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


if __name__ == '__main__':
    unittest.main()
