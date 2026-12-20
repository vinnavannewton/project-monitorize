"""Unprivileged readiness and enrollment metadata for Remote Login."""

import os
from pathlib import Path

from monitorize.platform.remote_login_host import _constant, _read

HELPER = Path('/usr/libexec/monitorize/monitorize-system-setup')
ENTRY = Path('/usr/libexec/monitorize/remote-login/entry.py')
POLICY = Path('/usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy')
REMOTE_LOGIN_PROFILE_PROTOCOL = 1


def _installed_protocol(path, name):
    return _constant(_read(path, Path('/'), 0).decode(), name)


def controller_protocol_available():
    try:
        return _installed_protocol(ENTRY, 'FLATPAK_CONTROLLER_PROTOCOL') == 1
    except (OSError, ValueError, SyntaxError):
        return False


def terminal_authorization_available():
    try:
        return (os.access(ENTRY, os.X_OK)
                and _installed_protocol(HELPER, 'TERMINAL_SETUP_PROTOCOL') == 1
                and _installed_protocol(ENTRY, 'TERMINAL_SETUP_PROTOCOL') == 1
                and b'io.github.vinnavannewton.monitorize.terminal-setup' in _read(POLICY, Path('/'), 0))
    except (OSError, ValueError, SyntaxError):
        return False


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



def enrollment(*, profile_variant='flatpak'):
    """Report this variant's enrollment and ownership without probing packages."""
    from monitorize.remote_login.settings import SETTINGS, read_settings

    state = dict(enabled=False, enrollment_enabled=False, profile_variant=None,
                 create_login_virtual_display=False,
                 display_idle_timeout_seconds=20, desktop_fallback_allowed=False)
    if not SETTINGS.exists():
        return state
    try:
        settings = read_settings()
    except ValueError:
        return {**state, 'reason': 'invalid_enrollment',
                'message': 'Remote-login configuration needs administrator repair.'}
    if settings.uid != os.getuid():
        return {**state, 'reason': 'enrollment_conflict',
                'message': 'Remote login belongs to another local account.'}
    state['profile_variant'] = getattr(settings, 'profile_variant', 'native')
    state['desktop_backend'] = getattr(settings, 'desktop_backend', 'vkms')
    state['enrollment_enabled'] = settings.enabled
    if state['profile_variant'] != profile_variant:
        return {**state, 'reason': 'enrollment_conflict',
                'switch_profile_available': not settings.enabled,
                'message': ('Remote Login pairing belongs to another Monitorize installation. '
                            'Use that installation to manage its startup and pairing.')}
    if settings.enabled:
        from monitorize.platform.remote_login_identity import desktop_fallback_allowed

        state['desktop_fallback_allowed'] = desktop_fallback_allowed(settings)
    return dict(state, enabled=settings.enabled, manager=settings.manager,
                create_login_virtual_display=settings.create_login_virtual_display,
                display_idle_timeout_seconds=settings.display_idle_timeout_seconds)


def status(*, profile_variant='flatpak', source_install=False, requested_desktop_backend='vkms'):
    """Read enrollment metadata without contacting or activating a service."""
    from monitorize.remote_login.display_managers import manager_capabilities
    capability=manager_capabilities()
    from monitorize.platform.remote_login_host import host_readiness
    enrolled = enrollment(profile_variant=profile_variant)
    desktop_backend = (enrolled.get('desktop_backend', 'vkms') if enrolled.get('enabled')
                       else requested_desktop_backend)
    requires_vkms = desktop_backend != 'compositor' or enrolled.get('create_login_virtual_display',False)
    host=host_readiness() if requires_vkms else host_readiness(requires_vkms=False)
    repair=('Use Repair remote login in Settings to install matching service files with administrator authorization.'
            if source_install else 'Verify or restore the Monitorize native package through your package manager, then refresh startup status. Reinstalling VKMS does not restore Monitorize package files.')
    live=host_readiness(require_live=True) if requires_vkms else host
    result={'available':host['available'],'live_available':bool(live['available'] and capability['supported']),
            'live_message':live['message'],'enabled':False,'create_login_virtual_display':False,'login_display_policy_available':login_display_policy_available(),'display_idle_timeout_seconds':20,'reason':host['reason'],'protocols':host['protocols'],
            'supported':capability['supported'],'manager':capability['manager'],
            'compositor':capability['compositor'],'validated':capability['validated'],
            'message':capability['message'] if host['available'] else host['message']}
    if (not requires_vkms and capability['manager']=='sddm.service'
            and capability.get('display_server')=='wayland' and capability['compositor']!='kde'):
        message='Existing-display Remote Login on SDDM requires X11 or KWin.'
        result.update(supported=False,live_available=False,message=message,live_message=message)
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
    if requires_vkms and result['available'] and capability['manager'] == 'lightdm.service':
        from monitorize.platform.remote_login_host import _constant, _read
        runtime = Path('/usr/lib/monitorize-vkms/monitorize_vkms/boot_runtime.py')
        try:
            current = _constant(_read(runtime, Path('/'), 0), 'CINNAMON_REMOTE_LOGIN_PROTOCOL') == 2
        except (OSError, ValueError, SyntaxError):
            current = False
        if not current:
            result.update(available=False, live_available=False, reason='host_incompatible',
                          message='Install the matching monitorize-vkms update for LightDM remote login.')
    result['existing_login_display_only'] = capability['manager'] == 'greetd.service' or (capability['manager'] in ('sddm.service', 'lightdm.service') and capability.get('display_server') == 'x11')
    manager = enrolled.pop('manager', None)
    result.update(enrolled, flatpak_profile_supported=False)
    if capability['manager'] == 'greetd.service':
        result['login_display_policy_available'] = False
    result['requested_desktop_backend'] = desktop_backend
    result['requires_vkms'] = requires_vkms
    if 'reason' in enrolled:
        result['available'] = False
    elif manager is not None and manager != capability['manager']:
        result.update(supported=False, message='Display manager changed after enrollment. Revalidate remote-login setup.')
    try:
        profile_supported = all(
            _installed_protocol(path, 'REMOTE_LOGIN_PROFILE_PROTOCOL') == REMOTE_LOGIN_PROFILE_PROTOCOL
            for path in (HELPER, ENTRY)
        )
    except (OSError, ValueError, SyntaxError):
        profile_supported = False
    if profile_variant == 'flatpak':
        result['flatpak_profile_supported'] = profile_supported and controller_protocol_available()
        if result['available'] and not result['flatpak_profile_supported']:
            result.update(available=False, reason='service_update_required',
                          message='Install the Monitorize Remote Login host support for Flatpak.')
        result['terminal_authorization'] = terminal_authorization_available()
    result['switch_profile_available'] = (result.get('switch_profile_available') is True
                                          and profile_supported)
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
