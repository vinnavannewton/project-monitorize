"""Read-only firewalld network scope discovery and change detection."""
import hashlib
import json
import os
import re
import shutil
import subprocess

ZONE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}')
PORTS = ('50084/tcp', '50089/tcp', '50090/tcp', '50110/tcp',
         '51084/tcp', '51089/tcp', '51090/tcp', '51110/tcp',
         '50098-50110/udp', '51098-51110/udp', '5353/udp')
AUTHORIZATION_DENIED_MESSAGE = (
    'Firewall network inspection is restricted by system Polkit policy. '
    'Run from an active local desktop session or authorize system setup as administrator.'
)
FIREWALLD_INFO_ACTION = 'org.fedoraproject.FirewallD1.info'


class AuthorizationError(RuntimeError):
    """Raised when firewalld rejects a read-only query due to Polkit policy."""


def _is_authorization_error(result):
    if result.returncode == 253:
        return True
    combined = '\n'.join(part for part in (result.stderr, result.stdout) if part)
    return 'NotAuthorizedException' in combined or 'Authorization failed' in combined


def _raise_command_error(result, fallback):
    if _is_authorization_error(result):
        raise AuthorizationError(AUTHORIZATION_DENIED_MESSAGE)
    raise RuntimeError(result.stderr.strip() or result.stdout.strip() or fallback)


def _is_flatpak():
    return os.path.isfile('/.flatpak-info')


def _host_firewall_cmd():
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        return None
    result = subprocess.run(
        [spawn, '--host', '--directory=/', 'sh', '-c', 'command -v firewall-cmd'],
        stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=5, check=False,
        env={**os.environ, 'LC_ALL': 'C'},
    )
    if result.returncode != 0:
        return None
    path = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ''
    return path if path.startswith('/') else None


def _preflight_polkit_info(flatpak):
    """Check org.fedoraproject.FirewallD1.info without triggering interactive Polkit auth."""
    if not flatpak and os.geteuid() == 0:
        return
    if flatpak:
        spawn = shutil.which('flatpak-spawn')
        if not spawn:
            raise RuntimeError('flatpak-spawn is not available to inspect host firewall networks.')
        command = [
            spawn, '--host', '--directory=/', '/bin/sh', '-c',
            'command -v pkcheck >/dev/null 2>&1 || exit 0; '
            'exec pkcheck --action-id "$1" --process "$$"',
            'sh', FIREWALLD_INFO_ACTION,
        ]
    else:
        if not shutil.which('pkcheck'):
            return
        command = [
            '/bin/sh', '-c',
            'exec pkcheck --action-id "$1" --process "$$"',
            'sh', FIREWALLD_INFO_ACTION,
        ]
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, text=True, capture_output=True,
        timeout=5, check=False, env={**os.environ, 'LC_ALL': 'C'},
    )
    if result.returncode in (1, 2, 3):
        raise AuthorizationError(AUTHORIZATION_DENIED_MESSAGE)


def execute(command):
    # firewalld 2.4+ retries a missing D-Bus connection for ten seconds before
    # reporting NOT_RUNNING (252). Give the initial daemon probe that headroom.
    timeout = 15 if command[1:] in (['--get-active-zones'], ['--state']) else 5
    effective = command
    if _is_flatpak():
        spawn = shutil.which('flatpak-spawn')
        if not spawn:
            raise RuntimeError('flatpak-spawn is not available to inspect host firewall networks.')
        effective = [spawn, '--host', '--directory=/', *command]
    return subprocess.run(effective, stdin=subprocess.DEVNULL, text=True, capture_output=True,
                          timeout=timeout, check=False, env={**os.environ, 'LC_ALL': 'C'})


def output(command, run):
    result = run(command)
    if result.returncode:
        _raise_command_error(result, 'Could not inspect firewall networks.')
    return result.stdout


def snapshot(executable, run=execute):
    zones = []
    running = False
    if executable:
        # Query --get-active-zones directly instead of --state: firewalld maps
        # --get-active-zones (and --get-default-zone) to the read-only
        # org.fedoraproject.FirewallD1.info Polkit action, whereas --state
        # requires org.fedoraproject.FirewallD1.config (which prompts for an
        # admin password on every subprocess under server Polkit profiles such
        # as openSUSE Tumbleweed). Both exit 252 when firewalld is not running.
        active = run([executable, '--get-active-zones'])
        if active.returncode not in (0, 252):
            _raise_command_error(active, 'Could not inspect firewalld status.')
        running = active.returncode == 0
        if running:
            for line in active.stdout.splitlines():
                if not line.strip():
                    continue
                if not line[0].isspace():
                    name = line.split()[0]
                    if not ZONE.fullmatch(name):
                        raise ValueError('Unsupported firewalld zone name.')
                    zones.append({'name': name, 'interfaces': [], 'sources': [], 'default': False})
                elif zones:
                    field, separator, text = line.strip().partition(':')
                    if separator and field in ('interfaces', 'sources'):
                        zones[-1][field] = sorted(text.split())
            if not zones:
                name = output([executable, '--get-default-zone'], run).strip()
                if not ZONE.fullmatch(name):
                    raise ValueError('Could not identify the default firewalld zone.')
                zones = [{'name': name, 'interfaces': [], 'sources': [], 'default': True}]
    zones.sort(key=lambda entry: entry['name'])
    value = {'running': running, 'zones': zones}
    value['fingerprint'] = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return value


