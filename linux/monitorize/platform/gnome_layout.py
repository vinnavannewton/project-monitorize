"""Temporary Mutter logical-monitor policies for the desktop recovery guardian.

No ScreenCast sessions or persistent monitor files are created here. Snapshots
retain clone groups, mode IDs, scale and transform, not KDE output commands.
"""
import copy
import math
from pathlib import Path
import re
import subprocess
import time
from .session_layout import output_identity

_MUTTER_DEST = 'org.gnome.Mutter.DisplayConfig'
_MUTTER_PATH = '/org/gnome/Mutter/DisplayConfig'
_PROPS_IFACE = 'org.freedesktop.DBus.Properties'


class _GdbusError(RuntimeError):
    def __init__(self, message, dbus_name=''):
        super().__init__(message)
        self._dbus_name = dbus_name

    def get_dbus_name(self):
        return self._dbus_name


def _parse_gvariant_text(text):
    """Parse GLib gdbus text output (tuples, arrays, dicts, variants, scalars)."""
    s = text.strip()
    n = len(s)
    pos = [0]

    def skip_ws():
        while pos[0] < n and s[pos[0]] in ' \t\r\n':
            pos[0] += 1

    def parse_string(quote):
        pos[0] += 1
        out = []
        while pos[0] < n:
            ch = s[pos[0]]
            pos[0] += 1
            if ch == '\\' and pos[0] < n:
                esc = s[pos[0]]
                pos[0] += 1
                if esc in ('u', 'U'):
                    length = 4 if esc == 'u' else 8
                    digits = s[pos[0]:pos[0] + length]
                    if len(digits) != length or not re.fullmatch(r'[0-9a-fA-F]+', digits):
                        raise ValueError('Invalid Unicode escape in GVariant')
                    out.append(chr(int(digits, 16)))
                    pos[0] += length
                else:
                    out.append({'a': '\a', 'b': '\b', 'f': '\f', 'n': '\n', 'r': '\r',
                                't': '\t', 'v': '\v'}.get(esc, esc))
            elif ch == quote:
                return ''.join(out)
            else:
                out.append(ch)
        raise ValueError('Unterminated GVariant string')

    def parse_value():
        skip_ws()
        if pos[0] >= n:
            raise ValueError('Unexpected end of GVariant')
        # Optional type annotation like @a{sv}, @a(ssss), or @as
        if s[pos[0]] == '@':
            pos[0] += 1
            while pos[0] < n and s[pos[0]] not in ' \t\r\n':
                pos[0] += 1
            skip_ws()
        # Optional type prefix word like uint32, int32, double, byte, objectpath
        match = re.match(r'(?:uint16|uint32|uint64|int16|int32|int64|double|byte|boolean|string|objectpath|signature)\s+', s[pos[0]:])
        if match:
            pos[0] += match.end()
            skip_ws()
        ch = s[pos[0]]
        if ch == '<':
            pos[0] += 1
            val = parse_value()
            skip_ws()
            if pos[0] >= n or s[pos[0]] != '>':
                raise ValueError('Expected > in GVariant')
            pos[0] += 1
            return val
        if ch in ("'", '"'):
            return parse_string(ch)
        if ch == '(':
            pos[0] += 1
            items = []
            skip_ws()
            if pos[0] < n and s[pos[0]] == ')':
                pos[0] += 1
                return tuple(items)
            while True:
                items.append(parse_value())
                skip_ws()
                if pos[0] < n and s[pos[0]] == ',':
                    pos[0] += 1
                    skip_ws()
                    if pos[0] < n and s[pos[0]] == ')':
                        pos[0] += 1
                        return tuple(items)
                elif pos[0] < n and s[pos[0]] == ')':
                    pos[0] += 1
                    return tuple(items)
                else:
                    raise ValueError(f'Unexpected token in tuple at {pos[0]}')
        if ch == '[':
            pos[0] += 1
            items = []
            skip_ws()
            if pos[0] < n and s[pos[0]] == ']':
                pos[0] += 1
                return items
            while True:
                items.append(parse_value())
                skip_ws()
                if pos[0] < n and s[pos[0]] == ',':
                    pos[0] += 1
                    skip_ws()
                    if pos[0] < n and s[pos[0]] == ']':
                        pos[0] += 1
                        return items
                elif pos[0] < n and s[pos[0]] == ']':
                    pos[0] += 1
                    return items
                else:
                    raise ValueError(f'Unexpected token in array at {pos[0]}')
        if ch == '{':
            pos[0] += 1
            result = {}
            skip_ws()
            if pos[0] < n and s[pos[0]] == '}':
                pos[0] += 1
                return result
            while True:
                key = parse_value()
                skip_ws()
                if pos[0] >= n or s[pos[0]] != ':':
                    raise ValueError(f'Expected : in dict at {pos[0]}')
                pos[0] += 1
                val = parse_value()
                result[key] = val
                skip_ws()
                if pos[0] < n and s[pos[0]] == ',':
                    pos[0] += 1
                    skip_ws()
                    if pos[0] < n and s[pos[0]] == '}':
                        pos[0] += 1
                        return result
                elif pos[0] < n and s[pos[0]] == '}':
                    pos[0] += 1
                    return result
                else:
                    raise ValueError(f'Unexpected token in dict at {pos[0]}')
        # Scalar literal (true, false, number)
        m = re.match(r'[^\s,:)\]}<>]+', s[pos[0]:])
        if not m:
            raise ValueError(f'Unexpected character at {pos[0]}: {s[pos[0]:pos[0]+20]!r}')
        token = m.group(0)
        pos[0] += len(token)
        if token == 'true':
            return True
        if token == 'false':
            return False
        if re.fullmatch(r'-?(?:0x[0-9a-fA-F]+|\d+)', token):
            return int(token, 0)
        return float(token)

    value = parse_value()
    skip_ws()
    if pos[0] != n:
        raise ValueError('Unexpected text after GVariant')
    return value


