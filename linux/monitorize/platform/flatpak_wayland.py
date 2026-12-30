"""Short-lived direct Wayland socket for exact Hyprland capture in Flatpak."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


_HOST_ENV_PROBE = (
    "import json, os; "
    "print(json.dumps({"
    "'wayland_display': os.environ.get('WAYLAND_DISPLAY', ''), "
    "'xdg_runtime_dir': os.environ.get('XDG_RUNTIME_DIR', '')"
    "}))"
)

_HOST_LINK = r'''import os, stat, sys
source, destination = sys.argv[1:]
src = os.lstat(source)
src_parent = os.lstat(os.path.dirname(source))
parent = os.lstat(os.path.dirname(destination))
if (not stat.S_ISSOCK(src.st_mode) or src.st_uid != os.getuid()
        or not stat.S_ISDIR(src_parent.st_mode) or src_parent.st_uid != os.getuid()
        or src_parent.st_mode & 0o077
        or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
        or parent.st_mode & 0o077):
    raise SystemExit("Unsafe Wayland socket or destination")
os.link(source, destination, follow_symlinks=False)
'''


def _query_host_wayland_env():
    """Read host WAYLAND_DISPLAY and XDG_RUNTIME_DIR via flatpak-spawn --host."""
    result = subprocess.run(
        ['flatpak-spawn', '--host', '--directory=/', '/usr/bin/python3', '-I', '-c', _HOST_ENV_PROBE],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError('Could not inspect host Wayland environment: ' + result.stderr.strip()[:256])
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError('Invalid host Wayland environment response.') from exc
    if not isinstance(data, dict):
        raise RuntimeError('Invalid host Wayland environment response.')
    return str(data.get('wayland_display') or ''), str(data.get('xdg_runtime_dir') or '')


class DirectWaylandSocket:
    """Link the host socket into a private app runtime directory until closed."""

    def __init__(self):
        display, host_runtime = _query_host_wayland_env()
        if not re.fullmatch(r'wayland-[0-9]{1,5}', display):
            raise RuntimeError('The active Wayland socket could not be identified.')
        default_root = Path('/run/user') / str(os.getuid())
        host_root = Path(host_runtime) if (host_runtime and Path(host_runtime).is_absolute()) else default_root
        app_dir = default_root / 'app' / 'com.vinnavan.monitorize'
        self.directory = Path(tempfile.mkdtemp(prefix='monitorize-wayland-', dir=app_dir))
        self.path = self.directory / 'socket'
        host_dest = host_root / 'app' / 'com.vinnavan.monitorize' / self.directory.name / 'socket'
        try:
            result = subprocess.run(
                ['flatpak-spawn', '--host', '--directory=/', '/usr/bin/python3', '-I', '-c',
                 _HOST_LINK, str(host_root / display), str(host_dest)],
                capture_output=True, text=True, timeout=8, check=False,
            )
            if result.returncode:
                raise RuntimeError('Could not connect to the host Wayland socket: ' + result.stderr.strip()[:512])
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            self.close()
            raise RuntimeError('Could not prepare direct Wayland capture: ' + str(exc)) from exc

    def close(self):
        shutil.rmtree(self.directory, ignore_errors=True)
