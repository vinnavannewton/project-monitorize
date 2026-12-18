"""Persistent settings for Monitorize's Sunshine display sessions."""

import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from PyQt6.QtCore import QSettings

from monitorize.config.validation import (
    DEFAULT_PRIMARY_RESOLUTION,
    DEFAULT_SECONDARY_RESOLUTION,
    sanitize_display_type,
    sanitize_fps,
    sanitize_resolution,
)


_NATIVE_CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".config", "monitorize")
_FLATPAK_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME") if os.path.isfile("/.flatpak-info") else None
CONFIG_DIR = (os.path.join(_FLATPAK_CONFIG_HOME, "monitorize")
              if _FLATPAK_CONFIG_HOME else _NATIVE_CONFIG_DIR)
CONFIG_FILE = os.path.join(CONFIG_DIR, "settings.ini")
MAX_PRESETS = 4
PRESET_VERSION = 2
_GPU_PCI_ID = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")


def _normalize_gpu_id(value) -> str:
    value = str(value or "").strip().lower()
    return value if _GPU_PCI_ID.fullmatch(value) else ""


def _import_flatpak_settings():
    if not _FLATPAK_CONFIG_HOME or os.path.lexists(CONFIG_FILE):
        return
    legacy = os.path.join(_NATIVE_CONFIG_DIR, "settings.ini")
    if not os.path.isfile(legacy):
        return
    # Publish a complete private copy without replacing another process's file.
    with tempfile.NamedTemporaryFile(dir=CONFIG_DIR) as pending:
        with open(legacy, "rb") as source:
            shutil.copyfileobj(source, pending)
        pending.flush()
        try:
            os.link(pending.name, CONFIG_FILE)
        except FileExistsError:
            pass


def _get_settings() -> QSettings:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass
    _import_flatpak_settings()
    settings = QSettings(CONFIG_FILE, QSettings.Format.IniFormat)
    if any(key.startswith("General/") for key in settings.allKeys()):
        # INI group casing may return as General in a fresh process, even after
        # writing general. Preserve every key, including newer preferences.
        previous = {key[len('General/'):]: settings.value(key)
                    for key in settings.allKeys() if key.startswith('General/')}
        settings.remove("General")
        for key, value in previous.items():
            settings.setValue('general/' + key, value)
        settings.sync()
    return settings


def _save_group(group: str, values: dict) -> None:
    settings = _get_settings()
    settings.beginGroup(group)
    for key, value in values.items():
        if value is not None:
            settings.setValue(key, value)
    settings.endGroup()
    settings.sync()
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass


def _load_group(group: str, defaults: dict, bool_keys=()) -> dict:
    settings = _get_settings()
    settings.beginGroup(group)
    values = {
        key: settings.value(key, default, type=bool)
        if key in bool_keys
        else settings.value(key, default)
        for key, default in defaults.items()
    }
    settings.endGroup()
    return values


def _startup_boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return ''


def save_startup_feedback(result):
    if result.get('cancelled'):
        return
    boot_id = _startup_boot_id() if result.get('reboot_required') else ''
    _save_group('startup_feedback', {
        'error': '' if result.get('success') else str(result.get('message') or 'Startup setup failed.'),
        'restart_boot_id': boot_id,
    })


def load_startup_feedback():
    values = _load_group('startup_feedback', {'error': '', 'restart_boot_id': ''})
    return {
        'error': values['error'],
        'restart_pending': bool(values['restart_boot_id'] and values['restart_boot_id'] == _startup_boot_id()),
    }


def save_general_settings(*, minimize_to_tray: bool | None = None,
                          system_setup_decided: bool | None = None,
                          streaming_backend: str | None = None,
                          sunshine_web_settings_enabled: bool | None = None,
                          client_listen_on_open: bool | None = None,
                          client_restart_on_crash: bool | None = None,
                          display_behavior: str | None = None,
                          theme_mode: str | None = None,
                          use_system_accent: bool | None = None):
    values = {
        "minimize_to_tray": (
            bool(minimize_to_tray) if minimize_to_tray is not None else None
        ),
        "system_setup_decided": system_setup_decided,
        "use_system_accent": use_system_accent,
        "sunshine_web_settings_enabled": sunshine_web_settings_enabled,
        "client_listen_on_open": client_listen_on_open,
        "client_restart_on_crash": client_restart_on_crash,
    }
    if streaming_backend is not None:
        values["streaming_backend"] = (
            streaming_backend if streaming_backend in ("sunshine", "none") else "sunshine"
        )
    if display_behavior is not None:
        if display_behavior not in ('extend', 'primary', 'virtual_only'):
            raise ValueError('Unsupported display behavior.')
        values['display_behavior'] = display_behavior
    if theme_mode is not None:
        if theme_mode not in ("system", "light", "dark"):
            raise ValueError("Unsupported theme mode.")
        values["theme_mode"] = theme_mode
    _save_group("general", values)


