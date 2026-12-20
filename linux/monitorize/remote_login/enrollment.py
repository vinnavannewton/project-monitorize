"""Explicit administrator enrollment; fixed root assets, no live display changes."""
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
from monitorize.platform.login_capture_probe import build_config
from monitorize.platform.remote_login_identity import migrate_identity,identity_paths,acquire_identity_lock,_read_private,source_fingerprint,IdentitySetupError
from .daemon import require_installed
from .root_files import RootFiles
from .runner import ENGINE,ASSETS,APPS,BOOT_CONFIG
from .settings import SETTINGS,read_settings

SETUP_RECOVERY_PROTOCOL = 1

NEW_UNITS=('monitorize-vkms-boot-display.service','monitorize-remote-login.service')
OLD_UNITS=('monitorize-login-capture.service','monitorize-remote-login-probe.service')


class Commands:
    def run(self,args):
        result=subprocess.run(args,capture_output=True,text=True,timeout=20,check=False)
        if result.returncode:raise RuntimeError('Remote-login system command failed: '+args[0])
        return result.stdout.strip()
    def enabled(self,name):
        return subprocess.run(['/usr/bin/systemctl','is-enabled','--quiet',name],
            capture_output=True,timeout=5,check=False).returncode==0
    def enable(self,name):self.run(['/usr/bin/systemctl','enable',name])
    def disable(self,name):
        # Missing old experimental units are harmless; installed production units
        # must succeed. No --now here: never unplug a live virtual output.
        result=subprocess.run(['/usr/bin/systemctl','disable',name],capture_output=True,text=True,timeout=10)
        if result.returncode and name not in OLD_UNITS:raise RuntimeError('Could not disable remote-login unit.')
    def reload(self):self.run(['/usr/bin/systemctl','daemon-reload'])


def configure_next_boot(values,hostname,groups,*,files,commands):
    """Transactional config/enablement; no service start or display-manager restart."""
    units = (NEW_UNITS if values.get('desktop_backend','vkms') == 'vkms' or values.get('create_login_virtual_display')
             else ('monitorize-remote-login.service',))
    previous={name:commands.enabled(name) for name in (*units,*OLD_UNITS)}
    directory=Path('/var/lib/monitorize/remote-login')/str(values['uid'])
    config=build_config(directory,hostname,values['encoder'],values['adapter'])
    replacements={'file_apps':str(APPS),'log_path':str(directory/'logs/boot.log')}
    config='\n'.join((key+' = '+replacements[key] if (key:=line.split('=',1)[0].strip()) in replacements else line)
                     for line in config.splitlines())+'\n'
    try:
        files.write('etc/monitorize/remote-login.json',json.dumps(values))
        files.write('etc/monitorize/remote-login/boot.conf',config)
        group_line='[Service]\nSupplementaryGroups='+' '.join(str(g) for g in groups)+'\n'
        for phase in ('boot','desktop'):
            files.write(f'etc/systemd/system/monitorize-remote-login-{phase}@{values["uid"]}.service.d/10-device-groups.conf',group_line)
        commands.reload()
        for name in OLD_UNITS:commands.disable(name)
        for name in units:commands.enable(name)
    except Exception:
        try:files.rollback()
        except Exception:pass
        for name,enabled in previous.items():
            try:(commands.enable if enabled else commands.disable)(name)
            except Exception:pass
        try:commands.reload()
        except Exception:pass
        raise RuntimeError('Remote-login setup failed; configuration/enablement rollback was attempted. Identity backup is retained.') from None


def configure_disabled(values,*,files,commands):
    """Roll back failed disablement without restarting stopped capture engines."""
    previous={name:commands.enabled(name) for name in NEW_UNITS}
    try:
        files.write('etc/monitorize/remote-login.json',json.dumps(values))
        for name in NEW_UNITS:commands.disable(name)
        commands.reload()
    except Exception:
        # Restoring enablement affects the next boot only. Never restart capture
        # here: the authenticated desktop owner has already been stopped.
        try:files.rollback()
        except Exception:pass
        for name,enabled in previous.items():
            try:(commands.enable if enabled else commands.disable)(name)
            except Exception:pass
        try:commands.reload()
        except Exception:pass
        raise RuntimeError('Remote-login disable failed; configuration/enablement rollback was attempted. Streaming remains stopped; retry setup before rebooting.') from None


