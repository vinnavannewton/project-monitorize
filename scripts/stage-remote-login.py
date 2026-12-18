#!/usr/bin/env python3
"""Prepare root-installable remote-login assets without modifying the system.

This stages service files only; it never enables the feature or installs anything.
Review and install the staging tree separately, then enroll through Settings.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import shlex
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'linux'))
from monitorize.remote_login.capability import engine_launch_error, exact_kms_engine
from monitorize.platform.remote_login_host import REQUIRED_PROTOCOLS, _constant, compatible_host_version


def prepare(destination,binary,assets,*,vkms_source=None,for_flatpak=False,compositor_only=False,announce=True):
    if os.geteuid()==0:raise ValueError('Stage as your normal user, without sudo.')
    destination=Path(destination).absolute();binary=Path(binary).resolve(strict=True);assets=Path(assets).resolve(strict=True)
    if not exact_kms_engine(binary):raise ValueError('Select the built Monitorize engine with exact KMS output support.')
    if not (assets/'web').is_dir():raise ValueError('Select Sunshine assets containing web/.')
    if compositor_only and vkms_source is not None:
        raise ValueError('A compositor-only bundle cannot include VKMS host files.')
    if for_flatpak:
        if vkms_source is not None:
            raise ValueError('Install monitorize-vkms separately when staging Flatpak Remote Login host support.')
        if not (assets/'web/index.html').is_file():
            raise ValueError('Select the complete native Sunshine web assets.')
        error = engine_launch_error(binary)
        if error:
            raise ValueError(error)
    host=None
    host_version=None
    if vkms_source is not None:
        host=Path(vkms_source).resolve(strict=True)/'monitorize_vkms'
        if not (host/'boot_display.py').is_file() or _constant((host/'helper.py').read_text(),'BOOT_DISPLAY_PROTOCOL')!=1:
            raise ValueError('Select the monitorize-vkms checkout with boot-display protocol v1.')
        if _constant((host/'boot_display.py').read_text(),'GREETER_ON_DEMAND_PROTOCOL')!=1:
            raise ValueError('Select the monitorize-vkms checkout with on-demand greeter protocol v1.')
        if _constant((host/'boot_display.py').read_text(),'IDLE_DISPLAY_PROTOCOL')!=1:
            raise ValueError('Select the monitorize-vkms checkout with idle-display protocol v1.')
        host_version=(host.parent/'VERSION').read_text().strip()
        if not compatible_host_version(host_version):
            raise ValueError('Select monitorize-vkms 0.3.0 or newer.')
    destination.mkdir(mode=0o700)
    try:
        spec=importlib.util.spec_from_file_location('remote_assets',ROOT/'packaging/remote-login/install-assets.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);module.stage(destination)
        engine=destination/'usr/libexec/monitorize/sunshine';engine.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(binary,engine);engine.chmod(0o755)
        target=destination/'usr/share/monitorize/sunshine/assets'
        shutil.copytree(assets,target,symlinks=False)
        if host is not None:
            target=destination/'usr/lib/monitorize-vkms/monitorize_vkms'
            target.mkdir(parents=True)
            for source in host.glob('*.py'):
                if source.is_symlink():raise ValueError('Host Python files must not be symlinks.')
                shutil.copyfile(source,target/source.name)
            (target.parent/'VERSION').write_text(host_version+'\n')
            manifest=destination/'usr/share/monitorize-vkms/capabilities.json'
            manifest.parent.mkdir(parents=True,exist_ok=True)
            protocols=dict(REQUIRED_PROTOCOLS)
            if _constant((host/'boot_display.py').read_text(),'LIVE_ENROLLMENT_PROTOCOL')==1:
                protocols['live_enrollment']=1
            manifest.write_text(json.dumps(dict(schema_version=1,version=host_version,remote_login_protocols=protocols))+'\n')
            # The standalone installer also keeps executable copies here. Update
            # them together so ordinary cleanup cannot bypass boot-lease guards.
            for module,name in (('helper.py','monitorize-vkms-helper'),('dbus_service.py','monitorize-vkms-dbus-service'),('authorization_setup.py','monitorize-vkms-authorization')):
                source=host/module
                if source.is_file():
                    target=destination/'usr/libexec/monitorize-vkms'/name
                    target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,target)
        if host is not None and (host/'authorization.py').is_file():
            for name,relative in (
                ('io.github.vinnavannewton.monitorize-vkms.policy','usr/share/polkit-1/actions'),
                ('io.github.vinnavannewton.MonitorizeVkms1.xml','usr/share/dbus-1/interfaces')):
                target=destination/relative/name;target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(host.parent/'packaging'/name,target)
        helper=destination/'usr/libexec/monitorize/monitorize-system-setup'
        shutil.copyfile(ROOT/'packaging/common/monitorize-system-setup',helper);helper.chmod(0o755)
        policy=destination/'usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy'
        policy.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(ROOT/'packaging/common/io.github.vinnavannewton.monitorize.system-setup.policy',policy)
        for source,relative in (
            ('packaging/fedora/monitorize.xml','usr/lib/firewalld/services/monitorize.xml'),
            ('packaging/deb/common/monitorize.ufw.profile','etc/ufw/applications.d/monitorize')):
            target=destination/relative;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(ROOT/source,target)
        for path in destination.rglob('*'):
            if path.is_dir():path.chmod(0o755)
            elif path not in (engine,helper):
                executable = (path.parent == destination/'usr/libexec/monitorize-vkms'
                              or (path.parent == destination/'usr/libexec/monitorize/remote-login'
                                  and path.name in ('entry.py', 'repair.py')))
                path.chmod(0o755 if executable else 0o644)
    except Exception:
        shutil.rmtree(destination);raise
    if announce:
        print('Prepared service assets:',destination)
        print('No system files, capabilities, services or display settings were changed.')
        if not compositor_only:
            print('Host monitorize-vkms boot-display protocol v1 must be installed before enrollment.')
        print('Before installation: stop streaming and fully quit Monitorize from its tray menu.')
        print('Then run (these commands work from any directory):')
        units=[]
        if any((Path(directory)/'monitorize-vkms.service').is_file() for directory in ('/etc/systemd/system','/usr/lib/systemd/system')):
            units.append('monitorize-vkms.service')
        if any((Path(directory)/'monitorize-remote-login.service').is_file() for directory in ('/etc/systemd/system','/usr/lib/systemd/system')):
            units.insert(0,'monitorize-remote-login.service')
        if units:
            print(shlex.join(['sudo','systemctl','stop',*units]))
        install=['sudo','/usr/bin/python3','-I',str(ROOT/'scripts/install-remote-login-assets.py'),'--stage',str(destination)]
        if compositor_only:
            install.append('--compositor-only')
        print(shlex.join(install))
        if for_flatpak:
            print('After installing host support, open Monitorize with: flatpak run com.vinnavan.monitorize')
    return destination


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',help='New staging directory; default: a unique directory in the system temporary directory.')
    parser.add_argument('--sunshine',default=str(ROOT/'external/sunshine/build/sunshine'))
    parser.add_argument('--assets',default=str(ROOT/'external/sunshine/build/assets'))
    parser.add_argument('--vkms-source',help='Include host Python support only; never rebuilds/replaces the kernel module.')
    parser.add_argument('--for-flatpak',action='store_true',help='Check a native engine for the Flatpak Remote Login host installation.')
    parser.add_argument('--compositor-only',action='store_true',help='Print installation instructions for an existing login-screen display and a compositor-native desktop.')
    args=parser.parse_args()
    # prepare() owns creation and cleanup; a random name avoids reusing an old bundle.
    output=args.output or str(Path(tempfile.gettempdir())/('monitorize-remote-login-'+secrets.token_hex(8)))
    try:prepare(output,args.sunshine,args.assets,vkms_source=args.vkms_source,for_flatpak=args.for_flatpak,compositor_only=args.compositor_only)
    except (ValueError,OSError) as error:parser.exit(1,str(error)+'\n')
