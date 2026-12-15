"""Sunshine-backed virtual-display session lifecycle."""

import json
import logging
import math
import os
import re
import subprocess
import sys
import time

from PyQt6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, pyqtSignal, pyqtSlot

try:
    from PyQt6.QtDBus import QDBusConnection
except ImportError:
    QDBusConnection = None

from monitorize.config import app_log
from monitorize.config.settings import load_general_settings
from monitorize.config.validation import (
    DEFAULT_FPS,
    DEFAULT_PRIMARY_RESOLUTION,
    DEFAULT_SECONDARY_RESOLUTION,
    sanitize_display_type,
    sanitize_fps,
    sanitize_resolution,
)
from monitorize.platform.gnome_virtual_monitor import (
    save_current_virtual_layout as save_current_gnome_virtual_layout,
)
from monitorize.platform.gpu_discovery import normalize_pci_id, resolve_encoding_gpu
from monitorize.platform.process_utils import stop_processes
from monitorize.platform.sunshine_service import (
    check_sunshine_health,
    find_flatpak_kms_bridge,
    get_sunshine_port,
    get_sunshine_startup_status,
    is_sunshine_settings_instance,
    get_sunshine_log_size,
    get_sunshine_kms_setup_error,
    get_sunshine_strict_selection_error,
    get_sunshine_x11_capture_status,
    is_sunshine_running,
    get_saved_sunshine_config,
    save_sunshine_config,
    start_sunshine,
    stop_sunshine,
    sync_sunshine_stream_config,
)
from monitorize.platform.utils import LINUX_DIR


GNOME_LAYOUT_CHANGE_DEBOUNCE_MS = 750
GNOME_DISPLAY_CONFIG_SERVICE = "org.gnome.Mutter.DisplayConfig"
GNOME_DISPLAY_CONFIG_PATH = "/org/gnome/Mutter/DisplayConfig"
GNOME_DISPLAY_CONFIG_IFACE = "org.gnome.Mutter.DisplayConfig"
GNOME_DISPLAY_CONFIG_SIGNAL = "MonitorsChanged"


def _vkms_requested_mode(resolution, refresh):
    match = re.fullmatch(r"(\d+)[xX](\d+)", str(resolution).split()[0] if str(resolution).split() else "")
    try:
        if not match:
            raise ValueError()
        width, height = int(match[1]), int(match[2])
        fps = float(refresh)
        if not (1 <= width <= 4095 and 1 <= height <= 4095 and math.isfinite(fps) and 24 <= fps <= 240):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("Invalid VKMS resolution or refresh rate; correct the display card before starting.") from None
    return width, height, fps


def _moonlight_codec_name(codec):
    """Return the Moonlight codec label for a strict Monitorize selection."""
    normalized = str(codec or "").strip().lower()
    if "av1" in normalized:
        return "AV1"
    if "h.265" in normalized or "hevc" in normalized or normalized == "h265":
        return "H.265 (HEVC)"
    if "h.264" in normalized or "avc" in normalized or normalized == "h264":
        return "H.264 (AVC)"
    return ""


def _sunshine_capture_method(
    desktop,
    pipewire_node=None,
    portal_source_type="",
    flatpak=None,
    vkms=False,
    kms_bridge_ready=None,
):
    """Choose an explicit backend for the active desktop session."""
    if portal_source_type:
        return "portal"

    normalized = str(desktop or "").strip().lower()
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
    in_flatpak_runtime = os.path.isfile("/.flatpak-info")
    is_flatpak = in_flatpak_runtime if flatpak is None else bool(flatpak)
    needs_flatpak_bridge_check = (
        is_flatpak
        and in_flatpak_runtime
        and vkms
        and session_type != "x11"
        and normalized in ("kde", "gnome", "hyprland", "sway", "niri")
    )
    if kms_bridge_ready is None:
        bridge_ready = bool(find_flatpak_kms_bridge()) if needs_flatpak_bridge_check else False
    else:
        bridge_ready = bool(kms_bridge_ready)

    if (
        vkms
        and normalized in ("gnome", "hyprland", "sway")
        and session_type != "x11"
        and (not is_flatpak or bridge_ready)
    ):
        return "kms"

    try:
        has_pipewire_node = int(pipewire_node) > 0
    except (TypeError, ValueError):
        has_pipewire_node = False
    if has_pipewire_node:
        return "pipewire_node"

    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "x11":
        return "x11"

    if is_flatpak:
        if normalized in ("kde", "niri") and vkms and bridge_ready:
            return "kms"
        return "portal"

    if normalized == "niri" and vkms:
        return "kms"
    if normalized == "cinnamon" and os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return "kms"
    if normalized == "cosmic" and os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return "portal"
    if normalized == "kde":
        return "kwin"
    if normalized in ("hyprland", "sway"):
        return "wlr"

    return "portal"


def _x11_capture_output(requested):
    """Find the connected XRandR name for a compositor or VKMS output.

    VKMS reports DRM names such as Virtual-1 while XRandR can expose
    Virtual-1-1. Never let Sunshine fall back to the whole desktop.
    """
    requested = str(requested or "").strip()
    if not requested:
        raise ValueError("No display was selected for X11 capture.")
    deadline = time.monotonic() + 3.0
    while True:
        try:
            result = subprocess.run(
                ["xrandr", "--query", "--prop"], capture_output=True, text=True, timeout=2,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"Could not query X11 displays: {exc}") from exc
        if result.returncode != 0:
            raise ValueError(
                "Could not query X11 displays: "
                + (result.stderr.strip() or result.stdout.strip() or "xrandr failed")
            )
        from monitorize.platform.xrandr_layout import parse_outputs, resolve_output
        try:
            return resolve_output(requested, parse_outputs(result.stdout))
        except ValueError:
            # A newly created output can still be arriving in Xorg. Retry the
            # same exact identity, never another monitor or the full desktop.
            pass
        if time.monotonic() >= deadline:
            raise ValueError(f"X11 display {requested} is not connected; refusing to capture another screen.")
        time.sleep(0.2)


