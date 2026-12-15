"""Independent layout owner and display-holder supervisor for native KDE.

The GUI uses disposable relay processes. Only this detached manager owns holder
stdin and parent-death relationships, so GUI death cannot remove the last screen
before physical restoration. No shell commands or privileged execution are used.
"""
import argparse
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

from monitorize.platform.session_layout import (
    KdeLayout,
    LayoutTransaction,
    borrowed_output_name,
    current_layout_backend,
    flatpak_host_layout_capabilities,
    guarded_holder_supported,
    layout_supported,
)

MAX_FRAME = 65536
HOST_GUARDIAN_MODULES = (
    ('platform', 'session_layout.py'),
    ('platform', 'gnome_layout.py'),
    ('platform', 'hyprland_layout.py'),
    ('platform', 'niri_layout.py'),
    ('platform', 'xrandr_layout.py'),
    ('streaming', 'recovery_guardian.py'),
)
VKMS_BUS_NAME = 'io.github.vinnavannewton.MonitorizeVkms1'
VKMS_OBJECT_PATH = '/io/github/vinnavannewton/MonitorizeVkms1'


def _flatpak_recovery_root():
    override = os.environ.get('MONITORIZE_RECOVERY_DIR', '').strip()
    if override:
        return Path(override)
    return Path.home() / '.local/state/monitorize/recovery'


def recovery_paths():
    if os.path.isfile('/.flatpak-info'):
        caps = flatpak_host_layout_capabilities() or {}
        session = '|'.join((
            str(caps.get('xdg_session_id') or os.environ.get('XDG_SESSION_ID', '')),
            str(caps.get('wayland_display') or os.environ.get('WAYLAND_DISPLAY', '')),
            str(caps.get('display') or os.environ.get('DISPLAY', '')),
        ))
        suffix = hashlib.sha256(session.encode()).hexdigest()[:16]
        return _flatpak_recovery_root(), suffix
    session = '|'.join(os.environ.get(key, '') for key in ('XDG_SESSION_ID', 'WAYLAND_DISPLAY', 'DISPLAY'))
    suffix = hashlib.sha256(session.encode()).hexdigest()[:16]
    directory = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'monitorize' / 'recovery'
    return directory, suffix


