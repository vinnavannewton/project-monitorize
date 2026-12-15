"""Transactional KDE layout policy, used only by the independent guardian."""
import json
import math
import os
from pathlib import Path
import subprocess
import shutil
import hashlib

MODES = ('extend', 'primary', 'virtual_only')

_FLATPAK_HOST_CAPS_UNSET = object()
_FLATPAK_HOST_CAPS = _FLATPAK_HOST_CAPS_UNSET
_HOST_LAYOUT_PROBE = (
    "import importlib.util, json, os, shutil; "
    "print(json.dumps({"
    "'python3': True, "
    "'kscreen-doctor': bool(shutil.which('kscreen-doctor')), "
    "'hyprctl': bool(shutil.which('hyprctl')), "
    "'niri': bool(shutil.which('niri')), "
    "'xrandr': bool(shutil.which('xrandr')), "
    "'gdbus': bool(shutil.which('gdbus')), "
    "'busctl': bool(shutil.which('busctl')), "
    "'dbus_py': bool(importlib.util.find_spec('dbus') or importlib.util.find_spec('gi')), "
    "'xdg_session_type': os.environ.get('XDG_SESSION_TYPE', '').lower(), "
    "'xdg_current_desktop': os.environ.get('XDG_CURRENT_DESKTOP', ''), "
    "'xdg_session_desktop': os.environ.get('XDG_SESSION_DESKTOP', ''), "
    "'xdg_session_id': os.environ.get('XDG_SESSION_ID', ''), "
    "'wayland_display': os.environ.get('WAYLAND_DISPLAY', ''), "
    "'display': os.environ.get('DISPLAY', ''), "
    "'niri_socket': os.environ.get('NIRI_SOCKET', ''), "
    "'hyprland_sig': os.environ.get('HYPRLAND_INSTANCE_SIGNATURE', '')"
    "}))"
)


def _reset_flatpak_host_layout_cache():
    global _FLATPAK_HOST_CAPS
    _FLATPAK_HOST_CAPS = _FLATPAK_HOST_CAPS_UNSET


