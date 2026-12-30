"""Sunshine service helper functions.

Detects, launches, and checks the status of the Sunshine GameStream server.
"""

import atexit
import ctypes
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time
import webbrowser
from pathlib import Path

PR_SET_PDEATHSIG = 1
_SUNSHINE_PROCESS: subprocess.Popen | None = None
_SUNSHINE_PROCESSES: dict[int, subprocess.Popen] = {}
_SUNSHINE_SETTINGS_INSTANCES: set[int] = set()
_SUNSHINE_ENGINE_OWNERS: dict[int, object] = {}
_SUNSHINE_PREVIOUS_LOG_HEADERS: dict[int, str] = {}


def _set_pdeathsig() -> None:
    """Set Linux parent-death signal on the child process to guarantee termination if Monitorize dies."""
    try:
        libc = ctypes.CDLL(None)
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
    except Exception:
        try:
            libc = ctypes.CDLL("libc.so.6")
            libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
        except Exception:
            pass


from monitorize.platform.sunshine_ports import SUNSHINE_BASE_PORT, get_sunshine_port, sunshine_port_conflict

SUNSHINE_HTTPS_PORT = SUNSHINE_BASE_PORT + 1
SUNSHINE_HTTP_PORT = SUNSHINE_BASE_PORT
SUNSHINE_WEB_URL = f"https://localhost:{SUNSHINE_HTTPS_PORT}"
PORTAL_RESTORE_TOKEN_FILES = (
    "portal_token",
    "portal_token_virtual",
    "portal_token_mirror",
    "portal_token_extend",
)
DEFAULT_SUNSHINE_APPS = {
    "apps": [{"image-path": "desktop.png", "name": "Desktop"}],
    "env": {"PATH": "$(PATH):$(HOME)/.local/bin"},
}


def get_sunshine_log_size(instance: int = 1) -> int:
    """Return the current Sunshine log size for reading only new diagnostics."""
    try:
        return os.path.getsize(os.path.join(get_sunshine_config_dir(instance), "sunshine.log"))
    except OSError:
        return 0


def get_sunshine_strict_selection_error(instance: int = 1, offset: int = 0) -> str:
    """Return a Monitorize strict-selection failure written after ``offset``."""
    log_file = os.path.join(get_sunshine_config_dir(instance), "sunshine.log")
    try:
        with open(log_file, "rb") as f:
            if offset > 0 and f.seek(0, os.SEEK_END) >= offset:
                f.seek(offset)
            else:
                f.seek(0)
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if "MONITORIZE_STRICT_" in line:
            return line.strip()
    return ""


def get_sunshine_x11_capture_status(instance: int, output_name: str, offset: int = 0) -> str:
    """Confirm X11 capture, or detect Sunshine's whole-desktop fallback."""
    log_file = os.path.join(get_sunshine_config_dir(instance), "sunshine.log")
    try:
        with open(log_file, "rb") as source:
            source.seek(0, os.SEEK_END)
            size = source.tell()
            source.seek(offset if 0 <= offset <= size else 0)
            lines = source.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return "pending"
    warning = f"Couldn't get info for requested display [{output_name}]"
    matched = f"Streaming display: {output_name} with res "
    if any(warning in line for line in lines):
        return "fallback"
    if any(matched in line for line in lines):
        return "matched"
    return "pending"


def get_sunshine_https_port(instance: int = 1) -> int:
    """Return the HTTPS Web UI port for a given Sunshine instance."""
    return get_sunshine_port(instance) + 1


def get_sunshine_web_url(instance: int = 1) -> str:
    """Return the local HTTPS URL for a given Sunshine instance."""
    return f"https://localhost:{get_sunshine_https_port(instance)}"


def get_sunshine_config_dir(instance: int = 1) -> str:
    """Return the isolated configuration directory for Monitorize's Sunshine engine."""
    override = os.environ.get("SUNSHINE_CONFIG_DIR")
    if override and instance == 1:
        return override
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(config_home, "monitorize", f"sunshine-{instance}")


def get_sunshine_config_path(instance: int = 1) -> str:
    """Return the absolute path to the active isolated sunshine.conf file."""
    return os.path.join(get_sunshine_config_dir(instance), "sunshine.conf")


def reset_sunshine_config(instance: int = 1) -> tuple[bool, str]:
    """Restore a Monitorize instance's initial config and apps, keeping pairing data."""
    path = get_sunshine_config_path(instance)
    directory = os.path.dirname(path)
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    profile_apps = os.path.join(
        config_home, "monitorize", f"sunshine-profile-{instance}", "sunshine", "apps.json"
    )
    files = {
        path: (
            f"sunshine_name = {get_sunshine_device_name(instance)}\n"
            "system_tray = disabled\n"
            f"port = {get_sunshine_port(instance)}\n"
            "origin_web_ui_allowed = lan\n"
        ),
        os.path.join(directory, "apps.json"): json.dumps(DEFAULT_SUNSHINE_APPS, indent=4),
        profile_apps: json.dumps(DEFAULT_SUNSHINE_APPS, indent=4),
    }
    try:
        for target, content in files.items():
            target_dir = os.path.dirname(target)
            os.makedirs(target_dir, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=target_dir, prefix=".monitorize-reset-",
                    delete=False,
                ) as output:
                    temporary = output.name
                    output.write(content)
                os.chmod(temporary, 0o600)
                os.replace(temporary, target)
            finally:
                if temporary is not None and os.path.exists(temporary):
                    os.unlink(temporary)
    except OSError as exc:
        return False, f"Could not reset Sunshine instance {instance}: {exc}"
    return True, f"Sunshine instance {instance} settings reset."


def clear_sunshine_portal_restore_tokens() -> tuple[int, list[str]]:
    """Delete restore tokens belonging to Monitorize-managed Sunshine profiles.

    Both ScreenCast token variants are removed from the current isolated
    instance directories as well as Monitorize's older profile locations.
    Personal Sunshine configuration outside Monitorize is never touched.
    """
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    monitorize_dir = os.path.join(config_home, "monitorize")
    data_dirs = {
        get_sunshine_config_dir(1),
        get_sunshine_config_dir(2),
        os.path.join(monitorize_dir, "sunshine-profile-1", "sunshine"),
        os.path.join(monitorize_dir, "sunshine-profile-2", "sunshine"),
        os.path.join(monitorize_dir, "sunshine"),
    }
    removed = 0
    errors = []
    for data_dir in sorted(data_dirs):
        filenames = set(PORTAL_RESTORE_TOKEN_FILES)
        try:
            for name in os.listdir(data_dir):
                for prefix in ("portal_token_mirror_", "portal_token_extend_"):
                    suffix = name.removeprefix(prefix)
                    if name.startswith(prefix) and suffix and all(c in "0123456789abcdef" for c in suffix):
                        filenames.add(name)
        except OSError:
            pass
        for filename in filenames:
            path = os.path.join(data_dir, filename)
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{path}: {exc}")
    return removed, errors


def is_sunshine_running(instance: int = 1, timeout: float = 0.5) -> bool:
    """Check whether Monitorize's Sunshine instance is currently running."""
    proc = _SUNSHINE_PROCESSES.get(instance)
    if proc is None and instance == 1:
        proc = _SUNSHINE_PROCESS
    if proc is not None and proc.poll() is None:
        return True

    return False


def is_sunshine_settings_instance(instance: int = 1) -> bool:
    """Whether this managed process was started for localhost settings."""
    return instance in _SUNSHINE_SETTINGS_INSTANCES and is_sunshine_running(instance)


def get_sunshine_process(instance: int = 1) -> subprocess.Popen | None:
    """Return the underlying subprocess.Popen for a Sunshine instance if managed by Monitorize."""
    proc = _SUNSHINE_PROCESSES.get(instance)
    if proc is None and instance == 1:
        proc = _SUNSHINE_PROCESS
    return proc


def get_sunshine_exit_code(instance: int = 1) -> int | None:
    """Return the exit code of Sunshine if terminated, or None if still running / not tracked."""
    proc = get_sunshine_process(instance)
    if proc is not None:
        return proc.poll()
    return None