class StreamingController(QObject):
    streamingChanged = pyqtSignal(bool)
    startFailed = pyqtSignal()
    vkmsRecoveryRequired = pyqtSignal()
    codecMismatch = pyqtSignal(str)
    statusChanged = pyqtSignal(str)
    errorReported = pyqtSignal(str)
    secondStreamChanged = pyqtSignal(bool)
    primaryReadyChanged = pyqtSignal(bool)
    logAppended = pyqtSignal(str, str)

    def __init__(self, de, local_ip="", parent=None):
        super().__init__(parent)
        self.de = de
        self.local_ip = local_ip
        self.streaming = False
        self.status = ""
        self.primary_ready = False
        self.streamer = None
        self.third_streamer = None
        self.third_streaming = False
        self.third_ready = False
        self.generation = 0
        self.third_generation = 0
        self.event_buffer = ""
        self.third_event_buffer = ""
        self.gnome_outputs = {}
        self.width, self.height = DEFAULT_PRIMARY_RESOLUTION
        self.fps = DEFAULT_FPS
        self.display_type = "Extend"
        self.virtual_display_creator = "native"
        self.encoder = "Auto"
        self.gpu_id = ""
        self.capture = "auto"
        self.codec = "Auto"
        self.native_pen_touch = True
        self.mirror_output = ""
        self.audio_enabled = False
        self.third_width, self.third_height = DEFAULT_SECONDARY_RESOLUTION
        self.third_fps = DEFAULT_FPS
        self.third_encoder = "Auto"
        self.third_capture = "auto"
        self.third_gpu_id = ""
        self.third_codec = "Auto"
        self.third_native_pen_touch = True
        self.third_audio_enabled = False
        self.pending_options = None
        self._is_stopping = False
        self.streaming_backend = "sunshine"
        self._sunshine_log_offsets = {1: 0, 2: 0}
        self._x11_capture_targets = {}
        self._pending_sunshine_ready = {}
        self.prepare_only = False
        self.display_events = {}
        self._vkms_retiring = {}
        self._vkms_cleanup_timer = QTimer(self)
        self._vkms_cleanup_timer.setInterval(250)
        self._vkms_cleanup_timer.timeout.connect(self._poll_vkms_cleanup)

        from monitorize.desktop.mirror_retry import MirrorRetry
        self.mirror_retry = MirrorRetry(lambda config: self.start(**config), self._set_status,
                                       lambda: is_sunshine_running(1))
        self.startFailed.connect(self._queue_mirror_failure)
        self.sunshine_watchdog_timer = QTimer(self)
        self.sunshine_watchdog_timer.setInterval(1000)
        self.sunshine_watchdog_timer.timeout.connect(self._check_sunshine_health)

        self.gnome_layout_change_timer = QTimer(self)
        self.gnome_layout_change_timer.setSingleShot(True)
        self.gnome_layout_change_timer.setInterval(GNOME_LAYOUT_CHANGE_DEBOUNCE_MS)
        self.gnome_layout_change_timer.timeout.connect(self._save_gnome_virtual_layout)
        self.gnome_display_config_bus = None
        self.gnome_display_config_connected = False
        self._gnome_monitors_changed_slot = self._on_gnome_monitors_changed

    def _set_streaming(self, value):
        if self.streaming == value:
            return
        self.streaming = value
        self.streamingChanged.emit(value)

    def _set_status(self, value):
        if self.status == value:
            return
        self.status = value
        self.statusChanged.emit(value)

    def _set_error(self, message):
        self._set_status(message)
        self.errorReported.emit(message)

    def _capture_start_error(self, instance, detail):
        capture = self.capture if instance == 1 else self.third_capture
        if capture != "auto" and detail:
            return f"{capture} capture could not start: {detail}"
        return detail

    def _set_primary_ready(self, value):
        if self.primary_ready == value:
            return
        self.primary_ready = value
        self.primaryReadyChanged.emit(value)

    def update_ip(self, value):
        self.local_ip = value

    def start(
        self,
        res,
        fps,
        display_type="Extend",
        encoder="Auto",
        codec="Auto",
        native_pen_touch=True,
        enable_audio=False,
        options=None,
        gpu_id="",
        mirror_output="",
        virtual_display_creator="native",
        capture="auto",
    ):
        if self._is_stopping or self._vkms_retiring:
            self._set_status("Previous session is still stopping — please wait")
            return
        if self.streaming and not self.primary_ready:
            self._set_status("Session startup is already in progress — please wait")
            return

        self.stop(preserve_mirror_retry=self.mirror_retry.restarting)
        if self._vkms_retiring:
            self._set_status("Previous VKMS displays are still stopping — please wait")
            return
        self.prepare_only = bool((options or {}).get("prepare_only"))
        self.generation += 1
        self.display_type = sanitize_display_type(display_type)
        self.virtual_display_creator = (
            virtual_display_creator
            if self.display_type == "Extend"
            and virtual_display_creator in ("native", "vkms")
            else "native"
        )
        try:
            if self.virtual_display_creator == "vkms":
                self.width, self.height, self.fps = _vkms_requested_mode(res, fps)
            else:
                self.width, self.height = sanitize_resolution(res, DEFAULT_PRIMARY_RESOLUTION)
                self.fps = sanitize_fps(fps)
        except ValueError as exc:
            self._set_error(str(exc))
            self.startFailed.emit()
            return
        self.encoder = str(encoder or "Auto")
        self.gpu_id = normalize_pci_id(gpu_id)
        self.codec = str(codec or "Auto")
        self.capture = str(capture or "auto")
        self.native_pen_touch = bool(native_pen_touch)
        self.mirror_output = str(mirror_output or "")
        self.audio_enabled = bool(enable_audio)
        self.mirror_retry.arm(dict(res=res, fps=fps, display_type=self.display_type,
            encoder=encoder, codec=codec, native_pen_touch=native_pen_touch, enable_audio=enable_audio,
            options=options, gpu_id=gpu_id, mirror_output=mirror_output,
            virtual_display_creator=virtual_display_creator, capture=capture),
            self.streaming_backend == "sunshine")
        self.event_buffer = ""
        self.pending_options = options
        self._set_streaming(True)
        self._set_primary_ready(False)

        if self.display_type == "Mirror":
            if self.streaming_backend == "none":
                self._set_streaming(False)
                self._set_error("Mirror mode requires the Sunshine backend")
                self.startFailed.emit()
                return
            from monitorize.platform.mirror_outputs import active_outputs, select_output
            try:
                target = select_output(active_outputs(self.de), self.mirror_output)
            except ValueError as exc:
                self._set_streaming(False)
                self._set_error(str(exc))
                self.logAppended.emit("DISPLAY", f"ERROR: {exc}")
                self.startFailed.emit()
                return
            self.mirror_output = target["id"]
            self.mirror_retry.bind_output(self.mirror_output)
            native_width = int(target.get("native_width") or 0)
            native_height = int(target.get("native_height") or 0)
            if native_width <= 0 or native_height <= 0:
                self._set_streaming(False)
                message = (
                    f"Could not determine the current native resolution of "
                    f"{self.mirror_output}"
                )
                self._set_error(message)
                self.logAppended.emit("DISPLAY", f"ERROR: {message}")
                self.startFailed.emit()
                return
            self.width, self.height = native_width, native_height
            self.logAppended.emit(
                "DISPLAY",
                f"Using {self.mirror_output} native resolution "
                f"{self.width}x{self.height}",
            )
            if not self._start_instance(1, self.mirror_output, self.width, self.height):
                self._set_streaming(False)
                self.startFailed.emit()
                return
            def ready():
                self._set_primary_ready(True)
                self._set_status(f"Mirroring {self.mirror_output} — ready for Moonlight")
                self._start_pending_second(options)
            self._await_sunshine_ready(1, ready)
            return

        self._set_status(
            "Creating a Monitorize VKMS display…"
            if self.virtual_display_creator == "vkms"
            else f"Creating a virtual display on {self.de.capitalize()}…"
        )

        self.streamer = self._start_display_process(
            "primary", self.width, self.height, self.fps, self.generation
        )

    def _start_display_process(self, slot, width, height, fps, generation):
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUNBUFFERED", "1")
        if self.virtual_display_creator == "vkms":
            requested = self.capture if slot == "primary" else self.third_capture
            capture = _sunshine_capture_method(self.de, vkms=True) if requested == "auto" else requested
            if (
                requested == "auto"
                and self.de == "gnome"
                and os.path.isfile("/.flatpak-info")
                and capture not in ("kms", "x11")
            ):
                capture = "pipewire_node"
            env.insert("MONITORIZE_VKMS_CAPTURE", capture)
        if self.de == "gnome" and slot == "additional" and self.gnome_outputs.get("primary"):
            env.insert("MONITORIZE_GNOME_PRIMARY_OUTPUT", self.gnome_outputs["primary"])

        process = QProcess(self)
        process.setWorkingDirectory(LINUX_DIR)
        process.setProcessEnvironment(env)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        if slot == "primary":
            process.readyReadStandardOutput.connect(
                lambda: self._read_display_process("primary", generation, process)
            )
            process.finished.connect(
                lambda code, status: self._display_finished(
                    "primary", code, status, generation, process
                )
            )
        else:
            process.readyReadStandardOutput.connect(
                lambda: self._read_display_process("additional", generation, process)
            )
            process.finished.connect(
                lambda code, status: self._display_finished(
                    "additional", code, status, generation, process
                )
            )
        process.errorOccurred.connect(
            lambda _error: self._process_error(slot, generation, process)
        )
        process.start(
            sys.executable,
            [
                "-m",
                "monitorize.streaming.headless_virtual_display",
                str(width),
                str(height),
                str(fps),
                slot,
                str(self.de),
                str(self.virtual_display_creator),
            ],
        )
        if self.de == "gnome":
            self._connect_gnome_display_config_signal()
        return process

    @staticmethod
    def _structured_event(line):
        if not line.startswith("MONITORIZE_EVENT "):
            return None
        try:
            return json.loads(line.split(" ", 1)[1])
        except (TypeError, ValueError):
            return None

    def _read_display_process(self, slot, generation, process):
        current_generation = self.generation if slot == "primary" else self.third_generation
        current_process = self.streamer if slot == "primary" else self.third_streamer
        if generation != current_generation or process is not current_process:
            return
        raw = bytes(process.readAllStandardOutput()).decode("utf-8", errors="replace")
        if not raw:
            return
        self.logAppended.emit("DISPLAY", raw)
        buffer_name = "event_buffer" if slot == "primary" else "third_event_buffer"
        combined = getattr(self, buffer_name) + raw
        lines = combined.split("\n")
        setattr(self, buffer_name, lines.pop())
        for line in lines:
            event = self._structured_event(line)
            if event and event.get("type") == "headless_ready":
                self._display_ready(slot, event)
            elif event and event.get("type") in ("vkms_recovery_required","vkms_reinstall_required"):
                self._set_error("VKMS host recovery is required. Open Recover host to check its service and module.")
                self.vkmsRecoveryRequired.emit()
            elif line.startswith("[ERROR]"):
                self._set_error(line.removeprefix("[ERROR]").strip())

    def _display_ready(self, slot, event):
        self.display_events[slot] = dict(event)
        output_name = str(event.get("name") or "")
        instance = 1 if slot == "primary" else 2
        if not output_name:
            self._set_error("Virtual display started without an output name")
            return
        width = int(event.get("width") or (self.width if instance == 1 else self.third_width))
        height = int(event.get("height") or (self.height if instance == 1 else self.third_height))
        fps = float(event.get("fps") or (self.fps if instance == 1 else self.third_fps))
        pipewire_node = None
        requested = self.capture if instance == 1 else self.third_capture
        selected_capture = (
            _sunshine_capture_method(self.de, pipewire_node=event.get("node_id"), vkms=bool(event.get("vkms")))
            if requested == "auto" else requested
        )
        if (
            (event.get("portal") or
             (self.de == "gnome" and (not event.get("vkms") or selected_capture == "pipewire_node")))
            and self.streaming_backend != "none"
        ):
            try:
                pipewire_node = int(event.get("node_id"))
            except (TypeError, ValueError):
                pipewire_node = 0
            if pipewire_node <= 0:
                self._set_error(
                    f"Virtual display {output_name} has no valid PipeWire capture node"
                )
                if instance == 1:
                    QTimer.singleShot(0, self.stop)
                    self.startFailed.emit()
                else:
                    QTimer.singleShot(0, self.stop_third)
                    self.startFailed.emit()
                return
        if self.de == "gnome":
            self.gnome_outputs[slot] = output_name

        if instance == 1:
            self.width, self.height = width, height
        else:
            self.third_width, self.third_height = width, height

        if self.streaming_backend == "none" or self.prepare_only:
            if instance == 1:
                self._set_primary_ready(True)
                self._set_status(
                    f"Virtual display {output_name} ({width}x{height}) is ready"
                    if event.get("portal") else
                    f"Virtual display {output_name} ({width}x{height}@{fps:g}Hz) is ready"
                )
                self._start_pending_second(self.pending_options)
            else:
                self.third_ready = True
                self._set_status(
                    f"Second display {output_name} ({width}x{height}@{fps:g}Hz) is ready"
                )
                self.secondStreamChanged.emit(True)
            return

        if not self._start_instance(
            instance,
            output_name,
            width,
            height,
            pipewire_node=pipewire_node,
            offset_x=int(event.get("offset_x") or 0),
            offset_y=int(event.get("offset_y") or 0),
            vkms=bool(event.get("vkms")),
        ):
            if instance == 1:
                QTimer.singleShot(0, self.stop)
                self.startFailed.emit()
            else:
                QTimer.singleShot(0, self.stop_third)
                self.startFailed.emit()
            return

        def ready():
            if instance == 1:
                self._set_primary_ready(True)
                self._set_status(
                    f"Virtual display {output_name} ({width}x{height}) is ready for Moonlight"
                    if event.get("portal") else
                    f"Virtual display {output_name} ({width}x{height}@{fps:g}Hz) is ready for Moonlight"
                )
                self._start_pending_second(self.pending_options)
            else:
                self.third_ready = True
                self._set_status(
                    f"Second display {output_name} ({width}x{height}@{fps:g}Hz) is ready on Sunshine port {get_sunshine_port(2)}"
                )
                self.secondStreamChanged.emit(True)
        self._await_sunshine_ready(instance, ready)

    def _await_sunshine_ready(self, instance, callback):
        """Keep the session starting until Sunshine finishes initialization."""
        state, _ = get_sunshine_startup_status(instance)
        if state == "ready":
            callback()
        else:
            self._pending_sunshine_ready[instance] = (time.monotonic(), callback)
            self._set_status(f"Starting Sunshine instance {instance}…")
            self.sunshine_watchdog_timer.start()

    def _start_instance(
        self,
        instance,
        output_name,
        width,
        height,
        pipewire_node=None,
        offset_x=0,
        offset_y=0,
        portal_source_type="",
        vkms=False,
    ):
        encoder = self.encoder if instance == 1 else self.third_encoder
        gpu_id = self.gpu_id if instance == 1 else self.third_gpu_id
        codec = self.codec if instance == 1 else self.third_codec
        native_pen_touch = (
            self.native_pen_touch if instance == 1 else self.third_native_pen_touch
        )
        audio = self.audio_enabled if instance == 1 else self.third_audio_enabled
        selected_gpu = resolve_encoding_gpu(encoder, gpu_id)
        if gpu_id and not selected_gpu:
            message = f"Selected encoding GPU {gpu_id} is unavailable; stream was not started."
            self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
            self._set_error(message)
            return False
        elif selected_gpu:
            self.logAppended.emit(
                "SUNSHINE",
                f"Using encoding GPU {selected_gpu['label']}",
            )
        adapter_name = selected_gpu.get("render_node", "") if selected_gpu else ""
        if not adapter_name and load_general_settings().get("sunshine_web_settings_enabled"):
            adapter_name = get_saved_sunshine_config(instance).get("adapter_name", "")
        sunshine_environment = None
        if selected_gpu and str(encoder).strip().lower() in ("nvidia", "nvenc"):
            cuda_device = selected_gpu.get("cuda_uuid") or selected_gpu.get("cuda_index")
            if cuda_device:
                sunshine_environment = {"CUDA_VISIBLE_DEVICES": str(cuda_device)}

        if sunshine_environment is None:
            sunshine_environment = {}
        
        
        
        sunshine_environment["SUNSHINE_PORTAL_TOKEN_SCOPE"] = (
            "mirror" if self.display_type == "Mirror" else "extend"
        )
        if self.display_type == "Mirror":
            sunshine_environment["MONITORIZE_CAPTURE_OUTPUT"] = self.mirror_output
        elif output_name and not portal_source_type:
            sunshine_environment["MONITORIZE_CAPTURE_OUTPUT"] = output_name

        if portal_source_type:
            sunshine_environment["SUNSHINE_PORTAL_SOURCE_TYPE"] = portal_source_type
            if portal_source_type == "virtual":
                if width and height:
                    sunshine_environment["MONITORIZE_VIRTUAL_WIDTH"] = str(int(width))
                    sunshine_environment["MONITORIZE_VIRTUAL_HEIGHT"] = str(int(height))
                fps = getattr(self, "fps", 60) if instance == 1 else getattr(self, "third_fps", 60)
                if fps:
                    sunshine_environment["MONITORIZE_VIRTUAL_FPS"] = str(int(fps))
        capture = _sunshine_capture_method(
            self.de,
            pipewire_node=pipewire_node,
            portal_source_type=portal_source_type,
            vkms=vkms,
        )
        requested = self.capture if instance == 1 else self.third_capture
        if requested != "auto":
            capture = requested
        if capture != "pipewire_node":
            pipewire_node = None
        cosmic_portal = (
            self.de == "cosmic"
            and os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
            and capture == "portal"
        )
        if cosmic_portal:
            target_output = sunshine_environment.get("MONITORIZE_CAPTURE_OUTPUT", "")
            if not target_output:
                message = "COSMIC portal capture requires a named display output."
                self._set_error(message)
                self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
                return False
            self.logAppended.emit(
                "SUNSHINE",
                f"Desktop detected: COSMIC; session type: Wayland; "
                f"capture backend: portal; target output: {target_output}",
            )
        if capture == "x11":
            try:
                capture_output = _x11_capture_output(output_name)
            except ValueError as exc:
                self._set_error(str(exc))
                self.logAppended.emit("SUNSHINE", f"ERROR: {exc}")
                return False
            self.logAppended.emit("SUNSHINE", f"X11 output {output_name} maps to {capture_output}")
            output_name = capture_output
        self.logAppended.emit(
            "SUNSHINE",
            f"Using {capture} capture for {output_name or 'the selected display'}",
        )
        if capture == "kms":
            error = get_sunshine_kms_setup_error(instance)
            if error:
                self._set_error(error)
                self.logAppended.emit("SUNSHINE", f"ERROR: {error}")
                return False
        if is_sunshine_settings_instance(instance):
            stop_sunshine(instance, clear_output_name=False)
        if cosmic_portal:
            self.logAppended.emit("SUNSHINE", "Configuring Sunshine capture=portal")
        ok, message = sync_sunshine_stream_config(
            output_name,
            encoder,
            codec,
            native_pen_touch,
            instance=instance,
            adapter_name=adapter_name,
            capture=capture,
        )
        if not ok:
            self._set_error(message)
            self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
            return False
        save_sunshine_config(
            {"stream_audio": "enabled" if audio else "disabled"}, instance=instance
        )
        start_kwargs = {
            "pipewire_node": pipewire_node,
            "offset_x": offset_x,
            "offset_y": offset_y,
            "width": width,
            "height": height,
        }
        if sunshine_environment:
            start_kwargs["extra_environment"] = sunshine_environment
        self._sunshine_log_offsets[instance] = get_sunshine_log_size(instance)
        ok, message = start_sunshine(instance, **start_kwargs)
        if not ok:
            message = self._capture_start_error(instance, message)
            self._set_error(message)
            self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
            return False
        if capture == "x11":
            deadline = time.monotonic() + 3.0
            status = "pending"
            while time.monotonic() < deadline:
                status = get_sunshine_x11_capture_status(
                    instance, output_name, self._sunshine_log_offsets[instance]
                )
                if status == "matched":
                    self._x11_capture_targets[instance] = output_name
                    break
                if status == "fallback" or not is_sunshine_running(instance):
                    break
                time.sleep(0.1)
            if status != "matched":
                stop_sunshine(instance)
                error = (f"Sunshine could not capture X11 display {output_name}; "
                         "stopped to avoid streaming another screen.")
                self._set_error(error)
                self.logAppended.emit("SUNSHINE", f"ERROR: {error}")
                return False
        self.logAppended.emit("SUNSHINE", message)
        QTimer.singleShot(1500, self.sunshine_watchdog_timer.start)
        return True

    def _process_error(self, slot, generation, process):
        current_generation = self.generation if slot == "primary" else self.third_generation
        current_process = self.streamer if slot == "primary" else self.third_streamer
        if generation == current_generation and process is current_process:
            message = f"Virtual display process error: {process.errorString()}"
            self.logAppended.emit("DISPLAY", message)
            self._set_error(message)
            if process.error() == QProcess.ProcessError.FailedToStart:
                self.startFailed.emit()
                QTimer.singleShot(0, self.stop if slot == "primary" else self.stop_third)

    def _display_finished(self, slot, code, _status, generation, process):
        current_generation = self.generation if slot == "primary" else self.third_generation
        current_process = self.streamer if slot == "primary" else self.third_streamer
        if generation != current_generation or process is not current_process:
            return
        if slot == "primary":
            self.streamer = None
            self._set_primary_ready(False)
            if self.streaming:
                message = self.status if code else "Virtual display stopped unexpectedly"
                self.logAppended.emit("DISPLAY", f"Process exited with code {code}")
                self.stop()
                self._set_error(message)
                self.startFailed.emit()
        else:
            self.third_streamer = None
            if self.third_streaming:
                self.logAppended.emit("DISPLAY", f"Second display exited with code {code}")
                self.stop_third()
                self.startFailed.emit()

    def start_third(
        self,
        res,
        fps,
        encoder="Auto",
        codec="Auto",
        native_pen_touch=True,
        enable_audio=False,
        gpu_id="",
        capture="auto",
    ):
        if not self.streaming or not self.primary_ready:
            self._set_error("Start the primary display before adding another display")
            return
        if self.virtual_display_creator != "vkms" and self.de not in ("kde", "gnome", "hyprland", "sway"):
            self._set_error("Additional displays require KDE, GNOME, Hyprland, or Sway")
            return
        if self._vkms_retiring:
            self._set_status("VKMS display cleanup is still in progress — please wait")
            return
        if self.third_streaming:
            self.stop_third()
            if self._vkms_retiring:
                return
        try:
            if self.virtual_display_creator == "vkms":
                self.third_width, self.third_height, self.third_fps = _vkms_requested_mode(res, fps)
            else:
                self.third_width, self.third_height = sanitize_resolution(res, DEFAULT_SECONDARY_RESOLUTION)
                self.third_fps = sanitize_fps(fps)
        except ValueError as exc:
            self._set_error(str(exc))
            self.startFailed.emit()
            return
        self.third_encoder = str(encoder or "Auto")
        self.third_gpu_id = normalize_pci_id(gpu_id)
        self.third_codec = str(codec or "Auto")
        self.third_capture = str(capture or "auto")
        self.third_native_pen_touch = bool(native_pen_touch)
        self.third_audio_enabled = bool(enable_audio)
        self.third_generation += 1
        self.third_event_buffer = ""
        self.third_streaming = True
        self.third_ready = False
        self.secondStreamChanged.emit(True)
        self._set_status("Creating the second virtual display…")
        self.third_streamer = self._start_display_process(
            "additional",
            self.third_width,
            self.third_height,
            self.third_fps,
            self.third_generation,
        )

    def _retire_vkms_process(self, process, slot):
        if process.state() == QProcess.ProcessState.NotRunning:
            return
        self._vkms_retiring[process] = {"slot": slot, "deadline": None, "reported": False}
        process.readyReadStandardOutput.connect(lambda: self._read_vkms_cleanup(process))
        process.finished.connect(lambda code, _status: self._vkms_cleanup_finished(process, code))
        self._read_vkms_cleanup(process)
        self._request_next_vkms_cleanup()
        self._vkms_cleanup_timer.start()
        self.primaryReadyChanged.emit(self.primary_ready)

    def _request_next_vkms_cleanup(self):
        # Host helper uses a nonblocking lifecycle lock: never disconnect both
        # holders concurrently, including while a cancelled create completes.
        if any(item["deadline"] is not None for item in self._vkms_retiring.values()):
            return
        for process, record in self._vkms_retiring.items():
            record["deadline"] = time.monotonic() + 360
            process.write(b"quit\n")
            break

    def _read_vkms_cleanup(self, process):
        raw = bytes(process.readAllStandardOutput()).decode("utf-8", errors="replace")
        if raw:
            self.logAppended.emit("DISPLAY", raw)
            for line in raw.splitlines():
                if line.startswith("[ERROR]"):
                    self._set_error(line.removeprefix("[ERROR]").strip())

    def _vkms_cleanup_finished(self, process, code):
        self._read_vkms_cleanup(process)
        record = self._vkms_retiring.pop(process, None)
        if record and code:
            self._set_error(f"VKMS {record['slot']} cleanup could not be confirmed. Use Remove virtual displays for recovery.")
        if not self._vkms_retiring:
            self._vkms_cleanup_timer.stop()
        else:
            self._request_next_vkms_cleanup()
        self.primaryReadyChanged.emit(self.primary_ready)

    def _poll_vkms_cleanup(self):
        for process, record in list(self._vkms_retiring.items()):
            if process.state() == QProcess.ProcessState.NotRunning:
                self._vkms_cleanup_finished(process, process.exitCode())
            elif record["deadline"] is not None and time.monotonic() >= record["deadline"] and not record["reported"]:
                record["reported"] = True
                self._set_error("VKMS cleanup is taking too long; its holder remains alive for safe recovery.")

    def stop_third(self):
        self._pending_sunshine_ready.pop(2, None)
        if not self.third_streaming and self.third_streamer is None:
            return
        self._save_gnome_virtual_layout()
        self.third_generation += 1
        stop_sunshine(instance=2)
        self._x11_capture_targets.pop(2, None)
        process = self.third_streamer
        self.third_streamer = None
        if process is not None:
            try:
                if self.virtual_display_creator != "vkms" and process.state() == QProcess.ProcessState.Running:
                    process.write(b"quit\n")
                    process.waitForBytesWritten(500)
            except Exception:
                pass
            if self.virtual_display_creator == "vkms":
                self._retire_vkms_process(process, "additional")
            else:
                stop_processes(process)
        self.gnome_outputs.pop("additional", None)
        self.display_events.pop("additional", None)
        self.third_streaming = False
        self.third_ready = False
        self.secondStreamChanged.emit(False)
        self.logAppended.emit("DISPLAY", "Second virtual display stopped")

    def third_active(self):
        return self.third_streaming

    def active_configuration(self):
        config = {
            "version": 2,
            "primary": {
                "resolution": f"{self.width}x{self.height}",
                "fps": str(self.fps),
                "display_type": self.display_type,
                "virtual_display_creator": self.virtual_display_creator,
                "sunshine_encoder": self.encoder,
                "sunshine_gpu": self.gpu_id,
                "sunshine_codec": self.codec,
                "sunshine_capture": self.capture,
                "sunshine_native_pen_touch": self.native_pen_touch,
                "mirror_output": self.mirror_output,
                "enable_audio": self.audio_enabled,
            },
            "second": {"enabled": self.third_streaming},
        }
        if self.third_streaming:
            config["second"].update(
                resolution=f"{self.third_width}x{self.third_height}",
                fps=str(self.third_fps),
                sunshine_encoder=self.third_encoder,
                sunshine_gpu=self.third_gpu_id,
                sunshine_codec=self.third_codec,
                sunshine_capture=self.third_capture,
                sunshine_native_pen_touch=self.third_native_pen_touch,
                enable_audio=self.third_audio_enabled,
            )
        return config

    def _start_pending_second(self, options):
        second = (options or {}).get("second")
        if not second or not second.get("enabled"):
            return
        generation = self.generation

        def start_second():
            if generation != self.generation or not self.streaming:
                return
            self.start_third(
                second["resolution"],
                second["fps"],
                second.get("sunshine_encoder", "Auto"),
                second.get("sunshine_codec", "Auto"),
                second.get("sunshine_native_pen_touch", True),
                second.get("enable_audio", False),
                gpu_id=second.get("sunshine_gpu", ""),
                capture=second.get("sunshine_capture", "auto"),
            )
            if self.pending_options is options:
                self.pending_options = None

        QTimer.singleShot(0, start_second)

    def _queue_mirror_failure(self):
        retry = getattr(self, "mirror_retry", None)
        if not retry or retry.intent is None:
            return False
        generation, message = self.generation, self.status
        def recover():
            if self.generation != generation or retry.intent is None:
                return
            self.stop(preserve_mirror_retry=True)
            retry.failed(message)
        QTimer.singleShot(0, recover)
        return True

    def _stop_after_primary_failure(self):
        if not self._queue_mirror_failure():
            QTimer.singleShot(0, self.stop)

    def _check_sunshine_health(self):
        if not self.streaming:
            self.sunshine_watchdog_timer.stop()
            return
        try:
            alive, exit_code, error = check_sunshine_health(1)
            if not alive:
                self.sunshine_watchdog_timer.stop()
                message = ("Sunshine instance 1 failed" if exit_code is None
                           else "Sunshine instance 1 stopped unexpectedly")
                if exit_code is not None:
                    message += f" (exit code {exit_code})"
                if error:
                    message += f": {error}"
                if 1 in self._pending_sunshine_ready:
                    message = self._capture_start_error(1, message)
                app_log.write("SUNSHINE", message, level=logging.ERROR)
                self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
                self._set_error(message)
                self._stop_after_primary_failure()
                return
            pending = self._pending_sunshine_ready.get(1)
            if pending:
                state, detail = get_sunshine_startup_status(1)
                if state == "ready":
                    self._pending_sunshine_ready.pop(1, None)
                    pending[1]()
                elif state == "failed" or time.monotonic() - pending[0] > 120:
                    self._pending_sunshine_ready.pop(1, None)
                    self._set_error(self._capture_start_error(1, detail or "Sunshine startup timed out"))
                    self.startFailed.emit()
                    self._stop_after_primary_failure()
                    return
            target = self._x11_capture_targets.get(1)
            if target and get_sunshine_x11_capture_status(
                1, target, self._sunshine_log_offsets[1]
            ) == "fallback":
                self._set_error(f"Sunshine lost X11 display {target}; streaming stopped to protect your other screens.")
                self.startFailed.emit()
                self._stop_after_primary_failure()
                return
            strict_error = get_sunshine_strict_selection_error(
                1, self._sunshine_log_offsets[1]
            )
            if strict_error:
                codec_name = (
                    _moonlight_codec_name(self.codec)
                    if "MONITORIZE_STRICT_CODEC_REJECTED" in strict_error
                    else ""
                )
                if codec_name:
                    toast_message = f"Select {codec_name} in Moonlight"
                    message = f"{toast_message}. Sunshine reported: {strict_error}"
                elif "MONITORIZE_STRICT_KMS_OUTPUT_MISSING" in strict_error:
                    toast_message = ""
                    message = f"Sunshine could not capture the selected KMS display: {strict_error}"
                else:
                    toast_message = ""
                    from monitorize.platform.gpu_discovery import diagnose_nvidia_encoder_failure
                    nvidia_mismatch = diagnose_nvidia_encoder_failure(self.encoder, strict_error)
                    message = nvidia_mismatch or f"Sunshine rejected the selected encoder or codec: {strict_error}"
                app_log.write("SUNSHINE", message, level=logging.ERROR)
                self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
                self._set_error(message)
                if toast_message:
                    self.codecMismatch.emit(toast_message)
                else:
                    self.startFailed.emit()
                self._stop_after_primary_failure()
                return
            if self.display_type == "Mirror" and self.primary_ready:
                self.mirror_retry.healthy()
            if self.third_streaming:
                alive, exit_code, error = check_sunshine_health(2)
                if not alive:
                    message = ("Sunshine instance 2 failed" if exit_code is None
                               else "Sunshine instance 2 stopped unexpectedly")
                    if exit_code is not None:
                        message += f" (exit code {exit_code})"
                    if error:
                        message += f": {error}"
                    if 2 in self._pending_sunshine_ready:
                        message = self._capture_start_error(2, message)
                    app_log.write("SUNSHINE", message, level=logging.ERROR)
                    self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
                    self._set_error(message)
                    QTimer.singleShot(0, self.stop_third)
                    return
                pending = self._pending_sunshine_ready.get(2)
                if pending:
                    state, detail = get_sunshine_startup_status(2)
                    if state == "ready":
                        self._pending_sunshine_ready.pop(2, None)
                        pending[1]()
                    elif state == "failed" or time.monotonic() - pending[0] > 120:
                        self._pending_sunshine_ready.pop(2, None)
                        self._set_error(self._capture_start_error(2, detail or "Sunshine startup timed out"))
                        self.startFailed.emit()
                        QTimer.singleShot(0, self.stop_third)
                        return
                target = self._x11_capture_targets.get(2)
                if target and get_sunshine_x11_capture_status(
                    2, target, self._sunshine_log_offsets[2]
                ) == "fallback":
                    self._set_error(f"Sunshine lost X11 display {target}; the second stream was stopped.")
                    self.startFailed.emit()
                    QTimer.singleShot(0, self.stop_third)
                    return
                strict_error = get_sunshine_strict_selection_error(
                    2, self._sunshine_log_offsets[2]
                )
                if strict_error:
                    codec_name = (
                        _moonlight_codec_name(self.third_codec)
                        if "MONITORIZE_STRICT_CODEC_REJECTED" in strict_error
                        else ""
                    )
                    if codec_name:
                        toast_message = f"Select {codec_name} in Moonlight"
                        message = f"Second display: {toast_message}. Sunshine reported: {strict_error}"
                    elif "MONITORIZE_STRICT_KMS_OUTPUT_MISSING" in strict_error:
                        toast_message = ""
                        message = f"Second Sunshine instance could not capture the selected KMS display: {strict_error}"
                    else:
                        toast_message = ""
                        from monitorize.platform.gpu_discovery import diagnose_nvidia_encoder_failure
                        nvidia_mismatch = diagnose_nvidia_encoder_failure(self.third_encoder, strict_error)
                        message = (
                            f"Second display: {nvidia_mismatch}"
                            if nvidia_mismatch
                            else f"Second Sunshine instance rejected the selected encoder or codec: {strict_error}"
                        )
                    app_log.write("SUNSHINE", message, level=logging.ERROR)
                    self.logAppended.emit("SUNSHINE", f"ERROR: {message}")
                    self._set_error(message)
                    if toast_message:
                        self.codecMismatch.emit(toast_message)
                    QTimer.singleShot(0, self.stop_third)
        except Exception as exc:
            app_log.write(
                "SUNSHINE",
                f"Failed to check Sunshine health: {exc}",
                level=logging.ERROR,
            )

    def _should_track_gnome_virtual_layout(self):
        return self.de == "gnome" and self.streaming and bool(self.gnome_outputs)

    def _save_gnome_virtual_layout(self):
        if not self._should_track_gnome_virtual_layout():
            return False
        topology = "+".join(
            role for role in ("primary", "additional") if self.gnome_outputs.get(role)
        )
        return save_current_gnome_virtual_layout(
            topology, role_connectors=dict(self.gnome_outputs)
        )

    def _connect_gnome_display_config_signal(self):
        if self.gnome_display_config_connected or QDBusConnection is None:
            return
        try:
            bus = QDBusConnection.sessionBus()
            connected = bus.connect(
                GNOME_DISPLAY_CONFIG_SERVICE,
                GNOME_DISPLAY_CONFIG_PATH,
                GNOME_DISPLAY_CONFIG_IFACE,
                GNOME_DISPLAY_CONFIG_SIGNAL,
                self._gnome_monitors_changed_slot,
            )
        except Exception:
            return
        if connected:
            self.gnome_display_config_bus = bus
            self.gnome_display_config_connected = True

    def _disconnect_gnome_display_config_signal(self):
        if not self.gnome_display_config_connected:
            return
        try:
            self.gnome_display_config_bus.disconnect(
                GNOME_DISPLAY_CONFIG_SERVICE,
                GNOME_DISPLAY_CONFIG_PATH,
                GNOME_DISPLAY_CONFIG_IFACE,
                GNOME_DISPLAY_CONFIG_SIGNAL,
                self._gnome_monitors_changed_slot,
            )
        except Exception:
            pass
        self.gnome_display_config_bus = None
        self.gnome_display_config_connected = False

    @pyqtSlot()
    def _on_gnome_monitors_changed(self):
        if self._should_track_gnome_virtual_layout():
            self.gnome_layout_change_timer.start()

    def stop(self, *, preserve_mirror_retry=False):
        if not preserve_mirror_retry:
            self.mirror_retry.cancel()
        self._pending_sunshine_ready.clear()
        if self._is_stopping:
            return
        self._is_stopping = True
        try:
            self._save_gnome_virtual_layout()
            self.gnome_layout_change_timer.stop()
            self._disconnect_gnome_display_config_signal()
            self.sunshine_watchdog_timer.stop()
            self.generation += 1
            if self.third_streaming or self.third_streamer is not None:
                self.stop_third()
                self.startFailed.emit()
            stop_sunshine()
            self._x11_capture_targets.clear()
            process = self.streamer
            self.streamer = None
            if process is not None:
                try:
                    if self.virtual_display_creator != "vkms" and process.state() == QProcess.ProcessState.Running:
                        process.write(b"quit\n")
                        process.waitForBytesWritten(500)
                except Exception:
                    pass
                if self.virtual_display_creator == "vkms":
                    self._retire_vkms_process(process, "primary")
                else:
                    stop_processes(process)
            self.gnome_outputs.clear()
            self.display_events.clear()
            self._set_primary_ready(False)
            self._set_streaming(False)
        finally:
            self._is_stopping = False
