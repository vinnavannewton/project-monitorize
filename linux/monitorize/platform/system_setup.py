"""Restricted client for the packaged Monitorize system-setup helper."""

from __future__ import annotations

from contextlib import ExitStack
import configparser
import grp
import json
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

from monitorize.platform.polkit_errors import authentication_error_message
from monitorize.platform.polkit_agent import run_authorized
from monitorize.platform import input_access

HELPER = Path("/usr/libexec/monitorize/monitorize-system-setup")
VKMS_AUTHORIZATION_HELPER = Path('/usr/libexec/monitorize-vkms/monitorize-vkms-authorization')
FLATPAK_INFO = Path('/.flatpak-info')
FLATPAK_HOST_SETUP_REL = Path('share/monitorize/flatpak-host-setup')
FLATPAK_HOST_SETUP_SCRIPT = 'monitorize-flatpak-host-setup'
_FLATPAK_SETUP_FLAGS = frozenset((
    '--input',
    '--firewall',
    '--firewall-zone',
    '--firewall-context',
    '--kms-bridge',
    '--remove-kms-bridge',
    '--request-id',
))


def _is_flatpak() -> bool:
    return FLATPAK_INFO.is_file()


def _flatpak_app_path() -> str | None:
    if not FLATPAK_INFO.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(FLATPAK_INFO, encoding='utf-8')
    except (OSError, configparser.Error):
        return None
    app_path = parser.get('Instance', 'app-path', fallback='').strip()
    return app_path if app_path.startswith('/') else None


def flatpak_host_setup_paths() -> tuple[str, str] | None:
    """Resolve host-visible (script_path, assets_dir) from /.flatpak-info."""
    app_path = _flatpak_app_path()
    if not app_path:
        return None
    sandbox_assets = Path('/app') / FLATPAK_HOST_SETUP_REL
    if not (sandbox_assets / FLATPAK_HOST_SETUP_SCRIPT).is_file():
        return None
    host_base = Path(app_path)
    host_assets = host_base / FLATPAK_HOST_SETUP_REL
    host_script = host_assets / FLATPAK_HOST_SETUP_SCRIPT
    return str(host_script), str(host_assets)