def get_sunshine_last_error(instance: int = 1, max_lines: int = 5) -> str:
    """Read the last Fatal/Error line from sunshine.log for user diagnostics."""
    config_dir = get_sunshine_config_dir(instance)
    log_file = os.path.join(config_dir, "sunshine.log")
    if not os.path.isfile(log_file):
        return ""
    errors = []
    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            for line in reversed(lines[-60:]):
                stripped = line.strip()
                if "Fatal:" in stripped or "Error:" in stripped or "SIGABRT" in stripped:
                    errors.append(sunshine_port_conflict(stripped) or stripped)
                    if len(errors) >= max_lines:
                        break
    except OSError:
        pass
    if errors:
        return " | ".join(reversed(errors))
    return ""


def get_sunshine_startup_status(instance: int = 1) -> tuple[str, str]:
    """Return pending/ready/failed for the latest launch, including capture health.

    Encoder probes can succeed with synthetic frames while PipeWire fails.
    Allow probe retries until initialization finishes; a later streaming state
    clears a previous PipeWire failure. Ignore diagnostics from older launches.
    """
    try:
        with open(os.path.join(get_sunshine_config_dir(instance), "sunshine.log"),
                  encoding="utf-8", errors="replace") as source:
            log = source.read()
    except OSError:
        return "pending", ""
    marker = log.rfind("Info: Sunshine version:")
    if marker < 0:
        return "pending", ""
    line_start = log.rfind("\n", 0, marker) + 1
    header = log[line_start:].splitlines()[0]
    if header == _SUNSHINE_PREVIOUS_LOG_HEADERS.get(instance):
        return "pending", ""
    log = log[marker:]
    initialized = False
    encoder = False
    capture_error = ""
    for line in log.splitlines():
        if "Video failed to find working encoder" in line or "Fatal:" in line:
            return "failed", sunshine_port_conflict(line) or line.strip()
        if "[pipewire]" in line:
            if "PipeWire stream error" in line or "Pipewire Error" in line:
                capture_error = line.strip()
            elif "PipeWire stream state:" in line and "-> streaming" in line:
                capture_error = ""
        if "Found H.264 encoder:" in line:
            encoder = True
        if "Configuration UI available at" in line:
            initialized = True
    if initialized and capture_error:
        return "failed", "Screen capture failed: " + capture_error
    return ("ready", "") if initialized and encoder else ("pending", "")


def check_sunshine_health(instance: int = 1) -> tuple[bool, int | None, str]:
    """Check if Sunshine instance is alive.

    Returns:
        tuple[bool, int | None, str]: (is_alive, exit_code, last_error_message)
    """
    proc = get_sunshine_process(instance)
    if proc is not None:
        code = proc.poll()
        if code is None:
            # Sunshine can keep its configuration UI alive after video startup
            # fails. That process cannot serve Moonlight even though it exists.
            error = get_sunshine_last_error(instance)
            if "Video failed to find working encoder" in error:
                return False, None, error
            state, detail = get_sunshine_startup_status(instance)
            if state == "failed":
                return False, None, detail
            return True, None, ""


        if is_sunshine_running(instance):
            return True, None, ""
        err = get_sunshine_last_error(instance)
        return False, code, err

    if is_sunshine_running(instance):
        return True, None, ""

    return False, None, get_sunshine_last_error(instance)


def _sunshine_bundles():
    """Known Monitorize-owned binary/assets pairs; never consult PATH."""
    if os.path.isfile("/.flatpak-info"):
        return [("/app/bin/sunshine", "/app/share/sunshine")]
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    bundles = [
        (os.path.join(root, "linux/venv/bin/sunshine"),
         os.path.join(root, "linux/venv/share/monitorize/sunshine/assets")),
        (os.path.join(root, "external/sunshine/build/sunshine"),
         os.path.join(root, "external/sunshine/build/assets")),
        ("/usr/libexec/monitorize/sunshine", "/usr/share/monitorize/sunshine/assets"),
    ]
    if os.path.isdir(os.path.join(root, "external/sunshine")):
        bundles.insert(0, (os.path.join(root, "sunshine-build/sunshine"),
                           os.path.join(root, "sunshine-build/assets")))
    explicit = os.environ.get("MONITORIZE_SUNSHINE_BIN", "").strip()
    suffix = "/usr/libexec/monitorize/sunshine"
    if explicit.endswith(suffix) and explicit != suffix:
        prefix = explicit[:-len(suffix)]
        bundles.insert(0, (explicit, prefix + "/usr/share/monitorize/sunshine/assets"))
    nix_bundle = _nix_store_sunshine_bundle(
        explicit, os.environ.get("MONITORIZE_SUNSHINE_ASSETS_DIR", "").strip()
    )
    if nix_bundle:
        bundles.insert(0, nix_bundle)
    if explicit:
        bundles.sort(key=lambda pair: pair[0] != explicit)
    return bundles


def _nix_store_sunshine_bundle(binary: str, assets: str) -> tuple[str, str] | None:
    """Accept only an explicit Sunshine/assets pair in one Nix store output."""
    if not binary or not assets:
        return None
    if os.path.normpath(binary) != binary or os.path.normpath(assets) != assets:
        return None

    binary_path = Path(binary)
    try:
        relative_binary = binary_path.relative_to("/nix/store")
    except ValueError:
        return None
    if (
        len(relative_binary.parts) != 3
        or relative_binary.parts[1:] != ("bin", "sunshine")
    ):
        return None

    package_root = binary_path.parent.parent
    if Path(assets) != package_root / "assets":
        return None
    return binary, assets


def get_sunshine_candidates(instance: int = 1) -> list[list[str]]:
    """Only Monitorize's private copies, never a system/user Sunshine."""
    config = get_sunshine_config_path(instance)
    return [[binary, config] for binary, _ in _sunshine_bundles()
            if os.path.isfile(binary) and os.access(binary, os.X_OK)
            and not os.path.islink(binary)]


def get_sunshine_assets_dir(command: str = "") -> str | None:
    """Use assets paired with the chosen embedded binary, not global overrides."""
    if not command:
        candidates = get_sunshine_candidates()
        command = candidates[0][0] if candidates else ""
    return next((assets for binary, assets in _sunshine_bundles()
                 if binary == command and os.path.isdir(assets)), None)


def sunshine_supports_client_display_protocol(binary: str, marker=b"MONITORIZE_CONTROL_PROTOCOL=1") -> bool:
    """Check the actual candidate before allowing a deferred-display listener."""
    try:
        with open(binary, "rb") as source:
            previous = b""
            while chunk := source.read(1024 * 1024):
                if marker in previous + chunk:
                    return True
                previous = chunk[-len(marker):]
    except OSError:
        pass
    return False


def find_sunshine_command(instance: int = 1) -> list[str] | None:
    """Find the first available command to start Sunshine."""
    candidates = get_sunshine_candidates(instance)
    return candidates[0] if candidates else None


FLATPAK_KMS_BRIDGE_CANDIDATES = (
    "/usr/local/libexec/monitorize/monitorize-kms-bridge",
    "/var/lib/monitorize/bin/monitorize-kms-bridge",
)
FLATPAK_BUNDLED_KMS_BRIDGE_SHA256 = "/app/share/monitorize/flatpak-host-setup/monitorize-kms-bridge.sha256"


def _bundled_flatpak_kms_bridge_sha256() -> str:
    try:
        line = Path(FLATPAK_BUNDLED_KMS_BRIDGE_SHA256).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    token = line.split()[0].lower() if line else ""
    return token if re.fullmatch(r"[0-9a-f]{64}", token) else ""


