"""Terminal client for installed Monitorize authorization and setup helpers."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess

from monitorize.platform import firewall_scope, system_setup
from monitorize.platform.polkit_agent import agent_missing, run_authorized
from monitorize.platform.remote_login_host import _constant, _read


_PKEXEC = Path('/usr/bin/pkexec')
_TERMINAL_ENTRY = Path('/usr/libexec/monitorize/remote-login/entry.py')
_POLICY = Path('/usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy')
_BOOT_ACTIONS = {
    'enable', 'enable-next-boot', 'disable', 'recover', 'recover-disable',
    'login-virtual-on', 'login-virtual-off', 'timeout',
}


def _failure(message, **details):
    return {'success': False, 'message': message, **details}


def _host_only(*, flatpak_allowed=False):
    if os.getuid() == 0:
        return _failure('Run Monitorize as the account that will stream and authorize the administrator action when prompted.')
    if not flatpak_allowed and system_setup._is_flatpak():
        return _failure('Run this administrator action with native Monitorize installed on the host.')
    return None


def _installed_setup():
    return _read(system_setup.HELPER, Path('/'), 0).decode()


def _terminal_protocol():
    try:
        return (os.access(_TERMINAL_ENTRY, os.X_OK)
                and _constant(_installed_setup(), 'TERMINAL_SETUP_PROTOCOL') == 1
                and _constant(_read(_TERMINAL_ENTRY, Path('/'), 0).decode(), 'TERMINAL_SETUP_PROTOCOL') == 1
                and b'io.github.vinnavannewton.monitorize.terminal-setup' in _read(_POLICY, Path('/'), 0))
    except (OSError, ValueError, SyntaxError):
        return False


def _run_installed(helper, arguments, *, request_id=None, terminal=False):
    error = _host_only()
    if error:
        return error
    try:
        _read(helper, Path('/'), 0)
    except (OSError, ValueError):
        return _failure('Install the matching trusted Monitorize host setup helper before running this action.')
    if not os.access(_PKEXEC, os.X_OK):
        return _failure('Install Polkit (pkexec) on the host before running this action.')
    if terminal and not _terminal_protocol():
        return _failure('Install the Monitorize host helper and Polkit policy with terminal setup support.')
    # pkexec registers a textual agent on the controlling TTY when the SSH
    # session has no agent. Helper output remains a separate JSON receipt.
    # Keep argv[1] visible to the operation-specific Polkit policy. The
    # terminal entry is reserved for the three standalone recovery commands.
    if terminal and arguments[:1] not in (['--remote-login'], ['--kms-binary']):
        command = [str(_PKEXEC), str(_TERMINAL_ENTRY), '--terminal', *arguments]
    else:
        command = [str(_PKEXEC), str(helper), *arguments]
    try:
        result = subprocess.run(command, text=True, capture_output=True, check=False)
    except KeyboardInterrupt:
        return _failure('Setup was interrupted. Refresh setup status before retrying.', outcome_unknown=True)
    except OSError as exc:
        return _failure(f'Could not start the administrator setup helper: {exc}')
    if result.returncode == 127 and not result.stdout.strip():
        if agent_missing(result.stderr):
            return _failure('Could not open terminal authentication. Connect with an SSH TTY (ssh -t) and retry.')
        return _failure('Administrator authorization failed. Check the host Polkit policy and try again.')
    return system_setup.parse_system_setup_result(
        result.returncode, result.stdout, result.stderr, request_id,
    )


def _setup_arguments(command, error):
    if error:
        return None, error
    # Existing GUI builders may offer a source bootstrap. The terminal client
    # only launches the trusted installed helper, never an interpreter/checkout.
    if str(system_setup.HELPER) not in command:
        return None, _failure('Install or update the trusted Monitorize setup helper on the host first.')
    return command[command.index(str(system_setup.HELPER)) + 1:], None


def _run_flatpak_authorized(command, *, text=True, capture_output=True, check=False):
    """Run a Flatpak host pkexec command via a host PTY + pkttyagent relay when a TTY is available."""
    try:
        terminal = open('/dev/tty', 'r+b', buffering=0)
    except OSError:
        return run_authorized(command, text=text, capture_output=capture_output, check=check)
    with terminal:
        attributes = None
        try:
            import termios
            attributes = termios.tcgetattr(terminal.fileno())
        except Exception:
            attributes = None
        try:
            from monitorize.platform.flatpak_remote_login import _boot_bundle_entry, host_command
            entry = _boot_bundle_entry()
            pkexec_idx = next((i for i, tok in enumerate(command) if os.path.basename(tok) == 'pkexec'), None)
            if entry and pkexec_idx is not None:
                relay_args = [tok for tok in command[pkexec_idx + 1:] if tok != '--disable-internal-agent']
                tty_command = [*host_command(), '--watch-bus', '/usr/bin/python3', '-I', entry, 'setup-relay', *relay_args]
            else:
                tty_command = [arg for arg in command if arg != '--disable-internal-agent']
                if '--host' in tty_command and '--watch-bus' not in tty_command:
                    idx = tty_command.index('--host') + 1
                    tty_command.insert(idx, '--watch-bus')
            return subprocess.run(tty_command, stdin=terminal, text=text,
                                  capture_output=capture_output, check=check)
        finally:
            if attributes is not None:
                import termios
                termios.tcsetattr(terminal.fileno(), termios.TCSADRAIN, attributes)


def _run_flatpak_setup(command, error):
    if error:
        return error
    request_id = command[command.index('--request-id') + 1] if '--request-id' in command else None
    try:
        result = _run_flatpak_authorized(command, text=True, capture_output=True, check=False)
    except KeyboardInterrupt:
        return _failure('Setup was interrupted. Refresh setup status before retrying.', outcome_unknown=True)
    except OSError as exc:
        return _failure(f'Could not start the administrator setup helper: {exc}')
    return system_setup.parse_system_setup_result(result.returncode, result.stdout, result.stderr, request_id)


def remove_flatpak_kms_bridge():
    return _remove_flatpak_support('--remove-kms-bridge')


def remove_flatpak_host_setup():
    return _remove_flatpak_support('--remove-host-setup')


def _remove_flatpak_support(action):
    blocked = _host_only(flatpak_allowed=True)
    if blocked:
        return blocked
    if not system_setup._is_flatpak():
        return _failure('Run this action from the Monitorize Flatpak.')
    return _run_flatpak_setup(*system_setup.setup_helper_command([action]))


def setup_status():
    from monitorize.platform.sunshine_service import get_sunshine_kms_setup_status
    from monitorize.platform.vkms_management import verify

    flatpak = system_setup._is_flatpak()
    blocked = _host_only(flatpak_allowed=True)
    status = system_setup.get_system_setup_status()
    if blocked:
        status.update(available=False, message=blocked['message'])
    elif not flatpak:
        try:
            trusted = _constant(_installed_setup(), 'FIRST_RUN_SETUP_PROTOCOL') == 2
        except (OSError, ValueError, SyntaxError):
            trusted = False
        if not trusted:
            status.update(available=False, message='Install the matching trusted Monitorize host setup helper first.')
    return {**status, 'firewall': firewall_scope.discover(),
            'kms': get_sunshine_kms_setup_status(), 'vkms': verify(),
            'terminal_authorization': not blocked and not flatpak and _terminal_protocol()}


def apply_setup(*, input_access=False, firewall=False, firewall_zones=None,
                vkms=False, kms_binary=None):
    flatpak = system_setup._is_flatpak()
    blocked = _host_only(flatpak_allowed=True)
    if blocked:
        return blocked
    if firewall_zones is not None and not firewall:
        return _failure('Select firewall setup before supplying firewall zones.')
    selected = input_access or firewall or (vkms and not flatpak) or (flatpak and kms_binary)
    if not selected and not kms_binary and not (flatpak and vkms):
        return _failure('Choose input, firewall, VKMS or KMS setup.')

    actions = {}
    response = {}
    if selected:
        scope = firewall_scope.discover() if firewall else None
        polkit_restricted = bool(scope and not scope['available'] and scope.get('polkit_restricted'))
        if scope and not scope['available'] and not polkit_restricted:
            return _failure(scope['message'] or 'Could not verify firewall networks.')
        if polkit_restricted:
            if firewall_zones is not None and (not isinstance(firewall_zones, (list, tuple)) or not firewall_zones):
                return _failure('Select at least one firewall network zone.')
            zones = firewall_zones
            firewall_context = None
            auto_zones = firewall_zones is None
        else:
            try:
                zones = firewall_scope.choose_zones(scope, firewall_zones) if scope else None
            except (RuntimeError, ValueError) as exc:
                return _failure(str(exc))
            firewall_context = scope['fingerprint'] if scope else None
            auto_zones = False
        command, error = system_setup.system_setup_command(
            input_access, firewall, vkms and not flatpak, firewall_zones=zones,
            firewall_context=firewall_context,
            firewall_auto_zones=auto_zones,
            enable_kms_bridge=bool(flatpak and kms_binary),
        )
        if flatpak:
            response = _run_flatpak_setup(command, error)
        else:
            arguments, error = _setup_arguments(command, error)
            if error:
                return error
            request_id = arguments[arguments.index('--request-id') + 1]
            response = _run_installed(system_setup.HELPER, arguments, request_id=request_id)
        actions.update(response.get('actions', {}))
        if not response.get('success'):
            return response
    if flatpak and vkms:
        vkms_result = apply_vkms(True)
        partial = bool(actions) and not vkms_result.get('success')
        actions['vkms'] = vkms_result
        response.update(vkms_result, actions=actions, partial=partial)
        if not vkms_result.get('success'):
            return response
    if kms_binary and not flatpak:
        if kms_binary is True:
            from monitorize.platform.sunshine_service import find_sunshine_command
            command = find_sunshine_command()
            if not command:
                kms = _failure('Install the bundled Monitorize Sunshine engine first.')
                return {**response, **kms, 'partial': bool(actions), 'actions': actions}
            kms_binary = command[0]
        arguments, error = _setup_arguments(*system_setup.kms_setup_command(kms_binary))
        kms = error or _run_installed(system_setup.HELPER, arguments, terminal=True)
        partial = bool(actions) and not kms.get('success')
        actions['kms'] = kms
        response.update(kms, actions=actions, partial=partial)
    if response.get('success') and (input_access or firewall):
        from monitorize.config.settings import save_general_settings
        save_general_settings(system_setup_decided=True)
    return response


def apply_vkms(enabled):
    if system_setup._is_flatpak():
        blocked = _host_only(flatpak_allowed=True)
        if blocked:
            return blocked
        command, error = system_setup.vkms_authorization_command(enabled)
        return _run_flatpak_setup(command, error)
    return _run_installed(system_setup.VKMS_AUTHORIZATION_HELPER,
                          ['enable' if enabled else 'disable'])


def _system_bus():
    import dbus
    from dbus.mainloop import NULL_MAIN_LOOP
    return dbus.SystemBus(private=True, mainloop=NULL_MAIN_LOOP)


def _remote_runtime():
    from monitorize.host_cli import _boot_rpc

    return _boot_rpc('GetStatus')


def boot_status():
    blocked = _host_only(flatpak_allowed=True)
    status = system_setup.remote_login_setup_status()
    if blocked:
        status.update(available=False, live_available=False, message=blocked['message'])
    status['terminal_authorization'] = (not blocked and
        (status.get('terminal_authorization') is True if system_setup._is_flatpak() else _terminal_protocol()))
    if status.get('enabled') and not blocked:
        try:
            status['runtime'] = _remote_runtime()
        except Exception:
            status['runtime_message'] = 'The enrolled remote-login coordinator is not reachable.'
    return status


def _has_graphical_session():
    if system_setup._is_flatpak():
        from monitorize.desktop.controller_launcher import require_local_graphical_session
        from monitorize.platform.flatpak_remote_login import host_command

        try:
            require_local_graphical_session(host=host_command())
        except RuntimeError:
            return False
        return True
    from monitorize.remote_login.dbus_service import SystemTransport
    from monitorize.remote_login.logind import LogindSessions

    bus = _system_bus()
    try:
        snapshot = LogindSessions(SystemTransport(bus)).snapshot()
        return any(session['uid'] == os.getuid() and session['active']
                   and not session['remote'] and session['type'] in ('x11', 'wayland')
                   for session in snapshot['sessions'])
    finally:
        bus.close()


def _boot_request(action, seconds=None):
    options = ['--remote-login', action]
    if seconds is not None:
        options.extend(['--display-idle-timeout', str(seconds)])
    if system_setup._is_flatpak():
        from monitorize.platform.flatpak_remote_login import run_terminal_authorized

        try:
            completed = run_terminal_authorized(action, *options[2:])
            result = system_setup.parse_system_setup_result(completed.returncode, completed.stdout, completed.stderr)
        except KeyboardInterrupt:
            return _failure('Setup was interrupted. Refresh boot status before retrying.', outcome_unknown=True)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return _failure(f'Could not start Remote Login authorization: {error}')
    else:
        result = _run_installed(system_setup.HELPER, options, terminal=True)
    if result.get('success') and result.get('action') != action:
        return _failure('The setup helper did not confirm the requested startup action. Refresh boot status.',
                        outcome_unknown=True)
    return result


def _prepare_boot_controller():
    from monitorize.desktop.remote_login_controller import (
        configure, controller_snapshot, restore_controller_snapshot,
    )
    from monitorize.platform.sunshine_service import (
        ensure_sunshine_tray_disabled, get_sunshine_config_path,
    )

    if not Path(get_sunshine_config_path(1)).is_file():
        ensure_sunshine_tray_disabled(1)
    system_setup.prepare_current_remote_login_profile()
    snapshot = controller_snapshot()
    try:
        configure(True)
    except Exception:
        restore_controller_snapshot(snapshot)
        raise
    return snapshot


def apply_boot(action, *, seconds=None):
    blocked = _host_only(flatpak_allowed=True)
    if blocked:
        return blocked
    if action not in _BOOT_ACTIONS:
        return _failure('Unsupported remote-login setup action.')
    if action == 'timeout':
        from monitorize.remote_login.settings import validate_idle_timeout
        try:
            seconds = validate_idle_timeout(seconds)
        except ValueError as exc:
            return _failure(str(exc))
    elif seconds is not None:
        return _failure('A timeout value is valid only for the boot timeout action.')
    flatpak = system_setup._is_flatpak()
    status = system_setup.remote_login_setup_status() if flatpak else None
    if not (status.get('terminal_authorization') if flatpak else _terminal_protocol()):
        return _failure('Install the Monitorize host helper and Polkit policy with terminal setup support.')
    if status is None and action not in ('enable', 'enable-next-boot'):
        from monitorize.remote_login.setup_status import enrollment

        status = enrollment(profile_variant='native')
    if status and status.get('reason') == 'enrollment_conflict':
        return _failure(status['message'])
    if flatpak and action not in ('enable', 'enable-next-boot') and status.get('profile_variant') != 'flatpak':
        return _failure('Enable Remote Login for this Monitorize Flatpak first.')

    enabling = action in ('enable', 'enable-next-boot')
    snapshot = None
    if enabling:
        status = status or system_setup.remote_login_setup_status()
        if not status['available'] or not status['supported']:
            return _failure(status['message'])
        if status.get('requested_desktop_backend') == 'compositor':
            action = 'enable-compositor'
        elif action == 'enable':
            try:
                live = _has_graphical_session()
            except Exception:
                return _failure('Could not verify the current desktop session. Use next-boot enrollment if appropriate.')
            if live and not status['live_available']:
                return _failure(status['live_message'])
            action = 'enable-live' if live else 'enable'
        else:
            action = 'enable'
        if flatpak:
            action += '-flatpak'
        try:
            snapshot = _prepare_boot_controller()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return _failure(f'Could not prepare the desktop controller: {exc}')

    if enabling and (status.get('install_bundled') or status.get('install_source')):
        runner = _run_flatpak_authorized if flatpak else None
        result = system_setup.apply_remote_login_setup(True, runner=runner)
    else:
        result = _boot_request(action, seconds)
    if enabling:
        if not result.get('success') and not result.get('configured') and not result.get('outcome_unknown'):
            if not system_setup.remote_login_setup_status().get('enabled'):
                from monitorize.desktop.remote_login_controller import restore_controller_snapshot
                try:
                    restore_controller_snapshot(snapshot)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    return {**result, 'partial': True, 'message': f"{result['message']} Controller restoration failed: {exc}"}
        if result.get('success'):
            result.update(configured=True, controller_configured=True)
    elif action == 'timeout' and result.get('success'):
        from monitorize.config.settings import save_display_idle_timeout
        try:
            save_display_idle_timeout(seconds)
        except (OSError, ValueError) as exc:
            return {**result, 'success': False, 'partial': True,
                    'message': f'Boot timeout was saved. The desktop timeout could not be saved: {exc}'}
    elif action in ('disable', 'recover-disable') and result.get('success'):
        from monitorize.desktop.remote_login_controller import configure
        try:
            configure(False)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return {**result, 'success': False, 'partial': True,
                    'message': f'Boot startup was disabled. Desktop startup restoration failed: {exc}'}
    return result


def recover_setup(action):
    blocked = _host_only(flatpak_allowed=action in ('network', 'boot-controller'))
    if blocked:
        return blocked
    if action == 'network' and system_setup._is_flatpak():
        try:
            return system_setup.recover_networkmanager()
        except KeyboardInterrupt:
            return _failure('NetworkManager recovery was interrupted. Refresh network status before retrying.',
                            outcome_unknown=True)
    if action == 'repair-boot':
        from monitorize.platform.remote_login_repair import repair_remote_login
        return repair_remote_login(terminal=True)
    if action == 'boot-controller':
        from monitorize.desktop.remote_login_controller import restore_managed
        try:
            status = system_setup.remote_login_setup_status()
            if status.get('reason') == 'enrollment_conflict':
                return _failure(status['message'])
            enabled = status['enabled']
            return restore_managed(enabled)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return _failure(f'Could not restore the managed desktop controller: {exc}')
    options = {
        'network': '--recover-networkmanager',
        'vkms': '--recover-host',
        'restart-vkms': '--restart-host',
    }
    if action not in options:
        return _failure('Unsupported system recovery action.')
    return _run_installed(system_setup.HELPER, [options[action]], terminal=True)


def _has_controlling_tty():
    try:
        with open('/dev/tty', 'r+b', buffering=0):
            return True
    except OSError:
        return False


@contextmanager
def _terminal_agent(*, flatpak=False):
    """Register an agent only for this CLI's direct NetworkManager request."""
    with open('/dev/tty', 'r+b', buffering=0) as terminal:
        if flatpak:
            spawn = shutil.which('flatpak-spawn')
            if not spawn:
                yield
                return
            process = None
            try:
                process = subprocess.Popen(
                    [spawn, '--host', '--directory=/', '/usr/bin/pkttyagent', '--fallback'],
                    stdin=terminal, stdout=terminal, stderr=terminal,
                )
                yield
            except OSError:
                yield
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            return
        read_fd, write_fd = os.pipe()
        process = None
        try:
            try:
                process = subprocess.Popen(
                    ['/usr/bin/pkttyagent', '--fallback', '--process', str(os.getpid()),
                     '--notify-fd', str(write_fd)],
                    stdin=terminal, stdout=terminal, stderr=terminal, pass_fds=(write_fd,),
                )
            finally:
                os.close(write_fd)
            ready, _, _ = select.select([read_fd], [], [], 5)
            if not ready or os.read(read_fd, 1) or process.poll() is not None:
                raise RuntimeError('Could not register terminal authentication with Polkit.')
            yield
        finally:
            os.close(read_fd)
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def boot_wifi_status():
    from monitorize.platform.networkmanager_boot_wifi import WifiOperations

    blocked = _host_only(flatpak_allowed=True)
    if blocked:
        return blocked
    return WifiOperations().discover()


def apply_boot_wifi(uuid, version, password):
    from monitorize.platform.networkmanager_boot_wifi import WifiOperations

    blocked = _host_only(flatpak_allowed=True)
    if blocked:
        return blocked
    in_flatpak = system_setup._is_flatpak()
    has_tty = _has_controlling_tty()
    try:
        if has_tty:
            with _terminal_agent(flatpak=in_flatpak):
                result = WifiOperations().configure(uuid, version, password)
        else:
            result = WifiOperations().configure(uuid, version, password)
    except KeyboardInterrupt:
        return _failure('Wi-Fi setup was interrupted. Refresh profile status before retrying.', outcome_unknown=True)
    except (OSError, RuntimeError):
        return _failure('Terminal authentication is unavailable. Install Polkit and connect with an SSH TTY (ssh -t).')
    if result.get('code') == 'authorization':
        if has_tty and not in_flatpak:
            result['message'] = 'NetworkManager authorization was denied or cancelled in the terminal.'
        elif not has_tty:
            result['message'] = 'NetworkManager authorization failed. Run inside a desktop session with a Polkit agent or connect with an SSH TTY (ssh -t).'
    return result