def _no_engines():
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if (process/'comm').read_text().strip()=='sunshine':
                raise RuntimeError('Stop all Sunshine streams before configuring remote login.')
        except (FileNotFoundError,ProcessLookupError):continue


def _groups():
    paths=[Path('/dev/uinput'),*Path('/dev/dri').glob('card*'),*Path('/dev/dri').glob('renderD*')]
    if not paths[0].exists():raise RuntimeError('Configure uinput access before enabling remote login.')
    group=paths[0].stat().st_gid
    if group==0 and not paths[0].stat().st_mode & 0o002:
        raise RuntimeError('Configure Monitorize input access first; root group access will not be granted.')
    return sorted({path.stat().st_gid for path in paths if path.exists() and path.stat().st_gid!=0})


def provision_identity(source,destination,uid,*,files):
    """Keep a root-written retry receipt separate from configuration rollback.

    Only explicit setup can create the destination in its root-owned parent.
    A retry never overwrites the published identity with a stale source snapshot.
    """
    receipt='etc/monitorize/remote-login-pending.json'
    expected=dict(uid=uid,source=str(source),destination=str(destination))
    previous=files._read(files._path(receipt))
    if destination.exists():
        record = json.loads(previous[0]) if previous else {}
        if any(record.get(key) != value for key, value in expected.items()):
            raise RuntimeError('An unrecognized retained identity exists; inspect it before enrolling again.')
        if record.get('source_fingerprint') != source_fingerprint(source, uid):
            raise IdentitySetupError('The desktop Sunshine identity changed after interrupted setup. Recover the retained identity before retrying.')
        return
    expected['source_fingerprint'] = source_fingerprint(source, uid)
    files.write(receipt,json.dumps(expected),0o600)
    migrate_identity(source,destination,uid=uid)
    expected['published_fingerprint'] = source_fingerprint(identity_paths(destination).directory, uid)
    files.write(receipt, json.dumps(expected), 0o600)


def discard_unmodified_identity(uid, *, files=None):
    """Remove only a newly provisioned identity that never acquired new state."""
    import shutil

    files = files or RootFiles()
    receipt = files._path('etc/monitorize/remote-login-pending.json')
    previous = files._read(receipt)
    destination = files._path(f'var/lib/monitorize/remote-login/{uid}')
    if not previous or not destination.exists():
        return
    record = json.loads(previous[0])
    if record.get('uid') != uid or record.get('destination') != str(destination):
        return
    paths = identity_paths(destination)
    with acquire_identity_lock(paths, uid=uid):
        if record.get('published_fingerprint') != source_fingerprint(paths.directory, uid):
            return
        shutil.rmtree(destination)
    receipt.unlink()


def restore_linger(uid,*,commands):
    files=RootFiles();record='etc/monitorize/remote-login-linger.json'
    previous=files._read(files._path(record))
    if previous is None:return
    values=json.loads(previous[0])
    if values.get('uid')!=uid:raise RuntimeError('Linger receipt belongs to another account.')
    if values.get('changed') is True:commands.run(['/usr/bin/loginctl','disable-linger',pwd.getpwuid(uid).pw_name])
    # Keep an inactive receipt to make repeat disablement safe.
    files.write(record,json.dumps(dict(uid=uid,changed=False,active=False)),0o600)


