"""Out-of-process VKMS health and user-owned source update adapter."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import time

_ARCH_IDS = frozenset({'arch', 'cachyos', 'endeavouros', 'manjaro', 'garuda', 'omarchy'})
_FEDORA_IDS = frozenset({'fedora', 'rhel', 'centos', 'rocky', 'almalinux', 'nobara', 'bazzite'})
_SUSE_IDS = frozenset({'opensuse', 'opensuse-tumbleweed', 'opensuse-leap', 'opensuse-slowroll', 'sles', 'suse'})
_DEBIAN_IDS = frozenset({'debian', 'ubuntu', 'linuxmint', 'pop', 'neon', 'elementary', 'zorin'})
_CACHYOS_SUBFLAVORS = {
    '': 'linux-cachyos-headers',
    'lto': 'linux-cachyos-lto-headers',
    'gcc': 'linux-cachyos-gcc-headers',
    'rt-bore': 'linux-cachyos-rt-bore-headers',
    'rt-bore-lto': 'linux-cachyos-rt-bore-lto-headers',
    'hardened': 'linux-cachyos-hardened-headers',
    'hardened-lto': 'linux-cachyos-hardened-lto-headers',
    'deckify': 'linux-cachyos-deckify-headers',
    'deckify-lto': 'linux-cachyos-deckify-lto-headers',
    'server': 'linux-cachyos-server-headers',
    'server-lto': 'linux-cachyos-server-lto-headers',
    'eevdf': 'linux-cachyos-eevdf-headers',
    'eevdf-lto': 'linux-cachyos-eevdf-lto-headers',
    'bore': 'linux-cachyos-bore-headers',
    'bore-lto': 'linux-cachyos-bore-lto-headers',
    'bmq': 'linux-cachyos-bmq-headers',
    'bmq-lto': 'linux-cachyos-bmq-lto-headers',
    'lts': 'linux-cachyos-lts-headers',
    'lts-lto': 'linux-cachyos-lts-lto-headers',
    'rc': 'linux-cachyos-rc-headers',
    'rc-lto': 'linux-cachyos-rc-lto-headers',
}
_ARCH_STOCK_RE = re.compile(r'-arch[0-9]+-[0-9]+$', re.IGNORECASE)
_CACHYOS_RE = re.compile(r'-cachyos(?:-(?P<subflavor>[a-z0-9-]+))?$', re.IGNORECASE)
_DEBIAN_STOCK_RE = re.compile(
    r'(?:-(?:generic|lowlatency|hwe-[0-9.]+|aws|azure|gcp|oem(?:-[0-9.]+)?'
    r'|amd64|arm64|cloud-amd64|cloud-arm64|rt-amd64|rt-arm64|686(?:-pae)?))$',
    re.IGNORECASE,
)
_FEDORA_STOCK_RE = re.compile(r'\.(?:fc|el)[0-9]+(?:\.|$)', re.IGNORECASE)

SOURCE_RECORD = Path('/usr/lib/monitorize-vkms/source-checkout')
VERSION = Path('/usr/lib/monitorize-vkms/VERSION')
REBOOT_RECORD = Path('/var/lib/monitorize-vkms/reboot-required.json')
HOST_ACTIVATION = Path('/usr/share/dbus-1/system-services/io.github.vinnavannewton.MonitorizeVkms1.service')
OFFICIAL_REMOTES = {
    'https://github.com/vinnavannewton/monitorize-vkms',
    'https://github.com/vinnavannewton/monitorize-vkms.git',
    'git@github.com:vinnavannewton/monitorize-vkms.git',
    'ssh://git@github.com/vinnavannewton/monitorize-vkms.git',
}
STATES = {'not_installed', 'working', 'needs_attention', 'restart_required', 'could_not_verify'}
_PACKAGE_MANAGED_NOTICE = (
    "Managed by your system package manager. Use your distribution's package manager "
    "(such as dnf, apt, pacman, or zypper) to update or reinstall Monitorize VKMS."
)


def _is_package_owned(target_path, env=None):
    if not target_path or not os.path.exists(target_path):
        return False
    search_path = (env or {}).get('PATH') or '/usr/sbin:/usr/bin:/sbin:/bin'
    for tool, args in (
        ('rpm', ['rpm', '-qf', '--', str(target_path)]),
        ('dpkg-query', ['dpkg-query', '-S', '--', str(target_path)]),
        ('pacman', ['pacman', '-Qo', '--', str(target_path)]),
    ):
        resolved = shutil.which(tool, path=search_path)
        if not resolved:
            continue
        try:
            res = subprocess.run(
                [resolved, *args[1:]],
                capture_output=True, text=True, check=False, timeout=3, env=env,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def _detect_install_method(executable=None, env=None):
    if SOURCE_RECORD.is_file():
        return 'source'
    target = executable or (str(VERSION) if VERSION.is_file() else '')
    if _is_package_owned(target, env=env):
        return 'package'
    return 'unknown'


def _is_flatpak():
    return os.path.isfile('/.flatpak-info')


def _flatpak_host_prefix():
    spawn = shutil.which('flatpak-spawn')
    if not spawn:
        raise ValueError('flatpak-spawn is not available to access host monitorize-vkms.')
    return [spawn, '--host', '--directory=/']


def _flatpak_host_verify():
    """Run passive host monitorize-vkms verification through flatpak-spawn."""
    installed = None
    try:
        prefix = [*_flatpak_host_prefix(), '/usr/bin/env', '-u', 'PYTHONPATH', '-u', 'PYTHONHOME', '-u', 'VIRTUAL_ENV']
        probe_script = (
            "import json, os, shutil, subprocess\n"
            "from pathlib import Path\n"
            "env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV')}\n"
            "env['PATH'] = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'\n"
            "exe = shutil.which('monitorize-vkms', path='/usr/local/bin:/usr/bin:/bin')\n"
            "version_path = Path('/usr/lib/monitorize-vkms/VERSION')\n"
            "source_record = Path('/usr/lib/monitorize-vkms/source-checkout')\n"
            "reboot_path = Path('/var/lib/monitorize-vkms/reboot-required.json')\n"
            "host_act = Path('/usr/share/dbus-1/system-services/io.github.vinnavannewton.MonitorizeVkms1.service')\n"
            "installed = bool(exe or version_path.parent.exists() or Path('/sys/module/monitorize_vkms').exists())\n"
            "if not installed:\n"
            "    mod = subprocess.run(['modinfo', '-n', 'monitorize_vkms'], capture_output=True, text=True, check=False, timeout=3, env=env)\n"
            "    installed = mod.returncode == 0\n"
            "source_managed = source_record.is_file()\n"
            "package_managed = False\n"
            "if installed and not source_managed:\n"
            "    target = exe or (str(version_path) if version_path.is_file() else '')\n"
            "    if target:\n"
            "        for tool, args in (('rpm', ['rpm', '-qf', '--', target]), ('dpkg-query', ['dpkg-query', '-S', '--', target]), ('pacman', ['pacman', '-Qo', '--', target])):\n"
            "            if shutil.which(tool, path=env['PATH']):\n"
            "                res = subprocess.run(args, capture_output=True, text=True, check=False, timeout=3, env=env)\n"
            "                if res.returncode == 0:\n"
            "                    package_managed = True\n"
            "                    break\n"
            "version = version_path.read_text().strip() if version_path.is_file() else ''\n"
            "reboot = reboot_path.read_text() if reboot_path.is_file() else ''\n"
            "kver = os.uname().release\n"
            "bdir = Path('/lib/modules') / kver / 'build'\n"
            "if not bdir.exists() and (Path('/usr/lib/modules') / kver / 'build').exists():\n"
            "    bdir = Path('/usr/lib/modules') / kver / 'build'\n"
            "mk_ok = (bdir / 'Makefile').is_file()\n"
            "gen_ok = (bdir / 'include/generated/utsrelease.h').is_file() or (bdir / 'include/config/auto.conf').is_file()\n"
            "os_rel = Path('/etc/os-release').read_text(encoding='utf-8', errors='replace') if Path('/etc/os-release').is_file() else ''\n"
            "print(json.dumps({'installed': installed, 'executable': exe or '', 'version': version, 'reboot': reboot, 'host_activation': host_act.is_file(), 'source_managed': source_managed, 'package_managed': package_managed, 'kernel': kver, 'makefile_present': mk_ok, 'headers_present': mk_ok and gen_ok, 'os_release': os_rel}))\n"
        )
        probe = subprocess.run(
            [*prefix, 'python3', '-I', '-c', probe_script],
            capture_output=True, text=True, check=False, timeout=10,
        )
        if probe.returncode != 0:
            raise ValueError(probe.stderr.strip() or probe.stdout.strip() or 'Could not inspect host VKMS state.')
        meta = result_object(probe.stdout)
        installed = bool(meta.get('installed'))
        executable = str(meta.get('executable') or '')
        if not installed:
            return dict(installed=False, state='not_installed', message='Monitorize VKMS not installed', version='')
        if not executable:
            raise ValueError('The VKMS installation is incomplete: its system CLI is missing.')

        completed = subprocess.run(
            [*prefix, executable, 'verify', '--json'],
            capture_output=True, text=True, check=False, timeout=20,
        )
        if completed.returncode == 2 and 'verify' in completed.stderr:
            completed = subprocess.run(
                [*prefix, executable, 'doctor', '--json'],
                capture_output=True, text=True, check=False, timeout=10,
            )
            legacy = result_object(completed.stdout)
            if type(legacy.get('all_passed')) is not bool or not isinstance(legacy.get('checks'), list):
                raise ValueError('The installed VKMS diagnostics returned an unsupported response.')
            checks = [check for check in legacy['checks'] if check.get('name') not in (
                'Desktop compositor detected', 'Create backend is enabled', 'Live removal backend is enabled')]
            service = subprocess.run(
                [*prefix, 'systemctl', 'show', 'monitorize-vkms.service', '--property=ActiveState', '--value'],
                capture_output=True, text=True, check=False, timeout=3,
            )
            module = subprocess.run(
                [*prefix, 'modinfo', '-F', 'vermagic', 'monitorize_vkms'],
                capture_output=True, text=True, check=False, timeout=3,
            )
            service_state = service.stdout.strip()
            ready = service_state == 'active' or (service_state == 'inactive' and bool(meta.get('host_activation')))
            checks.extend([
                dict(name='Host service ready', status='PASS' if ready else 'FAIL', detail=service_state),
                dict(name='Running kernel supported',
                     status='PASS' if module.returncode == 0 and module.stdout.split()[:1] == [os.uname().release] else 'FAIL',
                     detail=module.stdout.strip()),
            ])
            passed = all(check.get('status') == 'PASS' for check in checks)
            value = dict(installed=True, state='working' if passed else 'needs_attention',
                         checks=checks, message='Verified — working' if passed else 'Needs attention')
        else:
            value = result_object(completed.stdout)
            if value.get('schema_version') != 1 or value.get('state') not in STATES:
                raise ValueError('The installed VKMS verifier returned an unsupported response.')
        if value.get('installed') is False and installed:
            raise ValueError('VKMS files exist but the installation is incomplete.')
        value['installed'] = True
        value['version'] = str(meta.get('version') or '') or value.get('version', '')
        if meta.get('reboot'):
            try:
                marker = json.loads(meta['reboot'])
            except (OSError, ValueError):
                marker = None
            if value.get('state') == 'working' and isinstance(marker, dict) and marker.get('boot_id') == Path('/proc/sys/kernel/random/boot_id').read_text().strip():
                value.update(state='restart_required', message='System restart required', reboot_required=True)
        details = [str(value.get('detail', ''))]
        details.extend(f"{check.get('name', '')}: {check.get('detail', '')}" for check in value.get('checks', [])
                       if check.get('status') != 'PASS')
        details.extend(f"Kernel {record.get('kernel', '')}: {record.get('state', '')} — {record.get('detail', '')}"
                       for record in value.get('kernel_builds', []) if isinstance(record, dict))
        value['details'] = '\n'.join(item for item in details if item)
        value['unprepared_kernel_warning'] = _unprepared_kernel_warning(value.get('kernel_builds'))
        header_info = value.get('kernel_headers')
        if not isinstance(header_info, dict):
            header_info = _build_kernel_headers_info(
                str(meta.get('kernel') or os.uname().release),
                makefile_present=bool(meta.get('makefile_present')),
                headers_present=bool(meta.get('headers_present')),
                os_release_text=str(meta.get('os_release') or ''),
                version=value.get('version', ''),
            )
            value['kernel_headers'] = header_info
        value['missing_headers_notice'] = _missing_headers_notice(value, header_info)
        value['secure_boot_notice'] = _secure_boot_notice(
            value, running_kernel=str(meta.get('kernel') or os.uname().release)
        )
        package_managed = bool(meta.get('package_managed')) and not bool(meta.get('source_managed'))
        value['package_managed'] = package_managed
        value['install_method'] = 'source' if meta.get('source_managed') else ('package' if package_managed else 'unknown')
        value['package_managed_notice'] = _PACKAGE_MANAGED_NOTICE if package_managed else ''
        return value
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return dict(installed=installed, state='could_not_verify', message='Could not verify installation',
                    details=str(error), version='')


def _version_sort_key(name):
    parts = re.split(r'([0-9]+)', str(name))
    return tuple((1, int(part)) if part.isdigit() else (0, part) for part in parts if part)


def _parse_distro_family(os_release_text):
    values = {}
    for raw_line in (os_release_text or '').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"').strip("'").lower()
    distro_id = values.get('ID', '')
    id_like = set(values.get('ID_LIKE', '').split())
    tokens = ({distro_id} if distro_id else set()) | id_like
    if distro_id in _ARCH_IDS or tokens & _ARCH_IDS:
        return 'arch'
    if distro_id in _FEDORA_IDS or tokens & _FEDORA_IDS:
        return 'fedora'
    if distro_id.startswith('opensuse') or distro_id in _SUSE_IDS or any(
        token.startswith('opensuse') or token in _SUSE_IDS for token in tokens
    ):
        return 'suse'
    if distro_id in _DEBIAN_IDS or tokens & _DEBIAN_IDS:
        return 'debian'
    return 'unknown'


def _classify_kernel_flavor(kernel, distro_family):
    lower = kernel.lower()
    manjaro = re.fullmatch(r'(\d+)\.(\d+)\.\d+-\d+-manjaro', lower)
    if manjaro and distro_family in ('arch', 'unknown'):
        package = f'linux{manjaro[1]}{manjaro[2]}-headers'
        return ('manjaro', True, package, f'sudo pacman -S --needed {package}')
    cachyos_match = _CACHYOS_RE.search(lower)
    if cachyos_match:
        subflavor = cachyos_match.group('subflavor') or ''
        pkg = _CACHYOS_SUBFLAVORS.get(subflavor)
        if pkg:
            return ('cachyos', True, pkg, f'sudo pacman -S --needed {pkg}')
        return ('custom', False, '', '')
    if lower.endswith('-zen') and distro_family in ('arch', 'unknown'):
        return ('zen', True, 'linux-zen-headers', 'sudo pacman -S --needed linux-zen-headers')
    if lower.endswith('-hardened') and distro_family in ('arch', 'unknown'):
        return ('hardened', True, 'linux-hardened-headers', 'sudo pacman -S --needed linux-hardened-headers')
    if lower.endswith('-rt-lts') and distro_family == 'arch':
        return ('rt-lts', True, 'linux-rt-lts-headers', 'sudo pacman -S --needed linux-rt-lts-headers')
    if lower.endswith('-rt') and distro_family == 'arch':
        return ('rt', True, 'linux-rt-headers', 'sudo pacman -S --needed linux-rt-headers')
    if lower.endswith('-lts') and distro_family in ('arch', 'unknown'):
        return ('lts', True, 'linux-lts-headers', 'sudo pacman -S --needed linux-lts-headers')
    if _ARCH_STOCK_RE.search(lower) and distro_family in ('arch', 'unknown'):
        return ('arch', True, 'linux-headers', 'sudo pacman -S --needed linux-headers')
    if _FEDORA_STOCK_RE.search(kernel) and distro_family in ('fedora', 'unknown'):
        pkg = f'kernel-devel-{kernel}'
        return ('fedora', True, pkg, f'sudo dnf install {shlex.quote(pkg)}')
    if distro_family == 'suse':
        for suffix in ('default', 'longterm', 'vanilla'):
            if lower.endswith(f'-{suffix}'):
                pkg = f'kernel-{suffix}-devel'
                return (f'suse-{suffix}', True, pkg, f'sudo zypper install {pkg}')
    if distro_family == 'debian' and _DEBIAN_STOCK_RE.search(kernel):
        pkg = f'linux-headers-{kernel}'
        flavor = 'ubuntu' if any(tok in lower for tok in ('-generic', '-lowlatency', '-hwe-', '-oem')) else 'debian'
        return (flavor, True, pkg, f'sudo apt install {shlex.quote(pkg)}')
    if distro_family == 'unknown' and ('+deb' in lower or lower.endswith('-generic')):
        pkg = f'linux-headers-{kernel}'
        flavor = 'debian' if '+deb' in lower else 'ubuntu'
        return (flavor, True, pkg, f'sudo apt install {shlex.quote(pkg)}')
    return ('custom', False, '', '')


def _build_kernel_headers_info(kernel, *, makefile_present, headers_present, os_release_text='', version=''):
    status = 'ready' if headers_present else ('incomplete' if makefile_present else 'missing')
    distro_family = _parse_distro_family(os_release_text)
    flavor, recognized, header_package, install_command = _classify_kernel_flavor(kernel, distro_family)
    headers_path = f'/lib/modules/{kernel}/build/Makefile'
    rebuild_command = f'sudo monitorize-vkms rebuild --kernel {shlex.quote(kernel)}'
    if headers_present:
        message = f'Kernel headers found for {kernel} ({headers_path}).'
    elif recognized:
        reason = 'incomplete' if status == 'incomplete' else 'not found'
        message = (
            f'Kernel headers for {kernel} were {reason} ({headers_path}). '
            f'Install matching headers with: {install_command} '
            f'— then rebuild with: {rebuild_command} and reboot.'
        )
    else:
        reason = 'incomplete' if status == 'incomplete' else 'not found'
        message = (
            f'No matching kernel headers were found for custom kernel {kernel} '
            f'({headers_path} is {reason}). '
            f'Install matching headers for your custom kernel, then run DKMS rebuild: '
            f'{rebuild_command} and reboot.'
        )
    return dict(
        kernel=kernel,
        headers_path=headers_path,
        makefile_present=makefile_present,
        headers_present=headers_present,
        status=status,
        distro_family=distro_family,
        flavor=flavor,
        recognized=recognized,
        custom_kernel=not recognized,
        header_package=header_package,
        install_command=install_command,
        rebuild_command=rebuild_command,
        dkms_rebuild_command=rebuild_command,
        message=message,
    )


def detect_running_kernel_headers(kernel=None, *, root=Path('/'), version=''):
    """Inspect /lib/modules/<kernel>/build/Makefile for running-kernel header readiness."""
    target_kernel = kernel or os.uname().release
    root_path = Path(root)
    build_dir = root_path / 'lib/modules' / target_kernel / 'build'
    if not build_dir.exists() and (root_path / 'usr/lib/modules' / target_kernel / 'build').exists():
        build_dir = root_path / 'usr/lib/modules' / target_kernel / 'build'
    makefile_present = (build_dir / 'Makefile').is_file()
    generated_ready = (
        (build_dir / 'include/generated/utsrelease.h').is_file()
        or (build_dir / 'include/config/auto.conf').is_file()
    )
    os_release_path = root_path / 'etc/os-release'
    try:
        os_release_text = os_release_path.read_text(encoding='utf-8', errors='replace') if os_release_path.is_file() else ''
    except OSError:
        os_release_text = ''
    return _build_kernel_headers_info(
        target_kernel,
        makefile_present=makefile_present,
        headers_present=makefile_present and generated_ready,
        os_release_text=os_release_text,
        version=version,
    )


def _missing_headers_notice(value, header_info, running_kernel=None):
    """Return actionable missing-header guidance when running kernel lacks VKMS and headers."""
    explicit = str(value.get('header_warning') or '').strip()
    if explicit:
        return explicit
    running = running_kernel or (header_info.get('kernel') if isinstance(header_info, dict) else None) or os.uname().release
    checks = value.get('checks', [])
    module_check_failed = any(
        isinstance(c, dict)
        and c.get('name') in ('Module installed for running kernel', 'Running kernel supported')
        and c.get('status') != 'PASS'
        for c in checks
    )
    running_waiting_headers = any(
        isinstance(r, dict)
        and str(r.get('kernel') or '').strip() == running
        and str(r.get('state') or '').strip() == 'waiting_headers'
        for r in (value.get('kernel_builds') or [])
    )
    if (module_check_failed or running_waiting_headers) and isinstance(header_info, dict) and not header_info.get('headers_present'):
        return str(header_info.get('message') or '')
    return ''


def _secure_boot_notice(value, running_kernel=None):
    """Surface actionable Secure Boot MOK enrollment notices for the running kernel."""
    if value.get('state') == 'working':
        return ''
    running = running_kernel or (
        value.get('kernel_headers', {}).get('kernel')
        if isinstance(value.get('kernel_headers'), dict) else None
    ) or os.uname().release
    for record in (value.get('kernel_builds') or []):
        if not isinstance(record, dict):
            continue
        if str(record.get('kernel') or '').strip() != running:
            continue
        if str(record.get('state') or '').strip() != 'needs_attention':
            continue
        detail = str(record.get('detail') or '').strip()
        if detail and ('Secure Boot' in detail or 'mokutil' in detail or 'enroll' in detail.lower()):
            return detail
    return ''


def _unprepared_kernel_warning(kernel_builds, running_kernel=None):
    """Warn when a newer installed kernel does not have Monitorize VKMS prepared yet."""
    if not isinstance(kernel_builds, list):
        return ''
    running = running_kernel or os.uname().release
    running_key = _version_sort_key(running)
    unprepared = []
    for record in kernel_builds:
        if not isinstance(record, dict):
            continue
        kernel = str(record.get('kernel') or '').strip()
        state = str(record.get('state') or '').strip()
        if not kernel or kernel == running or state == 'prepared':
            continue
        if _version_sort_key(kernel) > running_key and state in (
            'queued', 'building', 'waiting_headers', 'build_failed', 'needs_attention'
        ):
            unprepared.append((_version_sort_key(kernel), kernel, state, record))
    if not unprepared:
        return ''
    unprepared.sort(reverse=True)
    _, kernel, state, record = unprepared[0]
    if state in ('queued', 'building'):
        return (
            f'Monitorize VKMS is still preparing for newly installed kernel {kernel} ({state}) — '
            'wait before rebooting so remote login and VKMS displays stay available.'
        )
    if state == 'waiting_headers':
        install_cmd = str(record.get('install_command') or '').strip()
        if install_cmd:
            return (
                f'Monitorize VKMS is not ready for newly installed kernel {kernel} ({state}) — '
                f'install matching headers with: {install_cmd}'
            )
        if record.get('custom_kernel'):
            return (
                f'Monitorize VKMS is not ready for newly installed custom kernel {kernel} ({state}) — '
                'install matching headers for your custom kernel and run DKMS rebuild before rebooting.'
            )
    detail = str(record.get('detail') or '').strip()
    if state == 'needs_attention' and ('Secure Boot' in detail or 'mokutil' in detail or 'enroll' in detail.lower()):
        return (
            f'Monitorize VKMS is not ready for newly installed kernel {kernel} ({state}) — {detail}'
        )
    return (
        f'Monitorize VKMS is not ready for newly installed kernel {kernel} ({state}) — '
        'resolve before rebooting so remote login and VKMS displays stay available.'
    )


def result_object(stdout):
    try:
        value = json.loads(stdout.strip())
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    for line in reversed(stdout.splitlines()):
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    raise ValueError('VKMS did not return a valid response.')


def verify():
    """Never use the interactive display/capability APIs for passive checks."""
    installed = None
    try:
        if _is_flatpak():
            return _flatpak_host_verify()
        executable = shutil.which('monitorize-vkms', path='/usr/local/bin:/usr/bin:/bin')
        installed = bool(executable or VERSION.parent.exists()
                         or Path('/sys/module/monitorize_vkms').exists())
        if not installed:
            module = subprocess.run(['modinfo', '-n', 'monitorize_vkms'], capture_output=True,
                                    text=True, check=False, timeout=3)
            installed = module.returncode == 0
        if not installed:
            return dict(installed=False, state='not_installed', message='Monitorize VKMS not installed', version='')
        if not executable:
            raise ValueError('The VKMS installation is incomplete: its system CLI is missing.')
        environment = {key: value for key, value in os.environ.items()
                       if key not in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV')}
        environment['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
        completed = subprocess.run([executable, 'verify', '--json'], capture_output=True,
                                   text=True, check=False, timeout=20, env=environment)
        if completed.returncode == 2 and 'verify' in completed.stderr:
            # Older source installations expose doctor, but not the shared verifier.
            completed = subprocess.run([executable, 'doctor', '--json'], capture_output=True,
                                       text=True, check=False, timeout=10, env=environment)
            legacy = result_object(completed.stdout)
            if type(legacy.get('all_passed')) is not bool or not isinstance(legacy.get('checks'), list):
                raise ValueError('The installed VKMS diagnostics returned an unsupported response.')
            checks = [check for check in legacy['checks'] if check.get('name') not in (
                'Desktop compositor detected', 'Create backend is enabled', 'Live removal backend is enabled')]
            service = subprocess.run(['systemctl', 'show', 'monitorize-vkms.service', '--property=ActiveState', '--value'],
                                     capture_output=True, text=True, check=False, timeout=3, env=environment)
            module = subprocess.run(['modinfo', '-F', 'vermagic', 'monitorize_vkms'],
                                    capture_output=True, text=True, check=False, timeout=3, env=environment)
            service_state = service.stdout.strip()
            ready = service_state == 'active' or (service_state == 'inactive' and HOST_ACTIVATION.is_file())
            checks.extend([
                dict(name='Host service ready', status='PASS' if ready else 'FAIL', detail=service_state),
                dict(name='Running kernel supported', status='PASS' if module.returncode == 0 and module.stdout.split()[:1] == [os.uname().release] else 'FAIL', detail=module.stdout.strip())])
            passed = all(check.get('status') == 'PASS' for check in checks)
            value = dict(installed=True, state='working' if passed else 'needs_attention',
                         checks=checks, message='Verified — working' if passed else 'Needs attention')
        else:
            value = result_object(completed.stdout)
            if value.get('schema_version') != 1 or value.get('state') not in STATES:
                raise ValueError('The installed VKMS verifier returned an unsupported response.')
        # Independent markers win over a stale CLI claiming the component is absent.
        if value.get('installed') is False and installed:
            raise ValueError('VKMS files exist but the installation is incomplete.')
        value['installed'] = True
        value['version'] = VERSION.read_text().strip() if VERSION.is_file() else value.get('version', '')
        if REBOOT_RECORD.is_file():
            try:
                marker = json.loads(REBOOT_RECORD.read_text())
            except (OSError, ValueError):
                marker = None
            if value.get('state') == 'working' and isinstance(marker, dict) and marker.get('boot_id') == Path('/proc/sys/kernel/random/boot_id').read_text().strip():
                value.update(state='restart_required', message='System restart required', reboot_required=True)
        details = [str(value.get('detail', ''))]
        details.extend(f"{check.get('name', '')}: {check.get('detail', '')}" for check in value.get('checks', [])
                       if check.get('status') != 'PASS')
        details.extend(f"Kernel {record.get('kernel', '')}: {record.get('state', '')} — {record.get('detail', '')}"
                       for record in value.get('kernel_builds', []) if isinstance(record, dict))
        value['details'] = '\n'.join(item for item in details if item)
        value['unprepared_kernel_warning'] = _unprepared_kernel_warning(value.get('kernel_builds'))
        header_info = value.get('kernel_headers')
        if not isinstance(header_info, dict):
            header_info = detect_running_kernel_headers(version=value.get('version', ''))
            value['kernel_headers'] = header_info
        value['missing_headers_notice'] = _missing_headers_notice(value, header_info)
        value['secure_boot_notice'] = _secure_boot_notice(value)
        install_method = _detect_install_method(executable, environment)
        package_managed = install_method == 'package'
        value['package_managed'] = package_managed
        value['install_method'] = install_method
        value['package_managed_notice'] = _PACKAGE_MANAGED_NOTICE if package_managed else ''
        return value
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return dict(installed=installed, state='could_not_verify', message='Could not verify installation',
                    details=str(error), version='')


def source_checkout():
    if _is_flatpak():
        prefix = _flatpak_host_prefix()
        reader = (
            "import os, stat, sys\n"
            "from pathlib import Path\n"
            "p = Path(sys.argv[1])\n"
            "uid = int(sys.argv[2])\n"
            "try:\n"
            "    info = p.lstat()\n"
            "except FileNotFoundError:\n"
            "    sys.exit(2)\n"
            "if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode) or info.st_size > 4096:\n"
            "    sys.exit(3)\n"
            "try:\n"
            "    checkout = Path(p.read_text().strip()).resolve(strict=True)\n"
            "except FileNotFoundError:\n"
            "    sys.exit(4)\n"
            "if not checkout.is_dir() or checkout.stat().st_uid != uid:\n"
            "    sys.exit(5)\n"
            "sys.stdout.write(str(checkout))\n"
        )
        res = subprocess.run([*prefix, 'python3', '-I', '-c', reader, str(SOURCE_RECORD), str(os.getuid())],
                             capture_output=True, text=True, check=False, timeout=5)
        if res.returncode == 2:
            raise ValueError('VKMS has no recorded source checkout. Rerun its source installer to record the location.')
        if res.returncode == 3:
            raise ValueError('The recorded VKMS source location is unsafe.')
        if res.returncode == 4:
            raise ValueError('The recorded VKMS checkout is missing or moved. Restore its location before updating.')
        if res.returncode == 5:
            raise ValueError('The recorded VKMS checkout must belong to your user.')
        if res.returncode != 0 or not res.stdout.strip():
            raise ValueError('Could not read the recorded VKMS source location from the host.')
        return Path(res.stdout.strip())
    try:
        info = SOURCE_RECORD.lstat()
    except FileNotFoundError:
        exe = shutil.which('monitorize-vkms', path='/usr/local/bin:/usr/bin:/bin')
        if _is_package_owned(exe or (str(VERSION) if VERSION.is_file() else '')):
            raise ValueError(_PACKAGE_MANAGED_NOTICE) from None
        raise ValueError('VKMS has no recorded source checkout. Rerun its source installer to record the location.') from None
    if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
        raise ValueError('The recorded VKMS source location is unsafe.')
    try:
        checkout = Path(SOURCE_RECORD.read_text().strip()).resolve(strict=True)
    except FileNotFoundError:
        raise ValueError('The recorded VKMS checkout is missing or moved. Restore its location before updating.') from None
    if not checkout.is_dir() or checkout.stat().st_uid != os.getuid():
        raise ValueError('The recorded VKMS checkout must belong to your user.')
    return checkout


def git(checkout, *args, timeout=15):
    if _is_flatpak():
        prefix = _flatpak_host_prefix()
        cmd = [*prefix, '--env=GIT_TERMINAL_PROMPT=0', '--env=GIT_SSH_COMMAND=ssh -oBatchMode=yes',
               'git', '-C', str(checkout), *args]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    else:
        environment = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_SSH_COMMAND': 'ssh -oBatchMode=yes'}
        result = subprocess.run(['git', '-C', str(checkout), *args], capture_output=True,
                                text=True, check=False, timeout=timeout, env=environment)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout or 'Git failed.').strip()[-2048:])
    return result.stdout.strip()


def installed_source_matches(checkout):
    """Check installed files independently of the checkout's current HEAD."""
    if _is_flatpak():
        try:
            prefix = _flatpak_host_prefix()
        except ValueError:
            return False
        checker = (
            "import re, sys\n"
            "from pathlib import Path\n"
            "checkout = Path(sys.argv[1])\n"
            "version_path = Path(sys.argv[2])\n"
            "try:\n"
            "    if version_path.read_bytes() != (checkout / 'VERSION').read_bytes():\n"
            "        sys.exit(1)\n"
            "    version = version_path.read_text().strip()\n"
            "    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+_-]*', version):\n"
            "        sys.exit(1)\n"
            "    staged = Path('/usr/src') / f'monitorize-vkms-{version}'\n"
            "    module_files = [checkout / 'dkms.conf', checkout / 'src/vkms/Makefile',\n"
            "                    checkout / 'scripts/probe-drm-atomic-api.sh']\n"
            "    module_files.extend((checkout / 'src/vkms').glob('*.[ch]'))\n"
            "    if any(source.read_bytes() != (staged / source.relative_to(checkout)).read_bytes()\n"
            "           for source in module_files if source.name != 'vkms_oot_features.h'):\n"
            "        sys.exit(1)\n"
            "    sources = list((checkout / 'monitorize_vkms').glob('*.py'))\n"
            "    ok = bool(sources) and all(\n"
            "        source.read_bytes() == (version_path.parent / 'monitorize_vkms' / source.name).read_bytes()\n"
            "        for source in sources\n"
            "    )\n"
            "    sys.exit(0 if ok else 1)\n"
            "except OSError:\n"
            "    sys.exit(1)\n"
        )
        res = subprocess.run([*prefix, 'python3', '-I', '-c', checker, str(checkout), str(VERSION)],
                             capture_output=True, text=True, check=False, timeout=10)
        return res.returncode == 0
    try:
        if VERSION.read_bytes() != (checkout / 'VERSION').read_bytes():
            return False
        version = VERSION.read_text().strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+_-]*', version):
            return False
        staged = Path('/usr/src') / f'monitorize-vkms-{version}'
        module_files = [checkout / 'dkms.conf', checkout / 'src/vkms/Makefile',
                        checkout / 'scripts/probe-drm-atomic-api.sh']
        module_files.extend((checkout / 'src/vkms').glob('*.[ch]'))
        if any(source.read_bytes() != (staged / source.relative_to(checkout)).read_bytes()
               for source in module_files if source.name != 'vkms_oot_features.h'):
            return False
        sources = list((checkout / 'monitorize_vkms').glob('*.py'))
        return bool(sources) and all(
            source.read_bytes() == (VERSION.parent / 'monitorize_vkms' / source.name).read_bytes()
            for source in sources
        )
    except OSError:
        return False