def choose_zones(scope, selected=None, fingerprint=None, *, auto=False):
    if fingerprint and fingerprint != scope['fingerprint']:
        raise RuntimeError('Firewall networks changed during authorization. Refresh network selection and retry.')
    if not scope['running']:
        if selected:
            raise RuntimeError('The selected firewalld networks are no longer available. Refresh setup.')
        return []
    available = {entry['name'] for entry in scope['zones']}
    if selected is None:
        if auto and not fingerprint:
            return sorted(available)
        if fingerprint or len(available) != 1:
            raise RuntimeError('Choose the network zones to allow in system setup before authorizing firewall access.')
        return sorted(available)
    if not isinstance(selected, (list, tuple)) or not selected:
        raise ValueError('Select at least one firewall network zone.')
    if (any(not isinstance(name, str) or not ZONE.fullmatch(name) for name in selected)
            or not set(selected).issubset(available)):
        raise ValueError('A selected firewall network is no longer available. Refresh setup.')
    return sorted(set(selected))


def evidence(scope, selected):
    return {'firewalld_running': scope['running'], 'zones': list(selected),
            'observed_zones': [entry['name'] for entry in scope['zones']],
            'fingerprint': scope['fingerprint']}


def _valid_saved_scope(saved):
    return (
        isinstance(saved, dict)
        and type(saved.get('firewalld_running')) is bool
        and isinstance(saved.get('zones'), list)
        and isinstance(saved.get('observed_zones'), list)
        and not any(not isinstance(name, str) or not ZONE.fullmatch(name)
                    for name in saved['zones'] + saved['observed_zones'])
        and (not saved['firewalld_running'] or bool(saved['zones']))
    )


def assess(scope, saved, executable=None, run=execute):
    """A previous success does not prove access on a newly introduced network."""
    if saved is None:
        return {'needs_attention': False, 'scope_current': None, 'message': ''}
    if not _valid_saved_scope(saved):
        return {'needs_attention': True, 'scope_current': False,
                'message': 'Firewall access needs verification with the updated system setup.'}
    if saved['firewalld_running'] != scope['running']:
        return {'needs_attention': True, 'scope_current': False,
                'message': 'The active firewall changed. Review network access in system setup.'}
    active = {entry['name'] for entry in scope['zones']}
    introduced = active - set(saved['observed_zones'])
    if introduced:
        return {'needs_attention': True, 'scope_current': False,
                'message': 'New firewall networks need your choice: ' + ', '.join(sorted(introduced)) + '.'}
    if scope['running'] and executable:
        for zone in saved['zones']:
            if not isinstance(zone, str) or not ZONE.fullmatch(zone):
                raise ValueError('Invalid saved firewall network scope.')
            for persistent in (False, True):
                options = ['--permanent'] if persistent else []
                ports = output([executable, *options, '--zone=' + zone, '--list-ports'], run).split()
                if not covers_ports(ports):
                    return {'needs_attention': True, 'scope_current': False,
                            'message': 'Monitorize firewall rules changed in ' + zone + '. Review system setup.'}
    return {'needs_attention': False, 'scope_current': True, 'message': ''}


def covers_ports(ports):
    intervals = {'tcp': [], 'udp': []}
    for port in ports:
        try:
            number, protocol = port.split('/')
            parts = number.split('-')
            low, high = int(parts[0]), int(parts[-1])
            if len(parts) not in (1, 2) or not 1 <= low <= high <= 65535:
                continue
            intervals[protocol].append((low, high))
        except (ValueError, KeyError):
            continue
    for port in PORTS:
        number, protocol = port.split('/')
        parts = number.split('-')
        for value in range(int(parts[0]), int(parts[-1]) + 1):
            if not any(low <= value <= high for low, high in intervals[protocol]):
                return False
    return True


def saved_scope():
    from monitorize.platform.setup_state import read_receipt
    receipt = read_receipt(os.getuid())
    if not receipt:
        return None
    action = {**receipt['history'], **receipt['actions']}.get('firewall')
    if not action:
        return None
    if action.get('state') != 'succeeded':
        return {}
    return action.get('evidence', {})


def discover():
    try:
        flatpak = _is_flatpak()
        executable = _host_firewall_cmd() if flatpak else shutil.which('firewall-cmd')
        if executable:
            _preflight_polkit_info(flatpak)
        current = snapshot(executable)
        # Unprivileged --list-ports / --permanent --list-ports invoke
        # org.fedoraproject.FirewallD1.config.info / .config, which prompt for
        # an admin password on every subprocess under server Polkit profiles
        # (e.g. openSUSE Tumbleweed). Only run port-list readback as host root.
        verify_executable = executable if (not flatpak and os.geteuid() == 0) else None
        return {**current, **assess(current, saved_scope(), verify_executable),
                'available': True, 'polkit_restricted': False}
    except AuthorizationError as exc:
        try:
            has_verified_scope = _valid_saved_scope(saved_scope())
        except (OSError, ValueError):
            has_verified_scope = False
        return {'available': False, 'polkit_restricted': True, 'running': False, 'zones': [], 'fingerprint': '',
                'needs_attention': not has_verified_scope,
                'scope_current': None if has_verified_scope else False,
                'message': str(exc)}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {'available': False, 'polkit_restricted': False, 'running': False, 'zones': [], 'fingerprint': '',
                'needs_attention': True, 'scope_current': False, 'message': str(exc)}
