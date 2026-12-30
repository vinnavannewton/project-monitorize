"""Install the offline Flatpak boot payload through Monitorize host setup."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

ASSETS = Path(__file__).resolve().parent
LIBRARY = 'usr/lib/monitorize-remote-login'
SETUP = Path('/etc/monitorize/remote-login.json')
ENTRY = Path('/usr/libexec/monitorize/remote-login/entry.py')
DEPLOYER = 'usr/libexec/monitorize/remote-login/deploy.py'
RECEIPT = Path('/usr/share/monitorize/remote-login/flatpak-payload.sha256')
ACTION = 'enable-compositor-flatpak'


def digest(assets):
    value = (assets / 'remote-login.sha256').read_text().strip()
    if not re.fullmatch('[a-f0-9]{64}', value):
        raise ValueError('The bundled Remote Login checksum is invalid.')
    return value


def host_prerequisites():
    try:
        import dbus
        from gi.repository import GLib
    except (ImportError, ValueError) as error:
        raise RuntimeError('The host needs Python D-Bus and PyGObject (GLib) for login-screen streaming.') from error
    if not Path('/run/systemd/system').is_dir():
        raise RuntimeError('Login-screen streaming needs a systemd host.')


def capability():
    from monitorize.remote_login.display_managers import manager_capabilities

    result = manager_capabilities()
    if (result['manager'] == 'sddm.service' and result.get('display_server') == 'wayland'
            and result['compositor'] != 'kde'):
        result.update(supported=False, message='Existing-display Remote Login on SDDM requires X11 or KWin.')
    return result


def _host_vkms_ready():
    host = Path('/usr/lib/monitorize-vkms/monitorize_vkms')
    unit_exists = any(
        (Path(directory) / 'monitorize-vkms-bootstrap.service').is_file()
        for directory in ('/usr/lib/systemd/system', '/etc/systemd/system')
    )
    return (host / 'boot_display.py').is_file() and (host / 'helper.py').is_file() and unit_exists


def status(desktop_backend='compositor'):
    from monitorize.remote_login.setup_status import enrollment

    if not (ASSETS / 'remote-login.tar.gz').is_file():
        raise ValueError('This Flatpak is missing its bundled Remote Login support.')
    host_prerequisites()
    state = enrollment()
    if state.get('reason'):
        return state
    if state.get('enrollment_enabled'):
        return dict(state, reason='host_support_in_use',
                    message='Disable Start at login screen before replacing the installed host support.')
    if ENTRY.exists() and not RECEIPT.is_file():
        return dict(reason='host_support_external',
                    message='Update the existing Remote Login host support through its original installer.')
    if not ENTRY.exists():
        try:
            if os.statvfs('/usr').f_flag & os.ST_RDONLY:
                msg = 'Start at login screen cannot install its host support on a read-only /usr system (immutable host). Use Start after sign-in.'
                return dict(available=False, supported=False, live_available=False,
                            install_bundled=False, reason='immutable_host',
                            message=msg, live_message=msg)
        except OSError:
            pass
    result = capability()
    if not result['supported']:
        return result
    is_vkms = desktop_backend == 'vkms'
    if is_vkms and not _host_vkms_ready():
        return dict(result, **state, success=True, available=False, live_available=False,
                    install_bundled=False, requested_desktop_backend='vkms', requires_vkms=True,
                    reason='vkms_missing',
                    message='Install Monitorize VKMS on the host or switch Display Backend to Compositor to use Start at login screen.')
    return dict(result, **state, success=True, available=True, live_available=True,
                install_bundled=True, terminal_authorization=True,
                requested_desktop_backend='vkms' if is_vkms else 'compositor',
                requires_vkms=is_vkms,
                login_display_policy_available=is_vkms,
                existing_login_display_only=result.get('display_server') == 'x11' or result.get('manager') == 'greetd.service',
                message='Monitorize will install its bundled Remote Login support after administrator approval.')


def unpack(assets, directory, expected):
    archive = assets / 'remote-login.tar.gz'
    fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as source, tempfile.TemporaryFile() as snapshot:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 256 * 1024 * 1024:
            raise ValueError('Invalid bundled Remote Login archive.')
        sha = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            block = source.read(min(remaining, 1024 * 1024))
            if not block:
                raise ValueError('Bundled Remote Login archive is truncated.')
            remaining -= len(block)
            sha.update(block)
            snapshot.write(block)
        if sha.hexdigest() != expected:
            raise ValueError('Bundled Remote Login archive checksum mismatch.')
        snapshot.seek(0)
        total = 0
        with tarfile.open(fileobj=snapshot, mode='r:gz') as bundle:
            for index, member in enumerate(bundle):
                path = PurePosixPath(member.name)
                total += member.size
                if (index >= 10000 or total > 512 * 1024 * 1024 or member.size < 0
                        or not member.isfile() or path.is_absolute() or '..' in path.parts):
                    raise ValueError('Unexpected bundled Remote Login archive member.')
                target = directory.joinpath(*path.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as incoming, target.open('xb') as output:
                    shutil.copyfileobj(incoming, output)
                target.chmod(0o644)


def install(assets, uid, *, desktop_backend='compositor', configure_input=None):
    """Install and enroll under the existing system setup lock."""
    if os.geteuid() != 0 or type(uid) is not int or uid <= 0:
        raise PermissionError('Authorize bundled Remote Login installation through Monitorize.')
    host_prerequisites()
    is_vkms = desktop_backend == 'vkms'
    action = 'enable-live-flatpak' if is_vkms else ACTION
    checksum = digest(assets)
    with tempfile.TemporaryDirectory(prefix='monitorize-boot-') as temporary:
        stage = Path(temporary)
        unpack(assets, stage, checksum)
        spec = importlib.util.spec_from_file_location('monitorize_boot_deployer', stage / DEPLOYER)
        deployer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(deployer)
        deployer.validate_bundle(stage, compositor_only=not is_vkms)
        (stage / RECEIPT.relative_to('/')).write_text(checksum + '\n')
        sys.path.insert(0, str(stage / LIBRARY))
        from monitorize.remote_login.enrollment import _groups, _no_engines, enable
        from monitorize.remote_login.live_setup import enable_live, setup_lock
        from monitorize.remote_login.settings import read_settings
        from monitorize.remote_login.capability import ENGINE, engine_launch_error

        manager = capability()
        if not manager['supported']:
            raise RuntimeError(manager['message'])
        with setup_lock():
            if SETUP.exists():
                enrolled = read_settings()
                if enrolled.uid != uid or enrolled.enabled:
                    raise PermissionError('Existing Remote Login enrollment must be disabled and owned by this account.')
                if not is_vkms and enrolled.profile_variant == 'flatpak' and enrolled.create_login_virtual_display:
                    raise PermissionError('Turn off Create virtual display at login before using bundled compositor Remote Login.')
            if ENTRY.exists() and not RECEIPT.is_file():
                raise RuntimeError('Update existing Remote Login files through their original installer.')
            _no_engines()
            installer = deployer.Installer()
            for item in stage.rglob('*'):
                target = Path('/') / item.relative_to(stage)
                if item.is_file() and target.is_file() and deployer.package_owner(target):
                    raise RuntimeError(f'Update the package that owns {target} before using bundled Remote Login.')
            backup = installer.install(stage)
            try:
                error = engine_launch_error(ENGINE)
                if error:
                    raise RuntimeError(error)
                try:
                    _groups()
                except RuntimeError:
                    if configure_input is None:
                        raise
                    configure_input()
                if is_vkms:
                    installed_lib = Path('/') / LIBRARY
                    live_mod = sys.modules.get('monitorize.remote_login.live_setup')
                    live_file = str(getattr(live_mod, '__file__', '') or '')
                    if (live_file.startswith(str(stage))
                            and (installed_lib / 'monitorize/remote_login/live_setup.py').is_file()):
                        stage_prefix = str(stage)
                        for mod_name in list(sys.modules):
                            mod = sys.modules.get(mod_name)
                            mod_file = getattr(mod, '__file__', None)
                            if mod_file and str(mod_file).startswith(stage_prefix):
                                sys.modules.pop(mod_name, None)
                        sys.path.insert(0, str(installed_lib))
                        from monitorize.remote_login.live_setup import enable_live as installed_enable_live
                        result = installed_enable_live(uid, profile_variant='flatpak')
                    else:
                        result = enable_live(uid, profile_variant='flatpak')
                else:
                    result = enable(uid, profile_variant='flatpak', desktop_backend='compositor')
            except Exception as error:
                if SETUP.exists() and read_settings().enabled:
                    return dict(success=False, configured=True, message=str(error), action=action)
                installer.rollback(backup, failed_install=True)
                raise
            return dict(result, action=action)


def _validated_relay_command(arguments):
    """Allow only Monitorize's fixed host setup helper or VKMS authorization helper."""
    if not arguments:
        raise ValueError('A setup relay target is required.')
    host_script = str(ASSETS / 'monitorize-flatpak-host-setup')
    vkms_helper = '/usr/libexec/monitorize-vkms/monitorize-vkms-authorization'
    if (len(arguments) >= 4
            and arguments[:3] == ['/usr/bin/python3', '-I', host_script]
            and '--assets-dir' in arguments):
        return ['/usr/bin/pkexec', *arguments]
    if len(arguments) == 2 and arguments[0] == vkms_helper and arguments[1] in ('enable', 'disable'):
        return ['/usr/bin/pkexec', *arguments]
    raise ValueError('Unsupported Flatpak terminal relay command.')


def main():
    if os.geteuid() == 0:
        raise PermissionError('Use the authorized Monitorize host setup for installation.')
    sys.path.insert(0, str(ASSETS / 'host-python'))
    if sys.argv[1:] == ['status']:
        print(json.dumps(status('compositor')))
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == 'status' and sys.argv[2] in ('compositor', 'vkms'):
        print(json.dumps(status(sys.argv[2])))
        return 0
    if len(sys.argv) == 5 and sys.argv[1] == 'setup-controller':
        from monitorize.remote_login.controller import dispatch
        return dispatch(*sys.argv[2:])
    if len(sys.argv) >= 3 and sys.argv[1] == 'setup-relay':
        if not os.isatty(0):
            raise RuntimeError('Run Flatpak terminal authorization from an interactive terminal.')
        from monitorize.remote_login.terminal import _relay
        return _relay(_validated_relay_command(sys.argv[2:]))
    raise ValueError('Unsupported bundled Remote Login command.')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as error:
        print(json.dumps(dict(success=False, message=str(error))))
        sys.exit(1)
