"""Authenticate a Hyprland greeter process against the active logind session."""
from pathlib import Path
import re
import json
import os
import pwd
import socket
import stat
import struct
import subprocess

from .logind import ROOT, MANAGER, SESSION


def verify_peer(bus, context, pid):
    """Reject compositor peers outside the authenticated local greeter session."""
    if type(pid) is not int or pid <= 0:
        raise PermissionError('Invalid Hyprland compositor process.')
    path = bus.call(ROOT, MANAGER, 'GetSessionByPID', pid)
    values = bus.properties(path, SESSION)
    if (str(values.get('Id', '')) != context['session']
            or int(values.get('User', (-1,))[0]) != context['greeter_uid']
            or values.get('Class') != 'greeter' or not values.get('Active')
            or values.get('Remote') or values.get('Seat', ('',))[0] != 'seat0'
            or values.get('Type') != 'wayland'):
        raise PermissionError('Hyprland does not belong to the active local greeter.')
    executable = Path('/proc') / str(pid) / 'exe'
    resolved = executable.resolve(strict=True)
    if resolved.name != 'Hyprland':
        raise PermissionError('The greeter Wayland peer is not Hyprland.')
    from .daemon import require_installed
    require_installed(resolved)
    return resolved


def discover_socket(bus, context, *, runtime=None):
    """Find exactly one Wayland socket belonging to the authenticated greeter."""
    from .gdm_context import socket_owner

    uid = context['greeter_uid']
    runtime = Path(runtime) if runtime is not None else Path('/run/user') / str(uid)
    info = runtime.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
        raise PermissionError('Hyprland greeter runtime directory is unsafe.')
    candidates = [path for path in runtime.iterdir() if re.fullmatch(r'wayland-[0-9]{1,5}', path.name)]
    if len(candidates) > 16:
        raise PermissionError('Too many greeter Wayland sockets.')
    matches = []
    for path in candidates:
        try:
            pid = socket_owner(path, uid, runtime)
            verify_peer(bus, context, pid)
            matches.append((path, pid))
        except (OSError, PermissionError, ValueError):
            continue
    if len(matches) != 1:
        raise PermissionError('A unique authenticated Hyprland greeter socket is required.')
    path, pid = matches[0]
    if socket_owner(path, uid, runtime) != pid:
        raise PermissionError('Hyprland greeter socket changed during verification.')
    verify_peer(bus, context, pid)
    return path, pid


def discover_ipc(runtime, uid, compositor_pid):
    """Resolve one Hyprland IPC socket owned by the verified Wayland peer."""
    base = Path(runtime) / 'hypr'
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
        raise PermissionError('Hyprland IPC directory is unsafe.')
    entries = list(base.iterdir())
    if len(entries) > 32:
        raise PermissionError('Too many Hyprland instances.')
    matches = []
    for entry in entries:
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', entry.name):
            continue
        try:
            directory = entry.lstat()
            path = entry / '.socket.sock'
            node = path.lstat()
            if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != uid
                    or directory.st_mode & 0o022 or not stat.S_ISSOCK(node.st_mode)
                    or node.st_uid != uid):
                continue
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(1)
                connection.connect(str(path))
                pid, peer_uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if pid == compositor_pid and peer_uid == uid:
                matches.append(entry.name)
        except OSError:
            continue
    if len(matches) != 1:
        raise PermissionError('A unique authenticated Hyprland IPC socket is required.')
    return matches[0]


def query_primary(bus, context, check):
    """Read and revalidate the sole greeter output without changing its layout."""
    from .daemon import require_installed
    from .login_primary import select_hyprland_primary, verify_drm

    uid = context['greeter_uid']
    runtime = Path('/run/user') / str(uid)
    account = pwd.getpwuid(uid)
    command = Path('/usr/bin/hyprctl')
    require_installed(command)
    check()
    wayland, pid = discover_socket(bus, context)
    instance = discover_ipc(runtime, uid, pid)
    env = dict(XDG_RUNTIME_DIR=str(runtime), WAYLAND_DISPLAY=wayland.name,
               HYPRLAND_INSTANCE_SIGNATURE=instance, HOME=account.pw_dir,
               USER=account.pw_name, LOGNAME=account.pw_name, PATH='/usr/bin:/bin')

    def read():
        result = subprocess.run([str(command), '-i', instance, '-j', 'monitors', 'all'],
            env=env, user=uid, group=account.pw_gid,
            extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
            capture_output=True, text=True, timeout=4, check=True)
        if len(result.stdout) > 262144:
            raise ValueError('Hyprland display response exceeds the limit.')
        return select_hyprland_primary(json.loads(result.stdout))

    target = read()
    connector = verify_drm(target)
    check()
    if discover_socket(bus, context) != (wayland, pid) or discover_ipc(runtime, uid, pid) != instance:
        raise PermissionError('Hyprland greeter changed during display selection.')
    if read() != target or verify_drm(target) != connector:
        raise PermissionError('Hyprland greeter display changed during selection.')
    check()
    return dict(target, output_name=connector.name.split('-', 1)[1])