def load_general_settings() -> dict:
    data = _load_group(
        "general",
        {"minimize_to_tray": False, "system_setup_decided": False,
         "sunshine_web_settings_enabled": False,
         "client_listen_on_open": False, "client_restart_on_crash": False,
         "streaming_backend": "sunshine", "display_behavior": "extend", "theme_mode": "system", "use_system_accent": False},
        ("minimize_to_tray", "system_setup_decided", "sunshine_web_settings_enabled",
         "client_listen_on_open", "client_restart_on_crash", "use_system_accent"),
    )
    if data.get("streaming_backend") not in ("sunshine", "none"):
        data["streaming_backend"] = "sunshine"
    if data.get('display_behavior') not in ('extend', 'primary', 'virtual_only'):
        data['display_behavior'] = 'extend'
    if data.get("theme_mode") not in ("system", "light", "dark"):
        data["theme_mode"] = "system"
    return data


def last_update_reminder(product):
    return _load_group("update_reminders", {product: ""})[product]


def save_update_reminder(product, version):
    _save_group("update_reminders", {product: version})


DISPLAY_DEFAULTS = {
    "resolution": "1920x1080",
    "custom_w": "",
    "custom_h": "",
    "fps": "60",
    "custom_fps": "",
    "display_type": "Extend",
    "virtual_display_creator": "native",
    "sunshine_encoder": "Auto",
    "sunshine_gpu": "",
    "sunshine_codec": "Auto",
    "sunshine_capture": "auto",
    "streaming_customized": False,
    "sunshine_native_pen_touch": True,
    "mirror_output": "",
    "enable_audio": False,
    "use_client_display_settings": False,
}


def _normalize_display_settings(data, fallback=DEFAULT_PRIMARY_RESOLUTION):
    data = dict(data)
    data["display_type"] = sanitize_display_type(data.get("display_type"))
    data["virtual_display_creator"] = (
        data.get("virtual_display_creator")
        if data.get("virtual_display_creator") in ("native", "vkms")
        else "native"
    )
    data.pop("vkms_connector", None)
    data["fps"] = str(sanitize_fps(data.get("fps")))
    data["custom_fps"] = (
        str(sanitize_fps(data["custom_fps"])) if data.get("custom_fps") else ""
    )
    if data.get("resolution") == "Custom...":
        width, height = sanitize_resolution(
            f"{data.get('custom_w', '')}x{data.get('custom_h', '')}", fallback
        )
        data["custom_w"], data["custom_h"] = str(width), str(height)
    else:
        width, height = sanitize_resolution(data.get("resolution"), fallback)
        data["resolution"] = f"{width}x{height}"
        data["custom_w"] = data["custom_h"] = ""
    data["sunshine_encoder"] = str(data.get("sunshine_encoder") or "Auto")
    data["sunshine_gpu"] = _normalize_gpu_id(data.get("sunshine_gpu"))
    data["sunshine_codec"] = str(data.get("sunshine_codec") or "Auto")
    data["sunshine_capture"] = _normalize_capture(data.get("sunshine_capture"))
    data["streaming_customized"] = bool(data.get("streaming_customized", False))
    data["sunshine_native_pen_touch"] = bool(
        data.get("sunshine_native_pen_touch", True)
    )
    data["enable_audio"] = bool(data.get("enable_audio", False))
    data["use_client_display_settings"] = bool(data.get("use_client_display_settings", False))
    data["mirror_output"] = str(data.get("mirror_output") or "")
    return data


CAPTURE_MODES = ("auto", "kwin", "portal", "kms", "wlr", "x11", "nvfbc", "pipewire_node")