def _host_file_exists(path):
    if _is_flatpak():
        prefix = _flatpak_host_prefix()
        res = subprocess.run([*prefix, 'test', '-f', str(path)],
                             capture_output=True, text=True, check=False, timeout=5)
        return res.returncode == 0
    return Path(path).is_file()


def prepare_update(log=lambda text: None, *, reinstall=False):
    """Validate source, optionally fetch, before session interruption or root access."""
    if os.geteuid() == 0:
        raise ValueError('Run Monitorize as your normal desktop user.')
    checkout = source_checkout()
    toplevel = git(checkout, 'rev-parse', '--show-toplevel')
    toplevel_matches = (toplevel == str(checkout)) if _is_flatpak() else (Path(toplevel).resolve() == checkout)
    if (not toplevel_matches
            or git(checkout, 'remote', 'get-url', 'origin') not in OFFICIAL_REMOTES
            or git(checkout, 'branch', '--show-current') != 'main'):
        raise ValueError('Update requires the official Monitorize VKMS main checkout.')
    if git(checkout, 'status', '--porcelain', '--untracked-files=normal'):
        raise ValueError('The VKMS checkout has local changes. Save them before updating.')
    previous_revision = git(checkout, 'rev-parse', 'HEAD') if not reinstall else None
    if not reinstall:
        log('Fetching Monitorize VKMS…')
        git(checkout, 'fetch', 'origin', 'main', timeout=120)
        if git(checkout, 'rev-list', '--count', 'FETCH_HEAD..HEAD') != '0':
            raise ValueError('The VKMS checkout has local commits. Resolve them before updating.')
        git(checkout, 'merge', '--ff-only', 'FETCH_HEAD', timeout=30)
    revision = git(checkout, 'rev-parse', 'HEAD')
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('Invalid VKMS source revision.')
    if not _host_file_exists(checkout / 'monitorize_vkms/managed_install.py'):
        raise ValueError('This VKMS source version does not support graphical updates. Update it using its README first.')
    up_to_date = not reinstall and previous_revision == revision and installed_source_matches(checkout)
    if not up_to_date:
        log('Source ready. Preparing installation…')
    return dict(checkout=str(checkout), revision=revision, up_to_date=up_to_date)