def _flatpak_host_command_available(command: str) -> bool:
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        return False
    try:
        result = subprocess.run(
            [spawn, '--host', '--directory=/', 'sh', '-c', 'command -v "$1"', 'sh', command],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def flatpak_setup_command(arguments):
    """Build the flatpak-spawn --host pkexec command for Flatpak host setup."""
    paths = flatpak_host_setup_paths()
    if not paths:
        return None, {
            'success': False,
            'code': 'prerequisite_missing',
            'message': 'Flatpak host setup assets are unavailable in this installation.',
        }
    host_script, host_assets = paths
    terminal_cmd = ' '.join(
        shlex.quote(part)
        for part in ('pkexec', '/usr/bin/python3', '-I', host_script, '--assets-dir', host_assets, *arguments)
    )
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        return None, {
            'success': False,
            'code': 'prerequisite_missing',
            'message': f'flatpak-spawn is unavailable inside this sandbox. Run on the host:\n{terminal_cmd}',
            'terminal_command': terminal_cmd,
        }
    if not _flatpak_host_command_available('pkexec'):
        return None, {
            'success': False,
            'code': 'prerequisite_missing',
            'message': f'Polkit (pkexec) is not installed on the host. Install polkit or run as root on the host:\n{terminal_cmd}',
            'terminal_command': terminal_cmd,
        }
    return [
        spawn,
        '--host',
        '--directory=/',
        'pkexec',
        '--disable-internal-agent',
        '/usr/bin/python3',
        '-I',
        host_script,
        '--assets-dir',
        host_assets,
        *arguments,
    ], None


def flatpak_kms_bridge_setup_command(request_id=None):
    return flatpak_setup_command(['--kms-bridge', '--request-id', request_id or uuid.uuid4().hex])


def _is_flatpak_supported_arguments(arguments) -> bool:
    if list(arguments) == ['--recover-networkmanager']:
        return True
    idx = 0
    while idx < len(arguments):
        token = arguments[idx]
        if token not in _FLATPAK_SETUP_FLAGS:
            return False
        if token in ('--firewall-zone', '--firewall-context', '--request-id'):
            if idx + 1 >= len(arguments) or arguments[idx + 1].startswith('--'):
                return False
            idx += 2
        else:
            idx += 1
    return bool(arguments)


def source_bootstrap_command(arguments):
    repository=Path(__file__).resolve().parents[3]
    script=repository/'scripts/source-maintenance.py'
    if not script.is_file():return None
    from monitorize.platform.remote_login_repair import owning_package_manager
    if owning_package_manager(HELPER):return None
    pkexec=shutil.which('pkexec')
    return [pkexec,'--disable-internal-agent','/usr/bin/python3','-I',str(script),'bootstrap','--',*arguments] if pkexec else None


def setup_helper_command(arguments):
    if _is_flatpak():
        if _is_flatpak_supported_arguments(arguments):
            return flatpak_setup_command(arguments)
        return None, {'success': False, 'code': 'prerequisite_missing',
                      'message': 'Run this action with native Monitorize installed on the host.'}
    try:
        info=HELPER.stat()
        valid=info.st_uid==0 and not info.st_mode & 0o022 and not HELPER.is_symlink() and os.access(HELPER,os.X_OK) and "SYSTEM_RECOVERY_PROTOCOL = 1" in HELPER.read_text()
        if valid and any(option in arguments for option in ('--input', '--firewall', '--unattended-vkms')):
            valid = 'FIRST_RUN_SETUP_PROTOCOL = 2' in HELPER.read_text()
            if '--firewall' in arguments:
                valid = valid and 'FIREWALL_SCOPE_PROTOCOL = 1' in HELPER.read_text()
            for module in ('setup_state.py', 'input_access.py', 'firewall_scope.py', 'firewall_policy.py', 'system_recovery.py'):
                module_info = HELPER.with_name(module).lstat()
                valid = valid and (stat.S_ISREG(module_info.st_mode) and module_info.st_uid == 0
                                   and module_info.st_nlink == 1 and not module_info.st_mode & 0o022)
    except OSError:valid=False
    if valid:
        pkexec=shutil.which('pkexec')
        if pkexec:return [pkexec,'--disable-internal-agent',str(HELPER),*arguments],None
        return None,{'success':False,'message':'Polkit (pkexec) is not installed.'}
    command=source_bootstrap_command(arguments)
    if command:return command,None
    return None,{'success':False,'code':'prerequisite_missing','message':'A trusted installed system setup helper is required. Native package files remain managed by their package manager.'}


def kms_setup_command(binary):
    """Authorize only the selected executable, bound to its current file identity."""
    try:
        helper_stat = HELPER.stat()
        if (helper_stat.st_uid != 0 or helper_stat.st_mode & 0o022
                or HELPER.is_symlink() or not os.access(HELPER, os.X_OK)
                or "KMS_SETUP_PROTOCOL = 1" not in HELPER.read_text()):
            raise ValueError("Install the updated Monitorize system-setup helper and Polkit policy for graphical KMS permission repair.")
        path = Path(binary).resolve(strict=True)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("The selected Sunshine executable is not a regular file.")
    except (OSError, ValueError) as exc:
        try:
            path=Path(binary).resolve(strict=True);info=path.stat()
            command=source_bootstrap_command(['--kms-binary',str(path),'--kms-device',str(info.st_dev),'--kms-inode',str(info.st_ino)])
            if command:return command,None
        except (OSError,ValueError):pass
        return None, {"success": False, "message": str(exc)}
    pkexec = shutil.which("pkexec")
    if not pkexec:
        return None, {"success": False, "message": "Polkit (pkexec) is not installed."}
    return [pkexec, str(HELPER), "--kms-binary", str(path),
            "--kms-device", str(info.st_dev), "--kms-inode", str(info.st_ino)], None


def vkms_authorization_command(enabled):
    action = 'enable' if enabled else 'disable'
    if _is_flatpak():
        spawn = shutil.which('flatpak-spawn')
        if not spawn:
            return None, {'success': False, 'message': 'flatpak-spawn is required to authorize host monitorize-vkms.'}
        probe = subprocess.run(
            [spawn, '--host', '--directory=/', 'test', '-f', str(VKMS_AUTHORIZATION_HELPER)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False,
        )
        if probe.returncode != 0:
            return None, {'success': False, 'message': 'Install or upgrade monitorize-vkms on the host first.'}
        if not _flatpak_host_command_available('pkexec'):
            return None, {'success': False, 'message': 'Polkit (pkexec) is not installed on the host.'}
        return [spawn, '--host', '--directory=/', 'pkexec', '--disable-internal-agent',
                str(VKMS_AUTHORIZATION_HELPER), action], None
    if not VKMS_AUTHORIZATION_HELPER.is_file():
        return None, {'success': False, 'message': 'Install or upgrade monitorize-vkms on the host first.'}
    pkexec = shutil.which('pkexec')
    if not pkexec:
        return None, {'success': False, 'message': 'Polkit (pkexec) is not installed.'}
    return [pkexec, str(VKMS_AUTHORIZATION_HELPER), action], None


def _flatpak_host_input_group() -> tuple[int | None, bool, bool]:
    """Query host monitorize-input group and user enrollment via flatpak-spawn."""
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        return None, False, False
    try:
        grp_res = subprocess.run(
            [spawn, '--host', '--directory=/', 'getent', 'group', 'monitorize-input'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
        )
        if grp_res.returncode != 0 or not grp_res.stdout.strip():
            return None, False, False
        parts = grp_res.stdout.strip().splitlines()[0].split(':')
        if len(parts) < 4 or not parts[2].isdigit():
            return None, False, False
        group_gid = int(parts[2])
        members = {m.strip() for m in parts[3].split(',') if m.strip()}

        user_res = subprocess.run(
            [spawn, '--host', '--directory=/', 'id', '-un'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
        )
        username = user_res.stdout.strip() if user_res.returncode == 0 else ''
        groups_res = subprocess.run(
            [spawn, '--host', '--directory=/', 'id', '-G'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
        )
        session_gids = {int(tok) for tok in groups_res.stdout.split() if tok.isdigit()} if groups_res.returncode == 0 else set()
        current_member = group_gid in session_gids
        configured = current_member or (bool(username) and username in members)
        return group_gid, current_member, configured
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, False, False


def _input_status() -> dict[str, object]:
    configured = False
    device_healthy = False
    group_gid = None
    current_member = False
    if _is_flatpak():
        group_gid, current_member, configured = _flatpak_host_input_group()
    else:
        try:
            group = grp.getgrnam('monitorize-input')
            group_gid = group.gr_gid
            user = pwd.getpwuid(os.getuid())
            current_member = group_gid in {os.getgid(), *os.getgroups()}
            configured = current_member or getattr(user, 'pw_gid', None) == group_gid or user.pw_name in group.gr_mem
        except (KeyError, OSError):
            pass
    try:
        node = os.stat('/dev/uinput')
        device_healthy = bool(group_gid is not None and input_access.device_group_ready(node, group_gid))
        ready = stat.S_ISCHR(node.st_mode) and os.access('/dev/uinput', os.R_OK | os.W_OK)
        if ready:
            descriptor = os.open('/dev/uinput', os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            os.close(descriptor)
    except OSError:
        ready = False
    logout_required = configured and not current_member and not ready and device_healthy
    if ready:
        message = 'Touch and input are ready in this session.'
    elif logout_required:
        message = 'Input permission is configured. Log out and back in to enable input in this session.'
    elif configured:
        message = 'This session has input permission, but /dev/uinput is unavailable. Run input setup again to check the module and device permissions.'
    else:
        message = 'Run input setup to configure access to /dev/uinput.'
    return {'input_ready': ready, 'input_configured': configured,
            'logout_required': logout_required, 'input_message': message}


def _input_ready() -> bool:
    return bool(_input_status()['input_ready'])


def get_system_setup_status() -> dict[str, object]:
    """Separate saved enrollment, current session membership and device access."""
    try:
        command, error = setup_helper_command(['--input'])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        command, error = None, {'message': str(exc)}
    from PyQt6.QtCore import QSettings
    from monitorize.config.settings import CONFIG_FILE
    settings = QSettings(CONFIG_FILE, QSettings.Format.IniFormat)
    from monitorize.platform.setup_state import read_receipt, observe_receipt, process_alive
    completed = settings.value('system_setup/completed_actions', {}, type=dict)
    receipt_error = ''
    try:
        receipt = read_receipt(os.getuid())
        observation = observe_receipt(receipt)
        completed = dict(observation['completed_actions'])
        for name in observation.get('unknown_actions', []):
            completed.pop(name, None)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        observation = {'busy': False, 'interrupted': True, 'unknown_actions': []}
        completed = {}
        receipt_error = 'Previous setup could not be verified: ' + str(exc)
    pending = settings.value('system_setup/pending_request', {}, type=dict)
    if pending and pending.get('request_id') != observation.get('request_id'):
        try:
            live = process_alive(pending['process'], owners=(0, os.getuid()), host=False) if pending.get('process') else False
        except (KeyError, TypeError, ValueError, OSError):
            live = None
        observation.update(busy=live is not False, interrupted=live is False,
                           pending_request_id=pending.get('request_id'), outcome_unknown=True)
    elif pending and not observation['busy'] and not observation['interrupted']:
        clear_setup_request(pending['request_id'])
    extra = {'is_flatpak': _is_flatpak()}
    if extra['is_flatpak']:
        from monitorize.platform.sunshine_service import get_flatpak_kms_bridge_status
        bridge = get_flatpak_kms_bridge_status()
        extra['kms_bridge_ready'] = bool(bridge.get('ready'))
        extra['kms_bridge_code'] = str(bridge.get('code', ''))
        extra['kms_bridge_message'] = str(bridge.get('message', ''))
    return {**observation, 'available': command is not None,
            'message': (error.get('message', '') if error else '') or receipt_error,
            'completed_actions': completed, **_input_status(), **extra}


def track_setup_request(request_id, pid=None):
    from PyQt6.QtCore import QSettings
    from monitorize.config.settings import CONFIG_FILE
    from monitorize.platform.setup_state import process_start
    pending = {'request_id': request_id}
    if pid:
        try:
            pending['process'] = {'pid': int(pid), 'start': process_start(pid),
                                  'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
        except (OSError, ValueError):
            pass
    settings = QSettings(CONFIG_FILE, QSettings.Format.IniFormat)
    settings.setValue('system_setup/pending_request', pending)
    settings.sync()
    return settings.status() == QSettings.Status.NoError


def clear_setup_request(request_id):
    from PyQt6.QtCore import QSettings
    from monitorize.config.settings import CONFIG_FILE
    settings = QSettings(CONFIG_FILE, QSettings.Format.IniFormat)
    pending = settings.value('system_setup/pending_request', {}, type=dict)
    if pending.get('request_id') == request_id:
        settings.remove('system_setup/pending_request')
        settings.sync()


def save_setup_progress(actions):
    from PyQt6.QtCore import QSettings
    from monitorize.config.settings import CONFIG_FILE
    settings = QSettings(CONFIG_FILE, QSettings.Format.IniFormat)
    completed = settings.value('system_setup/completed_actions', {}, type=dict)
    for name in ('input', 'firewall', 'kms_bridge'):
        if name in actions:
            if actions[name].get('success') is True:
                completed[name] = actions[name].get('message', 'Completed')
            else:
                completed.pop(name, None)
    settings.setValue('system_setup/completed_actions', completed)
    settings.sync()
    return settings.status() == QSettings.Status.NoError



def apply_system_setup(enable_input: bool, enable_firewall: bool) -> dict[str, object]:
    """Authorize and run only the selected packaged setup actions via polkit."""
    command, error = system_setup_command(enable_input, enable_firewall)
    if error:
        return error

    try:
        result = run_authorized(command, text=True, capture_output=True, check=False)
    except subprocess.TimeoutExpired:
        return {"success": False, "message": "System setup timed out."}
    except OSError as exc:
        return {"success": False, "message": f"Could not start system setup: {exc}"}
    expected = command[command.index('--request-id') + 1] if '--request-id' in command else None
    return parse_system_setup_result(result.returncode, result.stdout, result.stderr, expected)


def system_setup_command(enable_input: bool, enable_firewall: bool, enable_vkms=False, *, request_id=None,
                         firewall_zones=None, firewall_context=None, enable_kms_bridge=False):
    """Build the fixed privileged command without starting it."""
    if not enable_input and not enable_firewall and not enable_vkms and not enable_kms_bridge:
        return None, {"success": False, "message": "Select at least one system setup action."}
    options=[]
    if enable_input:options.append('--input')
    if enable_firewall:options.append('--firewall')
    if enable_vkms:options.append('--unattended-vkms')
    if enable_kms_bridge:options.append('--kms-bridge')
    if firewall_zones is not None:
        from monitorize.platform.firewall_scope import ZONE
        if (not enable_firewall or not isinstance(firewall_zones, (list, tuple))
                or any(not isinstance(zone, str) or not ZONE.fullmatch(zone) for zone in firewall_zones)):
            return None, {'success': False, 'message': 'Invalid firewall network selection.'}
        for zone in sorted(set(firewall_zones)):
            options.extend(['--firewall-zone', zone])
    if firewall_context:
        if (not enable_firewall or not isinstance(firewall_context, str) or len(firewall_context) != 64
                or any(char not in '0123456789abcdef' for char in firewall_context)):
            return None, {'success': False, 'message': 'Invalid firewall network context.'}
        options.extend(['--firewall-context', firewall_context])
    options.extend(['--request-id', request_id or uuid.uuid4().hex])
    return setup_helper_command(options)


def parse_system_setup_result(returncode, stdout, stderr, expected_request_id=None):
    """Apply the same response rules to synchronous and Qt process callers."""
    if expected_request_id:
        try:
            payload = json.loads(stdout)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and (payload.get('request_id') is not None or payload.get('protocol') == 2):
            if payload.get('request_id') != expected_request_id or payload.get('protocol') != 2:
                return {'success': False, 'outcome_unknown': True,
                        'message': 'The setup result belongs to another request. Refresh setup status before retrying.'}
        elif returncode == 0:
            return {'success': False, 'outcome_unknown': True,
                    'message': 'The setup helper did not identify the completed request. Refresh setup status.'}
    if returncode != 0:
        response = {}
        try:
            failure = json.loads(stdout)
            if isinstance(failure, dict) and failure.get('success') is False:
                response = failure
        except (TypeError, ValueError):
            pass
        if returncode == 126 and not response:
            response['cancelled'] = True
        detail = str(response.get('message') or stderr.strip() or 'Authorization was cancelled or setup failed.')
        response.update(success=False, message=authentication_error_message(detail) or detail)
        return response

    try:
        response = json.loads(stdout)
    except (TypeError, json.JSONDecodeError):
        return {"success": False, "outcome_unknown": True, "message": "System setup returned an invalid response. Refresh status before retrying."}
    if not isinstance(response, dict):
        return {"success": False, "outcome_unknown": True, "message": "System setup returned an invalid response. Refresh status before retrying."}
    response["success"] = response.get("success") is True
    return response


def remote_login_setup_status():
    """Read enrollment metadata only; does not contact or activate a service."""
    if _is_flatpak():
        message = (
            'Start at boot (Remote Login) uses the host display manager, the native Monitorize '
            'service and Sunshine executable, and a separate monitorize-vkms installation. '
            'For a Flatpak installation, configure Remote Login using native Monitorize on the host.'
        )
        return {
            'available': False,
            'live_available': False,
            'live_message': message,
            'enabled': False,
            'create_login_virtual_display': False,
            'login_display_policy_available': False,
            'display_idle_timeout_seconds': 20,
            'reason': 'flatpak_unsupported',
            'protocols': {},
            'supported': False,
            'manager': '',
            'compositor': '',
            'validated': False,
            'message': message,
            'existing_login_display_only': False,
            'recovery_available': False,
            'maintenance_pending': False,
        }
    from monitorize.remote_login.settings import SETTINGS,read_settings
    entry=Path('/usr/libexec/monitorize/remote-login/entry.py')
    from monitorize.remote_login.display_managers import manager_capabilities
    capability=manager_capabilities()
    from monitorize.platform.remote_login_host import host_readiness
    host=host_readiness()
    source_stage=Path(__file__).resolve().parents[3]/'scripts/stage-remote-login.py'
    source_install=source_stage.is_file()
    repair=('Use Repair remote login in Settings to install matching service files with administrator authorization.'
            if source_install else 'Verify or restore the Monitorize native package through your package manager, then refresh startup status. Reinstalling VKMS does not restore Monitorize package files.')
    live=host_readiness(require_live=True)
    result={'available':host['available'],'live_available':bool(live['available'] and capability['supported']),
            'live_message':live['message'],'enabled':False,'create_login_virtual_display':False,'login_display_policy_available':login_display_policy_available(),'display_idle_timeout_seconds':20,'reason':host['reason'],'protocols':host['protocols'],
            'supported':capability['supported'],'manager':capability['manager'],
            'compositor':capability['compositor'],'validated':capability['validated'],
            'message':capability['message'] if host['available'] else host['message']}
    if host['reason'] in ('missing_assets', 'invalid_assets'):
        result['message']=host['message'] + '. ' + repair
    if host['available']:
        from monitorize.platform import remote_login_host
        installed_checker=Path('/usr/lib/monitorize-remote-login/monitorize/platform/remote_login_host.py')
        try:matching=installed_checker.read_bytes()==Path(remote_login_host.__file__).read_bytes()
        except OSError:matching=False
        if not matching:
            result.update(available=False,reason='service_update_required',
                          message='The app and installed remote-login setup helper have different compatibility checks. '+repair)
    if result['available'] and capability['manager'] in ('sddm.service','gdm.service','lightdm.service'):
        installed=Path('/usr/lib/monitorize-remote-login/monitorize/remote_login/display_managers.py')
        x11 = capability.get('display_server') == 'x11'
        protocol = ('LIGHTDM_X11_PROTOCOL' if capability['manager'] == 'lightdm.service' else
                    'SDDM_X11_PROTOCOL' if x11 else
                    'GDM_WAYLAND_PROTOCOL' if capability['manager'] == 'gdm.service' else 'SDDM_WAYLAND_PROTOCOL')
        try:
            version = 2 if capability['manager'] == 'lightdm.service' else 1
            current = f'{protocol} = {version}' in installed.read_text()
            if x11:
                current = current and installed.with_name('sddm_x11.py').is_file()
            if current and (capability['manager'] == 'lightdm.service'
                            or capability.get('service_unit') == 'display-manager-legacy.service'):
                from monitorize.remote_login import display_managers, sddm_x11
                modules = (display_managers, sddm_x11) if x11 else (display_managers,)
                current = all(
                    installed.with_name(Path(module.__file__).name).read_bytes()
                    == Path(module.__file__).read_bytes()
                    for module in modules
                )
        except OSError:
            current = False
        if not current:
            result.update(available=False, reason='service_update_required',
                          message='Install the matching remote-login service update before setup. '+repair)
    if result['available'] and capability['manager'] == 'lightdm.service':
        from monitorize.platform.remote_login_host import _constant, _read
        runtime = Path('/usr/lib/monitorize-vkms/monitorize_vkms/boot_runtime.py')
        try:
            current = _constant(_read(runtime, Path('/'), 0), 'CINNAMON_REMOTE_LOGIN_PROTOCOL') == 2
        except (OSError, ValueError, SyntaxError):
            current = False
        if not current:
            result.update(available=False, live_available=False, reason='host_incompatible',
                          message='Install the matching monitorize-vkms update for LightDM remote login.')
    result['existing_login_display_only'] = capability['manager'] in ('sddm.service', 'lightdm.service') and capability.get('display_server') == 'x11'
    if SETTINGS.exists():
        try:
            settings=read_settings()
            if settings.uid!=os.getuid():
                result.update(available=False,message='Remote login belongs to another local account.')
            else:
                result['enabled']=settings.enabled
                result['create_login_virtual_display']=getattr(settings,'create_login_virtual_display',False)
                result['display_idle_timeout_seconds']=getattr(settings,'display_idle_timeout_seconds',20)
                if getattr(settings,'manager','plasmalogin.service')!=capability['manager']:
                    result.update(supported=False,message='Display manager changed after enrollment. Revalidate remote-login setup.')
        except ValueError:result.update(available=False,message='Remote-login configuration needs administrator repair.')
    if not result['available']:
        result.update(live_available=False,live_message=result['message'])
    from monitorize.platform.remote_login_host import _constant
    try:
        result['recovery_available']=(_constant(Path('/usr/lib/monitorize-remote-login/monitorize/remote_login/enrollment.py').read_text(),'SETUP_RECOVERY_PROTOCOL')==1
            and _constant(HELPER.read_text(),'REMOTE_LOGIN_RECOVERY_PROTOCOL')==1)
    except (OSError,ValueError,SyntaxError):result['recovery_available']=False
    try:result['maintenance_pending']=Path('/var/lib/monitorize/remote-login-package.json').exists()
    except OSError:result['maintenance_pending']=False
    return result


def _prepare_remote_login_profile(profile, uid):
    """Remove group/other write access from the owner's enrollment inputs."""
    from monitorize.platform.remote_login_identity import FILES

    with ExitStack() as descriptors:
        def inspect(path, parent=None, *, directory=False):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            if directory:
                flags |= os.O_DIRECTORY
            try:
                fd = os.open(path, flags, dir_fd=parent)
            except FileNotFoundError:
                return None
            descriptors.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != uid or (not directory and (
                    not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                raise ValueError(f'Unsafe Sunshine profile entry: {Path(path).name}.')
            if info.st_mode & 0o022:
                changes.append((fd, stat.S_IMODE(info.st_mode) & ~0o022))
            return fd

        changes = []
        directory = inspect(profile, directory=True)
        if directory is None:
            return
        credentials = inspect('credentials', directory, directory=True)
        inspect('sunshine.conf', directory)
        inspect(FILES[0], directory)
        for name in FILES[1:]:
            inspect(name, credentials if credentials is not None else directory)
        for fd, mode in changes:
            os.fchmod(fd, mode)


def prepare_current_remote_login_profile():
    uid = os.getuid()
    profile = Path(pwd.getpwuid(uid).pw_dir) / '.config/monitorize/sunshine-1'
    try:
        _prepare_remote_login_profile(profile, uid)
    except (OSError, ValueError) as error:
        raise ValueError('Could not secure the primary Sunshine profile. '
                         'Check its ownership and permissions before retrying startup setup.') from error


def apply_remote_login_setup(enabled):
    status=remote_login_setup_status()
    # Compatibility is an enablement requirement. The installed root disable
    # action authenticates the enrolled owner and must remain a recovery path
    # when the host is missing, mixed or too old for new enrollment.
    if enabled and not status['available']:return {'success':False,'message':status['message']}
    if enabled and not status.get('live_available'):
        return {'success':False,'configured':bool(status.get('enabled')),'message':status.get('live_message','Install live-enrollment service updates first.')}
    pkexec=shutil.which('pkexec')
    if not pkexec:return {'success':False,'message':'Install Polkit and run an authentication agent in your desktop.'}
    if enabled:
        try:
            prepare_current_remote_login_profile()
        except ValueError as error:
            return {'success': False, 'message': str(error)}
    try:
        result=run_authorized([pkexec,str(HELPER),'--remote-login','enable-live' if enabled else 'disable'],
            text=True,capture_output=True,check=False)
    except subprocess.TimeoutExpired:return {'success':False,'outcome_unknown':True,'message':'Remote-login setup outcome is unknown. Refresh startup status before retrying.'}
    except OSError:return {'success':False,'message':'Could not start the installed administrator setup helper.'}
    response=parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    if response.get('action','enable-live' if enabled else 'disable')!=('enable-live' if enabled else 'disable'):
        return {'success':False,'outcome_unknown':True,'message':'The administrator helper reported a different startup action. Refresh startup status before retrying.'}
    return response


def apply_remote_login_recovery(disable_boot=False):
    status=remote_login_setup_status()
    if not status.get('recovery_available'):
        return {'success':False,'message':'The installed remote-login helper does not support maintenance recovery.'}
    pkexec=shutil.which('pkexec')
    if not pkexec:return {'success':False,'message':'Polkit (pkexec) is not installed.'}
    action='recover-disable' if disable_boot else 'recover'
    try:
        result=run_authorized([pkexec,str(HELPER),'--remote-login',action],capture_output=True,text=True,check=False)
        response=parse_system_setup_result(result.returncode,result.stdout,result.stderr)
        if response.get('action',action)!=action:
            return {'success':False,'outcome_unknown':True,'message':'The administrator helper did not confirm the requested recovery action. Refresh startup status.'}
        return {**response,'request_completed':bool(disable_boot and response.get('success'))}
    except OSError:return {'success':False,'message':'Could not start administrator recovery.'}



def prepare_desktop_fallback():
    """Explicit administrator handoff; no persistent boot preference changes."""
    installed=Path('/usr/lib/monitorize-remote-login/monitorize/remote_login/enrollment.py')
    try:
        if 'DESKTOP_FALLBACK_PROTOCOL = 1' not in installed.read_text():
            return {'success':False,'message':'Install the updated remote-login system assets once to enable safe desktop fallback.'}
    except OSError:return {'success':False,'message':'Install remote-login system assets to enable safe desktop fallback.'}
    pkexec=shutil.which('pkexec')
    if not pkexec:return {'success':False,'message':'Desktop fallback needs administrator authorization through Polkit.'}
    try:
        result=run_authorized([pkexec,str(HELPER),'--remote-login','fallback'],capture_output=True,text=True,timeout=90,check=False)
        return parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    except (OSError,subprocess.TimeoutExpired):return {'success':False,'message':'Desktop fallback authorization or ownership release failed; inspect the remote-login journal.'}


def login_display_policy_available():
    from monitorize.platform.remote_login_host import _constant
    try:
        enrollment=Path('/usr/lib/monitorize-remote-login/monitorize/remote_login/enrollment.py').read_text()
        capture=Path('/usr/lib/monitorize-remote-login/monitorize/remote_login/login_primary.py').read_text()
        return (_constant(enrollment,'LOGIN_DISPLAY_POLICY_PROTOCOL')==1
                and _constant(capture,'LOGIN_DISPLAY_POLICY_PROTOCOL')==1
                and 'login-virtual-on' in HELPER.read_text()
                and 'setup-login-virtual-on' in Path('/usr/libexec/monitorize/remote-login/entry.py').read_text())
    except (OSError,ValueError,SyntaxError):return False


def apply_login_virtual_display(enabled):
    """Save an enrolled account's boot-only display preference through Polkit."""
    if type(enabled) is not bool:return {'success':False,'message':'Invalid login-screen display preference.'}
    status=remote_login_setup_status()
    if not status.get('available') or not status.get('enabled'):
        return {'success':False,'message':'Enable Start at boot before changing login-screen capture.'}
    if not login_display_policy_available():
        return {'success':False,'message':'Install the login-screen display policy service update before changing this option.'}
    pkexec=shutil.which('pkexec')
    if not pkexec:return {'success':False,'message':'Login-screen settings need administrator authorization through Polkit.'}
    try:
        result=run_authorized([pkexec,str(HELPER),'--remote-login','login-virtual-on' if enabled else 'login-virtual-off'],
            capture_output=True,text=True,timeout=120,check=False)
        return parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    except (OSError,subprocess.TimeoutExpired):
        return {'success':False,'message':'Login-screen settings authorization failed or timed out. Check the saved option before retrying.'}


def apply_login_primary_display(enabled):
    if type(enabled) is not bool:return {'success':False,'message':'Invalid login-screen display preference.'}
    return apply_login_virtual_display(not enabled)


def apply_display_idle_timeout(seconds):
    from monitorize.remote_login.settings import validate_idle_timeout
    try:validate_idle_timeout(seconds)
    except ValueError as error:return {'success':False,'message':str(error)}
    status=remote_login_setup_status()
    if not status.get('available') or not status.get('enabled'):
        return {'success':False,'message':'Enable Start at boot before changing the display timeout.'}
    installed=Path('/usr/lib/monitorize-remote-login/monitorize/remote_login/enrollment.py')
    try:current='DISPLAY_IDLE_TIMEOUT_PROTOCOL = 1' in installed.read_text()
    except OSError:current=False
    if not current:return {'success':False,'message':'Install the display timeout service update before changing this option.'}
    pkexec=shutil.which('pkexec')
    if not pkexec:return {'success':False,'message':'Display timeout settings need administrator authorization through Polkit.'}
    try:
        result=run_authorized([pkexec,str(HELPER),'--remote-login','timeout','--display-idle-timeout',str(seconds)],
                              capture_output=True,text=True,timeout=60,check=False)
        return parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    except (OSError,subprocess.TimeoutExpired):
        return {'success':False,'message':'Display timeout authorization failed or timed out. Refresh Settings before retrying.'}


def apply_general_display_idle_timeout(seconds):
    from monitorize.remote_login.settings import validate_idle_timeout
    from monitorize.config.settings import save_display_idle_timeout
    try:
        seconds = validate_idle_timeout(seconds)
        status = remote_login_setup_status()
        if status.get('enabled') and status.get('display_idle_timeout_seconds') != seconds:
            result = apply_display_idle_timeout(seconds)
            if not result.get('success'):
                return result
        save_display_idle_timeout(seconds)
    except (ValueError, OSError):
        return {'success': False, 'message': 'Could not save the disconnect timer. Enter a value from 1 to 600 seconds and retry.'}
    return {'success': True, 'display_idle_timeout_seconds': seconds,
            'message': 'Disconnect timer saved. Applies after future disconnects; the current stream is unchanged.'}


def recover_networkmanager():
    command,error=setup_helper_command(['--recover-networkmanager'])
    if error:return error
    try:
        result=run_authorized(command,capture_output=True,text=True,timeout=120,check=False)
        return parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    except subprocess.TimeoutExpired:
        return {'success':False,'outcome_unknown':True,
                'message':'NetworkManager recovery timed out. Refresh network status before retrying.'}
    except OSError:return {'success':False,'message':'NetworkManager recovery could not start.'}


def recover_vkms_host():
    command,error=setup_helper_command(['--recover-host'])
    if error:return error
    try:
        result=run_authorized(command,capture_output=True,text=True,check=False)
        return parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    except OSError:return {'success':False,'message':'Host recovery could not start.'}


def restart_vkms_host():
    try:current='VKMS_MANAGEMENT_PROTOCOL = 1' in HELPER.read_text()
    except OSError:current=False
    if not current:
        command=source_bootstrap_command(['--restart-host'])
        if not command:return {'success':False,'message':'Update Monitorize system helpers before using VKMS Restart.'}
        error=None
    else:command,error=setup_helper_command(['--restart-host'])
    if error:return error
    try:
        result=run_authorized(command,capture_output=True,text=True,check=False)
        return parse_system_setup_result(result.returncode,result.stdout,result.stderr)
    except OSError:return {'success':False,'message':'VKMS service restart could not start.'}