def _gvariant_str(value):
    escaped = str(value).replace('\\', '\\\\').replace("'", "\\'")
    return f"'{escaped}'"


def _gvariant_prop_dict(mapping):
    if not mapping:
        return '@a{sv} {}'
    entries = []
    for key, value in mapping.items():
        if isinstance(value, bool):
            encoded = f"<{'true' if value else 'false'}>"
        elif isinstance(value, int):
            encoded = f'<uint32 {int(value)}>'
        elif isinstance(value, float):
            encoded = f'<double {repr(float(value))}>'
        else:
            encoded = f'<{_gvariant_str(value)}>'
        entries.append(f'{_gvariant_str(key)}: {encoded}')
    return '{' + ', '.join(entries) + '}'


class _GioDisplayConfig:
    """Host-safe Mutter DisplayConfig adapter using PyGObject Gio."""
    _native_adapter = True

    def __init__(self):
        from gi.repository import Gio, GLib
        self._Gio = Gio
        self._GLib = GLib
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def _call(self, interface, method, params, timeout=3):
        try:
            res = self._bus.call_sync(
                _MUTTER_DEST, _MUTTER_PATH, interface, method,
                params, None, self._Gio.DBusCallFlags.NONE, int(timeout * 1000), None,
            )
            return res.unpack() if res is not None else ()
        except Exception as exc:
            msg = str(exc)
            m = re.search(r'GDBus\.Error:([A-Za-z0-9_.]+):', msg)
            raise _GdbusError(msg, m.group(1) if m else '') from exc

    def GetCurrentState(self, **_kwargs):
        return self._call(_MUTTER_DEST, 'GetCurrentState', None)

    def Get(self, iface, prop, **_kwargs):
        return self._call(_PROPS_IFACE, 'Get', self._GLib.Variant('(ss)', (iface, prop)))[0]

    def Set(self, iface, prop, value, **_kwargs):
        self._call(_PROPS_IFACE, 'Set', self._GLib.Variant('(ssv)', (iface, prop, self._GLib.Variant('i', int(value)))))

    def ApplyMonitorsConfig(self, serial, method, payload, options, **_kwargs):
        GLib = self._GLib
        encoded_groups = []
        for x, y, scale, transform, primary, members in payload:
            encoded_members = []
            for name, mode, props in members:
                vprops = {}
                for k, v in props.items():
                    if isinstance(v, bool):
                        vprops[k] = GLib.Variant('b', v)
                    else:
                        vprops[k] = GLib.Variant('u', int(v))
                encoded_members.append((str(name), str(mode), vprops))
            encoded_groups.append((int(x), int(y), float(scale), int(transform), bool(primary), encoded_members))
        voptions = {str(k): GLib.Variant('u', int(v)) for k, v in options.items()}
        params = GLib.Variant('(uua(iiduba(ssa{sv}))a{sv})', (int(serial), int(method), encoded_groups, voptions))
        self._call(_MUTTER_DEST, 'ApplyMonitorsConfig', params)