def install_update(prepared, log=lambda text: None, *, resume_expired=False):
    """No timeout on authorized installation; the process owns rollback/completion."""
    if _is_flatpak():
        try:
            prefix = _flatpak_host_prefix()
        except ValueError as exc:
            return dict(success=False, message=str(exc))
        check = subprocess.run([*prefix, 'sh', '-c', 'command -v pkexec'],
                               capture_output=True, text=True, check=False, timeout=5)
        if check.returncode != 0 or not check.stdout.strip():
            return dict(success=False, message='Polkit is required on the host for graphical updates.')
        command = [*prefix, 'pkexec', '--disable-internal-agent', '/usr/bin/python3', '-I', '-B',
                   str(Path(prepared['checkout']) / 'monitorize_vkms/managed_install.py'),
                   'resume-expired' if resume_expired else 'install', '--revision', prepared['revision']]
    else:
        pkexec = shutil.which('pkexec')
        if not pkexec:
            return dict(success=False, message='Polkit is required for graphical updates.')
        command = [pkexec, '--disable-internal-agent', '/usr/bin/python3', '-I', '-B',
                   str(Path(prepared['checkout']) / 'monitorize_vkms/managed_install.py'),
                   'resume-expired' if resume_expired else 'install', '--revision', prepared['revision']]
    from monitorize.platform.polkit_agent import agent_missing, start_agent
    for attempt in range(2):
        lines = ''
        started = False
        process = subprocess.Popen(command, cwd=prepared['checkout'], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace')
        for line in process.stdout:
            started = started or 'management_started' in line
            lines = (lines + line)[-65536:]
            try:log(line.rstrip())
            except RuntimeError:pass
        code = process.wait()
        if code == 127 and not started and attempt == 0 and agent_missing(lines) and start_agent():
            time.sleep(.5)
            continue
        if code == 126:
            return dict(success=False, cancelled=True, message='VKMS update cancelled.')
        try:
            value = result_object(lines)
            if type(value.get('success')) is not bool:
                raise ValueError('Missing update result.')
            if code:
                value['success'] = False
            return value
        except ValueError:
            return dict(success=False, outcome_unknown=started or code not in (126, 127),
                        message='VKMS update failed. Review the log before retrying.')
