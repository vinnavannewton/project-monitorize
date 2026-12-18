"""Read-only compatibility discovery; never executes host code or requests Polkit."""
import ast
import json
import os
from pathlib import Path
import re
import stat

REQUIRED_PROTOCOLS = dict(boot_display=1, greeter_on_demand=1, idle_display=1)


def compatible_host_version(version):
    """The companion project publishes both major.minor and major.minor.patch."""
    return (isinstance(version,str)
            and re.fullmatch(r'[0-9]+\.[0-9]+(?:\.[0-9]+)?',version) is not None
            and tuple(map(int,version.split('.'))) >= (0,3))


def _read(path, root, owner_uid, maximum=262144):
    for item in (path.parent, *path.parent.parents):
        if not item.is_relative_to(root):
            break
        info=item.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=owner_uid or info.st_mode & 0o022:
            raise ValueError('Unsafe installed directory ownership or permissions: ' + str(item))
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    with os.fdopen(fd,'rb') as source:
        info=os.fstat(source.fileno())
        # RPM may deduplicate identical installed code with hard links. Trust is
        # established by the opened inode and its protected path, not link count.
        # Mutable enrollment records/locks retain their separate single-link checks.
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=owner_uid or info.st_mode & 0o022 or info.st_size>maximum:
            raise ValueError('Unsafe installed file type, ownership, permissions or size: ' + str(path))
        data=source.read(maximum+1)
    if len(data)>maximum:raise ValueError('Installed file exceeds its size bound.')
    return data


def _constant(source,name):
    # Static parsing avoids importing privileged host implementation into the GUI.
    values=[]
    for node in ast.parse(source).body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id==name for t in node.targets):
            values.append(ast.literal_eval(node.value))
    if len(values)!=1 or type(values[0]) is not int:return 0
    return values[0]


def _engine_ready(root, owner_uid):
    from monitorize.remote_login.capability import exact_kms_engine

    engine=root/'usr/libexec/monitorize/sunshine'
    try:
        for item in (engine,*engine.parents):
            if not item.is_relative_to(root):break
            info=item.lstat()
            if info.st_uid!=owner_uid or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
                return False
        return engine.is_file() and exact_kms_engine(engine)
    except (OSError,ValueError):
        return False