def flatpak_host_layout_capabilities():
    """Probe host Python + layout CLI capabilities once when running in Flatpak."""
    global _FLATPAK_HOST_CAPS
    if not os.path.isfile('/.flatpak-info'):
        return None
    if _FLATPAK_HOST_CAPS is not _FLATPAK_HOST_CAPS_UNSET:
        return _FLATPAK_HOST_CAPS
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        _FLATPAK_HOST_CAPS = None
        return None
    try:
        result = subprocess.run(
            [spawn, '--host', '--directory=/', '/usr/bin/python3', '-I', '-c', _HOST_LAYOUT_PROBE],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if isinstance(data, dict) and data.get('python3') is True:
                _FLATPAK_HOST_CAPS = data
                return _FLATPAK_HOST_CAPS
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    _FLATPAK_HOST_CAPS = None
    return None


def output_identity(output):
    """Prefer physical EDID identity; avoid replaying geometry onto replacements."""
    for connector in sorted(Path('/sys/class/drm').glob('card*-' + output['name'])):
        try:
            data = (connector / 'edid').read_bytes()
            if data:
                return hashlib.sha256(data).hexdigest()
        except OSError:
            pass
    return json.dumps([output['name'], output.get('type'), output.get('sizeMM')], sort_keys=True)


def layout_modes(desktop):
    if os.path.isfile('/.flatpak-info'):
        caps = flatpak_host_layout_capabilities()
        if not caps:
            return ('extend',)
        session = os.environ.get('XDG_SESSION_TYPE', '').lower() or str(caps.get('xdg_session_type') or '').lower()
        if session == 'x11' and (os.environ.get('DISPLAY') or caps.get('display')) and caps.get('xrandr'):
            return ('extend', 'virtual_only')
        if desktop == 'niri' and session == 'wayland' and (os.environ.get('NIRI_SOCKET') or caps.get('niri_socket')) and caps.get('niri'):
            return ('extend', 'virtual_only')
        if session != 'wayland':
            return ('extend',)
        if desktop == 'kde' and caps.get('kscreen-doctor'):
            return MODES
        if desktop == 'hyprland' and caps.get('hyprctl'):
            return MODES
        if desktop == 'gnome' and (caps.get('dbus_py') or caps.get('gdbus')):
            return MODES
        return ('extend',)
    session = os.environ.get('XDG_SESSION_TYPE', '').lower()
    if session == 'x11' and os.environ.get('DISPLAY') and shutil.which('xrandr'):
        return ('extend', 'virtual_only')
    if desktop == 'niri' and session == 'wayland' and os.environ.get('NIRI_SOCKET') and shutil.which('niri'):
        return ('extend', 'virtual_only')
    supported = (desktop in ('kde','hyprland','gnome')
            and os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland'
            and (desktop=='gnome' or bool(shutil.which('hyprctl' if desktop=='hyprland' else 'kscreen-doctor'))))
    return MODES if supported else ('extend',)


def _output_priority(output):
    try:
        value = int(output.get('priority') or 0)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _has_replication_source(output):
    source = output.get('replicationSource')
    return source not in (None, '', 0, '0')


def kde_output_logical_size(output):
    """Return KScreen's rotated and scaled geometry when both dimensions are known."""
    size = output.get('size') or {}
    try:
        width = float(size.get('width') or 0)
        height = float(size.get('height') or 0)
    except (TypeError, ValueError):
        return 0, 0
    if not all(math.isfinite(dimension) and dimension > 0 for dimension in (width, height)):
        return 0, 0
    try:
        rotation = int(output.get('rotation') or 1)
    except (TypeError, ValueError):
        rotation = 1
    if rotation in (2, 8):
        current_mode_id = str(output.get('currentModeId') or '')
        modes = output.get('modes') or []
        mode_matches_unrotated = False
        for mode in modes:
            if str(mode.get('id') or '') == current_mode_id:
                msize = mode.get('size') or {}
                if (
                    float(msize.get('width') or 0) == width
                    and float(msize.get('height') or 0) == height
                ):
                    mode_matches_unrotated = True
                break
        if mode_matches_unrotated or not modes:
            width, height = height, width
    try:
        scale = float(output.get('scale') or 1.0)
    except (TypeError, ValueError):
        scale = 1.0
    if not math.isfinite(scale) or scale <= 0:
        scale = 1.0
    return math.ceil(width / scale), math.ceil(height / scale)


def _output_rect(output, pos_override=None):
    pos = pos_override if pos_override is not None else output.get('pos')
    if not isinstance(pos, dict):
        return None
    try:
        x = int(pos.get('x') or 0)
        y = int(pos.get('y') or 0)
    except (TypeError, ValueError):
        return None
    width, height = kde_output_logical_size(output)
    return x, y, width, height


def _rects_overlap(rect_a, rect_b):
    if rect_a is None or rect_b is None:
        return False
    ax, ay, aw, ah = rect_a
    bx, by, bw, bh = rect_b
    if aw > 0 and ah > 0 and bw > 0 and bh > 0:
        return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah
    return (ax, ay) == (bx, by)


def _kde_unmirror_and_reposition_commands(anchor_outputs, virtual_outputs, *, pos_overrides=None):
    """Build kscreen-doctor commands to clear mirroring and resolve 2D overlaps."""
    pos_overrides = pos_overrides or {}
    commands = []
    for output in (*anchor_outputs, *virtual_outputs):
        if _has_replication_source(output):
            commands.append(f'output.{output["name"]}.mirror.none')

    placed = []
    right_edge = None
    anchor_y = 0
    for output in anchor_outputs:
        rect = _output_rect(output, pos_overrides.get(output['name']))
        if rect is not None:
            placed.append(rect)
            edge = rect[0] + (rect[2] if rect[2] > 0 else 1920)
            if right_edge is None or edge > right_edge:
                right_edge = edge
                anchor_y = rect[1]
    if right_edge is None:
        right_edge = 0

    for output in virtual_outputs:
        rect = _output_rect(output)
        mirrored = _has_replication_source(output)
        overlaps = rect is not None and any(_rects_overlap(rect, other) for other in placed)
        if mirrored or overlaps:
            new_x = right_edge
            new_y = anchor_y
            commands.append(f'output.{output["name"]}.position.{new_x},{new_y}')
            width = rect[2] if rect is not None else 0
            height = rect[3] if rect is not None else 0
            placed.append((new_x, new_y, width, height))
            right_edge = max(right_edge, new_x + (width if width > 0 else 1920))
        elif rect is not None:
            placed.append(rect)
            right_edge = max(right_edge, rect[0] + (rect[2] if rect[2] > 0 else 0))
    return commands


def _owned_stole_primary(active_physical, active_owned):
    min_owned = min((_output_priority(o) for o in active_owned if _output_priority(o) > 0), default=0)
    if min_owned <= 0:
        return False
    min_phys = min((_output_priority(o) for o in active_physical if _output_priority(o) > 0), default=0)
    return min_owned == 1 or min_phys == 0 or min_owned <= min_phys


def ensure_kde_extend_physical_enabled(backend, virtual_names, *, wait_seconds=0.0):
    """Ensure physical displays stay active, primary, unmirrored, and non-overlapping in KDE Extend mode.

    KWin persists per-topology layouts in kwinoutputconfig.json. A stale
    virtual_only, primary, or mirrored entry can disable physical displays,
    leave the newly created virtual output at priority 1 (primary), set
    replicationSource, or position the virtual output overlapping a physical
    display (which visually mirrors it).
    """
    if not virtual_names:
        return False
    outputs = backend.outputs()
    owned = {borrowed_output_name(backend, name, outputs) for name in virtual_names if name}
    active_owned = [o for o in outputs if o['name'] in owned and backend.active(o)]
    if not active_owned:
        return False
    active_physical = [o for o in outputs if o['name'] not in owned and backend.active(o)]
    enabling = not active_physical
    if enabling:
        physical = [o for o in outputs if o.get('connected') is True and o['name'] not in owned]
        if not physical:
            return False
        target_physical = sorted(
            physical,
            key=lambda o: (_output_priority(o) or 999, o['name']),
        )
        commands = [f'output.{o["name"]}.enable' for o in target_physical]
        need_priority = True
    else:
        target_physical = sorted(
            active_physical,
            key=lambda o: (_output_priority(o) or 999, o['name']),
        )
        commands = []
        need_priority = _owned_stole_primary(active_physical, active_owned)

    topology_commands = _kde_unmirror_and_reposition_commands(target_physical, active_owned)
    if not enabling and not need_priority and not topology_commands:
        return False

    target_names = [o['name'] for o in target_physical]
    priority_commands = [f'output.{name}.priority.{index + 1}' for index, name in enumerate(target_names)]
    priority_commands += [
        f'output.{o["name"]}.priority.{len(target_names) + index + 1}'
        for index, o in enumerate(active_owned)
    ]
    if need_priority:
        commands += priority_commands
    commands += topology_commands
    backend.apply(commands)
    if wait_seconds > 0:
        import time
        reapplied = False
        deadline = time.monotonic() + float(wait_seconds)
        while time.monotonic() < deadline:
            observed = backend.outputs()
            obs_phys = [o for o in observed if o['name'] in target_names and backend.active(o)]
            obs_owned = [o for o in observed if o['name'] in owned and backend.active(o)]
            if obs_phys:
                obs_topo = _kde_unmirror_and_reposition_commands(obs_phys, obs_owned)
                stole = bool(obs_owned and _owned_stole_primary(obs_phys, obs_owned))
                if not stole and not obs_topo:
                    break
                if not reapplied:
                    reapplied = True
                    retry_commands = []
                    if stole:
                        retry_commands += priority_commands
                    retry_commands += obs_topo
                    backend.apply(retry_commands)
            time.sleep(0.1)
    return True


def layout_supported(desktop):
    return len(layout_modes(desktop)) > 1


def guarded_holder_supported(desktop, creator):
    if os.environ.get('XDG_SESSION_TYPE', '').lower() == 'x11':
        return creator == 'vkms'
    return (desktop in ('kde', 'hyprland', 'gnome') and creator in ('native', 'vkms')
            or desktop == 'niri' and creator == 'vkms')


class KdeLayout:
    @staticmethod
    def _command(*args):
        command = ['kscreen-doctor', *args]
        if os.path.isfile('/.flatpak-info'):
            return ['flatpak-spawn', '--host', '--directory=/', *command]
        return command

    def outputs(self):
        result = subprocess.run(self._command('-j'), capture_output=True, text=True, timeout=4, check=True)
        outputs = json.loads(result.stdout)['outputs']
        if not outputs:
            raise RuntimeError('KDE returned no displays.')
        return outputs

    def apply(self, settings):
        if settings:
            subprocess.run(self._command(*settings), capture_output=True, text=True, timeout=4, check=True)

    @staticmethod
    def active(output):
        if output.get('connected') is not True:
            return False
        if 'enabled' in output:
            return output['enabled'] is True
        # KScreen omits enabled when the output does not advertise Disable.
        priority = output.get('priority')
        return type(priority) is int and priority > 0

    def restore(self, snapshot, owned):
        current = {o['name']: o for o in self.outputs()}
        commands, visible = [], []
        restored_positions = {}
        for saved in snapshot:
            output = current.get(saved['name'])
            if not output or not output.get('connected') or not saved['enabled']:
                continue
            name = output['name']
            commands.append(f'output.{name}.enable')
            if (not output.get('enabled') and saved.get('identity') == output_identity(output)
                    and saved.get('pos') is not None):
                position = saved['pos']
                commands.append(f'output.{name}.position.{int(position["x"])},{int(position["y"])}')
                restored_positions[name] = position
            visible.append(name)
        if not visible:
            # A saved monitor may have been unplugged. Recover visibility on a
            # newly connected non-owned output, without replaying old geometry.
            fallback = next((o for o in current.values() if o.get('connected') and o['name'] not in owned), None)
            if not fallback:
                raise RuntimeError('No physical display can be restored; keeping virtual displays alive.')
            visible = [fallback['name']]
            commands.append(f'output.{visible[0]}.enable')
        priorities = {o['name']: o['priority'] for o in snapshot}
        visible.sort(key=lambda name: priorities.get(name, 100))
        commands += [f'output.{name}.priority.{index + 1}' for index, name in enumerate(visible)]
        active_owned = []
        for index, name in enumerate(owned):
            if name in current and self.active(current[name]):
                commands.append(f'output.{name}.priority.{len(visible) + index + 1}')
                active_owned.append(current[name])
        if active_owned:
            restored_physical = [current[name] for name in visible if name in current]
            commands += _kde_unmirror_and_reposition_commands(
                restored_physical,
                active_owned,
                pos_overrides=restored_positions,
            )
        self.apply(commands)
        observed = self.outputs()
        confirmed = {o['name'] for o in observed if self.active(o)}
        if not set(visible).issubset(confirmed):
            raise RuntimeError('Physical display restoration could not be verified; virtual displays retained.')
        expected_primary = visible[0]
        if not any(o['name'] == expected_primary and int(o.get('priority') or 0) == 1 for o in observed):
            raise RuntimeError('Physical primary restoration could not be verified.')

    def policy(self, mode, snapshot, targets):
        outputs = {o['name']: o for o in self.outputs()}
        names = list(targets.values())
        if not names or any(name not in outputs or not self.active(outputs[name]) for name in names):
            states = {
                name: {key: output.get(key) for key in ('connected', 'enabled', 'priority')}
                for name, output in outputs.items()
            }
            raise RuntimeError(
                f'A streaming virtual display is unavailable. '
                f'Expected KScreen outputs: {names!r}; observed: {states!r}.'
            )
        commands = [f'output.{name}.priority.{index + 1}' for index, name in enumerate(names)]
        physical_active = []
        for index, saved in enumerate(snapshot):
            name = saved['name']
            if name not in outputs or not outputs[name].get('connected') or not saved['enabled']:
                continue
            if mode == 'virtual_only':
                commands.append(f'output.{name}.disable')
            else:
                if not self.active(outputs[name]):
                    commands.append(f'output.{name}.enable')
                commands.append(f'output.{name}.priority.{len(names) + index + 1}')
                physical_active.append(outputs[name])
        if mode == 'primary' and physical_active:
            commands += _kde_unmirror_and_reposition_commands(
                physical_active,
                [outputs[name] for name in names],
            )
        self.apply(commands)
        observed = {o['name']: o for o in self.outputs()}
        if any(name not in observed or not self.active(observed[name]) for name in names):
            raise RuntimeError('Virtual display was lost during layout change.')
        if int(observed[names[0]].get('priority') or 0) != 1:
            raise RuntimeError('Virtual primary selection was not applied.')
        if mode == 'virtual_only' and any(self.active(observed[s['name']]) for s in snapshot if s['name'] in observed and s['enabled']):
            raise RuntimeError('Physical outputs were not disabled.')


class LayoutTransaction:
    """One baseline per session, durable before the first layout mutation."""
    def __init__(self, backend, journal, mode):
        if mode not in MODES:
            raise ValueError('Unsupported display behavior.')
        self.backend, self.journal, self.mode = backend, Path(journal), mode
        self.snapshot = []
        self.targets = {}
        self.streaming = set()
        self.reservations = set()

    def _write(self):
        data = {'version': 1, 'snapshot': self.snapshot, 'owned': list(self.targets.values())}
        temporary = self.journal.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.journal)
        directory = os.open(self.journal.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def recover(self):
        if self.journal.exists():
            with self.journal.open() as source:
                data = json.load(source)
            if data.get('version') != 1:
                raise RuntimeError('Unsupported display recovery journal.')
            self.backend.restore(data['snapshot'], data['owned'])
            self.journal.unlink()

    def reserve(self, slot, exclude=(), outputs=None):
        if not self.snapshot:
            if outputs is None:
                outputs = self.backend.outputs()
            if any('priority' not in o for o in outputs if o.get('connected')):
                raise RuntimeError('This KDE version does not report display priorities for safe restoration.')
            self.snapshot = [dict(name=o['name'], enabled=self.backend.active(o),
                                  priority=int(o.get('priority') or 1), pos=o.get('pos'),
                                  mode=o.get('mode'),scale=o.get('scale'),
                                  identity=output_identity(o)) for o in outputs if o.get('connected') and o['name'] not in exclude]
            if hasattr(self.backend,'snapshot'):
                self.snapshot=self.backend.snapshot(outputs,exclude)
            if not any(o['enabled'] for o in self.snapshot):
                self.snapshot = []
                raise RuntimeError('A physical display baseline is required before using this mode.')
            self._write()
        self.reservations.add(slot)

    def ready(self, slot, name):
        if not name or any(o['name'] == name for o in self.snapshot):
            raise RuntimeError('Virtual output must be separate from the saved physical displays.')
        self.targets[slot] = name
        self._write()

    def stream(self, slot, active):
        if slot not in self.targets:
            raise RuntimeError('Virtual display is not ready for layout changes.')
        old_streaming = set(self.streaming)
        if active:
            self.streaming.add(slot)
        else:
            self.streaming.discard(slot)
        try:
            self.reconcile()
        except Exception:
            if active:
                self.streaming = old_streaming
            raise

    def reconcile(self, excluding=()):
        if not self.snapshot:
            return
        if not self.streaming:
            self.backend.restore(self.snapshot, self.targets.values())
            return
        try:
            # Stable slot 1 is primary whenever it is streaming, otherwise slot 2.
            active = {key: self.targets[key] for key in sorted(self.streaming)}
            active.update({key: value for key, value in self.targets.items() if key not in active and key not in excluding})
            self.backend.policy(self.mode, self.snapshot, active)
        except Exception:
            self.backend.restore(self.snapshot, self.targets.values())
            raise

    def prepare_release(self, slot):
        # Reconcile before the holder is allowed to destroy its output.
        old_streaming = set(self.streaming)
        self.streaming.discard(slot)
        try:
            self.reconcile(excluding=(slot,))
        except Exception:
            self.streaming = old_streaming
            raise

    def release(self, slot):
        self.prepare_release(slot)
        self.targets.pop(slot, None)
        self.reservations.discard(slot)
        if self.targets or self.reservations:
            self._write()
        elif self.snapshot:
            self.journal.unlink(missing_ok=True)
            self.snapshot = []

    def restore(self):
        if self.snapshot:
            self.backend.restore(self.snapshot, self.targets.values())


def borrowed_output_name(backend, target, outputs):
    from .xrandr_layout import XrandrLayout, resolve_output

    if isinstance(backend, XrandrLayout):
        return resolve_output(target, outputs, require_connector_id=True)
    return target


def current_layout_backend():
    caps = flatpak_host_layout_capabilities() or {}
    session = (os.environ.get('XDG_SESSION_TYPE') or caps.get('xdg_session_type') or '').lower()
    desktop = ':'.join(
        os.environ.get(env) or caps.get(env.lower()) or ''
        for env in ('XDG_CURRENT_DESKTOP', 'XDG_SESSION_DESKTOP')
    ).lower()
    if session == 'x11':
        from .xrandr_layout import XrandrLayout
        return XrandrLayout()
    if 'niri' in desktop or os.environ.get('NIRI_SOCKET') or caps.get('niri_socket'):
        from .niri_layout import NiriLayout
        return NiriLayout()
    if 'gnome' in desktop.split(':'):
        from .gnome_layout import GnomeLayout
        return GnomeLayout()
    if 'hyprland' in desktop or os.environ.get('HYPRLAND_INSTANCE_SIGNATURE') or caps.get('hyprland_sig'):
        from .hyprland_layout import HyprlandLayout
        return HyprlandLayout()
    return KdeLayout()
