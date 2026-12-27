"""Give the fixed host Polkit action a terminal across Flatpak's host spawn."""

import errno
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import termios
import tty


_ENTRY = '/usr/libexec/monitorize/remote-login/entry.py'
_PKEXEC = '/usr/bin/pkexec'
_PKTTYAGENT = '/usr/bin/pkttyagent'
_ACTIONS = frozenset((
    'enable-flatpak', 'enable-live-flatpak', 'enable-compositor-flatpak',
    'disable', 'login-virtual-on', 'login-virtual-off', 'recover', 'recover-disable',
))


def _authorized_command(arguments):
    if not arguments:
        raise ValueError('A Remote Login action is required.')
    action, *options = arguments
    if action == 'timeout':
        if (len(options) != 2 or options[0] != '--display-idle-timeout'
                or not re.fullmatch(r'[1-9][0-9]{0,2}', options[1])
                or int(options[1]) > 600):
            raise ValueError('Invalid Remote Login timeout.')
    elif action not in _ACTIONS or options:
        raise ValueError('Unsupported Flatpak Remote Login authorization.')
    return [_PKEXEC, _ENTRY, '--terminal', '--remote-login', action, *options]


def _write_all(fd, data):
    pending = memoryview(data)
    while pending:
        pending = pending[os.write(fd, pending):]


def _relay(command):
    """Relay the prompt through a private PTY and leave stdout as JSON."""
    terminal = 0
    original = termios.tcgetattr(terminal)
    json_fd = os.dup(1)
    try:
        tty.setraw(terminal)
        child, master = pty.fork()
        if child == 0:
            try:
                os.dup2(json_fd, 1)
                os.close(json_fd)
                pktty = _PKTTYAGENT if os.access(_PKTTYAGENT, os.X_OK) else shutil.which('pkttyagent')
                if pktty and os.path.basename(command[0]) == 'pkexec':
                    r_fd, w_fd = os.pipe()
                    agent = subprocess.Popen(
                        [pktty, '--process', str(os.getpid()), '--notify-fd', str(w_fd)],
                        pass_fds=(w_fd,), stdin=0, stdout=2, stderr=2,
                    )
                    os.close(w_fd)
                    try:
                        os.read(r_fd, 1)
                    finally:
                        os.close(r_fd)
                    try:
                        exec_cmd = list(command)
                        if '--disable-internal-agent' not in exec_cmd:
                            exec_cmd.insert(1, '--disable-internal-agent')
                        rc = subprocess.call(exec_cmd)
                    finally:
                        agent.terminate()
                        try:
                            agent.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            agent.kill()
                    os._exit(rc)
                os.execv(command[0], command)
            except OSError as error:
                os.write(2, (str(error) + '\n').encode())
                os._exit(127)
        os.close(json_fd)
        json_fd = -1
        try:
            while True:
                ready, _, _ = select.select((terminal, master), (), ())
                if master in ready:
                    try:
                        data = os.read(master, 8192)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        data = b''
                    if not data:
                        break
                    _write_all(terminal, data)
                if terminal in ready:
                    data = os.read(terminal, 8192)
                    if not data:
                        break
                    _write_all(master, data)
        finally:
            os.close(master)
            _, status = os.waitpid(child, 0)
    finally:
        if json_fd != -1:
            os.close(json_fd)
        termios.tcsetattr(terminal, termios.TCSADRAIN, original)
    code = os.waitstatus_to_exitcode(status)
    return 128 - code if code < 0 else code


def dispatch(arguments):
    if os.geteuid() == 0 or not os.isatty(0):
        raise SystemExit('Run Flatpak authorization as the desktop user from an interactive terminal.')
    try:
        command = _authorized_command(arguments)
    except ValueError as error:
        raise SystemExit(str(error)) from error

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    for event in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(event, stop)
    return _relay(command)