def stage_host_guardian_runtime(recovery_dir):
    """Stage pure-stdlib layout & guardian modules into a host-readable directory."""
    package_root = Path(__file__).resolve().parents[1]
    stage_root = Path(recovery_dir) / 'host_runtime'
    pkg_dir = stage_root / 'monitorize'
    for sub in (stage_root, pkg_dir, pkg_dir / 'platform', pkg_dir / 'streaming'):
        sub.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(sub, 0o700)

    def _write_if_changed(target: Path, content: bytes):
        digest = hashlib.sha256(content).hexdigest()
        try:
            existing = target.read_bytes()
            if hashlib.sha256(existing).hexdigest() == digest:
                return
        except OSError:
            pass
        tmp = target.with_name(f'.{target.name}.{secrets.token_hex(6)}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
                stream.flush()
            os.replace(tmp, target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    for init_path in (pkg_dir / '__init__.py', pkg_dir / 'platform' / '__init__.py', pkg_dir / 'streaming' / '__init__.py'):
        _write_if_changed(init_path, b'"""Staged host recovery runtime."""\n')

    for subdir, filename in HOST_GUARDIAN_MODULES:
        src = package_root / subdir / filename
        _write_if_changed(pkg_dir / subdir / filename, src.read_bytes())

    entry_script = (
        b"import pathlib, sys\n"
        b"sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))\n"
        b"from monitorize.streaming.recovery_guardian import main\n"
        b"if __name__ == '__main__':\n"
        b"    main()\n"
    )
    _write_if_changed(stage_root / 'host_entry.py', entry_script)

    return stage_root


def _destroy_host_vkms_display(vkms_slot, vkms_generation):
    """Best-effort host VKMS display cleanup AFTER physical displays are restored."""
    if vkms_slot not in ('mon1', 'mon2') or not isinstance(vkms_generation, str) or not vkms_generation:
        return False
    gdbus = shutil.which('gdbus')
    if gdbus:
        try:
            res = subprocess.run(
                [gdbus, 'call', '--system', '--dest', VKMS_BUS_NAME, '--object-path', VKMS_OBJECT_PATH,
                 '--method', f'{VKMS_BUS_NAME}.DestroyDisplay', vkms_slot, vkms_generation],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    busctl = shutil.which('busctl')
    if busctl:
        try:
            res = subprocess.run(
                [busctl, 'call', VKMS_BUS_NAME, VKMS_OBJECT_PATH, VKMS_BUS_NAME,
                 'DestroyDisplay', 'ss', vkms_slot, vkms_generation],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def recovery_lock_available():
    """Observe whether the session guardian has relinquished ownership."""
    directory, suffix = recovery_paths()
    try:
        lock = os.open(directory / f'{suffix}.lock', os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(lock)


def recover_before_cleanup():
    """Never let legacy stale-output cleanup race the independent owner."""
    directory, suffix = recovery_paths()
    if not directory.exists():
        return True
    lock = os.open(directory / f'{suffix}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        LayoutTransaction(current_layout_backend(), directory / f'{suffix}.json', 'primary').recover()
        return True
    finally:
        os.close(lock)


def _identity(pid):
    try:
        # comm can contain spaces and parentheses; starttime is field 22.
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return None if fields[0] == 'Z' else fields[19]
    except (OSError, IndexError):
        return None


def _frame(data):
    return json.dumps(data, separators=(',', ':')).encode() + b'\n'


class GuardianClient:
    def __init__(self, mode, desktop, runtime_dir):
        self.mode, self.desktop = mode, desktop
        self.host_mode = os.path.isfile('/.flatpak-info')
        if self.host_mode:
            runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
            app = os.environ.get('FLATPAK_ID', 'com.vinnavan.monitorize')
            root = runtime / 'app' / app
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.directory = Path(tempfile.mkdtemp(prefix='g-', dir=str(root)))
            self.directory.chmod(0o700)
            self.path = str(self.directory / 's')
        else:
            self.directory = Path(tempfile.mkdtemp(prefix='guardian-', dir=runtime_dir))
            self.directory.chmod(0o700)
            self.path = str(self.directory / 'control.sock')
        self.token = secrets.token_hex(32)
        self.process = None
        self._watch_socket = None

    def is_alive(self):
        if self.host_mode:
            sock = self._watch_socket
            if sock is None:
                return False
            try:
                readable, _, _ = select.select([sock], [], [], 0)
                if readable:
                    peek = sock.recv(1, socket.MSG_PEEK)
                    if not peek:
                        return False
                return True
            except OSError:
                return False
        return bool(self.process and self.process.poll() is None)

    def _connect_watch(self):
        peer = socket.socket(socket.AF_UNIX)
        peer.settimeout(5)
        try:
            peer.connect(self.path)
            peer.sendall(_frame(dict(token=self.token, operation='watch')))
            data = b''
            while b'\n' not in data and len(data) <= MAX_FRAME:
                chunk = peer.recv(4096)
                if not chunk:
                    break
                data += chunk
            reply = json.loads(data)
            if not reply.get('ok'):
                raise RuntimeError(reply.get('error') or 'Host display recovery guardian rejected watch connection.')
            peer.settimeout(None)
            self._watch_socket = peer
        except Exception:
            try:
                peer.close()
            except OSError:
                pass
            raise

    def start(self):
        if self.is_alive():
            return
        if not layout_supported(self.desktop):
            raise RuntimeError('Display recovery is unavailable for the current display server.')
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        Path(self.path).unlink(missing_ok=True)
        if self.host_mode:
            spawn = shutil.which('flatpak-spawn')
            if not spawn:
                raise RuntimeError('Host display recovery requires flatpak-spawn.')
            rec_dir, rec_suffix = recovery_paths()
            rec_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            stage_root = stage_host_guardian_runtime(rec_dir)
            cmd = [
                spawn, '--host', '--directory=/',
                '/usr/bin/python3', '-I', str(stage_root / 'host_entry.py'),
                'serve-host', self.path, self.token, self.mode, str(rec_dir), rec_suffix,
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=6, check=False)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or '').strip()
                raise RuntimeError(
                    'Host display recovery guardian could not start.'
                    + (f' {detail}' if detail else ' Check the recovery log.')
                )
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if Path(self.path).exists():
                    try:
                        self._connect_watch()
                        return
                    except OSError:
                        pass
                time.sleep(.02)
            raise RuntimeError('Host display recovery guardian did not become ready.')
        args = [sys.executable, '-m', __name__, 'serve', self.path, self.token, self.mode, str(os.getpid())]
        self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError('Display recovery guardian could not start. Check the recovery log.')
            if Path(self.path).exists():
                self.command('ping')
                return
            time.sleep(.02)
        raise RuntimeError('Display recovery guardian did not become ready.')

    def command(self, operation, **values):
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(30)
            peer.connect(self.path)
            peer.sendall(_frame(dict(token=self.token, operation=operation, **values)))
            data = b''
            while b'\n' not in data and len(data) <= MAX_FRAME:
                chunk = peer.recv(4096)
                if not chunk:
                    break
                data += chunk
            reply = json.loads(data)
            if not reply.get('ok'):
                raise RuntimeError(reply.get('error') or 'Display recovery guardian failed.')
            return reply

    def retire(self):
        """Ask the guardian to restore (if needed) and exit cleanly."""
        if self.host_mode:
            if self.is_alive():
                try:
                    self.command('retire')
                except (RuntimeError, OSError, ValueError):
                    pass
            sock, self._watch_socket = self._watch_socket, None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            if not Path(self.path).exists():
                try:
                    self.directory.rmdir()
                except OSError:
                    pass
            return
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()

    def relay_args(self, slot, args):
        return ['-m', __name__, 'hold', self.path, self.token, str(slot), *args]


class Guardian:
    def __init__(self, path, token, mode, owner, transaction, *, watch_mode=False):
        self.path, self.token, self.owner = path, token, owner
        self.watch_mode = bool(watch_mode)
        self.owner_identity = None if self.watch_mode else _identity(owner)
        self.watch_connected = False
        self.owner_dead = False
        self.started_at = time.monotonic()
        self.layout = transaction
        self.lock = asyncio.Lock()
        self.holders = {}
        self.reserved = set()
        self.borrowed = set()
        self.external_slots = set()
        self.external_vkms = {}
        self.pending_release = set()
        self.stopping = False
        self.recovery_pending = False
        self.server = None
        self._wake = None
        self._watch_writers = set()

    async def _layout(self, method, *args):
        return await asyncio.to_thread(getattr(self.layout, method), *args)

    def _notify(self):
        if self._wake is not None:
            self._wake.set()

    async def release(self, slot):
        self.pending_release.add(slot)
        async with self.lock:
            if slot not in self.reserved:
                self.pending_release.discard(slot)
                return
            await self._layout('prepare_release', slot)
            self.recovery_pending = False
            process = self.holders.get(slot)
            if process:
                if process.returncode is None:
                    try:
                        process.stdin.write(b'quit\n')
                        await process.stdin.drain()
                        process.stdin.close()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    # Holder owns compositor/VKMS cleanup. Never force-kill it.
                    try:
                        await asyncio.wait_for(process.wait(), 8)
                    except asyncio.TimeoutError:
                        raise RuntimeError('Display cleanup remains pending; guardian is retaining ownership.')
                if process.returncode:
                    observed = await asyncio.to_thread(self.layout.backend.outputs)
                    name = self.layout.targets.get(slot)
                    known = {o['name'] for o in self.layout.snapshot}
                    known.update(value for key, value in self.layout.targets.items() if key != slot)
                    leftovers = [o for o in observed if o.get('connected') and
                                 (o['name'] == name if name else o['name'] not in known)]
                    if leftovers:
                        raise RuntimeError('Display holder cleanup failed; inspect the recovery log.')
                    print(f'Guardian verified failed holder {slot} left no connected output.', flush=True)
                self.holders.pop(slot, None)
            elif slot in self.external_slots:
                vkms_info = self.external_vkms.pop(slot, None)
                if vkms_info is not None:
                    vkms_slot, vkms_gen = vkms_info
                    removed = await asyncio.to_thread(_destroy_host_vkms_display, vkms_slot, vkms_gen)
                    print(f'Guardian host VKMS cleanup for slot {slot} ({vkms_slot}): removed={removed}', flush=True)
            await self._layout('release', slot)
            self.reserved.discard(slot)
            self.borrowed.discard(slot)
            self.external_slots.discard(slot)
            self.external_vkms.pop(slot, None)
            self.pending_release.discard(slot)

    async def handle(self, reader, writer):
        slot = None
        hold = False
        reserved_here = False
        holder_error = None
        try:
            raw = writer.get_extra_info('socket')
            _pid, uid, _gid = struct.unpack('3i', raw.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            request = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if uid != os.getuid() or not secrets.compare_digest(str(request.get('token', '')), self.token):
                raise RuntimeError('Unauthorized guardian connection.')
            operation = request.get('operation')
            if operation == 'ping':
                pass
            elif operation == 'watch':
                self.watch_connected = True
                self._watch_writers.add(writer)
                writer.write(_frame({'ok': True}))
                await writer.drain()
                try:
                    while await reader.read(1024):
                        pass
                finally:
                    self._watch_writers.discard(writer)
                    self.owner_dead = True
                    self._notify()
                return
            elif operation == 'retire':
                self.stopping = True
                self._notify()
            elif operation == 'configure':
                async with self.lock:
                    mode = request.get('mode')
                    if mode not in ('primary', 'virtual_only') or (self.reserved and self.layout.mode != mode):
                        raise RuntimeError('Stop all displays before changing display behavior.')
                    self.layout.mode = mode
            elif operation == 'reserve':
                slot = request.get('slot')
                if type(slot) is not int or slot not in (1, 2):
                    raise ValueError('Invalid external display slot.')
                async with self.lock:
                    if self.stopping or slot in self.reserved:
                        raise RuntimeError('Display layout is already owned or recovering.')
                    await self._layout('reserve', slot)
                    self.reserved.add(slot)
                    self.external_slots.add(slot)
            elif operation == 'prepare_release':
                slot = request.get('slot')
                if type(slot) is not int or slot not in (1, 2):
                    raise ValueError('Invalid external display slot.')
                async with self.lock:
                    if slot in self.external_slots:
                        try:
                            await self._layout('prepare_release', slot)
                        except Exception:
                            self.recovery_pending = True
                            raise
                        self.recovery_pending = False
            elif operation == 'release_external':
                slot = request.get('slot')
                if type(slot) is not int or slot not in (1, 2):
                    raise ValueError('Invalid external display slot.')
                async with self.lock:
                    if slot in self.external_slots:
                        await self._layout('release', slot)
                        self.reserved.discard(slot)
                        self.external_slots.discard(slot)
                        self.external_vkms.pop(slot, None)
                        self.pending_release.discard(slot)
            elif operation == 'attach':
                # Borrow only layout control; the root coordinator retains the
                # VKMS reservation and is solely responsible for its removal.
                slot=request.get('slot');name=request.get('name')
                if type(slot) is not int or slot!=1 or not isinstance(name,str) or not name.startswith('Virtual-') or not name[8:].isdigit():
                    raise ValueError('Invalid remote display identity.')
                async with self.lock:
                    if self.stopping or slot in self.reserved:
                        raise RuntimeError('Display layout is already owned or recovering.')
                    outputs=await asyncio.to_thread(self.layout.backend.outputs)
                    name=await asyncio.to_thread(borrowed_output_name,self.layout.backend,name,outputs)
                    if not any(o['name']==name and self.layout.backend.active(o) for o in outputs):
                        raise RuntimeError('Remote display is not active.')
                    await self._layout('reserve',slot,(name,),outputs)
                    self.reserved.add(slot);self.borrowed.add(slot)
                    reserved_here = True
                    await self._layout('ready',slot,name)
            elif operation == 'detach':
                slot=request.get('slot')
                if type(slot) is not int or slot!=1 or slot in self.holders:
                    raise ValueError('Unknown borrowed display.')
                if slot in self.borrowed:await self.release(slot)
            elif operation == 'hold':
                slot = request['slot']
                args = request['args']
                if type(slot) is not int or slot not in (1, 2) or not isinstance(args, list) or len(args) != 6:
                    raise ValueError('Invalid display holder request.')
                if not guarded_holder_supported(args[4], args[5]):
                    raise ValueError('Unsupported guarded display backend.')
                async with self.lock:
                    if self.stopping or slot in self.reserved:
                        raise RuntimeError('Display holder is already owned or recovering.')
                    await self._layout('reserve', slot)
                    self.reserved.add(slot)
                    reserved_here = True
                    # A small whitelist preserves per-slot VKMS routing hints.
                    environment = dict(os.environ)
                    for key, value in request.get('environment', {}).items():
                        if key in ('MONITORIZE_VKMS_CAPTURE', 'MONITORIZE_GNOME_PRIMARY_OUTPUT',
                                   'MONITORIZE_VKMS_UNATTENDED', 'MONITORIZE_DISPLAY_BEHAVIOR'):
                            environment[key] = str(value)
                    process = await self.spawn_holder(args, environment)
                    self.holders[slot] = process
                hold = True
                await self.forward(slot, reader, writer, process)
                return
            elif operation in ('ready', 'stream'):
                slot = request['slot']
                async with self.lock:
                    if slot not in self.holders and slot not in self.borrowed and slot not in self.external_slots:
                        raise RuntimeError('Unknown display holder generation.')
                    if operation == 'ready':
                        await self._layout('ready', slot, request['name'])
                        vkms_slot = str(request.get('vkms_slot') or '')
                        vkms_gen = str(request.get('vkms_generation') or '')
                        if slot in self.external_slots and vkms_slot in ('mon1', 'mon2') and vkms_gen:
                            self.external_vkms[slot] = (vkms_slot, vkms_gen)
                    else:
                        try:
                            await self._layout('stream', slot, bool(request['active']))
                        except Exception:
                            self.recovery_pending = True
                            raise
                        self.recovery_pending = False
            else:
                raise ValueError('Unknown guardian operation.')
            writer.write(_frame({'ok': True, 'borrowed': sorted(self.borrowed)}))
            await writer.drain()
        except Exception as exc:
            if reserved_here and not hold:
                self.pending_release.add(slot)
            print(f'Guardian: {exc}', flush=True)
            if hold:
                holder_error = str(exc)
            else:
                try:
                    writer.write(_frame({'ok': False, 'error': str(exc)}))
                    await writer.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
        finally:
            if hold:
                try:
                    await self.release(slot)
                except Exception as exc:
                    print(f'Guardian retaining display {slot}: {exc}', flush=True)
                    receipt = _frame({'ok': False, 'error': str(exc)})
                else:
                    receipt = b'MONITORIZE_EVENT ' + _frame({'type': 'guardian_result', 'cleanup_complete': True})
                    if holder_error:
                        receipt += _frame({'ok': False, 'error': holder_error})
                try:
                    writer.write(receipt)
                    await writer.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            writer.close()

    async def spawn_holder(self, args, environment):
        return await asyncio.create_subprocess_exec(sys.executable, '-m',
            'monitorize.streaming.headless_virtual_display', *map(str, args),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=environment, limit=MAX_FRAME)

    async def forward(self, slot, reader, writer, process):
        async def output():
            while line := await process.stdout.readline():
                writer.write(line)
                await writer.drain()
            await process.wait()
            if process.returncode:
                raise RuntimeError(f'Display holder exited with code {process.returncode}.')

        async def input_closed():
            await reader.read(1024)

        tasks = [asyncio.create_task(output()), asyncio.create_task(input_closed())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _owner_alive(self):
        if self.watch_mode:
            if self.owner_dead:
                return False
            if not self.watch_connected and time.monotonic() - self.started_at > 15.0:
                return False
            return True
        return _identity(self.owner) == self.owner_identity

    async def supervise(self):
        if self._wake is None:
            self._wake = asyncio.Event()
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=.5)
                self._wake.clear()
            except asyncio.TimeoutError:
                pass
            if self._owner_alive() and not self.stopping:
                # A relay can disappear while recovery failed. Keep retrying
                # restoration before allowing any retained holder to disappear.
                if self.recovery_pending:
                    try:
                        async with self.lock:
                            if self.recovery_pending:
                                await self._layout('restore')
                                self.recovery_pending = False
                    except Exception as exc:
                        print(f'Guardian layout recovery pending: {exc}', flush=True)
                for slot in list(self.pending_release):
                    try:
                        await self.release(slot)
                    except Exception as exc:
                        print(f'Guardian release pending: {exc}', flush=True)
                continue
            self.stopping = True
            try:
                async with self.lock:
                    await self._layout('restore')
                for slot in list(self.reserved):
                    await self.release(slot)
                for watch_writer in list(self._watch_writers):
                    try:
                        watch_writer.close()
                    except OSError:
                        pass
                if self.server is not None:
                    self.server.close()
                return
            except Exception as exc:
                print(f'Guardian recovery pending: {exc}', flush=True)
                await asyncio.sleep(1 if self.watch_mode else 2)

    async def run(self):
        self._wake = asyncio.Event()
        await self._layout('recover')
        self.server = await asyncio.start_unix_server(self.handle, self.path, limit=MAX_FRAME)
        os.chmod(self.path, 0o600)
        await self.supervise()
        await self.server.wait_closed()


def _run_guardian_server(directory, suffix, socket_path, token, mode, owner, *, watch_mode=False):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(directory / f'{suffix}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with (directory / f'{suffix}.log').open('a') as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        transaction = LayoutTransaction(current_layout_backend(), directory / f'{suffix}.json', mode)
        guardian = Guardian(socket_path, token, mode, owner, transaction, watch_mode=watch_mode)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, lambda: (setattr(guardian, 'stopping', True), guardian._notify()))
        try:
            loop.run_until_complete(guardian.run())
        finally:
            loop.close()
            Path(socket_path).unlink(missing_ok=True)
            try:
                Path(socket_path).parent.rmdir()
            except OSError:
                pass
            os.close(lock)


def _serve(args):
    # Session-scoped journal/lock prevents two guardians replaying each other's
    # layout. A restarted GUI waits/fails until the old owner has restored it.
    directory, suffix = recovery_paths()
    _run_guardian_server(directory, suffix, args.path, args.token, args.mode, args.owner, watch_mode=False)


def _serve_host(args):
    # Detach completely from flatpak-spawn so Flatpak teardown/SIGKILL never kills us.
    if not args.foreground:
        pid = os.fork()
        if pid > 0:
            os._exit(0)
        os.setsid()
        pid2 = os.fork()
        if pid2 > 0:
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        try:
            os.dup2(devnull, 0)
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
        finally:
            if devnull > 2:
                os.close(devnull)
    _run_guardian_server(
        Path(args.recovery_dir), args.recovery_suffix,
        args.path, args.token, args.mode, 0, watch_mode=True,
    )


def _hold(args):
    # This relay may die with the GUI; the guardian and real holder must not.
    with socket.socket(socket.AF_UNIX) as peer:
        peer.connect(args.path)
        peer.sendall(_frame(dict(token=args.token, operation='hold', slot=args.slot,
            args=args.holder_args, environment={key: os.environ[key] for key in
                ('MONITORIZE_VKMS_CAPTURE', 'MONITORIZE_GNOME_PRIMARY_OUTPUT',
                 'MONITORIZE_VKMS_UNATTENDED', 'MONITORIZE_DISPLAY_BEHAVIOR') if key in os.environ})))
        buffer = b''

        def output(data):
            nonlocal buffer
            buffer += data
            while b'\n' in buffer:
                line, buffer = buffer.split(b'\n', 1)
                if len(line) > MAX_FRAME:
                    raise RuntimeError('Guardian output frame exceeds limit.')
                if line.startswith(b'{'):
                    response = json.loads(line)
                    if response.get('ok') is False:
                        raise RuntimeError(response.get('error', 'Guardian failed.'))
                sys.stdout.buffer.write(line + b'\n')
                sys.stdout.buffer.flush()
            if len(buffer) > MAX_FRAME:
                raise RuntimeError('Guardian output frame exceeds limit.')

        while True:
            readable, _, _ = select.select([peer, sys.stdin.buffer], [], [], .5)
            if sys.stdin.buffer in readable:
                # EOF and explicit quit both request ordered cleanup.
                sys.stdin.buffer.readline()
                peer.shutdown(socket.SHUT_WR)
                break
            if peer in readable:
                data = peer.recv(MAX_FRAME)
                if not data:
                    return
                output(data)
        while data := peer.recv(MAX_FRAME):
            output(data)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='operation', required=True)
    for operation in ('serve', 'serve-host', 'hold'):
        child = sub.add_parser(operation)
        child.add_argument('path')
        child.add_argument('token')
        if operation == 'serve':
            child.add_argument('mode', choices=('primary', 'virtual_only'))
            child.add_argument('owner', type=int)
        elif operation == 'serve-host':
            child.add_argument('mode', choices=('primary', 'virtual_only'))
            child.add_argument('recovery_dir')
            child.add_argument('recovery_suffix')
            child.add_argument('--foreground', action='store_true')
        else:
            child.add_argument('slot', type=int)
            child.add_argument('holder_args', nargs=6)
    args = parser.parse_args()
    if args.operation == 'serve':
        _serve(args)
    elif args.operation == 'serve-host':
        _serve_host(args)
    else:
        _hold(args)


if __name__ == '__main__':
    main()