def enable(uid, *, files=None, commands=None, profile_variant='native', desktop_backend='vkms'):
    if type(uid) is not int or uid<=0:raise RuntimeError('Select a non-root account.')
    from .settings import DESKTOP_BACKENDS, profile_path, require_profile_owner
    if desktop_backend not in DESKTOP_BACKENDS:raise ValueError('Unsupported Remote Login desktop backend.')
    account=pwd.getpwuid(uid)
    profile=profile_path(account.pw_dir, profile_variant)
    existing=read_settings() if SETTINGS.exists() else None
    if existing is not None:
        require_profile_owner(existing, uid, profile_variant)
        if existing.enabled and getattr(existing,'desktop_backend','vkms') != desktop_backend:
            raise ValueError('Disable Start at boot before switching its desktop display creator.')
    from monitorize.platform.remote_login_host import host_readiness
    requires_vkms=desktop_backend=='vkms' or getattr(existing,'create_login_virtual_display',False)
    host=host_readiness() if requires_vkms else host_readiness(requires_vkms=False)
    if not host['available']:raise RuntimeError(host['message'])
    from .display_managers import require_manager
    manager=require_manager()
    if (desktop_backend=='compositor' and not getattr(existing,'create_login_virtual_display',False)
            and manager['manager']=='sddm.service' and manager.get('display_server')=='wayland'
            and manager.get('compositor')!='kde'):
        raise ValueError('Existing-display Remote Login on SDDM requires X11 or KWin.')
    for path in (ENGINE,ASSETS,APPS):require_installed(path)
    if requires_vkms:
        require_installed(Path('/usr/lib/systemd/system/monitorize-vkms-boot-display.service'))
        sys.path.insert(0,'/usr/lib/monitorize-vkms')
        from monitorize_vkms import helper, boot_display
        require_installed(helper.__file__);require_installed(boot_display.__file__)
        if getattr(helper,'BOOT_DISPLAY_PROTOCOL',0)!=1:
            raise RuntimeError('Upgrade the installed monitorize-vkms helper to boot-display protocol v1 first.')
        if getattr(boot_display,'GREETER_ON_DEMAND_PROTOCOL',0)!=1:
            raise RuntimeError('Install the VKMS host Python update with on-demand greeter protocol v1 first.')
        if getattr(boot_display,'IDLE_DISPLAY_PROTOCOL',0)!=1:
            raise RuntimeError('Upgrade the installed Monitorize VKMS host Python support to idle-display protocol v1 first.')
    from .capability import exact_kms_engine
    if not exact_kms_engine(ENGINE):raise RuntimeError('Install Monitorize Sunshine with the exact KMS output protocol first.')
    _no_engines();groups=_groups();commands=commands or Commands()
    # Read all profile prerequisites before publishing a retained identity.
    source={}
    try:
        config = _read_private(profile/'sunshine.conf', uid).decode()
    except ValueError as error:
        raise IdentitySetupError('The primary Sunshine configuration is missing, unreadable, or unsafe. '
                                 'Check its ownership and permissions before retrying startup setup.') from error
    for line in config.splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key,value=line.split('=',1);source[key.strip()]=value.strip()
    if (manager.get('display_server') == 'x11'
            and getattr(existing, 'create_login_virtual_display', False)):
        raise ValueError('Turn off Create virtual display at login before enabling X11 greeter remote login.')
    # Root-owned parents only. The selected account owns private identity/runtime.
    files=files or RootFiles()
    parent=Path('/var/lib/monitorize/remote-login')
    files._parents(parent/str(uid))
    directory=parent/str(uid)
    if existing is None:
        provision_identity(profile,directory,uid,files=RootFiles())
    with acquire_identity_lock(identity_paths(directory),uid=uid):
        paths=identity_paths(directory)
        for path in (paths.state,paths.cert,paths.key):_read_private(path,uid)
    for name in ('runtime','logs'):
        path=directory/name
        try:path.mkdir(mode=0o700)
        except FileExistsError:pass
        if path.is_symlink() or not path.is_dir():raise RuntimeError('Unsafe identity runtime directory.')
        info=path.lstat()
        if info.st_uid not in (0,uid) or info.st_mode & 0o077:raise RuntimeError('Unsafe identity runtime ownership.')
        os.chown(path,uid,account.pw_gid)
    values=dict(schema_version=1,enabled=True,uid=uid,gid=account.pw_gid,username=account.pw_name,
                home=account.pw_dir,profile=str(profile),profile_variant=profile_variant,
                manager=manager['manager'],encoder='software',adapter='',desktop_backend=desktop_backend)
    if existing is not None:values.update(encoder=existing.encoder,adapter=existing.adapter,
        create_login_virtual_display=getattr(existing,'create_login_virtual_display',False),
        display_idle_timeout_seconds=getattr(existing,'display_idle_timeout_seconds',20))
    caps=commands.run(['/usr/sbin/getcap','--',str(ENGINE)])
    old_caps=caps.removeprefix(str(ENGINE)).strip()
    changed='cap_sys_admin' not in old_caps
    try:
        if changed:commands.run(['/usr/sbin/setcap',(old_caps+' cap_sys_admin+p').strip(),str(ENGINE)])
        configure_next_boot(values,source.get('sunshine_name','Monitorize'),groups,files=files,commands=commands)
    except Exception:
        if changed:
            try:commands.run(['/usr/sbin/setcap',old_caps if old_caps else '-r',str(ENGINE)])
            except Exception:pass
        raise
    restore_linger(uid,commands=commands)  # Clean up only changes owned by the retired experiment.
    if desktop_backend == 'compositor' and not requires_vkms:
        return start_compositor_supervisor(commands, profile_variant)
    return dict(success=True,configured=True,profile_variant=profile_variant,desktop_backend=desktop_backend,reboot_required=True,
                message='Configured for next boot. Enable the desktop controller, then reboot. Existing probe is disabled; no services were started.')