def get_flatpak_kms_bridge_status() -> dict:
    """Verify the optional host monitorize-kms-bridge helper from inside Flatpak."""
    spawn = shutil.which("flatpak-spawn")
    if not spawn:
        return {
            "binary": "",
            "code": "missing_utility",
            "ready": False,
            "message": "KMS capture in Flatpak requires flatpak-spawn to reach the host KMS bridge.",
        }

    expected_sha = _bundled_flatpak_kms_bridge_sha256()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        return {
            "binary": "",
            "code": "check_failed",
            "ready": False,
            "message": "The Flatpak is missing a valid KMS bridge checksum. Reinstall the package.",
        }
    probe_script = (
        "import ctypes, hashlib, json, os, re, shutil, stat, subprocess, sys\n"
        "from pathlib import Path\n"
        "expected_sha, *candidates = sys.argv[1:]\n"
        "getcap = shutil.which('getcap', path='/usr/sbin:/usr/bin:/sbin:/bin')\n"
        "def session_group_pending(gid):\n"
        "    if gid in (os.getgid(), *os.getgroups()):\n"
        "        return False\n"
        "    try:\n"
        "        import pwd, grp\n"
        "        user = pwd.getpwuid(os.getuid())\n"
        "        group = grp.getgrnam('monitorize-kms')\n"
        "        return gid == group.gr_gid and gid in os.getgrouplist(user.pw_name, user.pw_gid)\n"
        "    except (KeyError, OSError):\n"
        "        return False\n"
        "def check_cap_libcap(raw):\n"
        "    try:\n"
        "        lib = ctypes.CDLL('libcap.so.2', use_errno=True)\n"
        "        lib.cap_get_file.argtypes = [ctypes.c_char_p]\n"
        "        lib.cap_get_file.restype = ctypes.c_void_p\n"
        "        lib.cap_get_flag.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]\n"
        "        lib.cap_free.argtypes = [ctypes.c_void_p]\n"
        "    except OSError:\n"
        "        return None\n"
        "    caps = lib.cap_get_file(os.fsencode(raw))\n"
        "    if not caps:\n"
        "        err = ctypes.get_errno()\n"
        "        return False if err in (0, 61) else None\n"
        "    try:\n"
        "        flag = ctypes.c_int()\n"
        "        if lib.cap_get_flag(caps, 21, 1, ctypes.byref(flag)) != 0:\n"
        "            return False\n"
        "        return flag.value == 1\n"
        "    finally:\n"
        "        lib.cap_free(caps)\n"
        "found = None\n"
        "for raw in candidates:\n"
        "    path = Path(raw)\n"
        "    try:\n"
        "        info = path.lstat()\n"
        "    except OSError:\n"
        "        continue\n"
        "    def trusted(metadata, directory=False):\n"
        "        valid = stat.S_ISDIR if directory else stat.S_ISREG\n"
        "        return valid(metadata.st_mode) and metadata.st_uid == 0 and not metadata.st_mode & 0o022\n"
        "    try:\n"
        "        safe = trusted(info) and not info.st_mode & 0o007 and all(\n"
        "            trusted(parent.lstat(), True) for parent in path.parents)\n"
        "    except OSError:\n"
        "        safe = False\n"
        "    if not safe:\n"
        "        if found is None:\n"
        "            found = {'binary': raw, 'unsafe': True}\n"
        "        continue\n"
        "    executable = os.access(raw, os.X_OK)\n"
        "    sha = ''\n"
        "    if os.access(raw, os.R_OK):\n"
        "        try:\n"
        "            sha = hashlib.sha256(path.read_bytes()).hexdigest()\n"
        "        except OSError:\n"
        "            pass\n"
        "    if not sha:\n"
        "        try:\n"
        "            checksum = Path(raw + '.sha256')\n"
        "            if not trusted(checksum.lstat()):\n"
        "                raise OSError('Unsafe bridge checksum')\n"
        "            line = checksum.read_text(encoding='utf-8').strip()\n"
        "            sha = line.split()[0].lower() if line else ''\n"
        "        except OSError:\n"
        "            pass\n"
        "    cap_ok = False\n"
        "    cap_err = ''\n"
        "    libcap_result = check_cap_libcap(raw)\n"
        "    if libcap_result is not None:\n"
        "        cap_ok = bool(libcap_result)\n"
        "    elif not getcap:\n"
        "        cap_err = 'missing_getcap'\n"
        "    else:\n"
        "        res = subprocess.run([getcap, '--', raw], capture_output=True, text=True, check=False, timeout=3)\n"
        "        if res.returncode != 0:\n"
        "            cap_err = res.stderr.strip() or 'getcap failed'\n"
        "        else:\n"
        "            cap_ok = bool(re.search(r'\\b(?:cap_[a-z0-9_]+,)*cap_sys_admin(?:,cap_[a-z0-9_]+)*=[eip]*p[eip]*\\b', res.stdout.lower()))\n"
        "    runtime_ready = None\n"
        "    if executable and cap_ok and sha == expected_sha:\n"
        "        try:\n"
        "            runtime_ready = subprocess.run([raw, '--check'], stdin=subprocess.DEVNULL,\n"
        "                capture_output=True, timeout=2, check=False).returncode == 0\n"
        "        except (OSError, subprocess.TimeoutExpired):\n"
        "            runtime_ready = False\n"
        "    candidate = {\n"
        "        'binary': raw,\n"
        "        'uid': info.st_uid,\n"
        "        'mode': stat.S_IMODE(info.st_mode),\n"
        "        'executable': executable,\n"
        "        'cap_ok': cap_ok,\n"
        "        'session_group_pending': runtime_ready is False and session_group_pending(info.st_gid),\n"
        "        'runtime_ready': runtime_ready,\n"
        "        'cap_err': cap_err,\n"
        "        'sha256': sha,\n"
        "    }\n"
        "    if runtime_ready:\n"
        "        found = candidate\n"
        "        break\n"
        "    if found is None or found.get('unsafe'):\n"
        "        found = candidate\n"
        "print(json.dumps(found))\n"
    )
    try:
        result = subprocess.run(
            [spawn, "--host", "--directory=/", "/usr/bin/python3", "-I", "-c", probe_script,
             expected_sha, *FLATPAK_KMS_BRIDGE_CANDIDATES],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "binary": "",
            "code": "check_failed",
            "ready": False,
            "message": f"Could not inspect host KMS capture bridge: {exc}",
        }
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "host probe failed"
        return {
            "binary": "",
            "code": "check_failed",
            "ready": False,
            "message": f"Could not inspect host KMS capture bridge: {detail}",
        }
    try:
        info = json.loads(result.stdout.strip() or "null")
    except ValueError:
        return {
            "binary": "",
            "code": "check_failed",
            "ready": False,
            "message": "Host KMS capture bridge probe returned an invalid response.",
        }
    if not isinstance(info, dict):
        return {
            "binary": "",
            "code": "missing_bridge",
            "ready": False,
            "message": "KMS capture in Flatpak requires installing the host monitorize-kms-bridge helper.",
        }
    bridge_path = str(info.get("binary") or "")
    if info.get("unsafe") or info.get("uid") != 0 or (int(info.get("mode", 0)) & 0o027):
        return {
            "binary": bridge_path,
            "code": "unsafe_bridge",
            "ready": False,
            "message": "The host monitorize-kms-bridge helper has unsafe ownership or permissions. Re-authorize KMS bridge setup.",
        }
    if info.get("cap_err") == "missing_getcap":
        return {
            "binary": bridge_path,
            "code": "missing_utility",
            "ready": False,
            "message": "KMS capture requires libcap or the getcap utility on the host to verify monitorize-kms-bridge.",
        }
    if info.get("cap_err"):
        return {
            "binary": bridge_path,
            "code": "check_failed",
            "ready": False,
            "message": f"Could not verify monitorize-kms-bridge capabilities: {info['cap_err']}",
        }
    if not info.get("cap_ok"):
        return {
            "binary": bridge_path,
            "code": "missing_capability",
            "ready": False,
            "message": "The host monitorize-kms-bridge helper lacks cap_sys_admin+p. Re-authorize KMS bridge setup.",
        }
    if info.get("sha256") != expected_sha:
        return {
            "binary": bridge_path,
            "code": "outdated_bridge",
            "ready": False,
            "message": "The host monitorize-kms-bridge helper does not match this Flatpak version. Re-authorize KMS bridge setup to update it.",
        }
    if info.get("executable") is False or info.get("session_group_pending") is True:
        return {
            "binary": bridge_path,
            "code": "logout_required",
            "ready": False,
            "message": "Log out and back in so your session can execute monitorize-kms-bridge (monitorize-kms group membership).",
        }
    if info.get("runtime_ready") is False:
        return {
            "binary": bridge_path,
            "code": "check_failed",
            "ready": False,
            "message": "The host could not start the KMS bridge with its required capability. "
                       "Check the monitorize-kms group and whether the helper filesystem permits file capabilities.",
        }
    return {
        "binary": bridge_path,
        "code": "ready",
        "ready": True,
        "message": f"KMS capture bridge is ready ({bridge_path}).",
    }


def find_flatpak_kms_bridge() -> str | None:
    """Return the verified host monitorize-kms-bridge path when ready inside Flatpak."""
    status = get_flatpak_kms_bridge_status()
    return status["binary"] if status.get("code") == "ready" and status.get("binary") else None


def get_sunshine_kms_setup_error(instance: int = 1) -> str:
    """Explain a missing capability before starting a KMS capture session."""
    status = get_sunshine_kms_setup_status(instance)
    return "" if status.get("code") == "ready" else str(status.get("message") or "")