def _normalize_capture(value):
    value = str(value or "auto").strip().lower()
    return value if value in CAPTURE_MODES else "auto"


def save_display_settings(
    *,
    resolution,
    custom_w="",
    custom_h="",
    fps="60",
    custom_fps="",
    display_type="Extend",
    virtual_display_creator="native",
    sunshine_encoder="Auto",
    sunshine_gpu="",
    sunshine_codec="Auto",
    sunshine_capture="auto",
    streaming_customized=False,
    sunshine_native_pen_touch=True,
    enable_audio=False,
    use_client_display_settings=False,
    mirror_output="",
):
    values = _normalize_display_settings(locals())
    _save_group("display", values)
    settings = _get_settings()
    settings.remove("display/vkms_connector")
    settings.sync()


def load_display_settings() -> dict:
    settings = _get_settings()
    group = "display"
    if not any(key.startswith("display/") for key in settings.allKeys()):
        legacy = _load_group(
            "wifi",
            DISPLAY_DEFAULTS,
            ("sunshine_native_pen_touch", "enable_audio", "use_client_display_settings"),
        )
        values = _normalize_display_settings(legacy)
        _save_group("display", values)
        group = "display"
    return _normalize_display_settings(
        _load_group(
            group,
            DISPLAY_DEFAULTS,
            ("streaming_customized", "sunshine_native_pen_touch", "enable_audio", "use_client_display_settings"),
        )
    )


SECOND_DISPLAY_DEFAULTS = {
    **DISPLAY_DEFAULTS,
    "resolution": "1920x1080",
    "enabled": False,
}


def save_second_display_settings(**values):
    normalized = _normalize_display_settings(values, DEFAULT_SECONDARY_RESOLUTION)
    normalized.pop("display_type", None)
    _save_group("second_display", normalized)


def load_second_display_settings() -> dict:
    values = _load_group(
        "second_display",
        SECOND_DISPLAY_DEFAULTS,
        ("streaming_customized", "sunshine_native_pen_touch", "enable_audio", "enabled", "use_client_display_settings"),
    )
    return _normalize_display_settings(values, DEFAULT_SECONDARY_RESOLUTION)


def _normalize_session(raw: dict, fallback=DEFAULT_PRIMARY_RESOLUTION):
    if not isinstance(raw, dict):
        return None
    width, height = sanitize_resolution(raw.get("resolution", ""), fallback)
    resolution = f"{width}x{height}"
    fps = str(sanitize_fps(raw.get("fps", 60)))
    return {
        "resolution": resolution,
        "fps": fps,
        "display_type": sanitize_display_type(raw.get("display_type", "Extend")),
        "virtual_display_creator": (
            raw.get("virtual_display_creator")
            if raw.get("virtual_display_creator") in ("native", "vkms")
            else "native"
        ),
        "sunshine_encoder": str(raw.get("sunshine_encoder") or "Auto"),
        "sunshine_gpu": _normalize_gpu_id(raw.get("sunshine_gpu")),
        "sunshine_codec": str(raw.get("sunshine_codec") or "Auto"),
        "sunshine_capture": _normalize_capture(raw.get("sunshine_capture")),
        "sunshine_native_pen_touch": bool(
            raw.get("sunshine_native_pen_touch", True)
        ),
        "enable_audio": bool(raw.get("enable_audio", False)),
        "use_client_display_settings": bool(raw.get("use_client_display_settings", False)),
        "mirror_output": str(raw.get("mirror_output") or ""),
    }


