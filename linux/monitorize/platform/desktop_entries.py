"""Automatic cleanup of stale user source-install .desktop entries when packaged.

When a user migrates from a source install (``./linux/scripts/install.sh``) to a
distribution package (RPM, DEB, Arch, Tumbleweed, or Nix), a leftover
``~/.local/share/applications/monitorize.desktop`` shadows the packaged
``/usr/share/applications/monitorize.desktop`` across XDG desktop environments
because user entries always take priority over system entries.

This module runs only for packaged, non-root, non-Flatpak launches and removes
only user-level entries that clearly belong to an old/broken source checkout,
preserving any intentional user overrides for the packaged ``monitorize``
command. When anything is removed, it refreshes standard XDG and KDE desktop
entry caches so all desktop environments pick up the packaged launcher.
"""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess

from monitorize.platform.utils import PACKAGE_DIR

FLATPAK_INFO = Path("/.flatpak-info")
SYSTEM_APPLICATIONS_DIR = Path("/usr/share/applications")
PACKAGED_PREFIXES = ("/usr/", "/nix/store/")

APP_DESKTOP_FILE = "monitorize.desktop"
HELPER_DESKTOP_FILES = (
    "monitorize-source-kde-virtual-output.desktop",
    "monitorize-kde-virtual-output.desktop",
)
LEGACY_DESKTOP_FILES = (
    "monitorize-udp.desktop",
    "monitorize-udp-kde-virtual-output.desktop",
)


def _resolved_package_dir() -> Path:
    return Path(PACKAGE_DIR).resolve()


def _is_under_prefix(path: Path, prefixes: tuple[str, ...] = PACKAGED_PREFIXES) -> bool:
    text = str(path)
    return any(text.startswith(prefix) for prefix in prefixes)


def _user_applications_dirs(home: Path | None = None, env: dict[str, str] | None = None) -> list[Path]:
    env_map = os.environ if env is None else env
    home_dir = (home or Path.home()).resolve()
    candidates: list[Path] = []
    xdg_data_home = env_map.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        p = Path(xdg_data_home)
        if p.is_absolute():
            candidates.append(p / "applications")
    candidates.append(home_dir / ".local" / "share" / "applications")
    return list(dict.fromkeys(candidates))


def _system_desktop_exists(home: Path | None = None, env: dict[str, str] | None = None) -> bool:
    if (SYSTEM_APPLICATIONS_DIR / APP_DESKTOP_FILE).is_file():
        return True
    env_map = os.environ if env is None else env
    home_dir = (home or Path.home()).resolve()
    xdg_data_dirs = env_map.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    for raw_dir in xdg_data_dirs.split(os.pathsep):
        raw_dir = raw_dir.strip()
        if not raw_dir:
            continue
        base = Path(raw_dir)
        if not base.is_absolute():
            continue
        try:
            resolved = base.resolve()
        except OSError:
            continue
        if resolved == home_dir or home_dir in resolved.parents:
            continue
        if (resolved / "applications" / APP_DESKTOP_FILE).is_file():
            return True
    return False


