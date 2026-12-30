"""Root-owned, fixed-target recovery primitives. No package installation or shell."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess

PROTOCOL = 1
ASSETS=Path('/usr/share/monitorize/recovery')
TARGETS={'firewalld.xml':Path('/usr/lib/firewalld/services/monitorize.xml'),
         'ufw.profile':Path('/etc/ufw/applications.d/monitorize'),
         'uinput.rules':Path('/usr/lib/udev/rules.d/70-monitorize-uinput.rules'),
         'uinput-access.rules':Path('/usr/lib/udev/rules.d/99-monitorize-input-access.rules')}


def owner(path):
    for executable,args in (('/usr/bin/pacman',['-Qoq','--']),
                            ('/usr/bin/dpkg-query',['-S','--']),
                            ('/usr/bin/rpm',['-qf','--queryformat','%{NAME}','--'])):
        if not Path(executable).is_file():continue
        result=subprocess.run([executable,*args,str(path)],capture_output=True,text=True,timeout=5)
        if result.returncode==0:return result.stdout.strip().split(': ',1)[0]
        if result.returncode!=1:raise ValueError('Could not verify package ownership.')
    return None


def read_safe(path,uid=0,limit=1024*1024):
    path=Path(path)
    for parent in path.parents:
        info=parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode & 0o022:
            raise ValueError('Unsafe installed recovery directory.')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=uid or info.st_nlink!=1 or info.st_mode & 0o022 or info.st_size>limit:
            raise ValueError('Unsafe installed recovery asset.')
        return stream.read(limit+1)


def write_owned(path,data,mode=0o644):
    path=Path(path)
    # Only fixed destinations chosen by the installed caller reach this function.
    missing=[];parent=path.parent
    while not parent.exists():missing.append(parent);parent=parent.parent
    for ancestor in (parent,*parent.parents):
        info=ancestor.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode & 0o022:
            raise ValueError('Unsafe recovery destination directory.')
    for directory in reversed(missing):directory.mkdir(mode=0o755)
    if path.exists() or path.is_symlink():read_safe(path)
    temporary=path.parent/('.monitorize-repair-'+secrets.token_hex(8))
    try:
        fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,mode)
        with os.fdopen(fd,'wb') as stream:
            os.fchmod(stream.fileno(),mode);stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:temporary.unlink(missing_ok=True)


BACKUP_ROOT = Path('/var/lib/monitorize/setup-backups')
# SHA-256 digests of previously shipped Monitorize system templates, allowing
# safe backup-and-upgrade of unowned historical templates without overwriting
# user-customized profiles.
HISTORICAL_HASHES = {
    'firewalld.xml': frozenset({
        '9346f86b15c325863eb759237b35cf7a860f09d4684d7b33983e927210b3a848',
        'ae95770bc1460dc37e5d17e4e18d01987da11e747cc518827482f82ee33e71d5',
        'a657636ca6332ca7bc7d7c349e368891ed54b324393cabca844aac3037f0d534',
        '653cf0cb3f4d7e80d8a0404645de7715d3acaa5f48ba12ac7be970c1b0fc37cd',
        '8426473eb6323e7536a77d4401674ea22a427496a6576fab087b9d335d8b4f08',
        '4cd5bf926da963416f392d3847e4633e40d8a5c1a3130f9a6e1907434f98d1c2',
    }),
    'ufw.profile': frozenset({
        '0b7295ecab888cd71ec5c926b8ef99483d12579016df9203764255de44081d88',
        'e46207d161b3c5d343252bd64d0334fe3c13f2288e3786190935657278f5720a',
    }),
    'uinput.rules': frozenset({
        '3c5def66d8d57a42e0636bf68557b293d3dadd6c208807523ecff5e499422258',
        '3a701a47960a41a6da5e19599f4dfeac7eab35b3ab7a066fa5ec8bce781dbdae',
        'ba7d0d06f03640437addd85065291c79268c70b86ee0d29568d36ec49b35d1d9',
    }),
    'uinput-access.rules': frozenset({
        '4fcc72ac2d12fea6dbffc1074ea8edf1aca58c3d3402c3ad432b3b26853f7c0e',
    }),
}


def restore_asset(name):
    if name not in TARGETS:raise ValueError('Unsupported recovery asset.')
    manifest=json.loads(read_safe(ASSETS/'manifest.json'))
    data=read_safe(ASSETS/name)
    if hashlib.sha256(data).hexdigest()!=manifest.get(name):raise ValueError('Recovery template integrity check failed.')
    target=TARGETS[name]
    if target.exists() or target.is_symlink():
        existing=read_safe(target)
        if existing==data:
            return False
        package=owner(target)
        if package:
            raise ValueError('The Monitorize profile is owned by a package and differs from the template; it was preserved.')
        if hashlib.sha256(existing).hexdigest() not in HISTORICAL_HASHES.get(name, frozenset()):
            raise ValueError('The Monitorize profile was modified. Review the conflicting configuration; it was preserved.')
        write_owned(BACKUP_ROOT/f'{name}-{secrets.token_hex(8)}.bak', existing, 0o600)
        write_owned(target, data)
        return True
    package=owner(target)
    if package and package!=owner(ASSETS/name):
        raise ValueError('Recovery template does not belong to the installed package.')
    write_owned(target,data)
    return True


def _nm_uses_iwd(root=Path('/')):
    """Return True when NetworkManager is explicitly configured with wifi.backend=iwd."""
    candidates = [root / 'etc/NetworkManager/NetworkManager.conf']
    for conf_dir in (root / 'etc/NetworkManager/conf.d', root / 'usr/lib/NetworkManager/conf.d'):
        if conf_dir.is_dir():
            candidates.extend(sorted(conf_dir.glob('*.conf')))
    for path in candidates:
        try:
            if not path.is_file() or path.is_symlink():
                continue
            in_device = False
            for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
                line = raw.strip()
                if not line or line.startswith('#') or line.startswith(';'):
                    continue
                if line.startswith('[') and line.endswith(']'):
                    in_device = line[1:-1].strip().lower() == 'device'
                    continue
                if in_device and '=' in line:
                    key, val = line.split('=', 1)
                    if key.strip().lower() == 'wifi.backend' and val.strip().lower() == 'iwd':
                        return True
        except OSError:
            continue
    return False


def start_networkmanager(run):
    """Start an intended installed manager, never replace active alternative networking."""
    conflicting = ['connman.service', 'wicd.service', 'systemd-networkd.service']
    if not _nm_uses_iwd():
        conflicting.append('iwd.service')
    for unit in conflicting:
        result=subprocess.run(['/usr/bin/systemctl','is-active','--quiet',unit],capture_output=True,timeout=5)
        if result.returncode==0:raise ValueError('Another network service is active. Network configuration was preserved.')
    load=run(['/usr/bin/systemctl','show','NetworkManager.service','--property=LoadState','--value']).strip()
    if load!='loaded':raise ValueError('NetworkManager is not installed. Install the intended network manager first.')
    enabled_proc=subprocess.run(['/usr/bin/systemctl','is-enabled','NetworkManager.service'],capture_output=True,text=True,timeout=5,check=False)
    enabled=enabled_proc.stdout.strip()
    if enabled not in ('enabled','enabled-runtime','static','indirect'):
        raise ValueError('NetworkManager is not the configured network manager. Its enablement was preserved.')
    run(['/usr/bin/systemctl','start','NetworkManager.service'])
    if run(['/usr/bin/systemctl','show','NetworkManager.service','--property=ActiveState','--value']).strip()!='active':
        raise RuntimeError('NetworkManager did not become active.')
    return dict(success=True,message='NetworkManager is available. Refresh and select the saved Wi-Fi profile.')


def recover_host(*, restart_only=False):
    """Use the enrolled maintenance boundary before touching a shared host service."""
    host=Path('/usr/libexec/monitorize-vkms/monitorize-vkms-recovery')
    try:
        if b'PROTOCOL=1' not in read_safe(host):raise ValueError('Unsupported host recovery protocol.')
    except FileNotFoundError:
        return dict(success=False,code='prerequisite_missing',message='The installed VKMS host does not provide recovery protocol 1. Matching host userspace is required.')
    if restart_only and b'RESTART_PROTOCOL=1' not in read_safe(host):
        return dict(success=False,message='Update Monitorize VKMS before using Restart.')
    enrolled=Path('/etc/monitorize/remote-login.json')
    if enrolled.exists():
        entry=Path('/usr/libexec/monitorize/remote-login/entry.py')
        action='setup-restart-host' if restart_only else 'setup-recover-host'
        if action.encode() not in read_safe(entry):
            return dict(success=False,code='prerequisite_missing',message='The installed remote-login service needs matching host recovery support.')
        command=['/usr/bin/python3','-I',str(entry),action]
    else:
        entry=Path('/usr/libexec/monitorize-vkms/monitorize-vkms-recovery')
        read_safe(entry)
        command=['/usr/bin/python3','-I',str(entry),'restart' if restart_only else 'recover']
    result=subprocess.run(command,capture_output=True,text=True,check=False)
    try:value=json.loads(result.stdout)
    except ValueError:return dict(success=False,outcome_unknown=True,message='Host recovery did not report its final state. Refresh before retrying.')
    if not isinstance(value,dict) or type(value.get('success')) is not bool:raise ValueError('Invalid host recovery response.')
    if result.returncode:value['success']=False
    return value
