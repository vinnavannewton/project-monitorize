"""Explicit, confirmed session-ending actions through login1 authorization."""
from pathlib import Path
import re
import subprocess

from monitorize.platform.polkit_agent import login_session


FLATPAK_INFO = Path('/.flatpak-info')


def _end_flatpak_session(operation):
    from monitorize.desktop.controller_launcher import require_local_graphical_session

    host = ['flatpak-spawn', '--host', '--directory=/']
    if operation == 'reboot':
        command = ['/usr/bin/systemctl', 'reboot']
    else:
        session = require_local_graphical_session(host=host)
        command = ['/usr/bin/loginctl', 'terminate-session', '--', session]
    result = subprocess.run([*host, *command], stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=45, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'The host did not complete the requested action.')


def end_session(operation):
    if operation not in ('reboot', 'logout'):
        raise ValueError('Unsupported session action.')
    try:
        if FLATPAK_INFO.is_file():
            _end_flatpak_session(operation)
        else:
            import dbus

            name = 'org.freedesktop.login1'
            manager = dbus.Interface(dbus.SystemBus().get_object(name, '/org/freedesktop/login1'),
                                     name + '.Manager')
            if operation == 'reboot':
                manager.Reboot(True)
            else:
                session = login_session()
                if not session or not re.fullmatch(r'[A-Za-z0-9_]{1,64}', session):
                    raise ValueError('This desktop session could not be identified.')
                manager.TerminateSession(session)
        return dict(success=True, message='Restart requested.' if operation == 'reboot' else 'Logout requested.')
    except Exception as error:
        return dict(success=False, message='Session action was not completed: ' + str(error))
