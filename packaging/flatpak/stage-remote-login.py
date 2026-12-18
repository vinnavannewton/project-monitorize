"""Bundle an engine and host assets for the Flatpak's authorized setup."""
import argparse
import hashlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stage(repository, app, sdk_libraries):
    assets = app / 'share/monitorize/flatpak-host-setup'
    assets.mkdir(parents=True, exist_ok=True)
    deployer = load(repository / 'scripts/install-remote-login-assets.py')
    native = load(repository / 'packaging/remote-login/install-assets.py')
    with tempfile.TemporaryDirectory() as temporary:
        payload = Path(temporary)
        native.stage(payload, repository=repository)
        for source, relative in (
            ('packaging/common/monitorize-system-setup', 'usr/libexec/monitorize/monitorize-system-setup'),
            ('packaging/common/io.github.vinnavannewton.monitorize.system-setup.policy',
             'usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize.system-setup.policy'),
            ('packaging/fedora/monitorize.xml', 'usr/lib/firewalld/services/monitorize.xml'),
            ('packaging/deb/common/monitorize.ufw.profile', 'etc/ufw/applications.d/monitorize'),
        ):
            target = payload / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repository / source, target)

        library = payload / deployer.ENGINE_LIBRARIES
        library.mkdir(parents=True, exist_ok=True)
        for component in ('log', 'program_options', 'filesystem', 'thread', 'date_time',
                          'container', 'chrono', 'atomic'):
            matches = list((app / 'lib').glob(f'libboost_{component}.so.*'))
            if len(matches) != 1:
                raise ValueError(f'Expected one version of the Boost {component} library.')
            shutil.copyfile(matches[0], library / matches[0].name)
        for location, names in ((app / 'lib', ('libminiupnpc.so.21',)),
                                (sdk_libraries, ('libssl.so.3', 'libcrypto.so.3'))):
            for name in names:
                shutil.copyfile(location / name, library / name)

        engine = payload / deployer.ENGINE
        shutil.copyfile(app / 'bin/sunshine', engine)
        # The kernel starts the engine with a file capability. Its private
        # libraries must resolve with the secure loader environment.
        subprocess.run(['patchelf', '--force-rpath', '--set-rpath', '/' + deployer.ENGINE_LIBRARIES,
                        str(engine)], check=True)
        shutil.copytree(app / 'share/sunshine', payload / 'usr/share/monitorize/sunshine/assets')
        deployer.validate_bundle(payload, compositor_only=True)
        # Host Python must import its own D-Bus and GI extensions. Expose
        # only our pure Python code to the unprivileged readiness probe.
        shutil.copytree(payload / 'usr/lib/monitorize-remote-login/monitorize',
                        assets / 'host-python/monitorize', dirs_exist_ok=True)

        archive = assets / 'remote-login.tar.gz'
        with tarfile.open(archive, 'w:gz') as bundle:
            for path in sorted(payload.rglob('*')):
                if path.is_file():
                    relative = path.relative_to(payload).as_posix()
                    if path.is_symlink() or not deployer.allowed(relative):
                        raise ValueError(f'Unexpected Remote Login asset {relative}')
                    bundle.add(path, arcname=relative)
        with archive.open('rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        (assets / 'remote-login.sha256').write_text(digest + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository', type=Path)
    parser.add_argument('app', type=Path)
    parser.add_argument('sdk_libraries', type=Path)
    args = parser.parse_args()
    stage(args.repository, args.app, args.sdk_libraries)