def start_compositor_supervisor(commands, profile_variant):
    result = dict(configured=True, profile_variant=profile_variant, desktop_backend='compositor', reboot_required=True)
    try:
        # A freshly installed Flatpak may have just added the system bus policy.
        commands.run(['/usr/bin/busctl', '--system', 'call', 'org.freedesktop.DBus',
                      '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'ReloadConfig'])
        commands.run(['/usr/bin/systemctl', 'start', 'monitorize-remote-login.service'])
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        return dict(result, success=False, partial=True,
                    message=f'Login-screen startup is saved, but the desktop supervisor could not start: {error}')
    return dict(result, success=True,
                message='Desktop streaming is available after the supervisor verifies this session. Restart to use login-screen streaming.')


def disable(uid):
    settings=read_settings()
    if uid!=settings.uid:raise PermissionError('Only the enrolled account can disable remote login.')
    from .package_lifecycle import InstalledBackend,PackageLifecycle
    try:
        PackageLifecycle(InstalledBackend()).disable_enrollment(uid)
        restore_linger(uid,commands=Commands())
        # A later enable must not replay an interrupted setup from before disable.
        from .live_setup import SetupReceipt
        receipt=SetupReceipt(uid);value=receipt.load()
        if value is not None:
            value['stage']='rolled_back';receipt.save(value)
    except Exception as error:
        current=read_settings()
        return dict(success=False,configured=current.enabled,partial=True,cleanup_pending=True,
            reboot_required=False,code='disable_cleanup_pending',
            message=('Boot startup is disabled, but cleanup needs retry: ' if not current.enabled
                     else 'Boot startup could not be fully disabled: ')+str(error))
    return dict(success=True,configured=False,reboot_required=False,
        message='Boot startup disabled. Normal streaming is available now. Pairing and Wi-Fi settings are retained.')


def switch_profile(uid, variant, *, files=None, backend=None):
    """Retarget disabled enrollment while preserving its single shared identity."""
    from .live_setup import SetupReceipt
    from .package_lifecycle import InstalledBackend, PackageLifecycle, unit_names
    from .settings import profile_path
    from monitorize.platform.remote_login_identity import verify_profile_pairing

    settings=read_settings()
    if settings.uid != uid:
        raise PermissionError('Only the enrolled account can switch Remote Login profiles.')
    if settings.enabled:
        raise RuntimeError('Disable Remote Login and complete its cleanup before switching profiles.')
    profile=profile_path(settings.home, variant)
    files=files or RootFiles()
    backend=backend or InstalledBackend()
    receipt=SetupReceipt(uid,root=files.base,owner_uid=files.owner_uid).load()
    lifecycle=PackageLifecycle(backend,root=files.base,owner_uid=files.owner_uid)
    if lifecycle.load() is not None or (receipt and receipt['stage'] not in ('rolled_back','complete')):
        raise RuntimeError('Complete the pending Remote Login recovery before switching profiles.')
    _, protected=backend.state()
    if protected:
        raise RuntimeError('Release the existing Remote Login display reservation before switching profiles.')
    backend.require_stopped(unit_names(uid))
    managed=identity_paths(settings.directory)
    with acquire_identity_lock(managed,uid=uid):
        _no_engines()
        verify_profile_pairing(profile,managed,uid)
        relative=str(SETTINGS).lstrip('/')
        previous=files._read(files._path(relative))
        if previous is None:
            raise RuntimeError('The Remote Login enrollment disappeared. Refresh before retrying.')
        values=json.loads(previous[0])
        if (values.get('uid') != uid or values.get('enabled') is not False
                or values.get('profile_variant', 'native') != settings.profile_variant):
            raise PermissionError('Remote Login ownership changed. Refresh before retrying.')
        values.update(profile=str(profile),profile_variant=variant)
        files.write(relative,json.dumps(values),previous[1])
    return dict(success=True,configured=False,reboot_required=False,profile_variant=variant,
                message='Remote Login is associated with this Monitorize profile. Existing pairing is retained.')


def recover_maintenance(uid):
    """Resume only the authorizing account's existing service-maintenance receipt."""
    from .package_lifecycle import InstalledBackend,PackageLifecycle
    settings=read_settings()
    if settings.uid!=uid:raise PermissionError('Only the enrolled account can recover remote login.')
    lifecycle=PackageLifecycle(InstalledBackend());value=lifecycle.load()
    if value is not None and value['uid']!=uid:
        raise PermissionError('Maintenance belongs to another account.')
    lifecycle.resume()
    return dict(success=True,configured=read_settings().enabled,reboot_required=False,
        message='Remote-login maintenance recovered. Settings and pairing retained.')



def recover_host(uid, *, restart_only=False):
    from .package_lifecycle import InstalledBackend,PackageLifecycle
    lifecycle=PackageLifecycle(InstalledBackend())
    settings=read_settings()
    if settings.uid!=uid:raise PermissionError('Only the enrolled account can recover this host.')
    previous=lifecycle.load()
    if previous is not None and (previous['uid']!=uid or previous['operation']!='upgrade'):
        raise RuntimeError('A different remote-login maintenance operation is pending.')
    if previous is not None and previous['boot_id']!=lifecycle.backend.boot_id:
        lifecycle.resume();previous=None
    # UI already obtained consent to stop this account's active desktop. The root
    # boundary still refuses unknown/other account capture and connected clients.
    if previous is not None and previous['stage']=='prepared':
        lifecycle.backend.pause(uid,previous['masks'],allow_disconnect=False)
    else:lifecycle.prepare('upgrade',include_idle_services=True)
    helper=Path('/usr/libexec/monitorize-vkms/monitorize-vkms-recovery')
    try:
        completed=subprocess.run(['/usr/bin/python3','-I',str(helper),'restart' if restart_only else 'recover'],capture_output=True,text=True,check=False)
        result=json.loads(completed.stdout)
        if not isinstance(result,dict) or type(result.get('success')) is not bool:raise ValueError('Invalid host recovery response.')
        if completed.returncode:result['success']=False
        if not result['success']:return {**result,'cleanup_pending':True}
        lifecycle.resume()
        return result
    except Exception as error:
        return dict(success=False,partial=True,cleanup_pending=True,message='Host recovery remains paused: '+str(error))

def remove_reserved(uid, *, release=False):
    """Administrator recovery only when coordinator and engine cgroups exited."""
    settings=read_settings()
    if uid!=settings.uid:raise PermissionError('Only the enrolled account may remove its display.')
    import dbus
    from dbus.mainloop import NULL_MAIN_LOOP
    from .dbus_service import SystemTransport
    from .systemd import EngineUnits
    bus=dbus.SystemBus(private=True,mainloop=NULL_MAIN_LOOP)
    try:
        transport=SystemTransport(bus)
        try:
            unit=transport.call('/org/freedesktop/systemd1','org.freedesktop.systemd1.Manager','GetUnit','monitorize-remote-login.service')
            state=transport.properties(unit,'org.freedesktop.systemd1.Unit')
            if state.get('ActiveState') not in ('inactive','failed'):
                raise RuntimeError('The coordinator is running; use its managed removal command.')
            group=str(transport.properties(unit,'org.freedesktop.systemd1.Service').get('ControlGroup',''))
            if group:
                if not group.startswith('/') or '..' in group.split('/'):raise RuntimeError('Invalid coordinator cgroup.')
                events=Path('/sys/fs/cgroup')/group.lstrip('/')/'cgroup.events'
                if events.exists() and 'populated 1' in events.read_text():
                    raise RuntimeError('Coordinator processes have not exited.')
        except dbus.DBusException as error:
            if error.get_dbus_name()!='org.freedesktop.systemd1.NoSuchUnit':raise
        units=EngineUnits(uid,transport,lambda:False,lambda *args:None)
        if units.running('boot') or units.running('desktop'):raise RuntimeError('Remote-login engines must exit before recovery.')
        sys.path.insert(0,'/usr/lib/monitorize-vkms')
        from monitorize_vkms.boot_display import desktop_operation_installed
        require_installed(sys.modules['monitorize_vkms.boot_display'].__file__)
        # The installed facade owns the lifecycle and identity locks, and checks
        # engine cgroups while holding them. Taking the same flock here prevents
        # its transaction from ever reaching release (flock is not reentrant).
        from monitorize_vkms import helper
        session,_=helper._active_session(uid)
        desktop_operation_installed(uid,session,'release' if release or not settings.enabled else 'idle',engines_stopped=True)
        return dict(success=True,changed=True,message='Reserved remote-login display removed. '+('Pairing and reservation retained.' if settings.enabled else 'Slot released for normal streaming; pairing retained.'))
    finally:bus.close()


DESKTOP_FALLBACK_PROTOCOL = 1


def desktop_fallback(uid):
    """Pause managed ownership until reboot; retain enrollment and pairing."""
    settings=read_settings()
    if uid!=settings.uid:raise PermissionError('Only the enrolled account can start desktop fallback.')
    sys.path.insert(0,'/usr/lib/monitorize-vkms')
    from monitorize_vkms import helper
    session,_=helper._active_session(uid)
    commands=Commands()
    units=['monitorize-remote-login.service',f'monitorize-remote-login-boot@{uid}.service',
           f'monitorize-remote-login-desktop@{uid}.service']
    previous_masks={unit:commands.run(['/usr/bin/systemctl','show',unit,'--property=LoadState','--value'])=='masked'
                    for unit in units}
    previous_enabled={unit:commands.enabled(unit) for unit in units}
    was_active=commands.run(['/usr/bin/systemctl','show',units[0],'--property=ActiveState','--value'])=='active'
    try:
        # /run masks disappear at reboot; persistent enablement is untouched.
        commands.run(['/usr/bin/systemctl','mask','--runtime',*units])
        commands.run(['/usr/bin/systemctl','stop',*units])
        for unit in units:
            if commands.run(['/usr/bin/systemctl','show',unit,'--property=LoadState','--value'])!='masked':
                raise RuntimeError('The boot engine could not be paused safely until reboot.')
        remove_reserved(uid,release=True)
        actual,_=helper._active_session(uid)
        if actual!=session:raise RuntimeError('Desktop session changed during fallback.')
        from monitorize.platform.remote_login_identity import fallback_grant_path
        grant=dict(schema_version=1,uid=uid,session=session,
                   boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                   unit_enablement=previous_enabled,
                   owned_runtime_masks=[unit for unit in units if not previous_masks[unit]])
        RootFiles().write(str(fallback_grant_path(uid)).lstrip('/'),json.dumps(grant),0o644)
    except Exception as error:
        # A failed recovery must not strand the listener behind our /run masks.
        # Keep administrator masks which were present before this request.
        try:
            created=[unit for unit in units if not previous_masks[unit]]
            if created:commands.run(['/usr/bin/systemctl','unmask','--runtime',*created])
            if was_active and not previous_masks[units[0]]:
                commands.run(['/usr/bin/systemctl','start',units[0]])
        except Exception as restore_error:
            raise RuntimeError(str(error)+'; restoring managed streaming also failed: '+str(restore_error)) from error
        raise
    return dict(success=True,message='Desktop streaming is available. Start at boot remains enabled for the next reboot.')


LOGIN_PRIMARY_DISPLAY_PROTOCOL = 1
LOGIN_DISPLAY_POLICY_PROTOCOL = 1


def configure_login_virtual_display(uid, enabled):
    """Save a next-boot capture preference without touching the active stream."""
    settings=read_settings()
    if uid!=settings.uid or not settings.enabled:
        raise PermissionError('Enable Start at boot for this account before changing login-screen capture.')
    if type(enabled) is not bool:raise ValueError('Login-screen display preference must be a boolean.')
    if enabled:
        from .display_managers import manager_capabilities
        capability = manager_capabilities()
        if capability.get('manager') == 'greetd.service':
            raise ValueError('greetd login streaming requires an existing display.')
        if capability['display_server'] == 'x11':
            raise ValueError('X11 greeter remote login requires an existing display.')
        if getattr(settings,'desktop_backend','vkms') == 'compositor':
            from monitorize.platform.remote_login_host import host_readiness
            host=host_readiness()
            if not host['available']:raise ValueError(host['message'])
    files=RootFiles()
    relative=str(SETTINGS).lstrip('/')
    previous=files._read(files._path(relative))
    if previous is None:raise ValueError('Remote-login enrollment disappeared; retry setup.')
    values=json.loads(previous[0])
    if values.get('uid')!=uid or values.get('enabled') is not True or values.get('manager')!=settings.manager:
        raise PermissionError('Remote-login enrollment changed; refresh Settings before retrying.')
    values.pop('login_primary_display',None)
    values['create_login_virtual_display']=enabled
    if getattr(settings,'desktop_backend','vkms') == 'compositor':
        commands=Commands()
        unit=NEW_UNITS[0]
        was_enabled=commands.enabled(unit)
        try:
            files.write(relative,json.dumps(values),previous[1])
            (commands.enable if enabled else commands.disable)(unit)
        except Exception:
            files.rollback()
            (commands.enable if was_enabled else commands.disable)(unit)
            raise
    else:
        files.write(relative,json.dumps(values),previous[1])
    return dict(success=True,reboot_required=True,message='Login-screen display preference saved for the next boot.')


def configure_login_primary_display(uid, enabled):
    """Compatibility alias: primary capture is the inverse of virtual login."""
    if type(enabled) is not bool:raise ValueError('Login-screen display preference must be a boolean.')
    return configure_login_virtual_display(uid,not enabled)


DISPLAY_IDLE_TIMEOUT_PROTOCOL = 1


def configure_display_idle_timeout(uid, seconds):
    from .settings import validate_idle_timeout
    seconds=validate_idle_timeout(seconds)
    settings=read_settings()
    if uid!=settings.uid or not settings.enabled:
        raise PermissionError('Enable Start at boot for this account before changing the display timeout.')
    files=RootFiles();relative=str(SETTINGS).lstrip('/')
    previous=files._read(files._path(relative))
    if previous is None:raise ValueError('Remote-login enrollment disappeared; retry setup.')
    values=json.loads(previous[0])
    if values.get('uid')!=uid or values.get('enabled') is not True:
        raise PermissionError('Remote-login enrollment changed; refresh Settings before retrying.')
    values['display_idle_timeout_seconds']=seconds
    files.write(relative,json.dumps(values),previous[1])
    return dict(success=True,display_idle_timeout_seconds=seconds,
                message='Display timeout saved. Applies to future idle periods; current streams and timers continue.')


def main(action, seconds=None):
    if os.geteuid()!=0:raise RuntimeError('Administrator setup is required.')
    require_installed(__file__)
    raw=os.environ.get('PKEXEC_UID','')
    if not raw.isdigit() or int(raw)<=0:raise RuntimeError('Run setup through Monitorize administrator authorization.')
    from .live_setup import enable_live,setup_lock
    try:
        with setup_lock():
            result={'enable':enable,'enable-live':enable_live,
                'enable-compositor':lambda uid:enable(uid,desktop_backend='compositor'),
                'enable-compositor-flatpak':lambda uid:enable(uid,profile_variant='flatpak',desktop_backend='compositor'),
                'enable-flatpak':lambda uid:enable(uid,profile_variant='flatpak'),
                'enable-live-flatpak':lambda uid:enable_live(uid,profile_variant='flatpak'),
                'switch-profile-flatpak':lambda uid:switch_profile(uid,'flatpak'),
                'switch-profile-native':lambda uid:switch_profile(uid,'native'),
                'disable':disable,'recover':recover_maintenance,'recover-host':recover_host,'restart-host':lambda uid:recover_host(uid,restart_only=True),'recover-disable':disable,'remove':remove_reserved,'fallback':desktop_fallback,
                'login-virtual-on':lambda uid:configure_login_virtual_display(uid,True),
                'login-virtual-off':lambda uid:configure_login_virtual_display(uid,False),
                'primary-on':lambda uid:configure_login_primary_display(uid,True),
                'primary-off':lambda uid:configure_login_primary_display(uid,False),
                'timeout':lambda uid:configure_display_idle_timeout(uid,seconds)}[action](int(raw))
    except Exception as error:
        result={'success':False,'message':str(error)}
    result['action']=action
    print(json.dumps(result));return 0 if result['success'] else 1