def _normalize_preset(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name", "")).strip()[:32]
    if not name:
        return None

    if raw.get("version") == 1:
        if raw.get("mode") != "wifi":
            return None
        current = load_display_settings()
        primary_raw = dict(raw.get("primary") or {})
        primary_raw.update(
            sunshine_encoder=current["sunshine_encoder"],
            sunshine_gpu=current["sunshine_gpu"],
            sunshine_codec=current["sunshine_codec"],
            sunshine_native_pen_touch=current["sunshine_native_pen_touch"],
        )
        old_second = raw.get("third") or {}
        second_raw = dict(old_second)
        second_raw.update(
            sunshine_encoder=current["sunshine_encoder"],
            sunshine_gpu=current["sunshine_gpu"],
            sunshine_codec=current["sunshine_codec"],
            sunshine_native_pen_touch=current["sunshine_native_pen_touch"],
        )
    elif raw.get("version") == PRESET_VERSION:
        primary_raw = raw.get("primary") or {}
        second_raw = raw.get("second") or {}
    else:
        return None

    if not isinstance(second_raw, dict):
        return None

    primary = _normalize_session(primary_raw)
    if primary is None:
        return None
    second = {"enabled": bool(second_raw.get("enabled", False))}
    if second["enabled"]:
        normalized = _normalize_session(second_raw, DEFAULT_SECONDARY_RESOLUTION)
        normalized.pop("display_type", None)
        normalized.pop("virtual_display_creator", None)
        second.update(normalized)
    return {
        "version": PRESET_VERSION,
        "name": name,
        "display_behavior": raw.get('display_behavior') if raw.get('display_behavior') in ('extend', 'primary', 'virtual_only') else 'extend',
        "primary": primary,
        "second": second,
    }


def load_presets() -> list[dict]:
    raw = _get_settings().value("presets/items", "[]")
    try:
        values = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(values, list):
        return []
    presets = []
    migrated = False
    for value in values:
        preset = _normalize_preset(value)
        if preset is not None:
            presets.append(preset)
            migrated = migrated or value.get("version") != PRESET_VERSION
        if len(presets) == MAX_PRESETS:
            break
    if migrated or len(presets) != len(values):
        save_presets(presets)
    return presets


def save_presets(presets: list[dict]) -> None:
    normalized = []
    for value in presets:
        preset = _normalize_preset(value)
        if preset is not None:
            normalized.append(preset)
        if len(normalized) == MAX_PRESETS:
            break
    _save_group("presets", {"items": json.dumps(normalized, separators=(",", ":"))})


def _gnome_virtual_group(_slot: str = "primary") -> str:
    return "gnome_virtual_primary"


def load_gnome_virtual_layout(slot: str = "primary") -> dict:
    data = _load_group(_gnome_virtual_group(slot), {"layout": ""})
    try:
        layout = json.loads(data["layout"]) if data["layout"] else None
    except (TypeError, ValueError, json.JSONDecodeError):
        layout = None
    if isinstance(layout, list):
        layout = {"version": 2, "topologies": {"primary": layout}}
    if not isinstance(layout, dict) or layout.get("version") != 2:
        layout = {"version": 2, "topologies": {}}
    topologies = layout.get("topologies")
    if not isinstance(topologies, dict):
        topologies = {}
    saved = topologies.get(slot)
    return {"logical_monitors": saved if isinstance(saved, list) else None}


def save_gnome_virtual_layout(slot: str, logical_monitors: list) -> None:
    data = _load_group(_gnome_virtual_group(), {"layout": ""})
    try:
        stored = json.loads(data["layout"]) if data["layout"] else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        stored = {}
    if isinstance(stored, list):
        stored = {"version": 2, "topologies": {"primary": stored}}
    if not isinstance(stored, dict) or stored.get("version") != 2:
        stored = {"version": 2, "topologies": {}}
    topologies = stored.setdefault("topologies", {})
    if not isinstance(topologies, dict):
        topologies = stored["topologies"] = {}
    topologies[slot] = logical_monitors
    _save_group(
        _gnome_virtual_group(),
        {"layout": json.dumps(stored, separators=(",", ":"))},
    )


def saved_display_idle_timeout():
    value = _get_settings().value('general/display_idle_timeout_seconds', None)
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = int(value)
        return seconds if 1 <= seconds <= 600 and str(seconds) == str(value) else None
    except (ValueError, TypeError):
        return None


def load_display_idle_timeout():
    saved = saved_display_idle_timeout()
    if saved is not None:
        return saved
    # Preserve an already configured remote timeout when introducing this setting.
    from monitorize.remote_login.settings import read_settings
    try:
        enrolled = read_settings()
        if enrolled.uid == os.getuid():
            return enrolled.display_idle_timeout_seconds
    except ValueError:
        pass
    return 20


def save_display_idle_timeout(seconds):
    from monitorize.remote_login.settings import validate_idle_timeout
    seconds = validate_idle_timeout(seconds)
    settings = _get_settings()
    settings.setValue('general/display_idle_timeout_seconds', seconds)
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise OSError('Could not save the disconnect timer.')