def get_sunshine_kms_setup_status(instance: int = 1, binary: str | None = None) -> dict:
    """Distinguish missing permission from an unavailable executable or failed check."""
    if binary is None and os.path.isfile("/.flatpak-info"):
        return get_flatpak_kms_bridge_status()
    command = [binary] if binary else find_sunshine_command(instance)
    result_info = {"binary": command[0] if command else "", "code": "ready", "message": ""}
    def failure(code, message):
        return dict(result_info, code=code, message=message)
    if not command:
        return failure("missing_binary", "Monitorize's Sunshine binary is unavailable.")
    getcap = shutil.which("getcap")
    if not getcap:
        return failure("missing_utility", "KMS capture requires the getcap utility to verify Sunshine's capability.")
    try:
        # Audited: use a static argv name while executing the absolute path
        # resolved above. List arguments and `--` keep the Sunshine path literal.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            ["getcap", "--", command[0]], executable=getcap,
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return failure("check_failed", f"Could not verify Sunshine's KMS capability: {exc}")
    if result.returncode != 0:
        return failure("check_failed", "Could not verify Sunshine's KMS capability: " + (result.stderr.strip() or "getcap failed."))
    if not re.search(r"\b(?:cap_[a-z0-9_]+,)*cap_sys_admin(?:,cap_[a-z0-9_]+)*=[eip]*p[eip]*\b", result.stdout.lower()):
        return failure("missing_capability",
            "KMS capture requires cap_sys_admin on Monitorize's Sunshine binary. "
            f"Run: sudo setcap cap_sys_admin+p {shlex.quote(command[0])}"
        )
    return result_info


def get_sunshine_device_name(instance: int = 1) -> str:
    """Return the advertised Sunshine host name formatted as '<Hostname> Monitor <Instance>'."""
    try:
        raw_host = socket.gethostname().strip()
        host = raw_host.split(".")[0] if raw_host else "Monitorize"
    except Exception:
        host = "Monitorize"
    return f"{host} Monitor {instance}"


def ensure_sunshine_tray_disabled(instance: int = 1) -> None:
    """Ensure sunshine.conf has dedicated non-clashing port and permanently disabled tray."""
    config_dir = get_sunshine_config_dir(instance)
    config_path = get_sunshine_config_path(instance)
    base_port = get_sunshine_port(instance)
    name_val = get_sunshine_device_name(instance)
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    profile_parent = os.path.join(config_home, "monitorize", f"sunshine-profile-{instance}")
    profile_sunshine_dir = os.path.join(profile_parent, "sunshine")

    for d in (config_dir, profile_parent, profile_sunshine_dir):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    lines = []
    has_tray = False
    has_port = False
    has_origin = False
    has_name = False
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("system_tray"):
                        lines.append("system_tray = disabled\n")
                        has_tray = True
                    elif stripped.startswith("port"):
                        lines.append(f"port = {base_port}\n")
                        has_port = True
                    elif stripped.startswith("sunshine_name"):
                        lines.append(f"sunshine_name = {name_val}\n")
                        has_name = True
                    elif stripped.startswith("origin_pin_allowed"):
                        continue
                    elif stripped.startswith("origin_web_ui_allowed"):
                        lines.append("origin_web_ui_allowed = lan\n")
                        has_origin = True
                    else:
                        lines.append(line)
        except OSError:
            pass
    if not has_name:
        lines.append(f"sunshine_name = {name_val}\n")
    if not has_tray:
        lines.append("system_tray = disabled\n")
    if not has_port:
        lines.append(f"port = {base_port}\n")
    if not has_origin:
        lines.append("origin_web_ui_allowed = lan\n")
    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError:
        pass


    apps_json_path = os.path.join(config_dir, "apps.json")
    profile_apps_json = os.path.join(profile_sunshine_dir, "apps.json")
    for p in (apps_json_path, profile_apps_json):
        if not os.path.exists(p):
            try:
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(DEFAULT_SUNSHINE_APPS, f, indent=4)
            except OSError:
                pass

    if instance == 1:

        legacy_sunshine_dir = os.path.join(config_home, "monitorize", "sunshine")
        if os.path.isdir(legacy_sunshine_dir):
            for filename in ("sunshine_state.json",):
                src = os.path.join(legacy_sunshine_dir, filename)
                dst = os.path.join(profile_sunshine_dir, filename)
                if os.path.isfile(src) and not os.path.isfile(dst):
                    try:
                        shutil.copy2(src, dst)
                    except OSError:
                        pass
            legacy_creds = os.path.join(legacy_sunshine_dir, "credentials")
            profile_creds = os.path.join(profile_sunshine_dir, "credentials")
            if os.path.isdir(legacy_creds) and not os.path.isdir(profile_creds):
                try:
                    shutil.copytree(legacy_creds, profile_creds, dirs_exist_ok=True)
                except OSError:
                    pass
            elif os.path.isdir(legacy_creds) and os.path.isdir(profile_creds):
                for cert_file in ("cacert.pem", "cakey.pem"):
                    src = os.path.join(legacy_creds, cert_file)
                    dst = os.path.join(profile_creds, cert_file)
                    if os.path.isfile(src) and not os.path.isfile(dst):
                        try:
                            shutil.copy2(src, dst)
                        except OSError:
                            pass


_SUNSHINE_PIPEWIRE_NODES: dict[int, int] = {}
_SUNSHINE_PIPEWIRE_OFFSETS: dict[int, tuple[int, int]] = {}
_SUNSHINE_PIPEWIRE_DIMS: dict[int, tuple[int, int]] = {}


def set_sunshine_pipewire_node(
    node_id: int | str | None,
    instance: int = 1,
    offset_x: int = 0,
    offset_y: int = 0,
    width: int | None = None,
    height: int | None = None,
) -> None:
    """Set the PipeWire stream node id, offset, and dimensions for direct capture."""
    if node_id is not None and str(node_id).isdigit() and int(node_id) > 0:
        _SUNSHINE_PIPEWIRE_NODES[instance] = int(node_id)
        _SUNSHINE_PIPEWIRE_OFFSETS[instance] = (int(offset_x), int(offset_y))
        if width and height:
            _SUNSHINE_PIPEWIRE_DIMS[instance] = (int(width), int(height))
    else:
        _SUNSHINE_PIPEWIRE_NODES.pop(instance, None)
        _SUNSHINE_PIPEWIRE_OFFSETS.pop(instance, None)
        _SUNSHINE_PIPEWIRE_DIMS.pop(instance, None)


def get_sunshine_pipewire_node(instance: int = 1) -> int | None:
    """Return the active PipeWire stream node id for an instance if set."""
    return _SUNSHINE_PIPEWIRE_NODES.get(instance)



def _enrolled_manual_identity(instance):
    if instance != 1:
        return None
    from monitorize.platform import flatpak_remote_login
    from monitorize.platform.remote_login_identity import compositor_desktop_ready, identity_paths
    if flatpak_remote_login.in_flatpak():
        status = flatpak_remote_login.manual_identity_status()
        directory = Path('/var/lib/monitorize/remote-login') / str(os.getuid())
        if status.get('reason') == 'invalid_enrollment' or (status.get('success') is False and directory.exists()):
            raise RuntimeError("Could not verify ownership of the managed Sunshine identity. Check Remote Login status.")
        if status.get('profile_variant') != 'flatpak':
            if status.get('enrollment_enabled'):
                raise RuntimeError("Remote Login is using the native Monitorize installation.")
            return None
        if status.get('enabled'):
            if status.get('desktop_backend') == 'compositor':
                if not compositor_desktop_ready('flatpak'):
                    raise RuntimeError('Waiting for Remote Login to release the login-screen stream.')
            elif not status.get('desktop_fallback_allowed'):
                raise RuntimeError("Remote login owns instance 1. Use the Session page to start or stop it.")
        return identity_paths(directory)
    from monitorize.remote_login.settings import SETTINGS, read_settings
    if not SETTINGS.exists():
        return None
    settings = read_settings()
    if settings.uid != os.getuid():
        return None
    if getattr(settings, 'profile_variant', 'native') != 'native':
        if settings.enabled:
            raise RuntimeError("Remote Login is using the Monitorize Flatpak.")
        return None
    if settings.enabled:
        from monitorize.platform.remote_login_identity import desktop_fallback_allowed
        if getattr(settings, 'desktop_backend', 'vkms') == 'compositor':
            if not compositor_desktop_ready('native'):
                raise RuntimeError('Waiting for Remote Login to release the login-screen stream.')
        elif not desktop_fallback_allowed(settings):
            raise RuntimeError("Remote login owns instance 1. Use the Session page to start or stop it.")
    # Disabling boot access does not resurrect the pre-enrollment pairing copy.
    return identity_paths(settings.directory)


