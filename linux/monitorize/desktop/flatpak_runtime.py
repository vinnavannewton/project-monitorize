"""Runtime paths and cross-namespace locks for Flatpak GUI processes."""

import fcntl
import os
from pathlib import Path

from PyQt6.QtCore import QStandardPaths

from monitorize.config.autostart import APP_ID, FLATPAK_APP_ID, FLATPAK_INFO


def desktop_file_name():
    return FLATPAK_APP_ID if FLATPAK_INFO.is_file() else APP_ID


def flatpak_runtime_directory():
    if not FLATPAK_INFO.is_file():
        return None
    runtime = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
    return Path(runtime) / "app" / FLATPAK_APP_ID


class InstanceLock:
    """Use a file lock whose ownership is independent of the sandbox PID."""

    def __init__(self, path):
        self._path = path
        self._file = None

    def tryLock(self, _timeout=0):
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        handle = os.fdopen(fd, "r+b")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        except OSError:
            handle.close()
            raise
        self._file = handle
        return True

    def unlock(self):
        if self._file is not None:
            self._file.close()
            self._file = None