class _GdbusDisplayConfig:
    """Zero-dependency Mutter DisplayConfig adapter using host gdbus CLI."""
    _native_adapter = True

    def _call(self, method, *args, timeout=3):
        cmd = ['gdbus', 'call', '--session', '--dest', _MUTTER_DEST, '--object-path', _MUTTER_PATH, '--method', method, *args]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2, check=False)
        if result.returncode != 0:
            err = (result.stderr or result.stdout or '').strip()
            m = re.search(r'GDBus\.Error:([A-Za-z0-9_.]+):', err)
            raise _GdbusError(err or f'gdbus {method} failed', m.group(1) if m else '')
        out = result.stdout.strip()
        return _parse_gvariant_text(out) if out else ()

    def GetCurrentState(self, **_kwargs):
        return self._call(f'{_MUTTER_DEST}.GetCurrentState')

    def Get(self, iface, prop, **_kwargs):
        return self._call(f'{_PROPS_IFACE}.Get', str(iface), str(prop))[0]

    def Set(self, iface, prop, value, **_kwargs):
        self._call(f'{_PROPS_IFACE}.Set', str(iface), str(prop), f'<int32 {int(value)}>')

    def ApplyMonitorsConfig(self, serial, method, payload, options, **_kwargs):
        groups = []
        for x, y, scale, transform, primary, members in payload:
            m_strs = [
                f"({_gvariant_str(name)}, {_gvariant_str(mode)}, {_gvariant_prop_dict(props)})"
                for name, mode, props in members
            ]
            m_arr = '[' + ', '.join(m_strs) + ']'
            groups.append(
                f"({int(x)}, {int(y)}, {repr(float(scale))}, uint32 {int(transform)}, {'true' if primary else 'false'}, {m_arr})"
            )
        payload_arg = '[' + ', '.join(groups) + ']'
        options_arg = _gvariant_prop_dict(options)
        self._call(f'{_MUTTER_DEST}.ApplyMonitorsConfig', str(int(serial)), str(int(method)), payload_arg, options_arg)