def start_sunshine(
    instance: int = 1,
    pipewire_node: int | str | None = None,
    offset_x: int = 0,
    offset_y: int = 0,
    width: int | None = None,
    height: int | None = None,
    extra_environment: dict[str, str] | None = None,
    settings_only: bool = False,
    managed_identity=None,
) -> tuple[bool, str]:
    """Start a managed engine, optionally restricted to loopback for settings.

    Settings restrictions are process arguments, never saved profile values.
    A normal start replaces a settings instance; opening settings reuses a
    running session without interrupting it.
    """
    global _SUNSHINE_PROCESS, _SUNSHINE_PROCESSES
    if managed_identity is None:
        try:
            managed_identity = _enrolled_manual_identity(instance)
        except (ValueError, RuntimeError) as error:
            return False, str(error)
    if managed_identity is not None and instance != 1:
        return False, "Remote login identity belongs to instance 1 only."
    existing_owner = _SUNSHINE_ENGINE_OWNERS.get(instance)
    if existing_owner is not None and not existing_owner.running:
        existing_owner.reap()
        _SUNSHINE_ENGINE_OWNERS.pop(instance, None)
        existing_owner = None
    if existing_owner is not None and managed_identity is None:
        return False, "Managed identity ownership must be retained until the engine stops."
    if (managed_identity is not None and is_sunshine_running(instance)
            and (existing_owner is None or existing_owner.paths != managed_identity)):
        return False, "Stop the existing engine before changing identity ownership."
    if is_sunshine_running(instance):
        if settings_only:
            # Opening settings must never interrupt an active streaming instance.
            return True, f"Sunshine instance {instance} is already running."
        if instance in _SUNSHINE_SETTINGS_INSTANCES:
            stopped = stop_sunshine(instance, clear_output_name=False)
            if not stopped[0]:
                return stopped
    ensure_sunshine_tray_disabled(instance)
    set_sunshine_pipewire_node(
        pipewire_node,
        instance,
        offset_x=offset_x,
        offset_y=offset_y,
        width=width,
        height=height,
    )

    effective_extra_env = {str(key): str(value) for key, value in (extra_environment or {}).items()}
    if (
        not settings_only
        and os.path.isfile("/.flatpak-info")
        and "MONITORIZE_KMS_BRIDGE_CMD" not in effective_extra_env
        and not os.environ.get("MONITORIZE_KMS_BRIDGE_CMD")
    ):
        saved_capture = str(get_saved_sunshine_config(instance).get("capture", "")).strip().lower()
        if saved_capture == "kms":
            bridge_path = find_flatpak_kms_bridge()
            if bridge_path:
                effective_extra_env["MONITORIZE_KMS_BRIDGE_CMD"] = bridge_path

    if is_sunshine_running(instance):
        target_node = _SUNSHINE_PIPEWIRE_NODES.get(instance)
        running_proc = _SUNSHINE_PROCESSES.get(instance) or (_SUNSHINE_PROCESS if instance == 1 else None)
        needs_restart = False
        if running_proc and running_proc.pid:
            try:
                with open(f"/proc/{running_proc.pid}/environ", "rb") as f:
                    env_data = f.read().split(b"\0")
                requested_node = f"SUNSHINE_PIPEWIRE_NODE={target_node}".encode()
                needs_restart = (
                    requested_node not in env_data
                    if target_node
                    else any(entry.startswith(b"SUNSHINE_PIPEWIRE_NODE=") for entry in env_data)
                )
                requested = {key: os.environ.get(key) for key in (
                    "CUDA_VISIBLE_DEVICES", "MONITORIZE_KMS_BRIDGE_CMD", "MONITORIZE_KMS_BRIDGE_FD",
                )}
                requested.update(effective_extra_env)
                for key, value in requested.items():
                    prefix = f"{key}=".encode()
                    if value is None:
                        needs_restart |= any(entry.startswith(prefix) for entry in env_data)
                    else:
                        needs_restart |= prefix + value.encode() not in env_data
                    if needs_restart:
                        break
            except OSError:
                needs_restart = True
        if needs_restart:
            stopped = stop_sunshine(instance, clear_pipewire_node=False, clear_output_name=False)
            if not stopped[0]:
                return stopped
        else:
            return True, f"Sunshine instance {instance} is already running."

    candidates = get_sunshine_candidates(instance)
    if (effective_extra_env.get("MONITORIZE_CONTROL_SOCKET")
            or effective_extra_env.get("MONITORIZE_REQUIRE_EXACT_OUTPUT") == "1"):
        candidates = [cmd for cmd in candidates if sunshine_supports_client_display_protocol(cmd[0])]
        if not candidates:
            return False, "Rebuild or install Monitorize Sunshine with client display protocol v1."
    if effective_extra_env.get('MONITORIZE_REQUIRE_CODEC_NEGOTIATION') == '1':
        candidates = [cmd for cmd in candidates if sunshine_supports_client_display_protocol(cmd[0], b'MONITORIZE_CODEC_NEGOTIATION=1')]
        if not candidates:
            return False, 'Rebuild or install Monitorize Sunshine with codec negotiation protocol v1.'
    if effective_extra_env.get('MONITORIZE_REQUIRE_LAYOUT_RECOVERY') == '1':
        candidates = [cmd for cmd in candidates if sunshine_supports_client_display_protocol(cmd[0], b'MONITORIZE_LAYOUT_RECOVERY=1')]
        if not candidates:
            return False, 'Rebuild or install Monitorize Sunshine with layout recovery protocol v1.'
    if not candidates:
        return False, "Sunshine not found. Please verify Monitorize Sunshine is built or installed."

    config_dir = get_sunshine_config_dir(instance)
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    profile_parent = os.path.join(config_home, "monitorize", f"sunshine-profile-{instance}")
    try:
        os.makedirs(profile_parent, exist_ok=True)
    except OSError:
        pass
    env = dict(os.environ)
    env.update(effective_extra_env)
    env["SUNSHINE_CONFIG_DIR"] = config_dir
    env["MONITORIZE_DESKTOP_CONFIG_HOME"] = config_home
    env["MONITORIZE_INPUT_INSTANCE"] = str(instance)
    env["XDG_CONFIG_HOME"] = profile_parent

    node = _SUNSHINE_PIPEWIRE_NODES.get(instance)
    if node:
        env["SUNSHINE_PIPEWIRE_NODE"] = str(node)

    offset = _SUNSHINE_PIPEWIRE_OFFSETS.get(instance, (int(offset_x), int(offset_y)))
    env["SUNSHINE_PIPEWIRE_OFFSET_X"] = str(offset[0])
    env["SUNSHINE_PIPEWIRE_OFFSET_Y"] = str(offset[1])

    dims = _SUNSHINE_PIPEWIRE_DIMS.get(instance)
    if dims and dims[0] and dims[1]:
        env["SUNSHINE_PIPEWIRE_WIDTH"] = str(dims[0])
        env["SUNSHINE_PIPEWIRE_HEIGHT"] = str(dims[1])
    elif width and height:
        env["SUNSHINE_PIPEWIRE_WIDTH"] = str(int(width))
        env["SUNSHINE_PIPEWIRE_HEIGHT"] = str(int(height))

    errors = []
    for cmd in candidates:
        if settings_only:
            cmd = [*cmd, "bind_address=127.0.0.1", "address_family=ipv4",
                   "upnp=disabled", "origin_web_ui_allowed=pc",
                   f"port={get_sunshine_port(instance)}"]
        candidate_env = dict(env)
        assets_dir = get_sunshine_assets_dir(cmd[0])
        if assets_dir:
            candidate_env["SUNSHINE_ASSETS_DIR"] = assets_dir
        try:
            try:
                with open(os.path.join(get_sunshine_config_dir(instance), "sunshine.log"),
                          "rb") as source:
                    headers = [line.decode("utf-8", "replace").strip()
                               for line in source if b"Info: Sunshine version:" in line]
                _SUNSHINE_PREVIOUS_LOG_HEADERS[instance] = headers[-1] if headers else ""
            except OSError:
                _SUNSHINE_PREVIOUS_LOG_HEADERS.pop(instance, None)
            if managed_identity is not None:
                from monitorize.remote_login.engine import EngineOwner
                owner = EngineOwner(managed_identity)
                managed_cmd = [*cmd, *(key + "=" + value for key, value in
                                      managed_identity.config_overrides().items())]
                owner.start(managed_cmd, candidate_env)
                proc = owner.process
                _SUNSHINE_ENGINE_OWNERS[instance] = owner
            else:
                proc = subprocess.Popen(
                    cmd,
                    env=candidate_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    preexec_fn=_set_pdeathsig,
                )
            _SUNSHINE_PROCESSES[instance] = proc
            if settings_only:
                _SUNSHINE_SETTINGS_INSTANCES.add(instance)
            else:
                _SUNSHINE_SETTINGS_INSTANCES.discard(instance)
            if instance == 1:
                _SUNSHINE_PROCESS = proc
            time.sleep(0.35)
            exit_code = proc.poll()
            if exit_code is not None:
                owner = _SUNSHINE_ENGINE_OWNERS.pop(instance, None)
                if owner is not None:
                    owner.reap()
                _SUNSHINE_PROCESSES.pop(instance, None)
                _SUNSHINE_SETTINGS_INSTANCES.discard(instance)
                if instance == 1:
                    _SUNSHINE_PROCESS = None
                detail = get_sunshine_last_error(instance)
                suffix = f": {detail}" if detail else ""
                errors.append(f"{cmd[0]} exited with code {exit_code}{suffix}")
                continue
            return True, f"Launched isolated Sunshine instance {instance} ({cmd[0]})."
        except (FileNotFoundError, OSError) as exc:
            errors.append(f"{cmd[0]}: {exc}")

    return False, f"Failed to start Sunshine instance {instance} ({'; '.join(errors)})"


