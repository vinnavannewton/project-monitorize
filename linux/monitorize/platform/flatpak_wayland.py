"""Short-lived direct Wayland socket for exact Hyprland capture in Flatpak."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


_HOST_LINK = r'''import os, stat, sys
source, destination = sys.argv[1:]
src = os.lstat(source)
parent = os.lstat(os.path.dirname(destination))
if (not stat.S_ISSOCK(src.st_mode) or src.st_uid != os.getuid()
        or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
        or parent.st_mode & 0o077):
    raise SystemExit("Unsafe Wayland socket or destination")
os.link(source, destination, follow_symlinks=False)
'''


class DirectWaylandSocket:
    """Link the host socket into a private app runtime directory until closed."""

    def __init__(self):
        display = os.environ.get('WAYLAND_DISPLAY', '')
        if not re.fullmatch(r'wayland-[0-9]{1,5}', display):
            raise RuntimeError('The active Wayland socket could not be identified.')
        root = Path('/run/user') / str(os.getuid())
        app_dir = root / 'app' / 'com.vinnavan.monitorize'
        self.directory = Path(tempfile.mkdtemp(prefix='monitorize-wayland-', dir=app_dir))
        self.path = self.directory / 'socket'
        try:
            result = subprocess.run(
                ['flatpak-spawn', '--host', '--directory=/', '/usr/bin/python3', '-I', '-c',
                 _HOST_LINK, str(root / display), str(self.path)],
                capture_output=True, text=True, timeout=8, check=False,
            )
            if result.returncode:
                raise RuntimeError('Could not connect to the host Wayland socket: ' + result.stderr.strip()[:512])
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            self.close()
            raise RuntimeError('Could not prepare direct Wayland capture: ' + str(exc)) from exc

    def close(self):
        shutil.rmtree(self.directory, ignore_errors=True)