class GnomeLayout:
    def __init__(self,interface=None):
        self.interface=interface

    def _interface(self):
        if self.interface is None:
            try:
                import dbus
                bus=dbus.SessionBus()
                self.interface=dbus.Interface(bus.get_object(_MUTTER_DEST,
                    _MUTTER_PATH,introspect=False),_MUTTER_DEST)
            except ImportError:
                try:
                    self.interface=_GioDisplayConfig()
                except Exception:
                    self.interface=_GdbusDisplayConfig()
        return self.interface

    @staticmethod
    def active(output):return bool(output.get('connected') and output.get('enabled'))

    def _read(self):
        interface=self._interface()
        serial,monitors,logical,properties=interface.GetCurrentState(signature='',timeout=3)
        self.layout_mode=int(properties.get('layout-mode',1))
        outputs={}
        for spec,modes,attributes in monitors:
            name=str(spec[0])
            if name in outputs:raise RuntimeError('Mutter returned ambiguous monitor identities.')
            available={str(mode[0]):dict(width=int(mode[1]),height=int(mode[2]),scales=[float(s) for s in mode[5]]) for mode in modes}
            mode=next((str(m[0]) for m in modes if m[6].get('is-current')),None)
            preferred=next((str(m[0]) for m in modes if m[6].get('is-preferred')),next(iter(available),None))
            outputs[name]=dict(name=name,connected=True,enabled=False,priority=2,
                pos=None,mode=mode or preferred,scale=1,available=available,
                properties={str(k):v for k,v in attributes.items() if k in ('color-mode','rgb-range','is-underscanning')},
                type=str(spec[1]),sizeMM=[int(attributes.get('width-mm',0)),int(attributes.get('height-mm',0))],
                monitor_identity=[str(value) for value in spec],layout_group=None)
        groups=[]
        for x,y,scale,transform,primary,specs,_attributes in logical:
            group=dict(x=int(x),y=int(y),scale=float(scale),transform=int(transform),primary=bool(primary),monitors=[])
            if not math.isfinite(group['scale']) or group['scale']<=0:raise ValueError('Invalid Mutter scale.')
            for spec in specs:
                name=str(spec[0]);output=outputs[name]
                if output['enabled'] or not output['mode']:raise RuntimeError('Mutter active mode is ambiguous.')
                group['monitors'].append(dict(name=name,mode=output['mode'],properties=dict(output['properties'])))
                output.update(enabled=True,priority=1 if primary else 2,pos={'x':int(x),'y':int(y)},scale=float(scale))
            groups.append(group)
            for monitor in group['monitors']:outputs[monitor['name']]['layout_group']=group
        return serial,outputs,groups,dict(properties)

    def outputs(self):return list(self._read()[1].values())

    def snapshot(self,outputs,exclude):
        result=[]
        for output in outputs:
            if output['name'] in exclude:continue
            group=copy.deepcopy(output['layout_group'])
            if group:group['monitors']=[m for m in group['monitors'] if m['name'] not in exclude]
            result.append(dict(name=output['name'],enabled=output['enabled'],priority=output['priority'],
                identity=output_identity(output),layout_mode=self.layout_mode,monitor_identity=output['monitor_identity'],layout_group=group))
        return result

    def _width(self,group,outputs):
        mode=outputs[group['monitors'][0]['name']]['available'][group['monitors'][0]['mode']]
        dimension=mode['height'] if group['transform']%2 else mode['width']
        return max(1,round(dimension/(group['scale'] if self.layout_mode==1 else 1)))

    def _commit(self,build):
        interface=self._interface()
        # dbus.Interface creates a method proxy for unknown instance attributes.
        native=getattr(type(interface),'_native_adapter',False)
        dbus=None if native else __import__('dbus')
        for attempt in range(4):
            serial,outputs,groups,properties=self._read()
            allowed=interface.Get('org.gnome.Mutter.DisplayConfig','ApplyMonitorsConfigAllowed',
                dbus_interface='org.freedesktop.DBus.Properties',signature='ss',timeout=3)
            if not allowed:raise RuntimeError('Mutter does not permit temporary display configuration.')
            desired=build(outputs,copy.deepcopy(groups))
            if not desired:raise RuntimeError('No display can be restored; retaining virtual output.')
            minimum_x=min(g['x'] for g in desired);minimum_y=min(g['y'] for g in desired)
            if not any(g['primary'] for g in desired):desired[0]['primary']=True
            if sum(g['primary'] for g in desired)!=1:raise ValueError('Layout requires one primary logical monitor.')
            payload=[]
            for group in desired:
                group['x']-=minimum_x;group['y']-=minimum_y
                members=[]
                for monitor in group['monitors']:
                    output=outputs[monitor['name']];mode=output['available'].get(monitor['mode'])
                    if mode is None or group['scale'] not in mode['scales']:
                        raise RuntimeError('Saved Mutter mode or scale is no longer supported.')
                    monitor_properties={}
                    for key,value in monitor.get('properties',{}).items():
                        if key in ('color-mode','rgb-range'):
                            monitor_properties[key]=int(value) if native else dbus.UInt32(value)
                        elif key=='is-underscanning':
                            monitor_properties['underscanning']=bool(value) if native else dbus.Boolean(value)
                    members.append((monitor['name'],monitor['mode'],monitor_properties if native else dbus.Dictionary(monitor_properties,signature='sv')))
                payload.append((group['x'],group['y'],group['scale'],group['transform'],group['primary'],
                    members if native else dbus.Array(members,signature='(ssa{sv})')))
            def normalized(groups):
                return sorted((g['x'],g['y'],g['scale'],g['transform'],g['primary'],
                    sorted((m['name'],m['mode'],sorted(m.get('properties',{}).items())) for m in g['monitors'])) for g in groups)
            if normalized(groups) == normalized(desired):
                return
            options={}
            if 'layout-mode' in properties and properties.get('supports-changing-layout-mode'):
                options['layout-mode']=int(properties['layout-mode']) if native else dbus.UInt32(properties['layout-mode'])
            try:
                if native:
                    interface.ApplyMonitorsConfig(int(serial),1,payload,options,timeout=3)
                else:
                    interface.ApplyMonitorsConfig(dbus.UInt32(serial),dbus.UInt32(1),
                        dbus.Array(payload,signature='(iiduba(ssa{sv}))'),dbus.Dictionary(options,signature='sv'),signature='uua(iiduba(ssa{sv}))a{sv}',timeout=3)
            except Exception as error:
                name=error.get_dbus_name() if hasattr(error,'get_dbus_name') else ''
                if attempt < 3 and name=='org.freedesktop.DBus.Error.AccessDenied' and 'stale information' in str(error):
                    time.sleep(.1)
                    continue
                raise
            _serial,_outputs,observed,_props=self._read()
            if normalized(observed)!=normalized(desired):
                raise RuntimeError('Mutter layout change could not be verified; retaining virtual output.')
            return

    @staticmethod
    def _native_target(output):
        identity = output.get('monitor_identity', ())
        return (len(identity) == 4 and identity[0].startswith('Meta-')
                and identity[1] == 'MetaVendor' and identity[2] == 'Virtual remote monitor')

    DRM_ROOT = Path('/sys/class/drm')

    @classmethod
    def _physical_outputs_off(cls, names):
        # Refuse ambiguous connector names rather than guessing across GPUs.
        all_off = True
        for name in sorted(names):
            paths = list(cls.DRM_ROOT.glob('card*-' + name))
            if len(paths) != 1:
                raise RuntimeError('Cannot verify physical DRM connector: ' + name)
            path = paths[0]
            enabled = (path / 'enabled').read_text().strip()
            dpms = (path / 'dpms').read_text().strip()
            all_off &= enabled == 'disabled' and dpms == 'Off'
        return all_off

    def _power_save_mode(self):
        return int(self._interface().Get('org.gnome.Mutter.DisplayConfig', 'PowerSaveMode',
                    dbus_interface='org.freedesktop.DBus.Properties', signature='ss', timeout=3))

    def _set_power_save_mode(self, mode):
        interface = self._interface()
        if getattr(type(interface), '_native_adapter', False):
            interface.Set('org.gnome.Mutter.DisplayConfig', 'PowerSaveMode', int(mode), timeout=3)
        else:
            import dbus
            interface.Set('org.gnome.Mutter.DisplayConfig', 'PowerSaveMode', dbus.Int32(mode),
                        dbus_interface='org.freedesktop.DBus.Properties', signature='ssv', timeout=3)

    def _finish_native_virtual_only(self, physical, names):
        # Mutter can leave the last physical CRTC scanning out when its final
        # onscreen view disappears. Use the compositor-owned power path, never
        # an external modeset, and only when physical scanout actually remains.
        if self._power_save_mode() != 0:
            raise RuntimeError('Mutter must be in normal power mode before native virtual-only streaming.')
        if not self._physical_outputs_off(physical):
            print('GNOME native virtual-only: clearing residual physical scanout via Mutter power cycle.', flush=True)
            try:
                self._set_power_save_mode(3)
                time.sleep(1)
            finally:
                self._set_power_save_mode(0)
            if self._power_save_mode() != 0:
                raise RuntimeError('Mutter did not return to normal power mode.')
            for _attempt in range(20):
                if self._physical_outputs_off(physical):
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('Physical DRM outputs remain active after Mutter power cycle.')
        _serial, outputs, groups, _properties = self._read()
        if ({o['name'] for o in outputs.values() if self.active(o)} != set(names)
                or outputs[names[0]]['priority'] != 1):
            raise RuntimeError('Native virtual-only layout changed during power verification.')
        print('GNOME native virtual-only: verified all baseline physical DRM outputs off.', flush=True)

    def policy(self,mode,snapshot,targets):
        if mode not in ('primary','virtual_only'):raise ValueError('Unsupported GNOME layout policy.')
        names=list(targets.values());physical={s['name'] for s in snapshot if s['enabled']}
        initial = {o['name']: o for o in self.outputs()}
        native_only = mode == 'virtual_only' and any(name.startswith('Meta-') for name in names)
        if native_only:
            if not all(self._native_target(initial.get(name, {})) for name in names):
                raise RuntimeError('Unverified native GNOME virtual output.')
            # Check the baseline connector mapping before changing the layout.
            if not physical:
                raise RuntimeError('Native virtual-only requires a physical baseline.')
            self._physical_outputs_off(physical)
        def build(outputs,groups):
            if not names or any(name not in outputs or not self.active(outputs[name]) for name in names):
                raise RuntimeError('A streaming virtual display is unavailable.')
            desired=[]
            for group in groups:
                members={m['name'] for m in group['monitors']}
                if members.intersection(names) and not members.issubset(names):
                    raise RuntimeError('Virtual target shares a clone group with a physical output.')
                if mode=='virtual_only':group['monitors']=[m for m in group['monitors'] if m['name'] not in physical]
                if not group['monitors']:continue
                group['primary']=names[0] in {m['name'] for m in group['monitors']}
                desired.append(group)
            if mode=='virtual_only':
                right=0
                for group in desired:
                    group.update(x=right,y=0);right+=self._width(group,outputs)
            if native_only and {m['name'] for g in desired for m in g['monitors']} != set(names):
                raise RuntimeError('Unowned display is active; refusing native virtual-only transition.')
            return desired
        self._commit(build)
        if native_only:
            self._finish_native_virtual_only(physical, names)

    def restore(self,snapshot,owned):
        owned=set(owned)
        # A crash between OFF and ON must not strand the restored physical layout.
        if any(name.startswith('Meta-') for name in owned) and self._power_save_mode() != 0:
            self._set_power_save_mode(0)
            if self._power_save_mode() != 0:
                raise RuntimeError('Could not restore normal Mutter power mode.')
        def build(outputs,groups):
            if any(saved.get('layout_mode',self.layout_mode)!=self.layout_mode for saved in snapshot):
                raise RuntimeError('Mutter coordinate layout mode changed; retaining virtual output.')
            desired=[];restored=set()
            for saved in snapshot:
                if not saved['enabled'] or not saved.get('layout_group'):continue
                group=copy.deepcopy(saved['layout_group'])
                members=[]
                for monitor in group['monitors']:
                    name=monitor['name'];output=outputs.get(name)
                    original=next((s for s in snapshot if s['name']==name),None)
                    if name in restored or output is None or original is None:continue
                    if original.get('monitor_identity')!=output['monitor_identity'] or original['identity']!=output_identity(output):continue
                    members.append(monitor);restored.add(name)
                if members:group['monitors']=members;desired.append(group)
            if not desired:
                fallback=next((o for o in outputs.values() if o['name'] not in owned and o['mode']),None)
                if fallback is None:raise RuntimeError('No physical display can be restored; retaining virtual output.')
                mode=fallback['available'][fallback['mode']]
                desired=[dict(x=0,y=0,scale=mode['scales'][0],transform=0,primary=True,
                    monitors=[dict(name=fallback['name'],mode=fallback['mode'],properties=dict(fallback['properties']))])]
                restored.add(fallback['name'])
            # Retain current virtual/new groups until restoration has been verified.
            right=max(g['x']+self._width(g,outputs) for g in desired)
            for group in groups:
                group['monitors']=[m for m in group['monitors'] if m['name'] not in restored]
                if group['monitors']:
                    group.update(x=right,y=0,primary=False);desired.append(group)
                    right+=self._width(group,outputs)
            return desired
        self._commit(build)