def stop_sunshine(
    instance: int | None = None, clear_pipewire_node: bool = True,
    clear_output_name: bool = True,
) -> tuple[bool, str]:
    """Gracefully stop Monitorize's Sunshine child process without affecting user's personal Sunshine."""
    global _SUNSHINE_PROCESS, _SUNSHINE_PROCESSES
    if instance is not None:
        instances_to_stop = [instance]
    else:
        instances_to_stop = list(_SUNSHINE_PROCESSES.keys())
        if _SUNSHINE_PROCESS is not None and 1 not in instances_to_stop:
            instances_to_stop.append(1)
        if not instances_to_stop:
            instances_to_stop = [1, 2]

    for inst in instances_to_stop:
        owner = _SUNSHINE_ENGINE_OWNERS.get(inst)
        if owner is not None:
            try:
                owner.stop()
            except Exception:
                return False, "Managed Sunshine did not exit; identity ownership is retained."
            _SUNSHINE_ENGINE_OWNERS.pop(inst, None)
        proc = _SUNSHINE_PROCESSES.get(inst)
        if proc is None and inst == 1 and _SUNSHINE_PROCESS is not None:
            proc = _SUNSHINE_PROCESS
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception:
                pass
            if proc.poll() is None:
                return False, "Sunshine did not exit; process ownership is retained. Retry after it stops."
        _SUNSHINE_PROCESSES.pop(inst, None)
        if inst == 1:
            _SUNSHINE_PROCESS = None
        _SUNSHINE_SETTINGS_INSTANCES.discard(inst)
        if clear_pipewire_node:
            set_sunshine_pipewire_node(None, inst)
        if clear_output_name:
            clear_sunshine_output_name(inst)

    if instance is None or instance == 1:
        _SUNSHINE_PROCESS = None

    return True, "Sunshine stopped successfully."


atexit.register(stop_sunshine)


def sunshine_web_ready(instance: int = 1) -> bool:
    """Probe only the local HTTPS interface, independent of capture health."""
    # Sunshine uses a self-signed certificate; this request is loopback-only.
    connection = http.client.HTTPSConnection(
        "127.0.0.1", get_sunshine_https_port(instance), timeout=0.2,
        context=ssl._create_unverified_context(),
    )
    try:
        connection.request("GET", "/config")
        return connection.getresponse().status < 500
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def open_sunshine_dashboard(path_or_instance: str | int = "", path: str = "", instance: int = 1) -> bool:
    """Open Sunshine Web UI in the default browser, auto-starting Sunshine if needed."""
    if isinstance(path_or_instance, int):
        target_instance = path_or_instance
        clean_path = path.strip("/")
    elif isinstance(path_or_instance, str):
        clean_path = path_or_instance.strip("/")
        target_instance = instance
    else:
        target_instance = instance
        clean_path = path.strip("/")

    if not is_sunshine_running(target_instance):
        ok, _ = start_sunshine(target_instance, settings_only=True)
        if not ok:
            return False

    url = get_sunshine_web_url(target_instance)
    if clean_path:
        url = f"{url}/{clean_path}"

    try:
        return webbrowser.open(url)
    except Exception:
        return False