def is_packaged_user_runtime(
    *,
    package_dir: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True only when running a packaged system install as a non-root user."""
    if os.geteuid() == 0:
        return False
    if FLATPAK_INFO.is_file():
        return False
    pkg_dir = (package_dir or _resolved_package_dir()).resolve()
    if not _is_under_prefix(pkg_dir):
        return False
    return _system_desktop_exists(home=home, env=env)


def _parse_desktop_entry_keys(content: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    in_section = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            if line == "[Desktop Entry]":
                in_section = True
                continue
            if in_section:
                break
            continue
        if not in_section or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key and key not in keys:
            keys[key] = value.strip()
    return keys


def _strip_env_wrapper(tokens: list[str]) -> list[str]:
    """Unwrap leading ``env [OPTION]... [NAME=VALUE]...`` prefixes."""
    if not tokens:
        return []
    first = Path(tokens[0]).name
    if first != "env":
        return tokens
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        if "=" in tok and not tok.startswith("="):
            idx += 1
            continue
        break
    return tokens[idx:]


def _looks_like_venv_path(executable: str) -> bool:
    parts = [part.lower() for part in Path(executable).parts]
    return any(part in ("venv", ".venv") for part in parts)


def _is_source_checkout_path(raw_path: str) -> bool:
    if not raw_path:
        return False
    path = Path(raw_path)
    if not path.is_absolute():
        return False
    if _is_under_prefix(path):
        return False
    if not path.exists():
        return True
    if (path / "monitorize" / "__main__.py").is_file():
        return True
    if (path / "scripts" / "install.sh").is_file():
        return True
    return False


def _is_stale_or_source_desktop_entry(
    path: Path,
    *,
    is_helper: bool = False,
    is_legacy: bool = False,
) -> bool:
    """Return True if *path* is a broken or source-install desktop entry."""
    try:
        st = path.lstat()
    except OSError:
        return False

    if path.is_symlink():
        if not path.exists():
            return True
        try:
            target = path.resolve()
        except OSError:
            return True
        return _looks_like_venv_path(str(target)) or is_legacy

    if not os.path.isfile(path) or st.st_size > 65536:
        return False

    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False

    keys = _parse_desktop_entry_keys(content)
    exec_raw = keys.get("Exec", "")
    try_exec = keys.get("TryExec", "")
    work_dir = keys.get("Path", "")

    if is_legacy:
        if not exec_raw or "monitorize-udp" in exec_raw or "monitorize" in exec_raw:
            return True

    if try_exec:
        try_path = Path(try_exec)
        if try_path.is_absolute() and not try_path.exists():
            return True

    if not exec_raw:
        return True

    try:
        tokens = _strip_env_wrapper(shlex.split(exec_raw))
    except ValueError:
        return True

    if not tokens:
        return True

    exe = tokens[0]
    exe_path = Path(exe)
    exe_name = exe_path.name

    # Broken absolute executable path (e.g. deleted repo/venv).
    if exe_path.is_absolute() and not exe_path.exists():
        return True

    if is_helper:
        if exe_path.is_absolute() and _is_under_prefix(exe_path):
            return False
        if exe_name == "monitorize-kde-virtual-output":
            return exe_path.is_absolute() and not _is_under_prefix(exe_path)
        return _looks_like_venv_path(exe)

    # Source-install main launcher created by linux/scripts/install.sh:
    #   Exec="/path/to/repo/linux/venv/bin/python3" -m monitorize
    #   Path=/path/to/repo/linux
    if _looks_like_venv_path(exe):
        return True

    is_python_module_launch = (
        exe_name.startswith("python")
        and len(tokens) >= 3
        and tokens[1] == "-m"
        and (tokens[2] == "monitorize" or tokens[2].startswith("monitorize."))
    )
    if is_python_module_launch:
        if exe_path.is_absolute() and not _is_under_prefix(exe_path):
            return True
        if _is_source_checkout_path(work_dir):
            return True

    if exe_name == "monitorize" and exe_path.is_absolute() and not _is_under_prefix(exe_path):
        # e.g. ~/.local/bin/monitorize or custom checkout bin/monitorize
        try:
            resolved_exe = exe_path.resolve()
        except OSError:
            return True
        if not resolved_exe.exists() or _looks_like_venv_path(str(resolved_exe)):
            return True

    if work_dir and _is_source_checkout_path(work_dir):
        return True

    return False


def refresh_desktop_caches(applications_dirs: list[Path]) -> None:
    """Refresh XDG and KDE desktop entry caches across all desktop environments."""
    update_db = shutil.which("update-desktop-database")
    if update_db:
        for app_dir in applications_dirs:
            if not app_dir.is_dir():
                continue
            try:
                subprocess.run(
                    [update_db, str(app_dir)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass

    kbuild = shutil.which("kbuildsycoca6") or shutil.which("kbuildsycoca5")
    if kbuild:
        args = [kbuild, "--noincremental"] if Path(kbuild).name == "kbuildsycoca6" else [kbuild]
        try:
            subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def cleanup_stale_source_desktop_entries(
    *,
    package_dir: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> list[Path]:
    """Remove stale user source-install .desktop entries when running packaged.

    Returns the list of removed entry paths. Refreshes desktop entry caches only
    when at least one stale entry was removed. Never raises on filesystem or
    cache-refresh errors.
    """
    try:
        if not is_packaged_user_runtime(package_dir=package_dir, home=home, env=env):
            return []
    except OSError:
        return []

    app_dirs = _user_applications_dirs(home=home, env=env)
    removed: list[Path] = []
    touched_dirs: list[Path] = []

    candidates: list[tuple[str, bool, bool]] = [
        (APP_DESKTOP_FILE, False, False),
        *((name, True, False) for name in HELPER_DESKTOP_FILES),
        *((name, False, True) for name in LEGACY_DESKTOP_FILES),
    ]

    for app_dir in app_dirs:
        if not app_dir.is_dir():
            continue
        dir_changed = False
        for filename, is_helper, is_legacy in candidates:
            entry = app_dir / filename
            if not _is_stale_or_source_desktop_entry(entry, is_helper=is_helper, is_legacy=is_legacy):
                continue
            try:
                entry.unlink()
            except OSError:
                continue
            removed.append(entry)
            dir_changed = True
        if dir_changed:
            touched_dirs.append(app_dir)

    if removed:
        try:
            from monitorize.config import app_log
            app_log.write(
                "DESKTOP",
                "Removed stale source desktop entries: " + ", ".join(str(p) for p in removed),
            )
        except Exception:
            pass
        refresh_desktop_caches(touched_dirs)

    return removed
