"""Fixed host-side Remote Login status, setup and user controller calls."""

import configparser
import json
import os
from pathlib import Path
import shutil
import subprocess

INFO = Path('/.flatpak-info')
APP_ID = 'com.vinnavan.monitorize'
ENTRY = '/usr/libexec/monitorize/remote-login/entry.py'
HELPER = '/usr/libexec/monitorize/monitorize-system-setup'
INSTALL_MESSAGE = (
    'Monitorize Flatpak could not reach its Remote Login host support. Refresh startup status to check the bundled setup.'
)

# Read only ownership fields from the root-owned record. Older native packages
# have no enrollment command and wrote records without a profile variant.
_LEGACY_NATIVE_ENROLLMENT = """
import json
import os
from pathlib import Path
import pwd
import stat

path = Path('/etc/monitorize/remote-login.json')
try:
    for directory in (path.parent.parent, path.parent):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise ValueError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise ValueError()
        data = source.read(4097)
    if len(data) > 4096:
        raise ValueError()
    record = json.loads(data)
    account = pwd.getpwuid(os.getuid())
    if (not isinstance(record, dict) or record.get('schema_version') != 1
            or type(record.get('uid')) is not int or record['uid'] != account.pw_uid
            or type(record.get('gid')) is not int or record['gid'] != account.pw_gid
            or record.get('username') != account.pw_name or record.get('home') != account.pw_dir
            or type(record.get('enabled')) is not bool
            or record.get('profile_variant', 'native') != 'native'):
        raise ValueError()
except (OSError, ValueError, KeyError):
    raise SystemExit(1)
print(json.dumps({'profile_variant': 'native', 'enrollment_enabled': record['enabled']}))
"""


def in_flatpak():
    return INFO.is_file()


def host_command():
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        raise RuntimeError('Flatpak cannot access its host Remote Login support.')
    return [spawn, '--host', '--directory=/']


def _invoke(action, *args, payload=None, timeout=15, entry=None):
    try:
        command = host_command()
        host_config = os.environ.get('HOST_XDG_CONFIG_HOME', '')
        if action == 'setup-controller' and Path(host_config).is_absolute():
            command.append(f'--env=XDG_CONFIG_HOME={host_config}')
        result = subprocess.run(
            [*command, '/usr/bin/python3', '-I', entry or ENTRY, action, *args],
            input='' if payload is None else json.dumps(payload),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or (result.returncode and data.get('success') is not False):
            raise ValueError('Invalid Remote Login host response.')
        return data
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return {'success': False, 'message': INSTALL_MESSAGE}


def _boot_bundle_entry():
    from monitorize.platform.system_setup import FLATPAK_HOST_SETUP_REL, flatpak_host_setup_paths

    paths = flatpak_host_setup_paths()
    local = Path('/app') / FLATPAK_HOST_SETUP_REL
    if paths and all((local / name).is_file() for name in
                     ('remote-login-bootstrap.py', 'remote-login.tar.gz', 'remote-login.sha256')):
        return str(Path(paths[1]) / 'remote-login-bootstrap.py')
    return None


def setup_status(*, desktop_backend='vkms'):
    status = _invoke('setup-status-compositor' if desktop_backend == 'compositor' else 'setup-status', timeout=6)
    if desktop_backend == 'compositor' and status.get('success') is False:
        status = _invoke('setup-status', timeout=6)
    if not status.get('available') and not status.get('enabled'):
        entry = _boot_bundle_entry()
        active_conflict = (status.get('reason') == 'enrollment_conflict'
                           and status.get('enrollment_enabled') is not False)
        if entry and not active_conflict and status.get('reason') != 'invalid_enrollment':
            bundled_args = ('status',) if desktop_backend == 'compositor' else ('status', 'vkms')
            bundled = _invoke(*bundled_args, entry=entry, timeout=6)
            if bundled.get('reason') == 'host_support_external':
                status = {**status, **bundled, 'live_message': bundled.get('message', INSTALL_MESSAGE)}
            elif bundled.get('install_bundled'):
                status = bundled
            elif status.get('success') is False:
                status = bundled
    defaults = dict(available=False, live_available=False, live_message=INSTALL_MESSAGE, enabled=False,
                    create_login_virtual_display=False, display_idle_timeout_seconds=20,
                    login_display_policy_available=False, reason='host_support_missing', protocols={},
                    supported=False, manager='', compositor='', validated=False,
                    existing_login_display_only=False, recovery_available=False,
                    maintenance_pending=False, terminal_authorization=False,
                    message=INSTALL_MESSAGE)
    result = {**defaults, **status}
    from monitorize.remote_login.display_managers import _is_omarchy
    if _is_omarchy(Path('/run/host')):
        message = 'Start at login screen is unsupported on Omarchy. Use Start after sign-in.'
        result.update(supported=False, available=False, live_available=False,
                      message=message, live_message=message)
    return result


def enrollment():
    return _invoke('setup-enrollment', timeout=4)


def manual_identity_status():
    status = enrollment()
    if status.get('success') is not False:
        return status
    try:
        result = subprocess.run(
            [*host_command(), '/usr/bin/python3', '-I', '-c', _LEGACY_NATIVE_ENROLLMENT],
            capture_output=True, text=True, timeout=4, check=True,
        )
        legacy = json.loads(result.stdout)
        if (isinstance(legacy, dict) and legacy.get('profile_variant') == 'native'
                and type(legacy.get('enrollment_enabled')) is bool):
            return legacy
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        pass
    return status


def controller_request(action, payload=None):
    metadata = configparser.ConfigParser(interpolation=None)
    try:
        metadata.read(INFO, encoding='utf-8')
        if metadata.get('Application', 'name') != APP_ID:
            raise ValueError()
        arch, branch = (metadata.get('Instance', key) for key in ('arch', 'branch'))
    except (OSError, ValueError, configparser.Error):
        return {'success': False, 'message': 'The current Monitorize Flatpak deployment could not be identified.'}
    result = _invoke('setup-controller', action, arch, branch, payload=payload, timeout=90)
    if result.get('message') == INSTALL_MESSAGE and not result.get('success'):
        entry = _boot_bundle_entry()
        if entry:
            return _invoke('setup-controller', action, arch, branch, payload=payload, timeout=90, entry=entry)
    return result


def authorized_command(action, *arguments, terminal=False):
    if terminal:
        return [*host_command(), '/usr/bin/pkexec', ENTRY, '--terminal', '--remote-login', action, *arguments]
    return [*host_command(), '/usr/bin/pkexec', '--disable-internal-agent',
            HELPER, '--remote-login', action, *arguments]


def run_terminal_authorized(action, *arguments):
    """Use the invoking terminal when present, or the desktop Polkit agent."""
    from monitorize.platform.polkit_agent import run_authorized

    try:
        terminal = open('/dev/tty', 'r+b', buffering=0)
    except OSError:
        return run_authorized(authorized_command(action, *arguments, terminal=True),
                              capture_output=True, text=True, check=False)
    with terminal:
        attributes = None
        try:
            import termios

            attributes = termios.tcgetattr(terminal.fileno())
            command = [*host_command(), '--watch-bus', '/usr/bin/python3', '-I', ENTRY,
                       'setup-terminal', action, *arguments]
            return subprocess.run(command, stdin=terminal, capture_output=True, text=True, check=False)
        finally:
            if attributes is not None:
                termios.tcsetattr(terminal.fileno(), termios.TCSADRAIN, attributes)
