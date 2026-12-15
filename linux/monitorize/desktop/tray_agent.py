"""Lightweight boot tray for Monitorize."""

import os
import sys

from PyQt6.QtCore import QProcess
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

from monitorize.desktop.flatpak_runtime import InstanceLock, desktop_file_name, flatpak_runtime_directory
from monitorize.platform.utils import ASSETS_DIR, LINUX_DIR

TRAY_SERVER = 'monitorize-tray-agent'


def _tray_server_name():
    directory = flatpak_runtime_directory()
    return str(directory / TRAY_SERVER) if directory is not None else TRAY_SERVER


def dismiss_tray_agent():
    """Transfer tray ownership to the full app without touching its session."""
    socket = QLocalSocket()
    socket.connectToServer(_tray_server_name())
    if socket.waitForConnected(250):
        socket.write(b'quit')
        socket.waitForBytesWritten(250)
        return True
    return False


def _claim_tray(app):
    server_name = _tray_server_name()
    lock = None
    directory = flatpak_runtime_directory()
    if directory is not None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = InstanceLock(directory / "monitorize-tray.lock")
        if not lock.tryLock():
            return None
    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if socket.waitForConnected(250):
        if lock is not None:
            lock.unlock()
        return None
    if socket.error() not in (
        QLocalSocket.LocalSocketError.ServerNotFoundError,
        QLocalSocket.LocalSocketError.ConnectionRefusedError,
    ):
        if lock is not None:
            lock.unlock()
        return None
    QLocalServer.removeServer(server_name)
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(server_name):
        if lock is not None:
            lock.unlock()
        return None
    if lock is not None:
        server.destroyed.connect(lock.unlock)

    def accept():
        while server.hasPendingConnections():
            peer = server.nextPendingConnection()

            def read(peer=peer):
                if bytes(peer.readAll()) == b'quit':
                    app.quit()

            peer.readyRead.connect(read)
            peer.disconnected.connect(peer.deleteLater)
            read()

    server.newConnection.connect(accept)
    return server


def _start_full_app(args=None):
    result = QProcess.startDetached(
        sys.executable,
        ["-m", "monitorize", *(args or [])],
        LINUX_DIR,
    )
    return result[0] if isinstance(result, tuple) else result


class TrayAgent:
    def __init__(self):
        self.tray = QSystemTrayIcon()
        self.tray.setIcon(QIcon(
            os.path.join(ASSETS_DIR, "tray", "icon_tray_white.svg")
        ))
        self.tray.setToolTip("Monitorize")
        self.menu = QMenu()
        self.menu.addAction("Open").triggered.connect(self.show_app)
        self.menu.addSeparator()
        self.menu.addAction("Quit").triggered.connect(QApplication.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._activated)

    def show(self):
        self.tray.show()

    def show_app(self):
        self._launch_and_quit(['--restore-from-tray'])

    def _launch_and_quit(self, args):
        if _start_full_app(args):
            QApplication.quit()

    def _activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_app()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Monitorize")
    app.setDesktopFileName(desktop_file_name())
    QApplication.setQuitOnLastWindowClosed(False)
    server = _claim_tray(app)
    if server is None:
        return
    if not QSystemTrayIcon.isSystemTrayAvailable():
        _start_full_app([])
        return
    agent = TrayAgent()
    agent.show()
    sys.exit(app.exec())
