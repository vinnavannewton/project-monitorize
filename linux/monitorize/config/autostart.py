"""XDG autostart support for the Monitorize desktop app."""

import configparser
from pathlib import Path
import os
import shlex
import shutil
import sys

from monitorize.platform.utils import LINUX_DIR

APP_ID = "monitorize"
FLATPAK_APP_ID = "com.vinnavan.monitorize"
FLATPAK_INFO = Path("/.flatpak-info")
DESKTOP_FILE = f"{APP_ID}.desktop"
START_IN_TRAY_ARG = "--start-in-tray"
TRAY_AGENT_ARG = "--tray-agent"
SYSTEM_APPLICATIONS_DIR = Path("/usr/share/applications")


def _xdg_config_home():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def _xdg_data_home():
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))


def autostart_path():
    if FLATPAK_INFO.is_file():
        host_config = Path(os.environ.get("HOST_XDG_CONFIG_HOME") or Path.home() / ".config")
        return host_config / "autostart" / f"{FLATPAK_APP_ID}.desktop"
    return _xdg_config_home() / "autostart" / DESKTOP_FILE


def installed_desktop_path():
    user_entry = _xdg_data_home() / "applications" / DESKTOP_FILE
    if user_entry.exists():
        return user_entry
    system_entry = SYSTEM_APPLICATIONS_DIR / DESKTOP_FILE
    if system_entry.exists():
        return system_entry
    return user_entry


def _desktop_quote(value):
    value = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def _fallback_entry():
    venv_python = Path(LINUX_DIR) / "venv" / "bin" / "python3"
    python = venv_python if venv_python.exists() else Path(sys.executable)
    return "\n".join((
        "[Desktop Entry]",
        "Type=Application",
        "Name=Monitorize",
        "Comment=Sunshine virtual displays for Moonlight clients",
        f"Exec={_desktop_quote(python)} -m monitorize {TRAY_AGENT_ARG}",
        "Icon=monitorize",
        "Terminal=false",
        "Categories=Utility;System;",
        "StartupNotify=false",
        "StartupWMClass=monitorize",
        "X-GNOME-Autostart-enabled=true",
        f"Path={LINUX_DIR}",
        "",
    ))


def _flatpak_entry():
    info = configparser.ConfigParser(interpolation=None)
    info.read(FLATPAK_INFO, encoding="utf-8")
    branch = info.get("Instance", "branch", fallback="")
    arch = info.get("Instance", "arch", fallback="")
    if not branch or not arch:
        raise ValueError("The current Flatpak branch or architecture could not be identified.")
    return "\n".join((
        "[Desktop Entry]",
        "Type=Application",
        "Name=Monitorize Flatpak",
        f"Exec=/usr/bin/flatpak run --arch={arch} --branch={branch} {FLATPAK_APP_ID} {TRAY_AGENT_ARG}",
        "TryExec=/usr/bin/flatpak",
        f"Icon={FLATPAK_APP_ID}",
        "Terminal=false",
        "StartupNotify=false",
        "X-GNOME-Autostart-enabled=true",
        "",
    ))


def _value_for_key(content, key):
    prefix = f"{key}="
    for line in content.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return None


def _is_true(value):
    return str(value).strip().lower() in ("1", "true", "yes")


def _tray_agent_exec(exec_value):
    exec_value = exec_value.replace(START_IN_TRAY_ARG, "").strip()
    if TRAY_AGENT_ARG in exec_value:
        return exec_value
    return f"{exec_value} {TRAY_AGENT_ARG}".strip()


def is_enabled():
    return status()[0]


def status():
    path = autostart_path()
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, ""
    except (OSError, UnicodeError):
        return False, "Could not read the after-sign-in launcher. Select Start after sign-in to repair it."
    if _is_true(_value_for_key(content, "Hidden")):
        return False, ""
    if str(_value_for_key(content, "X-GNOME-Autostart-enabled")).lower() == "false":
        return False, ""
    try:
        command = shlex.split(_value_for_key(content, "Exec") or "")
        try_exec = _value_for_key(content, "TryExec")
        if FLATPAK_INFO.is_file():
            expected = shlex.split(_value_for_key(_flatpak_entry(), "Exec"))
            valid = command == expected and try_exec in (None, "/usr/bin/flatpak")
        else:
            valid = bool(command and shutil.which(command[0]) and (not try_exec or shutil.which(try_exec))
                         and any(flag in command for flag in (TRAY_AGENT_ARG, START_IN_TRAY_ARG)))
    except (OSError, ValueError, configparser.Error):
        valid = False
    if not valid:
        return False, "The after-sign-in launcher is invalid or points to a different installation. Select Start after sign-in to repair it."
    return True, ""


def _autostart_content(source):
    if "Exec=" not in source:
        return _fallback_entry()

    lines = []
    found_startup_notify = False
    found_gnome_enabled = False
    for line in source.splitlines():
        if line.startswith("Exec="):
            exec_value = line[len("Exec="):].strip()
            lines.append(f"Exec={_tray_agent_exec(exec_value)}")
        elif line.startswith("StartupNotify="):
            lines.append("StartupNotify=false")
            found_startup_notify = True
        elif line.startswith("X-GNOME-Autostart-enabled="):
            lines.append("X-GNOME-Autostart-enabled=true")
            found_gnome_enabled = True
        elif line.startswith("Hidden="):
            continue
        else:
            lines.append(line)

    if not found_startup_notify:
        lines.append("StartupNotify=false")
    if not found_gnome_enabled:
        lines.append("X-GNOME-Autostart-enabled=true")
    return "\n".join(lines).rstrip() + "\n"


def enable():
    if FLATPAK_INFO.is_file():
        content = _flatpak_entry()
    else:
        source_path = installed_desktop_path()
        if source_path.exists():
            source = source_path.read_text(encoding="utf-8")
            content = _autostart_content(source)
        else:
            content = _fallback_entry()

    path = autostart_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def disable():
    try:
        autostart_path().unlink()
    except FileNotFoundError:
        pass


def set_enabled(enabled):
    try:
        if enabled:
            enable()
            ready, message = status()
            if not ready:
                return message or "Could not verify the after-sign-in launcher."
        else:
            disable()
    except (OSError, ValueError, configparser.Error) as exc:
        return f"Could not update startup setting: {exc}"
    return ""