def pair_moonlight_pin(pin: str, name: str = "Monitorize Display", instance: int | None = None) -> tuple[bool, str]:
    """Submit a 4-digit Moonlight pairing PIN to Sunshine's local API.

    Tries the preferred instance first, falling back only when it has no
    pending request. Success requires the final Moonlight handshake result.

    Returns:
        tuple[bool, str]: (success, status_message)
    """
    clean_pin = str(pin or "").strip()
    if not (len(clean_pin) == 4 and clean_pin.isascii() and clean_pin.isdigit()):
        return False, "PIN must be exactly 4 digits."

    import json
    import ssl
    import urllib.request

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    base_payload = {"pin": clean_pin, "name": name}

    if instance is not None and str(instance).isdigit() and int(instance) in (1, 2):
        inst_num = int(instance)
        candidates = [inst_num] + [i for i in (1, 2) if i != inst_num]
    else:
        candidates = [1, 2]

    last_error = ""
    for inst in candidates:
        if not is_sunshine_running(inst):
            continue
        url = get_sunshine_web_url(inst)
        try:
            payload = dict(base_payload)
            pending_request = urllib.request.Request(f"{url}/api/pin", method="GET")
            try:
                with urllib.request.urlopen(pending_request, context=ctx, timeout=5.0) as response:
                    pending_body = json.loads(response.read().decode("utf-8"))
                pending = pending_body.get("pairings")
                if not isinstance(pending, list):
                    return False, "Sunshine returned an invalid pairing response. Try Sunshine settings."
                if not pending:
                    last_error = "No clients are waiting to pair. Request a PIN in Moonlight and try again."
                    continue
                if len(pending) != 1:
                    return False, (
                        f"Several clients are waiting on Display {inst}. "
                        "Open Sunshine settings → PIN and choose the client there."
                    )
                pairing_id = pending[0].get("id") if isinstance(pending[0], dict) else None
                if not (isinstance(pairing_id, str) and len(pairing_id) == 32
                        and all(c in "0123456789abcdefABCDEF" for c in pairing_id)):
                    return False, "Sunshine returned an invalid pairing request. Request a new PIN in Moonlight."
                payload["pairing_id"] = pairing_id
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 405):
                    raise
                exc.close()
                # Keep the existing completed-handshake contract with older
                # Monitorize engines that do not expose pending-request IDs.

            req = urllib.request.Request(
                f"{url}/api/pin",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, context=ctx, timeout=15.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("status") is True:
                    if data.get("pairing_complete") is True:
                        return True, "Paired successfully! Moonlight is now unlocked."
                    return False, "PIN submitted; pairing is not yet confirmed. Check Moonlight."
                last_error = data.get("error") or "Pairing failed. Request a new PIN in Moonlight and try again."
                if data.get("error_code") != "no_pending":
                    return False, last_error
        except urllib.error.HTTPError as exc:
            try:
                err_data = json.loads(exc.read().decode("utf-8"))
                last_error = err_data.get("error", f"Pairing error ({exc.code})")
            except Exception:
                last_error = f"Pairing failed with HTTP error {exc.code}."
            return False, last_error
        except Exception as exc:
            if not last_error:
                last_error = f"Could not connect to Sunshine API: {exc}"
            return False, last_error

    return False, last_error or "Pairing failed. Make sure Moonlight is asking for a PIN."



def sync_sunshine_stream_config(
    output_name: str,
    encoder: str = "Auto",
    codec: str = "Auto",
    native_pen_touch: bool = True,
    instance: int = 1,
    adapter_name: str = "",
    capture: str = "",
) -> tuple[bool, str]:
    """Atomically synchronize all active streaming parameters to sunshine.conf in a single pass."""
    clean_out = str(output_name or "").strip()

    clean_enc = str(encoder or "").strip()
    clean_capture = str(capture or "").strip().lower()
    clean_adapter = str(adapter_name or "").strip()
    mapping = {
        "auto": "",
        "nvidia": "nvenc",
        "nvidia nvenc": "nvenc",
        "nvidia nvenc (nvh264enc)": "nvenc",
        "nvenc": "nvenc",
        "va-api": "vaapi",
        "vaapi": "vaapi",
        "intel/amd va-api (vah264enc)": "vaapi",
        "vulkan": "vulkan",
        "software": "software",
        "software enc": "software",
        "software (cpu)": "software",
        "software (cpu / x264enc)": "software",
    }
    target_encoder = mapping.get(clean_enc.lower(), clean_enc)

    clean_codec = str(codec or "").strip().lower()
    if "h.264" in clean_codec or "avc" in clean_codec or clean_codec == "h264":
        hevc_val, av1_val = 1, 1
    elif "h.265" in clean_codec or "hevc" in clean_codec or clean_codec == "h265":
        hevc_val, av1_val = 2, 1
    elif "av1" in clean_codec:
        hevc_val, av1_val = 1, 2
    else:
        hevc_val, av1_val = 0, 0

    pen_touch_val = "enabled" if native_pen_touch else "disabled"

    config_path = get_sunshine_config_path(instance)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
    except OSError:
        pass

    lines = []
    found_output = False
    found_encoder = False
    found_hevc = False
    found_av1 = False
    found_tray = False
    found_pen_touch = False
    found_capture = False
    found_adapter = False
    prev_output = ""

    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("output_name"):
                        parts = stripped.split("=", 1)
                        if len(parts) == 2:
                            prev_output = parts[1].strip()
                        lines.append(f"output_name = {clean_out}\n")
                        found_output = True
                    elif stripped.startswith("encoder"):
                        lines.append(f"encoder = {target_encoder}\n")
                        found_encoder = True
                    elif stripped.startswith("hevc_mode"):
                        lines.append(f"hevc_mode = {hevc_val}\n")
                        found_hevc = True
                    elif stripped.startswith("av1_mode"):
                        lines.append(f"av1_mode = {av1_val}\n")
                        found_av1 = True
                    elif stripped.startswith("monitorize_mouse_to_touch"):
                        continue
                    elif stripped.startswith("native_pen_touch"):
                        lines.append(f"native_pen_touch = {pen_touch_val}\n")
                        found_pen_touch = True
                    elif stripped.startswith("capture"):
                        lines.append(f"capture = {clean_capture}\n")
                        found_capture = True
                    elif stripped.startswith("adapter_name"):
                        lines.append(f"adapter_name = {clean_adapter}\n")
                        found_adapter = True
                    elif stripped.startswith("system_tray"):
                        lines.append("system_tray = disabled\n")
                        found_tray = True
                    else:
                        lines.append(line)
        except OSError:
            pass

    if not found_output:
        lines.append(f"output_name = {clean_out}\n")
    if not found_encoder:
        lines.append(f"encoder = {target_encoder}\n")
    if not found_hevc:
        lines.append(f"hevc_mode = {hevc_val}\n")
    if not found_av1:
        lines.append(f"av1_mode = {av1_val}\n")
    if not found_pen_touch:
        lines.append(f"native_pen_touch = {pen_touch_val}\n")
    if not found_capture:
        lines.append(f"capture = {clean_capture}\n")
    if not found_adapter:
        lines.append(f"adapter_name = {clean_adapter}\n")
    if not found_tray:
        lines.append("system_tray = disabled\n")

    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as exc:
        return False, f"Could not write sunshine.conf: {exc}"

    if is_sunshine_running(instance):
        if prev_output and clean_out and prev_output != clean_out:
            restart_sunshine(instance)
        else:
            import json
            import ssl
            import urllib.request

            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

            url = get_sunshine_web_url(instance)
            payload = json.dumps({
                "output_name": clean_out,
                "encoder": target_encoder,
                "hevc_mode": hevc_val,
                "av1_mode": av1_val,
                "native_pen_touch": pen_touch_val,
                "capture": clean_capture,
                "adapter_name": clean_adapter,
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{url}/api/config",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, context=ctx, timeout=3.0) as _resp:
                    pass
            except Exception:
                pass

    return True, f"Synchronized Sunshine instance {instance} config"


def set_sunshine_output_name(output_name: str, instance: int = 1) -> tuple[bool, str]:
    """Configure Sunshine to capture a specific virtual display output name."""
    clean_name = str(output_name or "").strip()
    config_path = get_sunshine_config_path(instance)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
    except OSError:
        pass

    lines = []
    found_output = False
    found_tray = False
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("output_name"):
                        lines.append(f"output_name = {clean_name}\n")
                        found_output = True
                    elif stripped.startswith("system_tray"):
                        lines.append("system_tray = disabled\n")
                        found_tray = True
                    else:
                        lines.append(line)
        except OSError:
            pass

    if not found_output:
        lines.append(f"output_name = {clean_name}\n")
    if not found_tray:
        lines.append("system_tray = disabled\n")

    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as exc:
        return False, f"Could not write sunshine.conf: {exc}"

    if is_sunshine_running(instance):
        import json
        import ssl
        import urllib.request

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        url = get_sunshine_web_url(instance)
        payload = json.dumps({"output_name": clean_name}).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/api/config",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3.0) as _resp:
                pass
        except Exception:
            pass

    return True, f"Configured Sunshine instance {instance} output_name = {clean_name}"


def restart_sunshine(instance: int = 1) -> tuple[bool, str]:
    """Request Sunshine to restart its process and stream capture via local REST API."""
    if not is_sunshine_running(instance):
        return start_sunshine(instance)

    import ssl
    import urllib.request

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    url = get_sunshine_web_url(instance)
    req = urllib.request.Request(
        f"{url}/api/restart",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=4.0) as _resp:
            return True, f"Sunshine instance {instance} restarted successfully."
    except Exception as exc:
        return False, f"Could not restart Sunshine instance {instance} via API: {exc}"


def clear_sunshine_output_name(instance: int = 1) -> tuple[bool, str]:
    """Reset Sunshine output_name configuration back to default."""
    return set_sunshine_output_name("", instance=instance)


def set_sunshine_encoder(encoder_name: str, instance: int = 1) -> tuple[bool, str]:
    """Configure Sunshine's forced video encoder option in sunshine.conf and REST API."""
    clean = str(encoder_name or "").strip()
    mapping = {
        "auto": "",
        "nvidia": "nvenc",
        "nvidia nvenc": "nvenc",
        "nvidia nvenc (nvh264enc)": "nvenc",
        "nvenc": "nvenc",
        "va-api": "vaapi",
        "vaapi": "vaapi",
        "intel/amd va-api (vah264enc)": "vaapi",
        "vulkan": "vulkan",
        "software": "software",
        "software enc": "software",
        "software (cpu)": "software",
        "software (cpu / x264enc)": "software",
    }
    target_value = mapping.get(clean.lower(), clean)

    config_path = get_sunshine_config_path(instance)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
    except OSError:
        pass

    lines = []
    found = False
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("encoder"):
                        lines.append(f"encoder = {target_value}\n")
                        found = True
                    else:
                        lines.append(line)
        except OSError:
            pass

    if not found:
        lines.append(f"encoder = {target_value}\n")

    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as exc:
        return False, f"Could not write sunshine.conf: {exc}"

    if is_sunshine_running(instance):
        import json
        import ssl
        import urllib.request

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        url = get_sunshine_web_url(instance)
        payload = json.dumps({"encoder": target_value}).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/api/config",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3.0) as _resp:
                pass
        except Exception:
            pass

    return True, f"Sunshine instance {instance} encoder set to '{target_value or 'auto'}'."


def set_sunshine_codec(codec_name: str, instance: int = 1) -> tuple[bool, str]:
    """Configure Sunshine's forced video codec mode in sunshine.conf and REST API."""
    clean = str(codec_name or "").strip().lower()
    if "h.264" in clean or "avc" in clean or clean == "h264":
        hevc_val, av1_val, label = 1, 1, "H.264 (AVC)"
    elif "h.265" in clean or "hevc" in clean or clean == "h265":
        hevc_val, av1_val, label = 2, 1, "H.265 (HEVC)"
    elif "av1" in clean:
        hevc_val, av1_val, label = 1, 2, "AV1"
    else:
        hevc_val, av1_val, label = 0, 0, "Auto"

    config_path = get_sunshine_config_path(instance)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
    except OSError:
        pass

    lines = []
    found_hevc = False
    found_av1 = False
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("hevc_mode"):
                        lines.append(f"hevc_mode = {hevc_val}\n")
                        found_hevc = True
                    elif stripped.startswith("av1_mode"):
                        lines.append(f"av1_mode = {av1_val}\n")
                        found_av1 = True
                    else:
                        lines.append(line)
        except OSError:
            pass

    if not found_hevc:
        lines.append(f"hevc_mode = {hevc_val}\n")
    if not found_av1:
        lines.append(f"av1_mode = {av1_val}\n")

    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as exc:
        return False, f"Could not write sunshine.conf: {exc}"

    if is_sunshine_running(instance):
        import json
        import ssl
        import urllib.request

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        url = get_sunshine_web_url(instance)
        payload = json.dumps({"hevc_mode": hevc_val, "av1_mode": av1_val}).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/api/config",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3.0) as _resp:
                pass
        except Exception:
            pass

    return True, f"Sunshine instance {instance} video codec set to '{label}'."


def set_sunshine_native_pen_touch(enabled: bool, instance: int = 1) -> tuple[bool, str]:
    """Configure native_pen_touch (enabled/disabled) in sunshine.conf and sync via REST API."""
    val_str = "enabled" if enabled else "disabled"
    config_path = get_sunshine_config_path(instance)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
    except OSError:
        pass

    lines = []
    found = False
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("native_pen_touch"):
                        lines.append(f"native_pen_touch = {val_str}\n")
                        found = True
                    else:
                        lines.append(line)
        except OSError:
            pass

    if not found:
        lines.append(f"native_pen_touch = {val_str}\n")

    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as exc:
        return False, f"Could not write sunshine.conf: {exc}"

    if is_sunshine_running(instance):
        import json
        import ssl
        import urllib.request

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        url = get_sunshine_web_url(instance)
        payload = json.dumps({"native_pen_touch": val_str}).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/api/config",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3.0) as _resp:
                pass
        except Exception:
            pass

    status = "enabled" if enabled else "disabled"
    return True, f"Sunshine instance {instance} touch & stylus input set to '{status}'."



DEFAULT_SUNSHINE_CONFIG = {

    "locale": "en",
    "sunshine_name": "Monitorize Display",
    "min_log_level": "2",

    "controller": "enabled",
    "gamepad": "auto",
    "motion_as_ds4": "enabled",
    "touchpad_as_ds4": "enabled",
    "ds4_back_as_touchpad_click": "enabled",
    "ds5_inputtino_randomize_mac": "enabled",
    "back_button_timeout": "-1",
    "keyboard": "enabled",
    "key_repeat_delay": "500",
    "key_repeat_frequency": "24.9",
    "always_send_scancodes": "enabled",
    "key_rightalt_to_key_win": "disabled",
    "mouse": "enabled",
    "high_resolution_scrolling": "enabled",
    "native_pen_touch": "enabled",

    "audio_sink": "",
    "virtual_sink": "",
    "stream_audio": "enabled",
    "adapter_name": "",
    "output_name": "",
    "encoder": "",
    "max_bitrate": "0",
    "minimum_fps_target": "0",
    "dd_configuration_option": "disabled",
    "dd_resolution_option": "auto",
    "dd_manual_resolution": "",
    "dd_refresh_rate_option": "auto",
    "dd_manual_refresh_rate": "",
    "dd_hdr_option": "auto",

    "upnp": "disabled",
    "address_family": "both",
    "bind_address": "",
    "port": str(SUNSHINE_BASE_PORT),
    "origin_web_ui_allowed": "lan",
    "csrf_allowed_origins": "",
    "external_ip": "",
    "lan_encryption_mode": "0",
    "wan_encryption_mode": "1",
    "ping_timeout": "10000",
    "packetsize": "0",

    "file_apps": "",
    "credentials_file": "",
    "log_path": "",
    "pkey": "",
    "cert": "",
    "file_state": "",

    "fec_percentage": "20",
    "qp": "28",
    "min_threads": "2",
    "hevc_mode": "0",
    "av1_mode": "0",
    "capture": "",

    "nvenc_preset": "1",
    "nvenc_twopass": "quarter_res",
    "nvenc_spatial_aq": "disabled",
    "nvenc_vbv_increase": "0",
    "nvenc_realtime_hags": "enabled",
    "nvenc_split_encode": "driver_decides",
    "nvenc_latency_over_power": "enabled",
    "nvenc_h264_cavlc": "disabled",

    "amd_usage": "ultralowlatency",
    "amd_rc": "vbr_latency",
    "amd_enforce_hrd": "disabled",
    "amd_quality": "balanced",
    "amd_preanalysis": "disabled",
    "amd_vbaq": "enabled",
    "amd_coder": "auto",

    "qsv_preset": "medium",
    "qsv_coder": "auto",
    "qsv_slow_hevc": "disabled",

    "vaapi_rc": "auto",
    "vaapi_quality": "auto",
    "vaapi_strict_rc_buffer": "disabled",
    "vaapi_blbrc": "disabled",

    "vk_tune": "0",
    "vk_rc_mode": "0",

    "sw_preset": "superfast",
    "sw_tune": "zerolatency",
}


def get_sunshine_config(instance: int = 1) -> dict[str, str]:
    """Retrieve Sunshine configuration dictionary from REST API or local config file."""
    config = dict(DEFAULT_SUNSHINE_CONFIG)
    config["port"] = str(get_sunshine_port(instance))
    config["sunshine_name"] = get_sunshine_device_name(instance)


    config_path = get_sunshine_config_path(instance)
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    key = key.strip()
                    val = val.strip()
                    if key:
                        config[key] = val
        except OSError:
            pass


    if is_sunshine_running(instance):
        import json
        import ssl
        import urllib.request

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        url = get_sunshine_web_url(instance)
        req = urllib.request.Request(
            f"{url}/api/config",
            headers={"Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                for k, v in data.items():
                    if k not in ("status", "platform", "version") and v is not None:
                        config[k] = str(v)
        except Exception:
            pass

    return config


def get_saved_sunshine_config(instance: int = 1) -> dict[str, str]:
    """Read webpage-saved values from disk without runtime overrides or defaults."""
    config = {}
    try:
        with open(get_sunshine_config_path(instance), encoding="utf-8") as source:
            for line in source:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip():
                    config[key.strip()] = value.strip()
    except OSError:
        pass
    return config


def save_sunshine_adapter(adapter_name: str, instance: int = 1) -> bool:
    """Keep a Monitorize GPU selection in the webpage's saved profile."""
    path = get_sunshine_config_path(instance)
    try:
        with open(path, encoding="utf-8") as source:
            lines = source.readlines()
    except OSError:
        lines = []
    lines = [line for line in lines if line.split("=", 1)[0].strip() != "adapter_name"]
    if adapter_name:
        lines.append(f"adapter_name = {adapter_name}\n")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as output:
            output.writelines(lines)
    except OSError:
        return False
    return True


def save_sunshine_config(new_config: dict[str, str], instance: int = 1) -> tuple[bool, str]:
    """Save configuration dictionary to sunshine.conf and push to running Sunshine instance."""
    config_path = get_sunshine_config_path(instance)
    try:
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
    except OSError:
        pass

    current_config = get_sunshine_config(instance)
    current_config.update({str(k): str(v) for k, v in new_config.items() if v is not None})


    lines = [
        "# Sunshine configuration generated by Monitorize\n",
    ]
    for k, v in sorted(current_config.items()):
        if str(v).strip():
            lines.append(f"{k} = {v}\n")

    try:
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as exc:
        return False, f"Could not write sunshine.conf: {exc}"


    if is_sunshine_running(instance):
        import json
        import ssl
        import urllib.request

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        url = get_sunshine_web_url(instance)
        payload = json.dumps(current_config).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/api/config",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3.0) as _resp:
                pass
        except Exception:
            pass

        restart_sunshine(instance)

    return True, f"Sunshine instance {instance} settings saved and applied successfully."