def host_readiness(root=Path('/'), *, owner_uid=0, require_live=False, requires_vkms=True) -> dict:
    root=Path(root).absolute()
    protocols={}
    def result(reason,message):
        return dict(available=reason=='ready',reason=reason,message=message,protocols=protocols)
    assets=('usr/libexec/monitorize/remote-login/entry.py','usr/libexec/monitorize/monitorize-system-setup',
            'usr/lib/monitorize-remote-login/monitorize/remote_login/display_managers.py')
    if requires_vkms:
        assets += ('usr/lib/systemd/system/monitorize-vkms-boot-display.service',)
    for name in assets:
        try:
            _read(root/name,root,owner_uid)
        except FileNotFoundError:
            return result('missing_assets', 'Remote-login file is missing: /' + name)
        except (OSError, ValueError) as error:
            return result('invalid_assets', 'Remote-login file could not be validated: /' + name + '. ' + str(error))
    if not requires_vkms:
        supervisor='usr/lib/systemd/system/monitorize-remote-login.service'
        service='usr/lib/monitorize-remote-login/monitorize/remote_login/dbus_service.py'
        try:
            unit=_read(root/supervisor,root,owner_uid)
            protocol=_constant(_read(root/service,root,owner_uid),'COMPOSITOR_DESKTOP_PROTOCOL')
            if protocol != 1:
                raise ValueError('The desktop handoff method is missing.')
            if any(b'monitorize-vkms-boot-display.service' in line for line in unit.splitlines()
                   if line.startswith((b'Requires=',b'Wants=',b'Requisite=',b'BindsTo='))):
                raise ValueError('The supervisor still requires the VKMS unit.')
        except (OSError,ValueError,SyntaxError):
            return result('missing_assets','Install the Monitorize Remote Login supervisor with compositor desktop support.')
        if not _engine_ready(root,owner_uid):
            return result('engine_incompatible','Install the compatible Monitorize Sunshine engine with exact KMS output support.')
        return result('ready','Remote-login host assets for existing-display capture are installed.')
    package=root/'usr/lib/monitorize-vkms/monitorize_vkms'
    if not (package/'helper.py').exists():
        return result('host_missing','Install monitorize-vkms 0.3.0 or newer on the host, then refresh setup.')
    try:
        helper=_read(package/'helper.py',root,owner_uid)
        executable=_read(root/'usr/libexec/monitorize-vkms/monitorize-vkms-helper',root,owner_uid)
        boot=_read(package/'boot_display.py',root,owner_uid)
        version=_read(root/'usr/lib/monitorize-vkms/VERSION',root,owner_uid,128).decode().strip()
        manifest=json.loads(_read(root/'usr/share/monitorize-vkms/capabilities.json',root,owner_uid,4096))
        if helper!=executable:
            raise ValueError('Installed helper copies differ.')
    except (OSError,ValueError):
        return result('host_incomplete','The VKMS host installation is incomplete or mixed. Reinstall or upgrade monitorize-vkms as one complete installation.')
    try:
        if not isinstance(manifest,dict):raise ValueError('Invalid capabilities manifest.')
        if type(manifest.get('schema_version')) is not int or manifest['schema_version']!=1:
            raise ValueError('Unsupported VKMS capabilities manifest schema.')
        if manifest.get('version')!=version:
            raise ValueError('VKMS VERSION and capabilities manifest disagree. Reinstall monitorize-vkms as one complete installation.')
        if not compatible_host_version(version):
            raise ValueError('Installed monitorize-vkms version '+repr(version)+' is unsupported; version 0.3.0 or newer is required.')
        protocols=manifest.get('remote_login_protocols')
        if not isinstance(protocols,dict):raise ValueError('VKMS capabilities manifest is missing remote-login protocols.')
        declared=dict(boot_display=_constant(helper,'BOOT_DISPLAY_PROTOCOL'),
                      greeter_on_demand=_constant(boot,'GREETER_ON_DEMAND_PROTOCOL'),
                      idle_display=_constant(boot,'IDLE_DISPLAY_PROTOCOL'))
        missing=[k for k,v in REQUIRED_PROTOCOLS.items()
                 if type(protocols.get(k)) is not int or protocols[k]!=v or declared[k]!=v]
        if missing:
            raise ValueError('Installed monitorize-vkms lacks protocol v1 for: '+', '.join(missing)+'. Upgrade the host package or source installation.')
    except (ValueError,TypeError,KeyError,SyntaxError) as error:
        protocols={}
        message=str(error) if isinstance(error,ValueError) else 'Invalid VKMS protocol metadata. Reinstall monitorize-vkms as one complete installation.'
        return result('host_incompatible',message)
    if not _engine_ready(root,owner_uid):
        return result('engine_incompatible','Install the compatible Monitorize Sunshine engine with exact KMS output support.')
    if require_live:
        try:
            live=_read(root/'usr/lib/monitorize-remote-login/monitorize/remote_login/live_setup.py',root,owner_uid)
            enrollment=_read(root/'usr/lib/monitorize-remote-login/monitorize/remote_login/enrollment.py',root,owner_uid)
            entry=_read(root/'usr/libexec/monitorize/remote-login/entry.py',root,owner_uid)
            setup=_read(root/'usr/libexec/monitorize/monitorize-system-setup',root,owner_uid)
            if (type(protocols.get('live_enrollment')) is not int or protocols['live_enrollment']!=1
                or _constant(boot,'LIVE_ENROLLMENT_PROTOCOL')!=1 or _constant(live,'LIVE_ENROLLMENT_PROTOCOL')!=1
                or _constant(enrollment,'SETUP_RECOVERY_PROTOCOL')!=1
                or b'setup-enable-live' not in entry or b'enable-live' not in setup):
                raise ValueError('Live enrollment assets do not match.')
        except (OSError,ValueError,SyntaxError,TypeError):
            return result('live_incompatible','Install matching Monitorize and VKMS live-enrollment service updates before enabling remote login without reboot.')
    return result('ready','Remote-login service assets and VKMS host protocols are installed. Display-manager live validation is separate.')
