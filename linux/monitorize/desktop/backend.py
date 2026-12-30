"""QML-facing facade for Sunshine display sessions."""

import json
import copy
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, QObject, QProcess, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QDesktopServices, QGuiApplication

from monitorize.config import app_log, autostart, settings
from monitorize.platform import update_versions
from monitorize.config.settings import (
    CAPTURE_MODES,
    DISPLAY_DEFAULTS,
    MAX_PRESETS,
    load_display_settings,
    load_general_settings,
    load_presets,
    load_second_display_settings,
    save_display_settings,
    save_general_settings,
    save_presets,
    save_second_display_settings,
)
from monitorize.desktop.streaming_controller import StreamingController
from monitorize.platform.display_controller import DisplayController
from monitorize.platform.gpu_discovery import compatible_gpus, encoding_gpu_options, resolve_encoding_gpu
from monitorize.platform.sunshine_service import (
    clear_sunshine_portal_restore_tokens,
    find_sunshine_command,
    get_sunshine_config_dir,
    get_sunshine_config,
    get_saved_sunshine_config,
    get_sunshine_web_url,
    open_sunshine_dashboard,
    is_sunshine_running,
    is_sunshine_settings_instance,
    start_sunshine,
    stop_sunshine,
    sunshine_web_ready,
    pair_moonlight_pin,
    restart_sunshine,
    reset_sunshine_config,
    save_sunshine_config,
    save_sunshine_adapter,
    set_sunshine_codec,
    set_sunshine_encoder,
    set_sunshine_native_pen_touch,
)
from monitorize.platform.system_setup import (
    apply_system_setup, get_system_setup_status, parse_system_setup_result,
    system_setup_command, _is_flatpak, flatpak_host_setup_paths,
)
from monitorize.platform.utils import LINUX_DIR, get_local_ip
from monitorize.platform.monitorize_vkms_dbus import MonitorizeVkmsClient, VkmsCliNotFoundError
from monitorize.platform.vkms_backend import open_monitorize_vkms_install_page


def _verify_desktop_fallback(*, allow_disabled=False):
    from monitorize.platform import flatpak_remote_login
    from monitorize.platform.remote_login_identity import desktop_fallback_allowed
    from monitorize.remote_login.settings import read_settings

    if flatpak_remote_login.in_flatpak():
        status = flatpak_remote_login.enrollment()
        return (status.get('profile_variant') == 'flatpak'
                and (status.get('desktop_fallback_allowed') is True
                     or allow_disabled and status.get('enabled') is False))
    settings = read_settings()
    return (getattr(settings, 'profile_variant', 'native') == 'native'
            and (allow_disabled and not settings.enabled or desktop_fallback_allowed(settings)))


class MonitorizeBackend(QObject):
    UI_LOG_TAIL_BYTES = 16 * 1024
    _desktopFallbackFinished = pyqtSignal(object)
    configureDisplayRequestedForDraft = pyqtSignal()
    configurationChanged = pyqtSignal()
    extraDisplayFinished = pyqtSignal(int, bool, bool, str)
    extraDisplayStateChanged = pyqtSignal()

    @pyqtProperty("QVariantList", notify=extraDisplayStateChanged)
    def activeExtraDisplays(self):
        with self._independent_display_lock:
            return sorted(self._active_extra_displays)


    @pyqtSlot(int, "QVariantMap", bool, bool)
    def operateExtraDisplay(self, display_id, config, remove, vkms):
        if self._closing or display_id < 1 or self._extra_display_busy or self.virtualDisplayCleanupRunning:
            self.extraDisplayFinished.emit(display_id, remove, False, "Another display operation is in progress.")
            return
        self._extra_display_busy = True

        def work():
            try:
                message = self._operate_independent_display(display_id, config, remove, vkms)
                with self._independent_display_lock:
                    if remove:
                        self._active_extra_displays.discard(display_id)
                    else:
                        self._active_extra_displays.add(display_id)
                self.extraDisplayStateChanged.emit()
                success = True
            except Exception as exc:
                success, message = False, str(exc)
            finally:
                self._extra_display_busy = False
            self.extraDisplayFinished.emit(display_id, remove, success, message)

        self._background_executor.submit(work)

    def _operate_independent_display(self, display_id, config, remove, vkms):
        from monitorize.platform.kde_helper import stop_helper
        from monitorize.platform.monitorize_vkms_dbus import MonitorizeVkmsClient as HostVkmsClient

        name = f"Monitorize Display {display_id}"
        owner = self._independent_display_owners.get(display_id)
        if owner is not None and owner.poll() is not None:
            self._independent_display_owners.pop(display_id, None)
            owner = None
        if owner is not None:
            if not remove:
                raise ValueError(f"{name} is already active. Remove it before changing its mode.")
            stop_helper(owner)
            self._independent_display_owners.pop(display_id, None)
            if owner.returncode != 0:
                raise RuntimeError(f"{name} stopped with an error. Check desktop display settings before recreating it.")
            return ""

        managed = self._independent_vkms_generations.get(display_id)
        if managed is not None:
            if not remove:
                raise ValueError(f"{name} is already active. Remove it before changing its mode.")
            client = HostVkmsClient()
            try:
                if display_id <= 2:
                    client.remove_display(f"mon{display_id}", managed)
                else:
                    client.remove_named_display(name, managed)
            finally:
                client.close()
            self._independent_vkms_generations.pop(display_id, None)
            return ""

        if remove:
            if display_id > 2:
                client = HostVkmsClient()
                try:
                    if any(item.get("name") == name and item.get("managed") is False
                           for item in client.list_named_displays()):
                        client.remove_named_display(name)
                except VkmsCliNotFoundError:
                    if vkms:
                        raise
                finally:
                    client.close()
            return ""

        resolution = str(config.get("resolution") or "").split()
        if not resolution:
            raise ValueError("Select a resolution before creating the display.")
        if resolution[0] == "Custom...":
            width, height = int(config["custom_w"]), int(config["custom_h"])
        else:
            width, height = map(int, resolution[0].split("x"))
        fps = int(config.get("custom_fps") or config["fps"])
        if width <= 0 or height <= 0 or not 24 <= fps <= 240:
            raise ValueError("Select a valid resolution and refresh rate.")
        if vkms and display_id in (1, 2):
            # Reuse the bootstrapped managed connectors on the existing VKMS card.
            client = HostVkmsClient()
            try:
                desktop = self._detected_de.lower()
                if desktop in ("kde", "hyprland", "x11"):
                    client.require_managed_backend(desktop)
                if desktop == "hyprland":
                    from monitorize.platform.hyprland_layout import HyprlandLayout
                    HyprlandLayout().require_vkms_lifecycle()
                result = client.create_display(width, height, fps, display=f"mon{display_id}")
                if not result["created"]:
                    raise RuntimeError(f"VKMS slot {display_id} already belongs to another session.")
                self._independent_vkms_generations[display_id] = result["generation"]
            finally:
                client.close()
        elif vkms:
            client = HostVkmsClient()
            try:
                result = client.create_named_display(name, width, height, fps)
                if not result["created"]:
                    raise RuntimeError(f"{name} already belongs to another session.")
                self._independent_vkms_generations[display_id] = result["generation"]
            finally:
                client.close()
        else:
            if self._detected_de == "kde" and not os.path.isfile("/.flatpak-info"):
                self._create_independent_kde_display(display_id, name, width, height, fps)
            elif self._detected_de in ("kde", "gnome", "hyprland", "sway"):
                self._create_independent_native_display(display_id, width, height, fps)
            else:
                raise ValueError("This desktop has no native virtual display backend. Select VKMS if supported.")
        return f"{name} created."

    def _create_independent_native_display(self, display_id, width, height, fps):
        import queue
        import subprocess
        from monitorize.platform.kde_helper import stop_helper

        owner = subprocess.Popen(
            [sys.executable, "-m", "monitorize.streaming.headless_virtual_display",
             str(width), str(height), str(fps), f"independent-{display_id}", self._detected_de],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        events = queue.Queue()

        def read_output():
            with owner.stdout:
                for line in owner.stdout:
                    if line.startswith("MONITORIZE_EVENT ") or line.startswith("[ERROR]"):
                        events.put(line.strip())
            events.put(f"[ERROR] Display owner exited with status {owner.wait()}.")

        threading.Thread(target=read_output, daemon=True).start()
        try:
            try:
                line = events.get(timeout=30)
            except queue.Empty as exc:
                raise RuntimeError("Timed out waiting for the compositor to create the display.") from exc
            if line.startswith("[ERROR]"):
                raise RuntimeError(line.removeprefix("[ERROR] "))
            event = json.loads(line.removeprefix("MONITORIZE_EVENT "))
            if event.get("type") != "headless_ready" or owner.poll() is not None:
                raise RuntimeError("The compositor did not confirm a live virtual display.")
            with self._independent_display_lock:
                if self._closing:
                    raise RuntimeError("Monitorize is closing.")
                self._independent_display_owners[display_id] = owner
        except Exception:
            stop_helper(owner)
            raise

    def _create_independent_kde_display(self, display_id, name, width, height, fps):
        import subprocess
        from monitorize.platform.kde_helper import find_helper, read_helper_event, stop_helper
        from monitorize.platform.kde_virtual_monitor import configure_native_virtual_output, wait_for_output_absent

        helper = find_helper()
        if not helper:
            raise RuntimeError("KDE native display helper is missing. Re-run the Monitorize installer.")
        base = f"Monitorize-Independent-{display_id}"
        output_name = f"Virtual-{base}"
        if not wait_for_output_absent(output_name):
            raise RuntimeError(f"{output_name} is already present in KWin.")
        owner = subprocess.Popen([helper, base, name, str(width), str(height)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, bufsize=1)
        try:
            ready = read_helper_event(owner, "owner_ready")
            actual_name = ready.get("name") or output_name
            ok, _, message = configure_native_virtual_output(actual_name, width, height, fps)
            if not ok or owner.poll() is not None:
                raise RuntimeError(message or "KWin virtual display owner exited.")
            with self._independent_display_lock:
                if self._closing:
                    raise RuntimeError("Monitorize is closing.")
                self._independent_display_owners[display_id] = owner
        except Exception:
            stop_helper(owner)
            raise

    configurationApplyFinished = pyqtSignal(bool, str)
    themeModeChanged = pyqtSignal()
    accentChanged = pyqtSignal()
    sunshineSettingsChanged = pyqtSignal()
    sessionChanged = pyqtSignal()
    detectedDeChanged = pyqtSignal(str)
    localIpChanged = pyqtSignal(str)
    isStreamingChanged = pyqtSignal(bool)
    streamingStartFailed = pyqtSignal()
    vkmsRecoveryRequired = pyqtSignal()
    streamingCodecMismatch = pyqtSignal(str)
    streamingStatusChanged = pyqtSignal(str)
    sessionErrorChanged = pyqtSignal()
    logAppended = pyqtSignal(str, str)
    secondStreamActiveChanged = pyqtSignal(bool)
    configureDisplayRequested = pyqtSignal()
    clientDisplaySettingsChanged = pyqtSignal()
    presetsChanged = pyqtSignal()
    presetLaunchStatusChanged = pyqtSignal(str)
    systemSetupAvailableChanged = pyqtSignal(bool)
    systemSetupPendingChanged = pyqtSignal(bool)
    setupCompletionQuitRequested = pyqtSignal()
    streamingBackendChanged = pyqtSignal(str)
    vkmsHelperAvailabilityChanged = pyqtSignal()
    _vkmsWorkerFinished = pyqtSignal(bool, str, bool)
    _updateChecked = pyqtSignal(str, object)
    updateNotice = pyqtSignal(str, str)
    updateStatusChanged = pyqtSignal()
    virtualDisplayCleanupChanged = pyqtSignal()
    virtualDisplayCleanupFinished = pyqtSignal(bool, str)
    uiVisibleChanged = pyqtSignal(bool)
    systemSetupFinished = pyqtSignal("QVariantMap")
    systemSetupProgressReady = pyqtSignal("QVariantMap")
    systemSetupStatusReady = pyqtSignal(int, "QVariantMap")
    _setupStatusChecked = pyqtSignal(int, object)
    firewallScopeReady = pyqtSignal('QVariantMap')
    systemSetupAttentionChanged = pyqtSignal()
    _firewallScopeWorkerFinished = pyqtSignal(int, object)
    bootWifiChanged = pyqtSignal()
    bootWifiFinished = pyqtSignal("QVariantMap")
    systemSetupRunningChanged = pyqtSignal(bool)
    pairMoonlightFinished = pyqtSignal(int, bool, str)
    pairingRunningChanged = pyqtSignal(bool)
    _pairingWorkerFinished = pyqtSignal(int, bool, str)
    encodingGpuOptionsReady = pyqtSignal(int, str, "QVariant")
    _encodingGpuWorkerFinished = pyqtSignal(int, str, object)
    mirrorScreensChanged = pyqtSignal()
    mirrorOutputsReady = pyqtSignal(int, "QVariant")
    _mirrorWorkerFinished = pyqtSignal(int, object, object)
    sunshineChoicesSavingChanged = pyqtSignal(bool)
    sunshineChoicesFinished = pyqtSignal(int, bool, str)
    _sunshineChoicesWorkerFinished = pyqtSignal(int, bool, str)
    sunshineSettingsRevisionChanged = pyqtSignal(int)

    vkmsManagementChanged = pyqtSignal()
    vkmsMaintenanceRecoveryRequested = pyqtSignal('QVariantMap')
    vkmsAuthorizationReady = pyqtSignal("QVariantMap")
    vkmsAuthorizationChanged = pyqtSignal("QVariantMap")
    _vkmsAuthorizationWorkerFinished = pyqtSignal("QVariantMap")
    remoteLoginChanged = pyqtSignal()
    remoteLoginSetupChanged = pyqtSignal()
    remoteLoginSetupFinished = pyqtSignal("QVariantMap")
    remoteLoginRepairOptionsReady = pyqtSignal("QVariantMap")
    _remoteLoginRepairOptionsWorkerFinished = pyqtSignal("QVariantMap")
    remoteLoginSetupBlocked = pyqtSignal(str)
    recoveryDecisionRequested = pyqtSignal("QVariantMap")
    recoveryOperationFinished = pyqtSignal("QVariantMap")
    _remoteLoginSetupWorkerFinished = pyqtSignal("QVariantMap")

    def __init__(self, de, parent=None):
        super().__init__(parent)
        self._detected_de = de
        self._ui_visible = False
        self._session_errors = []
        self._display_errors = {}
        self._observed_runtime_errors = set()
        self._observed_remote_error = ""
        self.native_compositor_resolver = None
        self._settings_instance = None
        self._settings_deadline = 0.0
        self._settings_message = ""
        self._settings_timer = QTimer(self)
        self._settings_timer.setInterval(250)
        self._settings_timer.timeout.connect(self._poll_sunshine_settings)
        self._virtual_display_cleanup_process = None
        self._system_setup_process = None
        self._system_setup_request_id = None
        self._system_setup_is_vkms_auth = False
        self._system_setup_cancelled = False
        self._background_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="monitorize-ui")
        self._update_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="monitorize-updates")
        self._remote_runtime_closures = []
        self._closing = False
        self._extra_display_busy = False
        self._independent_display_owners = {}
        self._active_extra_displays = set()
        self._independent_vkms_generations = {}
        self._independent_display_lock = threading.Lock()
        self._firewall_scope_status = {'available': False, 'checking': True, 'scope_current': None}
        self._firewall_scope_busy = False
        self._firewall_scope_checked_at = 0.0
        self._firewall_scope_generation = 0
        self._system_setup_attention = ''
        self._firewall_scope_monitor = False
        self._firewall_scope_poll_paused = False
        self._firewallScopeWorkerFinished.connect(self._finish_firewall_scope)
        from monitorize.desktop.incoming_pairing import IncomingPairing
        self._incoming_pairing = IncomingPairing(self)
        from monitorize.desktop.kms_authorization import KmsAuthorization
        self._kms_authorization = KmsAuthorization(self)
        self._kms_authorization.changed.connect(self.sessionChanged)
        self._kms_authorization.changed.connect(self.configurationChanged)
        self._vkms_management = None
        self._vkms_authorization_busy = False
        self._vkmsAuthorizationWorkerFinished.connect(self._finish_vkms_authorization)
        self._remote_login = None
        self._remote_setup_busy = False
        self._pending_login_after_boot_disable = -1
        self._remote_repair_options_busy = False
        self._remote_repair_options = {'repair_kind': '', 'repair_needed': False, 'repair_message': ''}
        self._last_remote_login_status = None
        self._remoteLoginRepairOptionsWorkerFinished.connect(self._finish_remote_repair_options)
        self._remoteLoginSetupWorkerFinished.connect(self._finish_remote_login_setup)
        self._boot_wifi_client = None
        self._boot_wifi_profiles = []
        self._boot_wifi_status = {"code": "checking", "message": "Check NetworkManager Wi-Fi settings."}
        self._pairing_serial = 0
        self._pairing_active = 0
        self._pairingWorkerFinished.connect(self._finish_pairing)
        self._gpu_request_serial = 0
        self._encodingGpuWorkerFinished.connect(self._finish_gpu_options)
        self._mirror_request_serial = 0
        self._mirrorWorkerFinished.connect(self._finish_mirror_outputs)
        self._observed_screens = []
        self._sunshine_save_pending = {}
        self._sunshine_save_active = None
        self._sunshine_save_serial = 0
        self._sunshine_settings_revision = 0
        self._pending_session_start = False
        self._pending_listeners_only = False
        self._listen_on_open_attempted = False
        self._compositor_start_pending = False
        self._compositor_ready = False
        self._session_start_generation = 0
        self._sunshineChoicesWorkerFinished.connect(self._finish_sunshine_choices)
        self._local_ip = get_local_ip()
        self._sunshine_available = find_sunshine_command(1) is not None
        from monitorize.desktop.system_accent import system_accent
        self._accent_source = system_accent(QGuiApplication.instance())
        self._accent_source.changed.connect(self._on_system_accent_changed)
        if isinstance(QGuiApplication.instance(), QGuiApplication):
            scheme_changed = getattr(QGuiApplication.styleHints(), 'colorSchemeChanged', None)
            if scheme_changed is not None:
                scheme_changed.connect(self._on_system_accent_changed)
        general = load_general_settings()
        if general.get("use_system_accent", False):
            self._accent_source.refresh()
        self._streaming_backend = general.get("streaming_backend", "sunshine")
        self._web_settings_enabled = general.get("sunshine_web_settings_enabled", False)
        if not self._sunshine_available:
            self._streaming_backend = "none"
        self.streaming = StreamingController(de, self._local_ip, self)
        self.streaming.streaming_backend = self._streaming_backend
        from monitorize.desktop.session import Session
        self.session = Session(self.streaming, self)
        self.session.changed.connect(self.sessionChanged)
        self.session.changed.connect(lambda: self.isStreamingChanged.emit(self.session.active))
        self.session.changed.connect(self._resume_vkms_preset)
        from monitorize.desktop.remote_login_runtime import RemoteLoginRuntime
        self._remote_login = RemoteLoginRuntime(self)
        self._remote_login.changed.connect(self._remote_login_changed)
        self._desktop_fallback=False
        self._desktop_fallback_pending=False
        self._desktop_fallback_generation=0
        self._desktopFallbackFinished.connect(self._finish_desktop_fallback)
        try:
            self._desktop_fallback = self._remote_login.enabled and _verify_desktop_fallback()
        except (OSError,ValueError):pass
        if self._desktop_fallback:
            self._remote_login.timer.stop();self._remote_login.enabled=False
        from monitorize.desktop.configuration_state import ConfigurationState
        from monitorize.desktop.restart_transaction import RestartTransaction
        from monitorize.platform.session_layout import layout_modes
        allowed_behaviors = layout_modes(self._detected_de)
        effective_behavior = general.get("display_behavior", "extend")
        if effective_behavior not in allowed_behaviors:
            effective_behavior = allowed_behaviors[0]
        effective_general = dict(
            general,
            display_behavior=effective_behavior,
            streaming_backend="sunshine" if self._remote_login.enabled else self._streaming_backend,
        )
        self._streaming_backend = effective_general["streaming_backend"]
        self.streaming.streaming_backend = self._streaming_backend
        primary=load_display_settings()
        # Remote services use explicit KMS independently of the saved Auto choice.
        self.configuration_state = ConfigurationState(primary, load_second_display_settings(), effective_general)
        # Persisted intent is not evidence that a stream has ever started.
        self._verified_configuration = None
        self.session.runtime_configuration = copy.deepcopy(self.configuration_state.applied)
        self._restart = RestartTransaction(self._stop_owned_session, self._owned_session_stopped,
            self._launch_configuration, self._configuration_ready, self._configuration_failure,
            self._accept_configuration, self)
        self._restart.changed.connect(self.configurationChanged)
        self._restart.finished.connect(self._restart_finished)
        self._diagnostic_log_cache = {}
        self._presets = load_presets()
        self._preset_launch_status = ""
        self._vkms_resolution_options = [
            "1280x720", "1280x800", "1920x1080", "1920x1200",
            "2560x1440", "2560x1600", "3840x2160", "Custom...",
        ]
        self._vkms_helper_available = False
        self._vkms_install_required = False
        self._vkms_status_message = "Checking host monitorize-vkms…"
        self._vkms_check_running = False
        self._update_status = {
            "project": update_versions.update_status(update_versions.project_version()),
            "vkms": update_versions.update_status(""),
        }
        self._update_results = {}
        self._update_checks = set()
        self._update_queued = set()
        self._vkms_update_reminders = False
        self._vkms_pending_start = None
        self._vkms_pending_preset = None
        self.streaming.primaryReadyChanged.connect(self._resume_vkms_preset)
        self._vkmsWorkerFinished.connect(self._finish_vkms_check)
        self._updateChecked.connect(self._finish_update_check)
        self._setup_status_serial = 0
        self._setupStatusChecked.connect(self._finish_setup_status)
        # The page checks host authorization and devices in its worker.
        self._system_setup_available = (bool(flatpak_host_setup_paths()) if _is_flatpak()
                                        else bool(get_system_setup_status(check_package_owner=False)["available"]))
        self._system_setup_decided = bool(
            general.get("system_setup_decided", False)
        )
        self.streaming.streamingChanged.connect(self.isStreamingChanged)
        self.streaming.startFailed.connect(self.streamingStartFailed)
        self.streaming.vkmsRecoveryRequired.connect(self.vkmsRecoveryRequired)
        self.streaming.codecMismatch.connect(self.streamingCodecMismatch)
        self.streaming.statusChanged.connect(self.streamingStatusChanged)
        self.streaming.secondStreamChanged.connect(self.secondStreamActiveChanged)
        self.streaming.logAppended.connect(app_log.write)
        self.streaming.logAppended.connect(self.logAppended)
        self.streaming.errorReported.connect(self._remember_session_error)
        # Retain failures independently of status text, cleanup and QML page lifetime.
        self.configurationApplyFinished.connect(self._remember_session_failure)
        self.virtualDisplayCleanupFinished.connect(self._remember_session_failure)
        self.streamingStartFailed.connect(self._remember_streaming_failure)
        self.streamingCodecMismatch.connect(self._remember_codec_failure)
        self.remoteLoginSetupBlocked.connect(self._remember_session_error)
        self.sunshineChoicesFinished.connect(
            lambda instance, success, message: self._remember_session_failure(success, message)
        )
        self.session.changed.connect(self._remember_runtime_errors)
        self.network_timer = QTimer(self)
        self.network_timer.setInterval(5000)
        self.network_timer.timeout.connect(self._check_network_ip)
        self.network_timer.start()
        app = QGuiApplication.instance()
        if app is not None and hasattr(app, "screens"):
            app.screenAdded.connect(self._screen_added)
            app.screenRemoved.connect(self._screen_removed)
            for screen in app.screens():
                self._observe_screen(screen)

    def _observe_screen(self, screen):
        if screen in self._observed_screens:
            return
        self._observed_screens.append(screen)
        for name in ("geometryChanged", "refreshRateChanged"):
            signal = getattr(screen, name, None)
            if signal is not None:
                signal.connect(self._screen_output_changed)

    def _screen_added(self, screen):
        self._observe_screen(screen)
        self.mirrorScreensChanged.emit()

    def _screen_removed(self, screen):
        if screen in self._observed_screens:
            self._observed_screens.remove(screen)
            for name in ("geometryChanged", "refreshRateChanged"):
                signal = getattr(screen, name, None)
                if signal is not None:
                    try:
                        signal.disconnect(self._screen_output_changed)
                    except (TypeError, RuntimeError):
                        pass
        self.mirrorScreensChanged.emit()

    def _screen_output_changed(self, *_args):
        self.mirrorScreensChanged.emit()

    @pyqtProperty(str, notify=detectedDeChanged)
    def detectedDe(self):
        return self._detected_de

    @pyqtSlot(result=bool)
    def ensureNativeCompositor(self):
        """Resolve an unknown compositor only when native creation is requested."""
        if self._detected_de:
            return True
        if self.native_compositor_resolver is None:
            return False
        selected = self.native_compositor_resolver()
        if selected not in ("kde", "gnome", "hyprland", "sway"):
            return False
        self._detected_de = selected
        self.streaming.de = selected
        self.detectedDeChanged.emit(selected)
        return True

    @pyqtProperty(bool, notify=uiVisibleChanged)
    def uiVisible(self):
        return self._ui_visible

    @pyqtProperty(QObject, constant=True)
    def incomingPairing(self):
        return self._incoming_pairing

    def set_ui_visible(self, visible):
        visible = bool(visible)
        if visible != self._ui_visible:
            self._ui_visible = visible
            self.uiVisibleChanged.emit(visible)

    @pyqtSlot(result=str)
    def sessionLog(self):
        """Return every currently retained Monitorize and Sunshine log source."""
        sources = [
            ("Sunshine instance 1", Path(get_sunshine_config_dir(1)) / "sunshine.log"),
            ("Sunshine instance 2", Path(get_sunshine_config_dir(2)) / "sunshine.log"),
            ("Monitorize", app_log.LOG_FILE),
        ]
        sections = []
        for label, path in sources:
            try:
                state = path.stat()
                signature = (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns)
            except OSError:
                signature = None
            cached = self._diagnostic_log_cache.get(label)
            if cached is not None and cached[0] == path and cached[1] == signature:
                content = cached[2]
            else:
                content = app_log.read_tail(path, max_bytes=self.UI_LOG_TAIL_BYTES)
                self._diagnostic_log_cache[label] = (path, signature, content)
            if content:
                sections.append(f"===== {label} =====\n{content}")
        return "\n\n".join(sections) or "No retained diagnostic logs yet."

    @pyqtSlot(int, result=bool)
    def openDiagnosticLog(self, source):
        if source == 0:
            path = Path(app_log.LOG_FILE)
        elif source in (1, 2):
            path = Path(get_sunshine_config_dir(source)) / "sunshine.log"
        else:
            return False
        return path.is_file() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    @pyqtProperty(bool, notify=remoteLoginSetupChanged)
    def remoteLoginSetupBusy(self):
        return self._remote_setup_busy

    @pyqtProperty(str, notify=remoteLoginSetupChanged)
    def remoteLoginSetupProgress(self):
        return getattr(self,'_recovery_stage','') if self._remote_setup_busy else ''

    @pyqtSlot(result="QVariantMap")
    def getRemoteLoginSetupStatus(self):
        from monitorize.platform.system_setup import (
            apply_source_install_repair_options,
            remote_login_setup_status,
        )
        # Enrollment must be current when setup completion handlers read enabled.
        # Package database queries and source-engine hashing belong off the GUI thread.
        status = remote_login_setup_status(include_repair_options=False)
        self._last_remote_login_status = dict(status)
        status = apply_source_install_repair_options(status, self._remote_repair_options)
        self._refresh_remote_repair_options()
        return {**status, **self._remote_repair_options}

    def _refresh_remote_repair_options(self):
        if os.path.isfile('/.flatpak-info') or self._closing or self._remote_repair_options_busy:
            return
        self._remote_repair_options_busy = True

        def work():
            from monitorize.platform.remote_login_repair import repair_options
            try:
                result = repair_options()
            except Exception as error:
                result = {'repair_kind': '', 'repair_needed': False, 'repair_message': str(error)}
            try:
                self._remoteLoginRepairOptionsWorkerFinished.emit(result)
            except RuntimeError:
                pass

        self._background_executor.submit(work)

    @pyqtSlot('QVariantMap')
    def _finish_remote_repair_options(self, result):
        self._remote_repair_options_busy = False
        if self._closing:
            return
        self._remote_repair_options = dict(result)
        payload = dict(self._remote_repair_options)
        last_status = getattr(self, '_last_remote_login_status', None)
        if last_status is not None:
            from monitorize.platform.system_setup import (
                _can_install_source_remote_login,
                apply_source_install_repair_options,
            )
            if _can_install_source_remote_login(last_status):
                updated = apply_source_install_repair_options(last_status, self._remote_repair_options)
                payload.update(
                    available=updated['available'],
                    live_available=updated['live_available'],
                    install_source=bool(updated.get('install_source')),
                    message=updated['message'],
                )
        self.remoteLoginRepairOptionsReady.emit(payload)

    @pyqtSlot(str)
    def copySettingsMessage(self, message):
        QGuiApplication.clipboard().setText(message)

    @pyqtSlot()
    def repairRemoteLogin(self):
        if self._remote_setup_busy or self._closing:
            return
        # The worker rechecks package ownership before staging any changes.
        options = self._remote_repair_options
        if not options['repair_kind']:
            self.remoteLoginSetupFinished.emit({'success': False, 'repair': True, 'message': options['repair_message']})
            return
        self._recovery_operations().begin('source_repair')

    def _recovery_operations(self):
        if getattr(self,'_operations',None) is None:
            from monitorize.desktop.recovery_operations import RecoveryOperations
            self._operations=RecoveryOperations(self)
            self._operations.decisionRequested.connect(self.recoveryDecisionRequested.emit)
        return self._operations

    @pyqtSlot(bool)
    def recoverRemoteLogin(self,disable_boot):
        if disable_boot:self.configureRemoteLogin(False)
        else:self._recovery_operations().begin('maintenance_resume')

    @pyqtSlot()
    def requestSystemRestart(self):self._recovery_operations().begin('reboot')

    @pyqtSlot()
    def requestSessionLogout(self):self._recovery_operations().begin('logout')

    @pyqtSlot()
    def recoverVkmsHost(self):
        self._recovery_operations().begin('host_recovery')

    @pyqtSlot(bool)
    @pyqtSlot(bool, int)
    def queueBootStartupChange(self, enabled, login_after_disable=-1):
        if self._remote_setup_busy or self._closing:
            return
        self._pending_login_after_boot_disable = (
            int(login_after_disable) if (not enabled and login_after_disable in (0, 1)) else -1
        )
        generation = self._session_start_generation
        self._remote_setup_busy = True
        self.remoteLoginSetupChanged.emit()

        def apply():
            self._remote_setup_busy = False
            if self._closing:
                return
            if generation != self._session_start_generation:
                self._pending_login_after_boot_disable = -1
                self.remoteLoginSetupFinished.emit({
                    'success': False, 'cancelled': True,
                    'message': 'The session changed. Request the startup change again.',
                })
            else:
                self.configureRemoteLogin(enabled)
            if not self._remote_setup_busy:
                self.remoteLoginSetupChanged.emit()

        # Give Qt a frame to paint the toggle before synchronous setup preflight.
        QTimer.singleShot(50, apply)

    @pyqtSlot(bool)
    def configureRemoteLogin(self, enabled):
        if self._remote_setup_busy or self._closing:return
        if self.applyingConfiguration or self.systemSetupRunning:
            self._report_startup_result({"success":False,"message":"Wait for Apply or Restart to finish before changing remote-login setup."})
            return
        if enabled and str(load_display_settings().get('sunshine_capture','auto')).strip().lower() not in ('auto','kms'):
            message='Select KMS or Monitorize Auto in Sunshine settings before enabling Start at boot.'
            self._report_startup_result({'success':False,'message':message})
            self.remoteLoginSetupBlocked.emit(message)
            return
        if getattr(self,'_live_setup',None) is None:
            from monitorize.desktop.remote_login_setup import RemoteLoginSetupCoordinator
            self._live_setup=RemoteLoginSetupCoordinator(self)
            self._live_setup.finished.connect(self._report_startup_result)
            self._live_setup.interruptionRequested.connect(self.recoveryDecisionRequested.emit)
        self._live_setup.begin(enabled)

    def _apply_pending_login_after_boot_disable(self, result):
        pending = getattr(self, '_pending_login_after_boot_disable', -1)
        if pending not in (0, 1):
            return result
        if result.get('repair') and not result.get('request_completed'):
            if result.get('cancelled'):
                self._pending_login_after_boot_disable = -1
            return result
        if result.get('success'):
            self._pending_login_after_boot_disable = -1
            if not self.remoteLoginEnabled:
                error = self.setAutostartEnabled(pending == 1)
                if error:
                    return {**result, 'success': False, 'message': error, 'autostart_applied': True}
                return {**result, 'autostart_applied': True}
        elif result.get('cancelled'):
            self._pending_login_after_boot_disable = -1
        return result

    def _report_startup_result(self, result):
        from monitorize.config.settings import save_startup_feedback

        result = self._apply_pending_login_after_boot_disable(result)
        save_startup_feedback(result)
        self.remoteLoginSetupFinished.emit(result)

    @pyqtSlot(str,bool)
    def resolveRecoveryDecision(self,request_id,accepted):
        coordinator=getattr(self,'_live_setup',None)
        if coordinator is not None:coordinator.resolve(request_id,accepted)
        operations=getattr(self,'_operations',None)
        if operations is not None:operations.resolve(request_id,accepted)

    @pyqtSlot(bool)
    def configureLoginVirtualDisplay(self, enabled):
        if self.applyingConfiguration:
            self.remoteLoginSetupFinished.emit({"success":False,"message":"Wait for Apply or Restart to finish before changing login-screen settings."})
            return
        if self._remote_setup_busy or self._closing:return
        self._remote_setup_busy=True
        self.remoteLoginSetupChanged.emit()
        def work():
            from monitorize.platform.system_setup import apply_login_virtual_display
            try:result=apply_login_virtual_display(enabled)
            except Exception:result={"success":False,"message":"Login-screen settings could not be saved. Check the saved option before retrying."}
            self._remoteLoginSetupWorkerFinished.emit({**result,"primary_display_setting":True})
        self._background_executor.submit(work)

    @pyqtSlot(result=int)
    def getDisplayIdleTimeout(self):
        from monitorize.config.settings import load_display_idle_timeout
        return load_display_idle_timeout()

    @pyqtSlot(int)
    def configureDisplayIdleTimeout(self, seconds):
        if self._remote_setup_busy or self._closing:return
        self._remote_setup_busy=True
        self.remoteLoginSetupChanged.emit()
        def work():
            from monitorize.platform.system_setup import apply_general_display_idle_timeout
            try:result=apply_general_display_idle_timeout(seconds)
            except Exception:result={"success":False,"message":"Display timeout could not be saved. Refresh Settings before retrying."}
            self._remoteLoginSetupWorkerFinished.emit({**result,"timeout_setting":True})
        self._background_executor.submit(work)

    def _finish_remote_login_setup(self, result):
        if self._closing:
            return
        result=dict(result)
        live_pending=result.pop('_live_pending',False)
        reset_runtime=result.pop('_reset_remote_runtime',False)
        if not live_pending:self._remote_setup_busy = False
        if result.get('primary_display_setting') or result.get('timeout_setting'):
            # This changes next boot only. Preserve the active desktop runtime.
            self.remoteLoginSetupChanged.emit()
            self.remoteLoginSetupFinished.emit(result)
            return
        from monitorize.desktop.remote_login_runtime import RemoteLoginRuntime
        previous_enabled=self.remoteLoginEnabled
        # A timeout or partial user-unit failure can follow a successful root
        # enrollment change. Always reread the actual enrollment.
        if live_pending and not reset_runtime and self._remote_login is not None:
            self._remote_login.refresh_enrollment()
        else:
            if self._remote_login is not None:self._close_remote_runtime()
            self._remote_login = RemoteLoginRuntime(self)
            self._remote_login.changed.connect(self._remote_login_changed)
        if live_pending and result.get('configured'):
            self._desktop_fallback_generation+=1
            self._desktop_fallback_pending=False
            try:
                self._desktop_fallback = _verify_desktop_fallback()
            except (OSError,ValueError):self._desktop_fallback=True
        if self._desktop_fallback:
            self._remote_login.timer.stop();self._remote_login.enabled=False
        self._verified_configuration=None
        if self.remoteLoginEnabled:
            for bundle in (self.configuration_state.applied,self.configuration_state.saved,self.configuration_state.draft):
                bundle['streaming_backend']='sunshine'
            self._streaming_backend='sunshine';self.streaming.streaming_backend='sunshine'
            self.session.runtime_configuration=copy.deepcopy(self.configuration_state.applied)
            self.configurationChanged.emit();self.clientDisplaySettingsChanged.emit()
        elif previous_enabled:
            error=self._reconcile_desktop_configuration()
            if error:result={**result,'success':False,'partial':True,'message':error}
        self.remoteLoginSetupChanged.emit()
        self._remote_login_changed()
        if not live_pending:
            result = self._apply_pending_login_after_boot_disable(result)
            self.remoteLoginSetupFinished.emit(result)

    def _reconcile_desktop_configuration(self):
        from monitorize.desktop.configuration_state import save_bundle
        target=copy.deepcopy(self.configuration_state)
        target.reconcile_desktop_capture(self._detected_de)
        error=''
        try:
            if target.saved != self.configuration_state.saved:save_bundle(target.saved)
        except OSError as exc:
            # Publish corrected choices as an unsaved draft only. Disk and saved
            # state must continue to agree when persistence fails.
            self.configuration_state.draft=target.draft
            error='Desktop capture settings could not be saved: '+str(exc)+'. Use Apply or Restart to retry.'
        else:
            self.configuration_state=target
            self.session.runtime_configuration=copy.deepcopy(target.applied)
        self._verified_configuration=None
        self.configurationChanged.emit();self.clientDisplaySettingsChanged.emit()
        return error

    def _remote_login_changed(self):
        if self._closing:
            return
        if getattr(self._remote_login,'compositor_variant',None):
            ready=self._remote_login.status.get('compositor_ready') is True
            if self._compositor_ready and not ready:
                if self.sessionRunning or self.session.busy:
                    self._compositor_start_pending=True
                    self._listen_on_open_attempted=False
                self.session.stop()
            self._compositor_ready=ready
            if ready and self._compositor_start_pending:
                self.startConfiguredListeners()
        status = self._remote_login.status
        error = self._remote_login.message if status.get('state') in ('error', 'unavailable') else ""
        previous_error = self._observed_remote_error
        recovered = status.get('listening') is True and not error
        if previous_error and recovered:
            changed = False
            if self._display_errors.get(1) == previous_error:
                del self._display_errors[1]
                changed = True
            if previous_error in self._session_errors:
                self._session_errors.remove(previous_error)
                changed = True
            if changed:
                self.sessionErrorChanged.emit()
        if error and error != previous_error:
            self._remember_session_error(error)
        if error or recovered:
            self._observed_remote_error = error
        self.remoteLoginChanged.emit()
        self.sessionChanged.emit()
        self.streamingStatusChanged.emit(self.streamingStatus)
        self.isStreamingChanged.emit(self.isStreaming)

    @pyqtProperty(bool, notify=remoteLoginChanged)
    def remoteLoginEnabled(self):
        runtime = getattr(self, "_remote_login", None)
        return runtime is not None and runtime.enabled and not getattr(self,'_desktop_fallback',False)


    @pyqtProperty(str, notify=remoteLoginChanged)
    def remoteLoginMessage(self):
        return self._remote_login.message if getattr(self, "remoteLoginEnabled", False) else ""

    @pyqtProperty(str, notify=remoteLoginChanged)
    def remoteLoginState(self):
        return self._remote_login.status.get("state", "unavailable") if getattr(self, "remoteLoginEnabled", False) else "disabled"

    @pyqtProperty("QVariant", notify=sessionChanged)
    def sessionDisplays(self):
        if getattr(self, "remoteLoginEnabled", False):
            return []
        return self.session.cards()

    @pyqtProperty(bool, notify=sessionChanged)
    def sessionHasDisplays(self):
        return self.session.count > 0

    @pyqtProperty(bool, notify=sessionChanged)
    def sessionPendingDisplays(self):
        return self.session.pending_displays

    @pyqtProperty(bool, notify=sessionChanged)
    def sessionBusy(self):
        if getattr(self, '_vkms_management', None) is not None and self._vkms_management.busy:return True
        if self._kms_authorization.busy:return True
        if getattr(self,'_desktop_fallback_pending',False):return True
        if getattr(self, "remoteLoginEnabled", False):
            return self._remote_login.busy
        return self.session.busy or self._vkms_pending_start is not None or self._vkms_pending_preset is not None or bool(self.streaming._vkms_retiring)

    @pyqtProperty(bool, notify=sessionChanged)
    def sessionRunning(self):
        if getattr(self, "remoteLoginEnabled", False):
            return self._remote_login.status.get("listening", False) or self._remote_login.status.get("capture_ready", False)
        if self.session.client_runtime and self.session.client_runtime.active:
            return self.session.ready
        return self.streaming.streaming and self.streaming.primary_ready

    @pyqtProperty(str, notify=sessionChanged)
    def sessionMode(self):
        return self.session.mode

    @pyqtProperty(int, notify=sessionChanged)
    def sessionMaxDisplays(self):
        return self.session.max_displays

    @pyqtSlot()
    def addSessionDisplay(self):
        self.session.add()

    def _remote_unavailable(self):
        return self.remoteLoginEnabled and self._remote_login.status.get('state') in ('unavailable','error')

    def _request_desktop_fallback(self, action):
        if self._desktop_fallback_pending or self._closing:return
        self._desktop_fallback_pending=True
        self._desktop_fallback_generation+=1
        generation=self._desktop_fallback_generation
        self.sessionChanged.emit()
        def work():
            from monitorize.platform.system_setup import prepare_desktop_fallback
            try:result=prepare_desktop_fallback()
            except Exception as exc:result={'success':False,'message':'Desktop fallback failed: '+str(exc)}
            result=dict(result,action=action,generation=generation)
            self._desktopFallbackFinished.emit(result)
        self._background_executor.submit(work)

    def _finish_desktop_fallback(self, result):
        if self._closing:return
        self._desktop_fallback_pending=False
        if not result.get('success'):
            self.configurationApplyFinished.emit(False,result.get('message','Could not release boot-service ownership.'))
            self.sessionChanged.emit()
            return
        # A successful helper reply is not permission to bypass Sunshine's
        # independent ownership guard. Verify the same boot/session grant before
        # changing the UI runtime or starting an ordinary Mirror/Extend listener.
        try:
            if not _verify_desktop_fallback(allow_disabled=True):
                raise RuntimeError('Desktop handoff permission could not be verified for this login. Refresh remote-login setup and retry; normal streaming was not started.')
        except (OSError,ValueError,RuntimeError) as error:
            self.configurationApplyFinished.emit(False,str(error))
            self.sessionChanged.emit()
            return
        # Enrollment remains on disk; only this desktop uses ordinary hosting.
        self._desktop_fallback=True
        self._close_remote_runtime()
        self._remote_login.enabled=False
        error=self._reconcile_desktop_configuration()
        self.remoteLoginChanged.emit();self.sessionChanged.emit()
        if result['generation']!=self._desktop_fallback_generation:return
        if error:
            self.configurationApplyFinished.emit(False,error)
            return
        action=result['action']
        if action=='apply':self.applyConfiguration()
        elif action=='restart':self.restartSession()
        else:self._resume_fallback_start(result['generation'], time.monotonic() + 30)

    def _resume_fallback_start(self, generation, deadline):
        if self._closing or generation != self._desktop_fallback_generation:
            return
        try:
            if self._owned_session_stopped():
                self.startSession()
                return
            if time.monotonic() >= deadline:
                raise RuntimeError('Timed out waiting for display recovery. Check Diagnostics & logs, then retry Start.')
        except (OSError, RuntimeError) as error:
            self.configurationApplyFinished.emit(False, str(error))
            return
        QTimer.singleShot(100, lambda: self._resume_fallback_start(generation, deadline))

    @pyqtSlot()
    def startSession(self):
        if self.applyingConfiguration:return
        if self._remote_unavailable():
            self._request_desktop_fallback('start')
            return
        self._session_start_generation += 1
        self._pending_listeners_only = False
        self._clear_display_errors()
        if not self._authorize_kms(self.configuration_state.applied, "start"):
            return
        self._start_session_checked()

    def _authorize_kms(self, bundle, action):
        """Authorize a foreground launch or configuration change."""
        expected = copy.deepcopy(bundle)
        generation = self._session_start_generation

        def completed(success, message, instance):
            if self._closing or generation != self._session_start_generation:
                return
            current = (self.configuration_state.draft if action == "apply"
                       else self.configuration_state.applied)
            if expected != current:
                success, message = False, "Configuration changed during authorization. Click Start or Restart again."
            if not success:
                message = ("Display 2: " if instance == 2 else "") + message
                self._remember_session_error(message, instance)
                if action == "apply":
                    self.configurationApplyFinished.emit(False, message)
                else:
                    self.streaming._set_status(message)
                self.sessionChanged.emit()
                return
            # All selected paths and file identities have been rechecked. Do not
            # call ensure again: cancellation/failure must never cause a prompt loop.
            if action == "apply":
                self._apply_kms_verified = expected
                try:self.applyConfiguration()
                finally:self._apply_kms_verified = None
            else:
                self._start_session_checked()

        ready = self._kms_authorization.ensure(expected, self._detected_de,
                                               self.remoteLoginEnabled, completed)
        if not ready and self._kms_authorization.busy:
            self.streaming._set_status("Waiting for administrator authorization…")
        return ready

    def startConfiguredListeners(self, *, interactive=False):
        """Start hosting once per genuine launch; tray restoration is handled by the window."""
        if getattr(self, "remoteLoginEnabled", False):
            return
        if self._listen_on_open_attempted or self._closing:
            return
        compositor_handoff=bool(getattr(getattr(self,'_remote_login',None),'compositor_variant',None))
        if compositor_handoff and (not self._compositor_ready or self.session.busy):
            self._compositor_start_pending=True
            return
        self._compositor_start_pending=False
        self._listen_on_open_attempted = True
        if (self._streaming_backend != "sunshine"
                or not (compositor_handoff or getattr(self.session, "mode", "Extend") == "Mirror" or self.session.has_client_cards())):
            return
        self._pending_listeners_only = getattr(self.session, "mode", "Extend") != "Mirror"
        if interactive and self._pending_listeners_only:
            applied = self.configuration_state.applied
            if applied["primary"].get("virtual_display_creator") == "vkms":
                if not self._authorize_kms(applied, "start"):
                    return
        self._start_session_checked()

    def _start_session_checked(self, checked=False):
        if self._remote_unavailable():
            self._request_desktop_fallback('start')
            return
        if getattr(self, "remoteLoginEnabled", False):
            self._remote_login.start()
            return
        if self.streaming._vkms_retiring:
            self.streaming._set_status("VKMS displays are still stopping — please wait")
            return
        if self.sunshineChoicesSaving:
            self._pending_session_start = True
            return
        if self.virtualDisplayCleanupRunning:
            return
        config = self.session.configuration()
        compositor_handoff=bool(getattr(getattr(self,'_remote_login',None),'compositor_variant',None))
        if compositor_handoff and not self._compositor_ready:
            self.streaming._set_status('Waiting for Remote Login to release the login-screen stream.')
            return
        if compositor_handoff and config['display_type']=='Extend' and config['virtual_display_creator']!='native':
            self.streaming._set_error('Choose Compositor for this Remote Login enrollment, or disable Start at boot before switching to VKMS.')
            return
        if (config["display_type"] == "Extend"
                and config["virtual_display_creator"] == "vkms"):
            if not checked:
                self._vkms_pending_start = ("session", None)
                self.refreshVkmsHelperAvailability()
                self.sessionChanged.emit()
                return
        if (config["display_type"] == "Extend"
                and config["virtual_display_creator"] == "native"
                and not self.ensureNativeCompositor()):
            return
        self._cancel_settings_open()
        if compositor_handoff:
            self.session.start(listeners_only=self._pending_listeners_only, compositor_handoff=True)
        else:
            self.session.start(listeners_only=self._pending_listeners_only)
        self._pending_listeners_only = False

    @pyqtSlot()
    def stopSession(self):
        if getattr(self,'_compositor_start_pending',False):
            self._compositor_start_pending=False
            self._listen_on_open_attempted=True
        self._session_start_generation += 1
        self._desktop_fallback_generation += 1
        self._kms_authorization.cancel()
        if getattr(self,'_operations',None) is not None:self._operations.cancel()
        if getattr(self,'_live_setup',None) is not None and self._live_setup.busy:
            self._live_setup.cancel()
        if getattr(self,'_desktop_fallback_pending',False):
            return
        if hasattr(self, "_restart"):
            self._restart.cancel()
        if getattr(self, "remoteLoginEnabled", False):
            self._remote_login.stop()
            return
        self._session_start_generation += 1
        self._pending_listeners_only = False
        self._vkms_pending_preset = None
        self._vkms_pending_start = None
        self._pending_session_start = False
        self._cancel_settings_open()
        self.session.stop()
        if hasattr(self, "configuration_state"):
            self.session.runtime_configuration = copy.deepcopy(self.configuration_state.applied)
            self._streaming_backend = self.configuration_state.applied["streaming_backend"]
            self.streaming.streaming_backend = self._streaming_backend
            self.configurationChanged.emit()

    @pyqtSlot(int)
    def removeSessionDisplay(self, index):
        if index != 1 or self.applyingConfiguration:return
        self._update_draft("second", {"enabled":False})
        self.clientDisplaySettingsChanged.emit()
        self.configureDisplayRequestedForDraft.emit()

    @pyqtProperty(str, notify=localIpChanged)
    def localIp(self):
        return self._local_ip

    @pyqtProperty(int, constant=True)
    def sunshinePort(self):
        from monitorize.platform.sunshine_ports import SUNSHINE_BASE_PORT
        return SUNSHINE_BASE_PORT

    @pyqtProperty(bool, notify=isStreamingChanged)
    def isStreaming(self):
        return self.session.active or bool(getattr(self, "_remote_login", None) and self._remote_login.active)

    @pyqtProperty(bool, notify=sessionChanged)
    def canSavePreset(self):
        if self.session.client_runtime and self.session.client_runtime.active:
            return self.session.ready and not self.session.busy
        if not self.streaming.streaming or not self.streaming.primary_ready or self.session.busy:
            return False
        second = (self.streaming.pending_options or {}).get("second") or {}
        return not second.get("enabled") or self.streaming.third_ready

    @pyqtProperty(str, notify=streamingStatusChanged)
    def streamingStatus(self):
        return self.remoteLoginMessage if getattr(self, "remoteLoginEnabled", False) else self.streaming.status

    @pyqtProperty(str, notify=sessionErrorChanged)
    def sessionError(self):
        return "\n\n".join(self._session_errors)

    def _remember_session_error(self, message, instance=None):
        if not isinstance(message, str) or not message.strip():
            return
        message = message.strip()
        instance = instance or (2 if message.startswith(("Display 2:", "Second display:")) else 1)
        changed = self._display_errors.get(instance) != message
        self._display_errors[instance] = message
        if message not in self._session_errors:
            self._session_errors.append(message)
            changed = True
        if changed:
            self.sessionErrorChanged.emit()

    def _clear_display_errors(self):
        if self._display_errors:
            self._display_errors.clear()
            self.sessionErrorChanged.emit()

    @pyqtSlot(int, result=str)
    def displayError(self, instance):
        return self._display_errors.get(instance, "")

    @pyqtSlot(int, result=bool)
    def copyDisplayError(self, instance):
        message = self.displayError(instance)
        if not message or not isinstance(QGuiApplication.instance(), QGuiApplication):
            return False
        QGuiApplication.clipboard().setText(message)
        return True

    def _remember_session_failure(self, success, message):
        if not success:
            self._remember_session_error(message)

    def _remember_streaming_failure(self):
        self._remember_session_error(self.streaming.status or "Failed to start stream. See the session logs for details.")

    def _remember_codec_failure(self, message):
        detail = self.streaming.status
        self._remember_session_error(detail if isinstance(detail, str) and message in detail else message)

    def _remember_runtime_errors(self):
        runtime = self.session.client_runtime
        errors = set()
        if runtime:
            for instance, slot in runtime.slots.items():
                if isinstance(slot.error, str) and slot.error:
                    errors.add((instance, slot.error))
            for instance, message in sorted(errors - self._observed_runtime_errors):
                self._remember_session_error(message, instance)
        self._observed_runtime_errors = errors

    @pyqtSlot()
    def dismissSessionError(self):
        self._clear_display_errors()
        if self._session_errors:
            self._session_errors.clear()
            self.sessionErrorChanged.emit()

    @pyqtSlot(result=bool)
    def copySessionError(self):
        if not self.sessionError or not isinstance(QGuiApplication.instance(), QGuiApplication):
            return False
        QGuiApplication.clipboard().setText(self.sessionError)
        return True

    @pyqtProperty(bool, notify=secondStreamActiveChanged)
    def secondStreamActive(self):
        return self.streaming.third_active()

    @pyqtProperty("QVariant", notify=presetsChanged)
    def presets(self):
        return list(self._presets)

    @pyqtProperty(str, notify=presetLaunchStatusChanged)
    def presetLaunchStatus(self):
        return self._preset_launch_status

    @pyqtProperty(bool, notify=systemSetupAvailableChanged)
    def systemSetupAvailable(self):
        return self._system_setup_available

    @pyqtProperty(bool, notify=systemSetupPendingChanged)
    def systemSetupPending(self):
        if self._system_setup_decided or __file__.startswith("/nix/store/"):
            return False
        return bool(self._system_setup_available)

    @pyqtProperty(bool, notify=detectedDeChanged)
    def canConfigureDisplay(self):
        return self._detected_de in ("hyprland", "sway")

    @pyqtProperty(bool, constant=True)
    def sunshineAvailable(self):
        return self._sunshine_available

    @pyqtProperty(bool, constant=True)
    def vkmsCreatorAvailable(self):
        return True

    @pyqtProperty("QVariant", constant=True)
    def vkmsResolutionOptions(self):
        return list(self._vkms_resolution_options)

    @pyqtProperty(bool, notify=vkmsHelperAvailabilityChanged)
    def vkmsHelperAvailable(self):
        return self._vkms_helper_available

    @pyqtProperty(str, notify=vkmsHelperAvailabilityChanged)
    def vkmsAvailabilityMessage(self):
        return self._vkms_status_message

    @pyqtProperty(bool, notify=vkmsHelperAvailabilityChanged)
    def vkmsInstallRequired(self):
        return self._vkms_install_required

    @pyqtProperty("QVariantList", notify=bootWifiChanged)
    def bootWifiProfiles(self):
        return self._boot_wifi_profiles

    @pyqtProperty("QVariantMap", notify=bootWifiChanged)
    def bootWifiStatus(self):
        return self._boot_wifi_status

    @pyqtProperty(bool, notify=bootWifiChanged)
    def bootWifiBusy(self):
        return bool(self._boot_wifi_client and self._boot_wifi_client.busy)

    def _wifi_client(self):
        if self._boot_wifi_client is None:
            from monitorize.platform.networkmanager_boot_wifi import NetworkManagerBootWifi
            client = self._boot_wifi_client = NetworkManagerBootWifi(self)
            client.profilesChanged.connect(self._set_boot_wifi_profiles)
            client.statusChanged.connect(self._set_boot_wifi_status)
            client.busyChanged.connect(self.bootWifiChanged)
            client.operationFinished.connect(self.bootWifiFinished)
        return self._boot_wifi_client

    def _set_boot_wifi_profiles(self, profiles):
        self._boot_wifi_profiles = profiles
        self.bootWifiChanged.emit()

    def _set_boot_wifi_status(self, status):
        self._boot_wifi_status = status
        self.bootWifiChanged.emit()

    @pyqtSlot(bool)
    def setBootWifiPageVisible(self, visible):
        if not self._closing and (visible or self._boot_wifi_client is not None):
            self._wifi_client().set_visible(visible)

    @pyqtSlot()
    def refreshBootWifi(self):
        if not self._closing:
            self._wifi_client().refresh()

    @pyqtSlot()
    def recoverBootWifiService(self):
        if self._closing or self.isStreaming or self.applyingConfiguration:return
        self._wifi_client().recover_service()

    @pyqtSlot(str, str, str)
    def configureBootWifi(self, uuid, version, password):
        if not self._closing:
            self._wifi_client().configure(uuid, version, password)

    def _vkms_manager(self):
        if self._vkms_management is None:
            from monitorize.desktop.vkms_management import VkmsManagement
            self._vkms_management = VkmsManagement(self)
            self._vkms_management.changed.connect(self.vkmsManagementChanged)
            self._vkms_management.recoveryRequested.connect(self.vkmsMaintenanceRecoveryRequested.emit)
            self._vkms_management.changed.connect(self.sessionChanged)
            self._vkms_management.changed.connect(self.configurationChanged)
            self._vkms_management.changed.connect(lambda: self.systemSetupRunningChanged.emit(self.systemSetupRunning))
        return self._vkms_management

    @pyqtProperty('QVariantMap', notify=vkmsManagementChanged)
    def vkmsManagementStatus(self):
        return self._vkms_manager().snapshot()

    @pyqtSlot()
    def refreshVkmsManagement(self):self._vkms_manager().refresh()

    @pyqtProperty("QVariantMap", notify=updateStatusChanged)
    def projectUpdateStatus(self):
        return self._update_status["project"]

    @pyqtProperty("QVariantMap", notify=updateStatusChanged)
    def vkmsUpdateStatus(self):
        return self._update_status["vkms"]

    @pyqtProperty(str, constant=True)
    def projectGitHubUrl(self):
        return update_versions.PROJECT_URL

    @pyqtSlot()
    def checkProjectUpdate(self):
        self._check_update("project", update_versions.latest_project_release)

    @pyqtSlot(bool)
    def checkVkmsUpdate(self, selected):
        self._vkms_update_reminders = selected
        if selected:
            self.refreshVkmsVersionStatus()

    @pyqtSlot()
    def refreshVkmsVersionStatus(self):
        self._update_status["vkms"] = update_versions.update_status(
            update_versions.vkms_version(), *self._update_results.get("vkms", ("", ""))
        )
        self.updateStatusChanged.emit()
        if self.vkmsUpdateStatus["installed"]:
            self._check_update("vkms", update_versions.latest_vkms_version)

    def _check_update(self, product, fetch):
        if self._closing:
            return
        if product in self._update_results:
            self._offer_update_notice(product)
            return
        if product in self._update_checks:
            return
        self._update_checks.add(product)

        def check():
            try:
                result = fetch()
            except (OSError, ValueError):
                result = ("", "")
            if not self._closing:
                self._updateChecked.emit(product, result)

        self._update_executor.submit(check)

    def _finish_update_check(self, product, result):
        if self._closing:
            return
        self._update_checks.discard(product)
        self._update_results[product] = result
        current = self._update_status[product]["installed"]
        self._update_status[product] = update_versions.update_status(current, *result)
        self.updateStatusChanged.emit()
        self._offer_update_notice(product)

    def _offer_update_notice(self, product):
        if product == "vkms" and not self._vkms_update_reminders:
            return
        status = self._update_status[product]
        version = status["latest"]
        if status["state"] != "available" or (product, version) in self._update_queued:
            return
        shown = update_versions.version_key(settings.last_update_reminder(product))
        if shown is not None and shown >= update_versions.version_key(version):
            return
        self._update_queued.add((product, version))
        self.updateNotice.emit(product, version)

    @pyqtSlot(str, str)
    def markUpdateNoticeShown(self, product, version):
        if (product, version) in self._update_queued:
            settings.save_update_reminder(product, version)

    @pyqtSlot()
    def reinstallMonitorizeVkms(self):self._vkms_manager().start('reinstall')

    @pyqtSlot()
    def updateMonitorizeVkms(self):self._vkms_manager().start('update')

    @pyqtSlot(str, bool)
    def resolveVkmsMaintenanceRecovery(self, request_id, accepted):
        self._vkms_manager().resolve_recovery(request_id, accepted)

    @pyqtSlot()
    def refreshVkmsHelperAvailability(self):
        if self._vkms_check_running or self._closing:
            return
        self._vkms_check_running = True
        def check():
            client = MonitorizeVkmsClient()
            try:
                client.require_ready()
                result = (True, "", False)
            except Exception as exc:
                result = (False, str(exc), isinstance(exc, VkmsCliNotFoundError))
            finally:
                client.close()
            if not self._closing:
                self._vkmsWorkerFinished.emit(*result)
        self._background_executor.submit(check)

    def _finish_vkms_check(self, ready, message, install_required=False):
        self._vkms_check_running = False
        self._vkms_helper_available = ready
        self._vkms_status_message = message
        self._vkms_install_required = install_required
        self.vkmsHelperAvailabilityChanged.emit()
        pending, self._vkms_pending_start = self._vkms_pending_start, None
        self.sessionChanged.emit()
        if pending is None or self._closing:
            return
        if not ready:
            self.streaming._set_status(message)
            if pending[0] == "preset":
                self._set_preset_launch_status(message)
            self.streamingStartFailed.emit()
        elif pending[0] == "session":
            self._start_session_checked(True)
        else:
            self._launch_preset_checked(pending[1], True)

    @pyqtSlot(result=bool)
    def openMonitorizeVkmsInstallPage(self):
        opened = open_monitorize_vkms_install_page()
        if not opened:
            app_log.write(
                "VKMS",
                "Could not open the monitorize-vkms installation page.",
                level=logging.ERROR,
            )
        return opened

    @pyqtProperty(str, notify=configurationChanged)
    def appliedStreamingBackend(self):
        return self._streaming_backend

    @pyqtProperty(str, notify=streamingBackendChanged)
    def streamingBackend(self):
        return self.configuration_state.draft["streaming_backend"] if hasattr(self, "configuration_state") else self._streaming_backend

    @pyqtSlot(str)
    def setStreamingBackend(self, value):
        if self.applyingConfiguration:return
        value = value if value in ("sunshine", "none") else "sunshine"
        if value == self.streamingBackend:return
        self.configuration_state.draft["streaming_backend"] = value
        self.streamingBackendChanged.emit(value)
        self.clientDisplaySettingsChanged.emit()
        self.configurationChanged.emit()

    @pyqtSlot(result=int)
    def requestSystemSetupStatus(self):
        self._setup_status_serial += 1
        serial = self._setup_status_serial

        def work():
            try:
                status = get_system_setup_status()
            except Exception as error:
                status = {'available': False, 'message': f'Could not check host setup: {error}'}
            try:
                self._setupStatusChecked.emit(serial, status)
            except RuntimeError:
                pass  # The window closed while the host was responding.

        if not self._closing:
            self._background_executor.submit(work)
        return serial

    @pyqtSlot(int, object)
    def _finish_setup_status(self, serial, status):
        if self._closing:
            return
        if serial == self._setup_status_serial:
            self._set_setup_available(bool(status.get('available')))
        self.systemSetupStatusReady.emit(serial, {
            **status,
            'firewall_scope_current': self._firewall_scope_status.get('scope_current'),
            'firewall_scope_checking': self._firewall_scope_busy,
            'firewall_scope_polkit_restricted': bool(self._firewall_scope_status.get('polkit_restricted')),
            'firewall_scope_message': self._firewall_scope_status.get('message', ''),
        })

    def _set_setup_available(self, updated):
        was_pending = self.systemSetupPending
        if updated != self._system_setup_available:
            self._system_setup_available = updated
            self.systemSetupAvailableChanged.emit(updated)
        if was_pending != self.systemSetupPending:
            self.systemSetupPendingChanged.emit(self.systemSetupPending)

    @pyqtProperty(str, notify=systemSetupAttentionChanged)
    def systemSetupAttention(self):
        return self._system_setup_attention

    @pyqtSlot()
    def refreshFirewallScope(self):
        self._refresh_firewall_scope(force=True)

    def _refresh_firewall_scope(self, *, force=False):
        if self._closing or self._firewall_scope_busy:
            return
        if not force and (self._firewall_scope_poll_paused
                          or time.monotonic() - self._firewall_scope_checked_at < 15):
            return
        self._firewall_scope_busy = True
        generation = self._firewall_scope_generation
        def work():
            from monitorize.platform.firewall_scope import discover
            result = discover()
            try:
                self._firewallScopeWorkerFinished.emit(generation, result)
            except RuntimeError:
                pass  # The UI may have been destroyed while a read was finishing.
        self._background_executor.submit(work)

    @pyqtSlot(int, object)
    def _finish_firewall_scope(self, generation, result):
        self._firewall_scope_busy = False
        self._firewall_scope_checked_at = time.monotonic()
        if self._closing:
            return
        if generation != self._firewall_scope_generation:
            if not self.systemSetupRunning:
                self._refresh_firewall_scope(force=True)
            return
        self._firewall_scope_status = result
        if result.get('available'):
            self._firewall_scope_poll_paused = False
            self._firewall_scope_monitor = result.get('scope_current') is not None
        else:
            self._firewall_scope_poll_paused = True
            self._firewall_scope_monitor = False
        message = result.get('message', '') if result.get('needs_attention') else ''
        if message != self._system_setup_attention:
            self._system_setup_attention = message
            self.systemSetupAttentionChanged.emit()
        self.firewallScopeReady.emit(result)

    @pyqtSlot(bool, bool, 'QVariantList')
    @pyqtSlot(bool, bool, 'QVariantList', bool)
    def startScopedSystemSetup(self, enable_input, enable_firewall, zones, enable_kms_bridge=False):
        scope = self._firewall_scope_status
        polkit_restricted = bool(scope.get('polkit_restricted')) and not scope.get('available')
        if enable_firewall and (self._firewall_scope_busy or (not scope.get('available') and not polkit_restricted)):
            message = ('Wait for the current firewall network check, then retry.'
                       if self._firewall_scope_busy
                       else scope.get('message') or 'Wait for the current firewall network check, then retry.')
            self.systemSetupFinished.emit({'success': False, 'message': message})
            return
        if enable_firewall and polkit_restricted:
            kwargs = {'_firewall_auto_zones': True}
        else:
            kwargs = {
                '_firewall_zones': zones,
                '_firewall_context': scope.get('fingerprint') if enable_firewall else None,
            }
        if enable_kms_bridge:
            kwargs['_enable_kms_bridge'] = True
        self.startSystemSetup(enable_input, enable_firewall, **kwargs)

    @pyqtSlot()
    def refreshSystemSetupProgress(self):
        request_id = self._system_setup_request_id

        def work():
            from monitorize.platform.setup_state import read_receipt

            progress = {}
            try:
                receipt = read_receipt(os.getuid())
                if receipt and (receipt['request_id'] == request_id if request_id else receipt['phase'] == 'running'):
                    actions = receipt['actions']
                    progress = {
                        'total': len(receipt['selected']),
                        'finished': sum(action['state'] in ('succeeded', 'failed') for action in actions.values()),
                        'current': next((name for name in receipt['selected']
                                         if actions[name]['state'] == 'started'), ''),
                    }
            except (OSError, ValueError):
                pass
            try:
                self.systemSetupProgressReady.emit(progress)
            except RuntimeError:
                pass  # The window closed while reading the receipt.

        self._background_executor.submit(work)

    @pyqtSlot(bool, bool, result="QVariantMap")
    def applySystemSetup(self, enable_input: bool, enable_firewall: bool):
        result = apply_system_setup(enable_input, enable_firewall)
        if not _is_flatpak():
            self._set_setup_available(bool(get_system_setup_status(check_package_owner=False)["available"]))
        return result

    @pyqtProperty(bool, notify=systemSetupRunningChanged)
    def systemSetupRunning(self):
        return self._system_setup_process is not None or bool(getattr(self, '_vkms_management', None) and self._vkms_management.busy)

    @pyqtSlot(bool, bool)
    @pyqtSlot(bool, bool, bool)
    def startSystemSetup(self, enable_input: bool, enable_firewall: bool, enable_vkms=False, *,
                         _firewall_zones=None, _firewall_context=None, _firewall_auto_zones=False,
                         _enable_kms_bridge=False):
        if self.systemSetupRunning or self.applyingConfiguration:
            self.systemSetupFinished.emit({'success':False,'message':'Wait for the current setup operation to finish.'})
            return
        if _firewall_zones is not None:
            command, error = system_setup_command(enable_input, enable_firewall,
                firewall_zones=_firewall_zones if enable_firewall else None,
                firewall_context=_firewall_context,
                enable_kms_bridge=_enable_kms_bridge)
        elif _firewall_auto_zones:
            command, error = system_setup_command(enable_input, enable_firewall,
                firewall_auto_zones=enable_firewall,
                enable_kms_bridge=_enable_kms_bridge)
        else:
            command, error = (system_setup_command(enable_input, enable_firewall, True,
                                                   enable_kms_bridge=_enable_kms_bridge) if enable_vkms
                              else system_setup_command(enable_input, enable_firewall,
                                                        enable_kms_bridge=_enable_kms_bridge))
        if error:
            self.systemSetupFinished.emit(error)
            return
        self._firewall_scope_generation += 1
        process = QProcess(self)
        self._system_setup_cancelled = False
        self._system_setup_is_vkms_auth = False
        self._system_setup_process = process
        self.systemSetupRunningChanged.emit(True)
        process.finished.connect(lambda code, status, p=process: self._finish_system_setup(code, status) if self._system_setup_process is p else None)
        process.errorOccurred.connect(lambda error, p=process: self._system_setup_process_error(error) if self._system_setup_process is p else None)
        self._system_setup_command=command
        self._system_setup_request_id = command[command.index('--request-id') + 1] if '--request-id' in command else None
        if self._system_setup_request_id:
            from monitorize.platform.system_setup import track_setup_request
            if not track_setup_request(self._system_setup_request_id):
                self._complete_system_setup({'success': False, 'message': 'Could not save setup request. Check configuration directory permissions.'})
                return
            process.started.connect(lambda p=process: self._track_system_setup_process(p))
        self._system_setup_agent_retried=False
        process.start(command[0], command[1:])
        # Root work owns its transaction; authorization has no GUI deadline.

    @pyqtSlot()
    def refreshVkmsAuthorization(self):
        if self._closing or self._vkms_authorization_busy:
            return
        self._vkms_authorization_busy = True
        def work():
            from monitorize.platform.monitorize_vkms_dbus import VkmsServiceUnavailableError, VkmsProtocolError, VkmsCliNotFoundError
            result = None
            for attempt in range(3):
                client = MonitorizeVkmsClient()
                try:
                    result = client.get_authorization_state()
                    break
                except VkmsServiceUnavailableError as exc:
                    result = {"success": False, "message": str(exc)}
                    if attempt < 2:
                        time.sleep(0.5 * (attempt + 1))
                except (VkmsProtocolError, VkmsCliNotFoundError) as exc:
                    result = {"success": False, "host_update_required": True, "message": str(exc)}
                    break
                except Exception as exc:
                    result = {"success": False, "message": str(exc)}
                    break
                finally:
                    client.close()
            self._vkmsAuthorizationWorkerFinished.emit(result)
        self._background_executor.submit(work)

    @pyqtSlot("QVariantMap")
    def _finish_vkms_authorization(self, result):
        self._vkms_authorization_busy = False
        if not self._closing:
            self.vkmsAuthorizationReady.emit(result)

    @pyqtSlot(result='QVariantMap')
    def getVkmsAuthorizationStatus(self):
        from monitorize.platform.monitorize_vkms_dbus import MonitorizeVkmsClient
        client = MonitorizeVkmsClient()
        try:
            return client.get_authorization_state()
        except Exception as exc:
            return {'success': False, 'message': str(exc)}
        finally:
            client.close()

    @pyqtSlot(bool)
    def setVkmsUnattended(self, enabled):
        if self.systemSetupRunning or self.applyingConfiguration or (self.session.active and not enabled) or self.session.busy:
            return
        from monitorize.platform.system_setup import vkms_authorization_command
        command, error = vkms_authorization_command(enabled)
        if error:
            self.vkmsAuthorizationChanged.emit(error)
            return
        process = QProcess(self)
        self._system_setup_cancelled = False
        self._system_setup_request_id = None
        self._system_setup_is_vkms_auth = True
        self._system_setup_process = process
        self.systemSetupRunningChanged.emit(True)
        process.finished.connect(lambda code, status, p=process: self._finish_system_setup(code, status) if self._system_setup_process is p else None)
        process.errorOccurred.connect(lambda error, p=process: self._system_setup_process_error(error) if self._system_setup_process is p else None)
        self._system_setup_command=command
        self._system_setup_agent_retried=False
        process.start(command[0], command[1:])
        # Root work owns its transaction; authorization has no GUI deadline.

    def _complete_system_setup(self, result):
        process = self._system_setup_process
        if process is None:
            return
        is_vkms_auth = getattr(self, '_system_setup_is_vkms_auth', False)
        self._system_setup_is_vkms_auth = False
        self._system_setup_process = None
        process.deleteLater()
        if self._system_setup_request_id and not result.get('outcome_unknown'):
            from monitorize.platform.system_setup import clear_setup_request
            clear_setup_request(self._system_setup_request_id)
        self._system_setup_request_id = None
        self.systemSetupRunningChanged.emit(False)
        if is_vkms_auth:
            self.vkmsAuthorizationChanged.emit(result)
            self.refreshVkmsAuthorization()
            return
        if not _is_flatpak():
            self._set_setup_available(bool(get_system_setup_status(check_package_owner=False)["available"]))
        from monitorize.platform.system_setup import save_setup_progress
        if result.get('actions') and not save_setup_progress(result['actions']):
            result = {**result, 'success': False, 'message': result.get('message', '') + ' Could not save setup progress. Check configuration directory permissions.'}
        if 'firewall' in result.get('actions', {}):
            self._firewall_scope_generation += 1
            self._refresh_firewall_scope(force=True)
        self.systemSetupFinished.emit(result)

    def _finish_system_setup(self, exit_code, _exit_status):
        process = self._system_setup_process
        if process is None:
            return
        if self._system_setup_cancelled:
            result = {"success": False, "outcome_unknown": True, "message": "System setup was interrupted. Refresh status before retrying."}
        else:
            stdout=bytes(process.readAllStandardOutput()).decode("utf-8", "replace")
            stderr=bytes(process.readAllStandardError()).decode("utf-8", "replace")
            from monitorize.platform.polkit_agent import can_retry_agent,start_agent
            if (can_retry_agent(exit_code, stdout, stderr)
                    and getattr(self,'_system_setup_agent_retried',0) < 3):
                self._system_setup_agent_retried += 1
                if start_agent():
                    QTimer.singleShot(500 * self._system_setup_agent_retried,lambda:self._retry_system_setup_agent(process))
                    return
            result = parse_system_setup_result(exit_code,stdout,stderr,self._system_setup_request_id)
        self._complete_system_setup(result)

    def _track_system_setup_process(self, process):
        if self._system_setup_process is process and self._system_setup_request_id:
            from monitorize.platform.system_setup import track_setup_request
            track_setup_request(self._system_setup_request_id, int(process.processId()))

    def _leave_system_setup_running(self):
        """Release UI ownership without signalling an authorized root transaction."""
        process = self._system_setup_process
        if process is None:
            return
        self._system_setup_process = None
        process.setParent(QCoreApplication.instance())
        process.finished.connect(process.deleteLater)
        self.systemSetupRunningChanged.emit(False)
        self.systemSetupFinished.emit({'success': False, 'outcome_unknown': True,
            'request_id': self._system_setup_request_id,
            'message': 'Setup may still be running. Its saved result will be checked when you reopen setup.'})
        self._system_setup_request_id = None

    def _retry_system_setup_agent(self,process):
        if self._closing or self._system_setup_process is not process:return
        command=self._system_setup_command
        process.start(command[0],command[1:])
        # Wait for the helper to report its authoritative outcome.

    def _system_setup_process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._complete_system_setup({"success": False, "message": "Could not start system setup."})

    @pyqtSlot()
    def finishSystemSetup(self):
        self.markSystemSetupDecided()
        self.setupCompletionQuitRequested.emit()

    @pyqtSlot()
    def markSystemSetupDecided(self):
        if self._system_setup_decided:
            return
        self._system_setup_decided = True
        save_general_settings(system_setup_decided=True)
        self.systemSetupPendingChanged.emit(self.systemSetupPending)

    @pyqtSlot(result="QVariant")
    def loadDisplaySettings(self):
        return copy.deepcopy(self.configuration_state.draft["primary"])

    @pyqtSlot(result="QVariantMap")
    def loadDisplayBehavior(self):
        from monitorize.platform.session_layout import layout_modes
        modes = layout_modes(self.streaming.de)
        reason = ""
        if len(modes) <= 1:
            if os.path.isfile("/.flatpak-info"):
                reason = (
                    "Only Extend is available because host display layout recovery tools "
                    "are unavailable for this desktop."
                )
            else:
                reason = "Only Extend is available for the current display server."
        return {
            "value": self.configuration_state.draft['display_behavior'],
            "supported": len(modes) > 1,
            "modes": list(modes),
            "reason": reason,
        }

    @pyqtSlot(str, result=bool)
    def saveDisplayBehavior(self, value):
        from monitorize.platform.session_layout import layout_modes
        if self.applyingConfiguration or value not in layout_modes(self.streaming.de):
            return False
        self.configuration_state.draft["display_behavior"] = value
        self.configurationChanged.emit()
        return True

    def _sync_web_settings(self):
        """Import webpage choices before Monitorize prepares a session or UI."""
        if not self._web_settings_enabled:
            return
        changed = False
        for instance in (1, 2):
            changed = self._sync_web_settings_instance(instance) or changed
        if changed:
            self.session.configuration_changed()

    def _sync_web_settings_instance(self, instance):
        web = get_saved_sunshine_config(instance)
        if not web:
            return False
        load = load_display_settings if instance == 1 else load_second_display_settings
        save = save_display_settings if instance == 1 else save_second_display_settings
        saved = load()
        encoder = web.get("encoder", "").strip().lower()
        encoders = {"": "Auto", "auto": "Auto", "nvenc": "NVIDIA",
                    "vaapi": "VA-API", "vulkan": "Vulkan", "software": "Software"}
        if encoder in encoders:
            saved["sunshine_encoder"] = encoders[encoder]
            saved["streaming_customized"] = True
        if "hevc_mode" in web or "av1_mode" in web:
            hevc = web.get("hevc_mode", "0")
            av1 = web.get("av1_mode", "0")
            saved["sunshine_codec"] = (
                "AV1" if av1 == "2" else "HEVC" if hevc == "2" else
                "H.264" if hevc == "1" and av1 == "1" else "Auto"
            )
            saved["streaming_customized"] = True
        if "native_pen_touch" in web:
            saved["sunshine_native_pen_touch"] = web["native_pen_touch"].lower() in ("enabled", "true", "1")
        if "stream_audio" in web:
            saved["enable_audio"] = web["stream_audio"].lower() in ("enabled", "true", "1")
        if "adapter_name" in web:
            adapter = web["adapter_name"].strip()
            matched = next((gpu["id"] for gpu in compatible_gpus(saved["sunshine_encoder"])
                            if gpu.get("render_node") == adapter), "") if adapter else ""
            saved["sunshine_gpu"] = matched
        if saved != load():
            save(**saved)
            return True
        return False

    @pyqtSlot(result="QVariant")
    def loadVirtualDisplaySettings(self):
        """Return the persisted mode object for each configured virtual display."""
        primary = self.loadDisplaySettings()
        displays = [{
            "id": 1,
            "resolution": primary["resolution"],
            "custom_w": primary["custom_w"],
            "custom_h": primary["custom_h"],
            "fps": primary["fps"],
            "custom_fps": primary["custom_fps"],
            "use_client_display_settings": primary["use_client_display_settings"],
        }]
        second = self.loadSecondDisplaySettings()
        if second.get("enabled", False):
            displays.append({
                "id": 2,
                "resolution": second["resolution"],
                "custom_w": second["custom_w"],
                "custom_h": second["custom_h"],
                "fps": second["fps"],
                "custom_fps": second["custom_fps"],
                "use_client_display_settings": second["use_client_display_settings"],
            })
        from monitorize.config.settings import _get_settings
        try:
            extras = json.loads(_get_settings().value("extra_displays/modes", "[]", type=str))
            displays.extend(config for config in extras if isinstance(config, dict)
                            and type(config.get("id")) is int and config["id"] >= 3)
        except (ValueError, TypeError):
            pass
        return displays

    @pyqtSlot("QVariantList")
    def saveVirtualDisplaySettings(self, display_configs):
        """Persist streaming display modes and independent named display modes."""
        if self.applyingConfiguration:
            return
        configs = [dict(config) for config in list(display_configs or []) if isinstance(config, dict)]
        if not configs:
            return
        from monitorize.config.settings import _save_group
        _save_group("extra_displays", {"modes": json.dumps([config for config in configs
                     if type(config.get("id")) is int and config["id"] >= 3])})
        configs = [config for config in configs if config.get("id", 1) in (1, 2)]
        mode_keys = ("resolution", "custom_w", "custom_h", "fps", "custom_fps",
                     "use_client_display_settings")

        primary = self.loadDisplaySettings()
        primary.update({key: configs[0].get(key, primary[key]) for key in mode_keys})
        self._update_draft("primary", primary)

        second = self.loadSecondDisplaySettings()
        if len(configs) == 2:
            second.update({key: configs[1].get(key, second[key]) for key in mode_keys})
            second["enabled"] = True
        else:
            second["enabled"] = False
        self._update_draft("second", second)
        self.clientDisplaySettingsChanged.emit()

        self.session.preset_configuration = None
        self.session.configuration_changed()

    @pyqtSlot(str, result="QVariant")
    def getEncodingGpuOptions(self, encoder):
        return encoding_gpu_options(encoder)

    @pyqtSlot(str, result=int)
    def requestEncodingGpuOptions(self, encoder):
        if self._closing:
            return 0
        self._gpu_request_serial += 1
        request = self._gpu_request_serial

        def work():
            try:
                options = encoding_gpu_options(encoder)
            except Exception:
                options = []
            self._encodingGpuWorkerFinished.emit(request, encoder, options)

        self._background_executor.submit(work)
        return request

    @pyqtSlot(int, str, object)
    def _finish_gpu_options(self, request, encoder, options):
        if not self._closing:
            self.encodingGpuOptionsReady.emit(request, encoder, options)

    @pyqtSlot(result="QVariant")
    def getMirrorOutputs(self):
        from monitorize.platform.mirror_outputs import active_outputs

        return active_outputs(self._detected_de)

    @pyqtSlot(result=int)
    def requestMirrorOutputs(self):
        if self._closing:
            return 0
        from monitorize.platform.mirror_outputs import screen_outputs, _compositor_modes

        outputs = screen_outputs()
        self._mirror_request_serial += 1
        request = self._mirror_request_serial
        desktop = self._detected_de

        def work():
            try:
                modes = _compositor_modes(str(desktop or "").lower())
            except Exception:
                modes = {}
            self._mirrorWorkerFinished.emit(request, outputs, modes)

        self._background_executor.submit(work)
        return request

    @pyqtSlot(int, object, object)
    def _finish_mirror_outputs(self, request, outputs, modes):
        if self._closing:
            return
        from monitorize.platform.mirror_outputs import apply_modes

        self.mirrorOutputsReady.emit(request, apply_modes(outputs, modes))

    @pyqtSlot(str, str, str, str, str, str, str, str, str, bool, bool, bool, str, str)
    def saveDisplaySettings(
        self,
        resolution,
        custom_w,
        custom_h,
        fps,
        custom_fps,
        display_type,
        sunshine_encoder,
        sunshine_gpu,
        sunshine_codec,
        streaming_customized,
        sunshine_native_pen_touch,
        enable_audio,
        mirror_output="",
        virtual_display_creator="native",
    ):
        if self.applyingConfiguration:return
        previous = self.loadDisplaySettings()
        previous_gpu = previous.get("sunshine_gpu", "")
        self._update_draft("primary", dict(
            resolution=resolution,
            custom_w=custom_w,
            custom_h=custom_h,
            fps=fps,
            custom_fps=custom_fps,
            display_type=display_type,
            sunshine_encoder=sunshine_encoder,
            sunshine_gpu=sunshine_gpu,
            sunshine_codec=sunshine_codec,
            sunshine_capture=previous.get("sunshine_capture", "auto"),
            use_client_display_settings=previous.get("use_client_display_settings", False),
            streaming_customized=streaming_customized,
            sunshine_native_pen_touch=sunshine_native_pen_touch,
            enable_audio=enable_audio,
            mirror_output=mirror_output,
            virtual_display_creator=(
                virtual_display_creator
                if self.vkmsCreatorAvailable else "native"
            ),
        ))
    @pyqtSlot(int, "QVariantMap")
    def saveSunshineDisplaySettings(self, instance, values, sync_adapter=True):
        if instance not in (1, 2) or self.applyingConfiguration:
            return
        load = self.loadDisplaySettings if instance == 1 else self.loadSecondDisplaySettings
        save = lambda **values: self._update_draft("primary" if instance == 1 else "second", values)
        saved = load()
        previous_gpu = saved.get("sunshine_gpu", "")
        capture = str(values.get("sunshine_capture", "auto")).lower()
        if capture not in CAPTURE_MODES:
            capture = "auto"
        for key in (
            "sunshine_encoder", "sunshine_gpu", "sunshine_codec",
            "sunshine_native_pen_touch", "enable_audio", "streaming_customized",
        ):
            if key in values:
                saved[key] = values[key]
        saved["sunshine_capture"] = capture
        save(**saved)
        self._sunshine_settings_revision += 1
        self.sunshineSettingsRevisionChanged.emit(self._sunshine_settings_revision)

    @pyqtProperty(int, notify=sunshineSettingsRevisionChanged)
    def sunshineSettingsRevision(self):
        return self._sunshine_settings_revision

    def _prepare_sunshine_choices(self, instance, submitted):
        if instance not in (1, 2) or self.applyingConfiguration:
            return {"error": "Wait for Apply to finish."}
        if self._closing:
            return {"error": "Monitorize is closing."}
        customized = bool(submitted.get("streaming_customized"))
        encoder = str(submitted.get("sunshine_encoder", "Auto")) if customized else "Auto"
        codec = str(submitted.get("sunshine_codec", "Auto")) if customized else "Auto"
        encoder_values = {"Auto": "", "NVIDIA": "nvenc", "VA-API": "vaapi",
                          "Vulkan": "vulkan", "Software": "software"}
        codec_values = {"Auto": ("0", "0"), "H.264": ("1", "1"),
                        "HEVC": ("2", "1"), "AV1": ("1", "2")}
        if encoder not in encoder_values or codec not in codec_values:
            return {"error": "Unsupported Sunshine encoder or codec."}
        capture = str(submitted.get("sunshine_capture", "auto")).lower()
        if capture not in CAPTURE_MODES:
            return {"error": "Unsupported capture mode."}
        values = {
            "sunshine_encoder": encoder,
            "sunshine_gpu": str(submitted.get("sunshine_gpu", "")) if customized else "",
            "sunshine_codec": codec,
            "sunshine_capture": capture,
            "streaming_customized": customized,
            "sunshine_native_pen_touch": bool(submitted.get("sunshine_native_pen_touch")),
            "enable_audio": bool(submitted.get("enable_audio")),
        }
        saved = self.loadDisplaySettings() if instance == 1 else self.loadSecondDisplaySettings()
        return {"values":values, "config_patch":{}, "config_changed":False,
                "settings_changed":any(saved.get(key) != value for key,value in values.items())}

    @pyqtSlot(int, "QVariantMap", result="QVariantMap")
    def saveSunshineChoices(self, instance, submitted):
        prepared = self._prepare_sunshine_choices(instance, submitted)
        if "error" in prepared:return {"success": False, "message": prepared["error"]}
        self.saveSunshineDisplaySettings(instance, prepared["values"], sync_adapter=False)
        return {"success": True, "message": "Changes remain unapplied."}

    @pyqtProperty(bool, notify=sunshineChoicesSavingChanged)
    def sunshineChoicesSaving(self):
        return self._sunshine_save_active is not None or bool(self._sunshine_save_pending)

    @pyqtSlot(int, "QVariantMap", result="QVariantMap")
    def requestSaveSunshineChoices(self, instance, submitted):
        result = self.saveSunshineChoices(instance, submitted)
        QTimer.singleShot(0, lambda: self.sunshineChoicesFinished.emit(instance, result["success"], "" if result["success"] else result["message"]))
        return {"accepted": result["success"], "message": "" if result["success"] else result["message"]}

    def _launch_next_sunshine_save(self):
        if self._closing or self._sunshine_save_active is not None:
            return
        while self._sunshine_save_pending:
            instance = next(iter(self._sunshine_save_pending))
            submitted = self._sunshine_save_pending.pop(instance)
            prepared = self._prepare_sunshine_choices(instance, submitted)
            if "error" in prepared:
                self.sunshineChoicesFinished.emit(instance, False, prepared["error"])
                continue
            if not prepared["config_changed"]:
                if prepared["settings_changed"]:
                    self.saveSunshineDisplaySettings(instance, prepared["values"], sync_adapter=False)
                self.sunshineChoicesFinished.emit(instance, True, "")
                continue
            self._sunshine_save_serial += 1
            request = self._sunshine_save_serial
            self._sunshine_save_active = (request, instance, prepared)
            config_patch = prepared["config_patch"]

            def work():
                try:
                    success, message = save_sunshine_config(config_patch, instance=instance)
                except Exception as exc:
                    success, message = False, f"Could not save Sunshine settings: {exc}"
                self._sunshineChoicesWorkerFinished.emit(request, success, message)

            self._background_executor.submit(work)
            return
        self.sunshineChoicesSavingChanged.emit(False)
        if self._pending_session_start:
            self._pending_session_start = False
            generation = self._session_start_generation
            def resume_start():
                if not self._closing and generation == self._session_start_generation:
                    self._start_session_checked()
            QTimer.singleShot(0, resume_start)

    @pyqtSlot(int, bool, str)
    def _finish_sunshine_choices(self, request, success, message):
        active = self._sunshine_save_active
        if self._closing or active is None or active[0] != request:
            return
        _, instance, prepared = active
        self._sunshine_save_active = None
        if success and prepared["settings_changed"]:
            if self.isStreaming or self.sessionBusy:
                success, message = False, "Session started before Sunshine settings were saved."
            else:
                self.saveSunshineDisplaySettings(instance, prepared["values"], sync_adapter=False)
        if not success:
            self._pending_session_start = False
            app_log.write("SUNSHINE", message, level=logging.ERROR)
        self.sunshineChoicesFinished.emit(instance, success, "" if success else message)
        self._launch_next_sunshine_save()

    def _restart_finished(self, success, message):
        if not success and self._restart.publish:
            message='Settings saved. Restart failed: '+message
        if success:
            self._verified_configuration=copy.deepcopy(self.session.runtime_configuration)
            if self.remoteLoginEnabled and not self._remote_login.status.get('capture_ready'):
                message='Changes applied. Listener ready; video is checked when Moonlight connects.'
        if success and self._restart.publish and getattr(self, "_display_only_idle", False):
            message = "Changes saved. Use Create in Session to create the display."
        self._restart.message=message
        self.configurationChanged.emit()
        self.configurationApplyFinished.emit(success, message)

    def _update_draft(self, group, values):
        if self.applyingConfiguration:return
        self.configuration_state.update(group, values)
        self.configurationChanged.emit()

    @pyqtProperty(bool, notify=configurationChanged)
    def configurationDirty(self):
        return self.configuration_state.dirty

    @pyqtProperty(bool, notify=configurationChanged)
    def configurationRestartRequired(self):
        return self.configuration_state.restart_required

    @pyqtSlot(result=bool)
    def saveConfigurationForLater(self):
        if self.applyingConfiguration or self._closing:return False
        try:
            candidate=self.configuration_state.candidate(desktop=self._detected_de,remote_login=self.remoteLoginEnabled)
            from monitorize.desktop.configuration_state import save_bundle
            save_bundle(candidate)
            self.configuration_state.save_later(candidate)
            self.configurationChanged.emit()
            self.configurationApplyFinished.emit(True,'Changes saved. Restart the session to apply them.')
            return True
        except Exception as exc:
            self.configurationApplyFinished.emit(False,str(exc))
            return False

    @pyqtSlot(result=bool)
    def discardConfigurationChanges(self):
        if self.applyingConfiguration or self._closing:return False
        self.configuration_state.discard()
        self.streamingBackendChanged.emit(self.streamingBackend)
        self.clientDisplaySettingsChanged.emit()
        self.configurationChanged.emit()
        return True

    @pyqtProperty(bool, notify=configurationChanged)
    def configurationValid(self):
        return not self.configurationValidationMessage

    @pyqtProperty(str, notify=configurationChanged)
    def configurationValidationMessage(self):
        try:self.configuration_state.candidate(desktop=self._detected_de,remote_login=self.remoteLoginEnabled)
        except ValueError as exc:return str(exc)
        return ""

    @pyqtProperty(bool, notify=configurationChanged)
    def applyingConfiguration(self):
        return bool(self._kms_authorization.busy or getattr(self,'_remote_setup_busy',False) or (hasattr(self, "_restart") and self._restart.busy))

    @pyqtProperty(str, notify=configurationChanged)
    def configurationMessage(self):
        return self._restart.message if hasattr(self, "_restart") else ""

    def _require_host_capture(self, bundle):
        primary = bundle["primary"]
        if self.remoteLoginEnabled:
            if self._remote_unavailable():
                raise RuntimeError(self.remoteLoginMessage)
            self._validate_remote_candidate(bundle)
        elif (primary["display_type"] == "Extend"
              and primary["virtual_display_creator"] == "native"
              and not self.detectedDe):
            raise RuntimeError("No supported desktop compositor was detected for native display creation.")
        if bundle["streaming_backend"] == "sunshine" and not self.remoteLoginEnabled and not self.sunshineAvailable:
            raise RuntimeError("Install the Monitorize Sunshine engine before starting streaming.")
        messages = []
        ready = self._kms_authorization.ensure(
            bundle, self._detected_de, self.remoteLoginEnabled,
            lambda _ok, message, _instance: messages.append(message),
            interactive=False,
        )
        if not ready:
            raise RuntimeError(next(iter(messages), "Monitorize is checking capture authorization."))

    def _stage_host_configuration(self, bundle):
        draft = self.configuration_state.draft if self.configurationDirty else None
        self.configuration_state.accept(bundle)
        if draft is not None:
            self.configuration_state.draft = draft
        self._streaming_backend = bundle["streaming_backend"]
        self.streaming.streaming_backend = self._streaming_backend
        self.session.preset_configuration = None
        self.session.runtime_configuration = copy.deepcopy(bundle)
        self.session.count = (0 if bundle["primary"]["display_type"] == "Mirror"
                              else 2 if bundle["second"].get("enabled") else 1)
        self.configurationChanged.emit()
        self.streamingBackendChanged.emit(self._streaming_backend)
        self.clientDisplaySettingsChanged.emit()

    def startHostSession(self):
        """Start from terminal without triggering a graphical authorization prompt."""
        bundle = self.configuration_state.saved
        self._require_host_capture(bundle)
        self._stage_host_configuration(bundle)
        self._display_only_idle = False
        self._clear_display_errors()
        if self.remoteLoginEnabled:
            self._launch_configuration(bundle)
        else:
            self._start_session_checked()

    def markHostSessionVerified(self):
        self._verified_configuration = copy.deepcopy(self.session.runtime_configuration)

    def startHostPreset(self, name):
        """Run a saved preset for this session without changing saved defaults."""
        from monitorize.desktop.configuration_state import ConfigurationState

        if self.isStreaming or self.remoteLoginEnabled:
            raise RuntimeError("Stop desktop hosting and disable boot remote login before starting a preset.")
        presets = load_presets()
        index = next((index for index, preset in enumerate(presets)
                      if preset["name"].casefold() == name.strip().casefold()), None)
        if index is None:
            raise ValueError("No saved Monitorize preset has that name.")
        preset = presets[index]
        saved = self.configuration_state.saved
        state = ConfigurationState(
            dict(saved["primary"], **preset["primary"]),
            dict(saved["second"], **preset["second"]),
            {"streaming_backend": "sunshine", "display_behavior": preset["display_behavior"]},
        )
        bundle = state.candidate(desktop=self._detected_de)
        self._require_host_capture(bundle)
        self._presets = presets
        self._streaming_backend = "sunshine"
        self.streaming.streaming_backend = "sunshine"
        self._display_only_idle = False
        self._clear_display_errors()
        self._launch_preset_checked(index)
        if self.presetLaunchStatus:
            raise RuntimeError(self.presetLaunchStatus)

    def _host_restart_is_disruptive(self):
        if self.remoteLoginEnabled:
            state = self._remote_login.status
            return bool(state.get("capture_ready") or state.get("state") != "desktop_listening")
        runtime = self.session.client_runtime
        if runtime and runtime.active:
            return any(slot.status not in ("waiting", "ready") or slot.owner or slot.request_id
                       for slot in runtime.slots.values())
        # Legacy Mirror has no authoritative client lifecycle signal.
        return self.streaming.streaming or self.streaming.third_streaming

    def reloadHostConfiguration(self, *, restart=False, streaming_revision=None):
        """Apply edited settings through the same desktop runtime owner as the GUI."""
        from monitorize.config.host_config import reload_config

        if self.configurationDirty:
            raise RuntimeError("Save or discard the GUI's unapplied configuration before reloading JSON.")
        result = reload_config(desktop=self._detected_de, remote_login=self.remoteLoginEnabled)
        bundle = result["bundle"]
        general = load_general_settings()
        self._web_settings_enabled = general["sunshine_web_settings_enabled"]
        self._presets = load_presets()
        self.themeModeChanged.emit()
        self.accentChanged.emit()
        self.presetsChanged.emit()
        self.sunshineSettingsChanged.emit()
        result["restarting"] = False
        recovering = bool(self._remote_runtime_closures)
        if restart and not self.remoteLoginEnabled and not self.isStreaming:
            from monitorize.streaming.recovery_guardian import recovery_lock_available
            recovering = recovering or not recovery_lock_available()
        if not self.isStreaming and not (restart and recovering):
            self._stage_host_configuration(bundle)
            result["message"] = "Configuration saved for the next start."
        elif (not recovering and bundle == self.configuration_state.applied and not result["streaming_changed"]
              and result.get("streaming_revision") == streaming_revision):
            result["message"] = "Configuration is up to date."
        else:
            self.configuration_state.save_later(bundle)
            self.configurationChanged.emit()
            if not restart and self._host_restart_is_disruptive():
                result["message"] = "Configuration saved. Run monitorize reload --restart to apply pending changes."
                result["restart_pending"] = True
            else:
                self._require_host_capture(bundle)
                self._restart_display_only = self.session.active and self._streaming_backend == "none"
                if not self._restart.begin(bundle, self._verified_configuration):
                    raise RuntimeError(self._restart.message or "A configuration restart is already in progress.")
                result["restarting"] = True
        return result

    @pyqtSlot(result=bool)
    def applyConfiguration(self):
        if self.applyingConfiguration or self._closing:return False
        saved=False
        try:
            candidate = self.configuration_state.candidate(desktop=self._detected_de,remote_login=self.remoteLoginEnabled)
            # Persist selected intent before any runtime authorization or restart.
            # A failed launch may restore a working session, never the saved choices.
            from monitorize.desktop.configuration_state import save_bundle
            save_bundle(candidate)
            self.configuration_state.save_later(candidate)
            saved=True
            self.configurationChanged.emit()
            if self._remote_unavailable():
                self._request_desktop_fallback('apply')
                return True
            if self.remoteLoginEnabled:self._validate_remote_candidate(candidate)
            if candidate["streaming_backend"] == "sunshine" and not self.remoteLoginEnabled:
                if not self.sunshineAvailable:raise ValueError("Install Monitorize Sunshine before enabling streaming.")
            for instance, raw in ((1,candidate["primary"]),(2,candidate["second"])):
                if instance == 2 and not raw.get("enabled"):continue
                if raw.get("streaming_customized") and raw.get("sunshine_gpu") and not resolve_encoding_gpu(raw.get("sunshine_encoder","Auto"),raw["sunshine_gpu"]):
                    raise ValueError("Selected encoding GPU is unavailable.")
            if getattr(self, "_apply_kms_verified", None) != candidate:
                self._clear_display_errors()
                if not self._authorize_kms(candidate, "apply"):
                    return True
            self._restart_display_only = self.session.active and self._streaming_backend == "none"
            self._restart.begin(candidate, self._verified_configuration)
            return True
        except Exception as exc:
            message=('Settings saved. Restart failed: ' if saved else 'Settings could not be saved: ')+str(exc)
            self.configurationApplyFinished.emit(False, message)
            return saved

    @pyqtSlot()
    def restartSession(self):
        if self.applyingConfiguration or self._closing:return
        if self._remote_unavailable():
            self._request_desktop_fallback('restart')
            return
        # An explicit Restart is also an explicit request to use current choices.
        self.applyConfiguration()

    def _stop_owned_session(self):
        # Intentional stop cancels timers before cleanup; do not cancel this transaction.
        self._session_start_generation += 1
        self._vkms_pending_start = None
        self._vkms_pending_preset = None
        self._pending_session_start = False
        self._pending_listeners_only = False
        self._cancel_settings_open()
        if self.remoteLoginEnabled:self._remote_login.stop()
        else:self.session.stop()

    def _close_remote_runtime(self):
        for pending in self._remote_runtime_closures[:]:
            if pending.done() and pending.exception() is None:
                self._remote_runtime_closures.remove(pending)
        future = self._remote_login.close()
        if future not in self._remote_runtime_closures:
            self._remote_runtime_closures.append(future)

    def _owned_session_stopped(self):
        from monitorize.streaming.recovery_guardian import recovery_lock_available

        closures = self._remote_runtime_closures
        if any(not future.done() for future in closures):
            return False
        self._remote_runtime_closures = []
        for future in closures:
            future.result()
        if self.remoteLoginEnabled:
            if self._remote_login.busy:
                return False
            status = self._remote_login.status
            if status.get("startup_error"):
                raise RuntimeError(status["startup_error"])
            return status.get("state") == "stopped" and recovery_lock_available()
        runtime = self.session.client_runtime
        if runtime and runtime.cleanup_blocked and not runtime.retiring:
            raise RuntimeError(next(iter(runtime.cleanup_blocked.values())))
        return (not self.session.active and not self.session.busy
                and not any(is_sunshine_running(i) for i in (1,2))
                and recovery_lock_available())

    def _launch_configuration(self, bundle):
        self._streaming_backend = bundle["streaming_backend"]
        self.streaming.streaming_backend = self._streaming_backend
        self.session.preset_configuration = None
        self.session.runtime_configuration = copy.deepcopy(bundle)
        self.session.count = 0 if bundle["primary"].get("display_type") == "Mirror" else (2 if bundle["second"].get("enabled") else 1)
        if self.remoteLoginEnabled:
            # The fixed desktop service consumes its own saved Sunshine profile.
            options = self._remote_stream_options(bundle)
            if self._remote_login.status.get("desktop_options_version", 0) < 1:
                from monitorize.desktop.remote_login_runtime import legacy_stream_options
                legacy_stream_options(options,write=True,keep_enrolled_encoder=True)
            from monitorize.desktop.remote_login_runtime import desktop_mirror_supported
            intent = {}
            if desktop_mirror_supported(self._remote_login.status):
                primary = bundle['primary']
                intent['mirror_output'] = primary.get('mirror_output', '') if primary.get('display_type') == 'Mirror' else ''
            self._remote_login.start(options,display_behavior=bundle['display_behavior'],**intent)
        elif bundle["streaming_backend"] == "none":
            # Saving an idle display-only draft never creates a display on its own.
            self._display_only_idle = not getattr(self, "_restart_display_only", False)
            if not self._display_only_idle:self._start_session_checked()
        else:
            self._display_only_idle = False
            self._start_session_checked()
        self.sessionChanged.emit()

    def _configuration_ready(self):
        if self.remoteLoginEnabled:
            return self._remote_login.status.get("listening", False) or self._remote_login.status.get("capture_ready", False)
        if getattr(self, "_display_only_idle", False):return True
        runtime = self.session.client_runtime
        if runtime and runtime.active:
            expected = self.session.count
            return len(runtime.slots) == expected and all(slot.status in ("waiting", "ready", "streaming", "reconnecting") for slot in runtime.slots.values())
        return self.session.ready

    def _configuration_failure(self):
        if self.remoteLoginEnabled:
            if self._remote_login.status.get("state") in ("error", "unavailable", "authentication_error"):
                return self._remote_login.message
            return ""
        runtime = self.session.client_runtime
        if runtime:
            for slot in runtime.slots.values():
                if slot.status == "error":return slot.error or runtime.error or "Listener startup failed."
        if self._vkms_pending_start is None and not self.session.active and not self.session.busy and not getattr(self, "_display_only_idle", False):
            return self.streaming.status or "Session failed to start."
        return ""

    def _accept_configuration(self, bundle):
        draft=copy.deepcopy(self.configuration_state.draft)
        self.configuration_state.accept(bundle)
        if draft != bundle:
            self.configuration_state.draft=draft
        self.configurationChanged.emit()
        self.clientDisplaySettingsChanged.emit()

    def _validate_remote_candidate(self, candidate):
        if str(candidate['primary'].get('sunshine_capture','auto')).strip().lower() not in ('auto','kms'):
            raise ValueError('Remote login requires KMS or Monitorize Auto capture.')
        if candidate['streaming_backend']!='sunshine':
            raise ValueError('Disable remote login before switching to display-only mode.')
        if self._remote_login.status.get('desktop_options_version',0)<1:
            self._validate_legacy_remote_changes(candidate)
        allowed={'sunshine_encoder','sunshine_gpu','sunshine_codec','sunshine_capture',
                 'streaming_customized','sunshine_native_pen_touch','enable_audio'}
        if self._remote_login.status.get('desktop_mode_version',0)>=1:
            allowed.update({'use_client_display_settings','resolution','fps','custom_w','custom_h','custom_fps'})
        from monitorize.desktop.remote_login_runtime import desktop_mirror_supported
        if desktop_mirror_supported(self._remote_login.status):
            allowed.update({'display_type','mirror_output'})
            if candidate['primary'].get('display_type') == 'Mirror' and candidate['second'].get('enabled'):
                raise ValueError('Remote-login Mirror supports one stream. Disable the second display first.')
        old=self.configuration_state.applied
        if (any(candidate['primary'].get(k)!=old['primary'].get(k) for k in set(candidate['primary'])-allowed)
                or candidate['second']!=old['second']):
            raise ValueError('Remote login currently uses its reserved VKMS display. Disable remote login before changing its display modes or number of displays.')

    def _validate_legacy_remote_changes(self, bundle):
        # Old services already force the enrolled encoder even when the UI has
        # another selection. Do not block a codec-only change on that old mismatch.
        old=self.configuration_state.applied['primary']
        if any(bundle['primary'].get(k)!=old.get(k) for k in ('sunshine_encoder','sunshine_gpu')):
            raise ValueError('The installed remote-login service fixes its encoder and GPU at setup. Update remote-login setup to change those; codec changes are supported.')
        from monitorize.desktop.remote_login_runtime import legacy_stream_options
        legacy_stream_options(self._remote_stream_options(bundle),keep_enrolled_encoder=True)

    def _remote_stream_options(self, bundle):
        config = self.session._saved_values(bundle['primary'])
        hevc,av1 = {"Auto":("0","0"), "H.264":("1","1"), "HEVC":("2","1"), "AV1":("1","2")}[config["codec"]]
        device = resolve_encoding_gpu(config["encoder"], config["gpu_id"])
        if config["gpu_id"] and not device:raise ValueError("The selected encoding GPU is unavailable.")
        return {"encoder": {"Auto":"", "NVIDIA":"nvenc", "VA-API":"vaapi", "Vulkan":"vulkan", "Software":"software"}[config["encoder"]],
            "hevc_mode":hevc, "av1_mode":av1,
            "adapter_name":device.get("render_node", "") if device else "",
            "native_pen_touch":"enabled" if config["native_pen_touch"] else "disabled",
            "stream_audio":"enabled" if config["enable_audio"] else "disabled"}

    def _on_system_accent_changed(self):
        if self.useSystemAccent:
            from monitorize.desktop.appearance import apply_palette
            apply_palette(QGuiApplication.instance(), self.themeMode)
            self.accentChanged.emit()

    @pyqtProperty(bool, notify=accentChanged)
    def useSystemAccent(self):
        return load_general_settings().get("use_system_accent", False)

    @pyqtProperty(bool, notify=accentChanged)
    def systemThemeDark(self):
        from monitorize.desktop.appearance import system_dark
        return system_dark(QGuiApplication.instance())

    @pyqtProperty("QVariantMap", notify=accentChanged)
    def systemAccentColors(self):
        from monitorize.desktop.appearance import accent_colors, system_dark
        dark = self.themeMode == "dark" or (self.themeMode == "system" and
               system_dark(QGuiApplication.instance()))
        return accent_colors(self._accent_source.color, dark)

    @pyqtSlot(bool)
    def setUseSystemAccent(self, enabled):
        save_general_settings(use_system_accent=enabled)
        if enabled:
            self._accent_source.refresh()
        from monitorize.desktop.appearance import apply_palette
        apply_palette(QGuiApplication.instance(), self.themeMode, enabled)
        self.accentChanged.emit()

    @pyqtProperty(str, notify=themeModeChanged)
    def themeMode(self):
        return load_general_settings().get("theme_mode", "system")

    @pyqtSlot(str)
    def setThemeMode(self, mode):
        if mode not in ("system", "light", "dark"):
            return
        save_general_settings(theme_mode=mode)
        from monitorize.desktop.appearance import apply_palette
        from PyQt6.QtWidgets import QApplication
        apply_palette(QApplication.instance(), mode)
        self.themeModeChanged.emit()
        self.accentChanged.emit()

    @pyqtSlot(result="QVariant")
    def loadGeneralSettings(self):
        return load_general_settings()

    @pyqtSlot(bool)
    def saveGeneralSettings(self, minimize):
        save_general_settings(minimize_to_tray=minimize)

    @pyqtProperty(bool, notify=clientDisplaySettingsChanged)
    def clientDisplaySettingsAvailable(self):
        primary = load_display_settings()
        return self.streamingBackend == "sunshine" and primary["display_type"] in ("Mirror","Extend")

    @pyqtSlot(bool, bool)
    def saveClientListenerSettings(self, listen_on_open, restart_on_crash):
        """Legacy caller compatibility; hosting recovery is now built in."""
        return

    @pyqtSlot(result=bool)
    def isAutostartEnabled(self):
        if getattr(self, "remoteLoginEnabled", False):
            return True
        return autostart.is_enabled()

    @pyqtSlot(bool, result=str)
    def setAutostartEnabled(self, enabled):
        from monitorize.config.settings import save_startup_feedback

        error = autostart.set_enabled(enabled)
        save_startup_feedback({'success': not error, 'message': error})
        return error

    @pyqtSlot(result='QVariantMap')
    def startupFeedback(self):
        from monitorize.config.settings import load_startup_feedback

        feedback = load_startup_feedback()
        _, launcher_error = autostart.status()
        if not feedback['error']:
            feedback['error'] = launcher_error
        return feedback

    @pyqtProperty(bool, notify=virtualDisplayCleanupChanged)
    def virtualDisplayCleanupRunning(self):
        return self._virtual_display_cleanup_process is not None

    def _finish_virtual_display_cleanup(self, process, exit_code):
        if process is not self._virtual_display_cleanup_process:
            return
        result = {"success": False, "message": "Virtual display cleanup failed"}
        output = bytes(process.readAllStandardOutput()).decode("utf-8", errors="replace")
        for line in output.splitlines():
            if line.startswith("MONITORIZE_CLEANUP "):
                try:
                    parsed = json.loads(line.split(" ", 1)[1])
                    if isinstance(parsed, dict):
                        result = parsed
                except ValueError:
                    pass
        self._virtual_display_cleanup_process = None
        with self._independent_display_lock:
            if "removed_managed_ids" in result:
                for display_id in result["removed_managed_ids"]:
                    self._independent_vkms_generations.pop(display_id, None)
                    self._active_extra_displays.discard(display_id)
            for display_id in result.get("removed_independent_ids", []):
                if display_id > 2:
                    self._independent_vkms_generations.pop(display_id, None)
                self._active_extra_displays.discard(display_id)
            for display_id, owner in list(self._independent_display_owners.items()):
                if owner.poll() is not None and owner.returncode == 0:
                    self._independent_display_owners.pop(display_id)
                    self._active_extra_displays.discard(display_id)
        self.extraDisplayStateChanged.emit()
        process.deleteLater()
        self.virtualDisplayCleanupChanged.emit()
        self.virtualDisplayCleanupFinished.emit(
            exit_code == 0 and result.get("success") is True,
            str(result.get("message") or "Virtual display cleanup failed"),
        )

    @pyqtSlot()
    def removeStagnantVirtualDisplays(self):
        if self.virtualDisplayCleanupRunning or self._extra_display_busy:
            return
        if self.isStreaming and not getattr(self,'_applying_recovery',False):
            self._recovery_operations().begin('cleanup_displays');return
        if self.sessionBusy:
            self.virtualDisplayCleanupFinished.emit(False,'Display cleanup is still in progress.');return
        from monitorize.streaming.recovery_guardian import recover_before_cleanup
        try:
            if not recover_before_cleanup():
                raise RuntimeError('Display recovery is still running; owned outputs cannot be removed yet.')
        except Exception as exc:
            self.virtualDisplayCleanupFinished.emit(False, str(exc))
            return
        process = QProcess(self)
        process.setWorkingDirectory(LINUX_DIR)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.finished.connect(lambda code, _status: self._finish_virtual_display_cleanup(process, code))
        process.errorOccurred.connect(
            lambda error: self._finish_virtual_display_cleanup(process, 1)
            if error == QProcess.ProcessError.FailedToStart else None
        )
        self._virtual_display_cleanup_process = process
        self.virtualDisplayCleanupChanged.emit()
        process.start(sys.executable, ["-m", "monitorize.platform.virtual_display_cleanup", self._detected_de, "--include-independent"])

    @pyqtSlot(result="QVariantMap")
    def clearRestoreTokens(self):
        if self.isStreaming and not getattr(self,'_applying_recovery',False):
            return self._recovery_operations().begin('clear_tokens')
        removed, errors = clear_sunshine_portal_restore_tokens()
        if errors:
            return {
                "success": False,
                "message": "Some restore tokens could not be cleared",
            }
        if removed:
            return {
                "success": True,
                "message": "Restore tokens cleared — select the displays again",
            }
        return {
            "success": False,
            "message": "No restore tokens were found",
        }

    @pyqtSlot(result="QVariantMap")
    def resetSunshineSettings(self):
        if hasattr(self, "configuration_state"):
            if self.applyingConfiguration and not getattr(self,"_applying_recovery",False):return {"success":False,"message":"Wait for Apply to finish."}
            keys=("sunshine_encoder","sunshine_gpu","sunshine_codec","sunshine_capture","streaming_customized","sunshine_native_pen_touch","enable_audio")
            for group in ("primary","second"):
                self._update_draft(group,{key:DISPLAY_DEFAULTS[key] for key in keys})
            self._sunshine_settings_revision += 1
            self.sunshineSettingsRevisionChanged.emit(self._sunshine_settings_revision)
            return {"success":True,"message":"Defaults loaded. Open Configure and click Apply to restart."}
        if self.isStreaming and not getattr(self,'_applying_recovery',False):
            return self._recovery_operations().begin('reset_sunshine')
        if self.sessionBusy:return {'success':False,'message':'Display cleanup is still in progress.'}
        for instance in (1, 2):
            if is_sunshine_running(instance) and not is_sunshine_settings_instance(instance):
                return {"success": False, "message": "Stop Sunshine before resetting its settings"}
        if self._settings_instance is not None:
            self._cancel_settings_open()
        for instance in (1, 2):
            if is_sunshine_settings_instance(instance):
                stop_sunshine(instance, clear_output_name=False)
                if is_sunshine_running(instance):
                    return {"success": False, "message": f"Could not stop Sunshine instance {instance} before resetting its settings"}
            success, message = reset_sunshine_config(instance)
            if not success:
                return {"success": False, "message": message}
        defaults = {key: DISPLAY_DEFAULTS[key] for key in (
            "sunshine_encoder", "sunshine_gpu", "sunshine_codec", "sunshine_capture",
            "streaming_customized", "sunshine_native_pen_touch", "enable_audio",
        )}
        primary = load_display_settings()
        primary.update(defaults)
        save_display_settings(**primary)
        second = load_second_display_settings()
        second.update(defaults)
        save_second_display_settings(**second)
        self._web_settings_enabled = False
        save_general_settings(sunshine_web_settings_enabled=False)
        self.session.preset_configuration = None
        self.session.configuration_changed()
        return {"success": True, "message": "Sunshine settings restored to Monitorize defaults"}

    @pyqtSlot(str, str, str, str, str, str, bool, bool)
    def startStreaming(
        self,
        res,
        fps,
        display_type,
        encoder,
        gpu_id,
        codec,
        native_pen_touch,
        enable_audio,
    ):
        if self.virtualDisplayCleanupRunning:
            return
        self.streaming.start(
            res,
            fps,
            display_type,
            encoder,
            codec,
            native_pen_touch,
            enable_audio,
            gpu_id=gpu_id,
            capture=load_display_settings().get("sunshine_capture", "auto"),
        )

    @pyqtSlot()
    def stopStreaming(self):
        self.streaming.stop()

    @pyqtSlot()
    @pyqtSlot(int)
    def openSunshineWebUi(self, instance: int = 1):
        if getattr(self, "remoteLoginEnabled", False) and instance == 1:
            QDesktopServices.openUrl(QUrl(get_sunshine_web_url(1)))
            return
        if instance not in (1, 2) or self.sessionBusy or self._settings_instance is not None:
            return
        if not self._web_settings_enabled:
            self._web_settings_enabled = True
            save_general_settings(sunshine_web_settings_enabled=True)
        self._settings_instance = instance
        self._settings_message = "Opening Sunshine settings…"
        self.sunshineSettingsChanged.emit()
        ok, message = start_sunshine(instance, settings_only=True)
        if not ok:
            self._finish_settings_open(message)
            return
        self._settings_deadline = time.monotonic() + 20
        self._settings_timer.start()

    @pyqtProperty(bool, notify=sunshineSettingsChanged)
    def sunshineSettingsOpening(self):
        return self._settings_instance is not None

    @pyqtProperty(str, notify=sunshineSettingsChanged)
    def sunshineSettingsMessage(self):
        return self._settings_message

    def _finish_settings_open(self, message):
        self._settings_timer.stop()
        self._settings_instance = None
        self._settings_message = message
        self.sunshineSettingsChanged.emit()

    def _cancel_settings_open(self):
        self._finish_settings_open("")

    def _poll_sunshine_settings(self):
        instance = self._settings_instance
        if instance is None:
            return
        if not is_sunshine_running(instance):
            self._finish_settings_open("Sunshine stopped before its settings page was ready. Check the session logs.")
        elif sunshine_web_ready(instance):
            opened = open_sunshine_dashboard(instance, "config")
            self._finish_settings_open(
                "Sunshine settings opened in your browser." if opened
                else "Could not open your browser. Open "
                     + get_sunshine_web_url(instance) + "/config."
            )
        elif time.monotonic() >= self._settings_deadline:
            self._finish_settings_open("Sunshine settings did not become ready. Check the session logs and try again.")

    @pyqtSlot(str, result="QVariantMap")
    @pyqtSlot(str, int, result="QVariantMap")
    def pairMoonlightPin(self, pin: str, instance: int = 1):
        success, message = pair_moonlight_pin(pin, instance=instance)
        return {"success": success, "message": message}

    @pyqtProperty(bool, notify=pairingRunningChanged)
    def pairingRunning(self):
        return self._pairing_active != 0

    @pyqtSlot(str, int, result=int)
    def startPairMoonlightPin(self, pin, instance):
        if self._closing or self._pairing_active:
            return 0
        self._pairing_serial += 1
        request = self._pairing_serial
        self._pairing_active = request
        self.pairingRunningChanged.emit(True)

        def work():
            try:
                success, message = pair_moonlight_pin(pin, instance=instance)
            except Exception as exc:
                success, message = False, f"Pairing failed: {exc}"
            self._pairingWorkerFinished.emit(request, success, message)

        self._background_executor.submit(work)
        return request

    @pyqtSlot(int, bool, str)
    def _finish_pairing(self, request, success, message):
        if self._closing or request != self._pairing_active:
            return
        self._pairing_active = 0
        self.pairingRunningChanged.emit(False)
        self.pairMoonlightFinished.emit(request, success, message)

    @pyqtSlot(result="QVariantMap")
    @pyqtSlot(int, result="QVariantMap")
    def restartSunshine(self, instance: int = 1):
        runtime = self.session.client_runtime
        if runtime and instance in runtime.slots:
            success = runtime.restart_slot(instance)
            return {"success": success, "message": "Restarting listener." if success else runtime.error}
        success, message = restart_sunshine(instance)
        return {"success": success, "message": message}

    @pyqtSlot(result="QVariantMap")
    @pyqtSlot(int, result="QVariantMap")
    def getSunshineConfig(self, instance: int = 1):
        return get_sunshine_config(instance)

    @pyqtSlot("QVariantMap", result="QVariantMap")
    @pyqtSlot("QVariantMap", int, result="QVariantMap")
    def saveSunshineConfig(self, config_data, instance: int = 1):
        success, message = save_sunshine_config(
            dict(config_data or {}), instance=instance
        )
        return {"success": success, "message": message}

    @pyqtSlot(str, result="QVariantMap")
    @pyqtSlot(str, int, result="QVariantMap")
    def setSunshineEncoder(self, encoder_name: str, instance: int = 1):
        success, message = set_sunshine_encoder(encoder_name, instance=instance)
        return {"success": success, "message": message}

    @pyqtSlot(str, result="QVariantMap")
    @pyqtSlot(str, int, result="QVariantMap")
    def setSunshineCodec(self, codec_name: str, instance: int = 1):
        success, message = set_sunshine_codec(codec_name, instance=instance)
        return {"success": success, "message": message}

    @pyqtSlot(bool, result="QVariantMap")
    @pyqtSlot(bool, int, result="QVariantMap")
    def setSunshineNativePenTouch(self, enabled: bool, instance: int = 1):
        success, message = set_sunshine_native_pen_touch(enabled, instance=instance)
        return {"success": success, "message": message}

    @pyqtSlot(result="QVariant")
    def loadSecondDisplaySettings(self):
        return copy.deepcopy(self.configuration_state.draft["second"])

    @pyqtSlot(str, str, str, str, str, str, str, str, bool, bool)
    def saveSecondDisplaySettings(
        self,
        resolution,
        custom_w,
        custom_h,
        fps,
        custom_fps,
        encoder,
        gpu_id,
        codec,
        native_pen_touch,
        enable_audio,
    ):
        previous = self.loadSecondDisplaySettings()
        self._update_draft("second", dict(
            resolution=resolution,
            custom_w=custom_w,
            custom_h=custom_h,
            fps=fps,
            custom_fps=custom_fps,
            sunshine_encoder=encoder,
            sunshine_gpu=gpu_id,
            sunshine_codec=codec,
            sunshine_capture=previous.get("sunshine_capture", "auto"),
            sunshine_native_pen_touch=native_pen_touch,
            enable_audio=enable_audio,
        ))

    @pyqtSlot(str, str, str, str, str, bool, bool)
    def startSecondStream(
        self, res, fps, encoder, gpu_id, codec, native_pen_touch, enable_audio
    ):
        if self.virtualDisplayCleanupRunning:
            return
        self.streaming.start_third(
            res, fps, encoder, codec, native_pen_touch, enable_audio,
            gpu_id=gpu_id,
            capture=load_second_display_settings().get("sunshine_capture", "auto"),
        )

    @pyqtSlot()
    def stopSecondStream(self):
        self.streaming.stop_third()

    @pyqtSlot()
    def configureDisplay(self):
        if not self.canConfigureDisplay:
            return
        self.configureDisplayRequested.emit()

    @pyqtSlot(str, int, result=str)
    def saveCurrentPreset(self, name, replace_index=-1):
        name = name.strip()
        if not self.canSavePreset:
            return "Wait until the session is ready before saving a preset."
        if not name:
            return "Enter a preset name."
        if len(name) > 32:
            return "Preset names can contain at most 32 characters."
        duplicate = next(
            (
                index
                for index, preset in enumerate(self._presets)
                if preset["name"].casefold() == name.casefold()
                and index != replace_index
            ),
            -1,
        )
        if duplicate >= 0:
            return "A preset with this name already exists. Choose it under Replace preset."
        if replace_index < -1 or replace_index >= len(self._presets):
            return "Invalid preset selection."
        if replace_index == -1 and len(self._presets) >= MAX_PRESETS:
            return "full"
        preset = (self.session.configured_snapshot() if self.session.client_runtime and self.session.client_runtime.active
                  else self.streaming.active_configuration())
        preset["name"] = name
        if replace_index >= 0:
            self._presets[replace_index] = preset
        else:
            self._presets.append(preset)
        save_presets(self._presets)
        self._presets = load_presets()
        self.presetsChanged.emit()
        return ""

    @pyqtSlot(int)
    def launchPreset(self, index):
        if self.applyingConfiguration or index < 0 or index >= len(self._presets):return
        preset = copy.deepcopy(self._presets[index])
        draft = self.configuration_state.draft
        draft["primary"].update(preset["primary"])
        draft["primary"]["streaming_customized"] = True
        draft["second"].update(preset.get("second", {}))
        draft["second"]["streaming_customized"] = True
        draft["display_behavior"] = preset.get("display_behavior", "extend")
        draft["streaming_backend"] = "sunshine"
        self.configurationChanged.emit()
        self.clientDisplaySettingsChanged.emit()
        self._set_preset_launch_status("Preset loaded as unapplied changes. Open Configure and click Apply.")
        self.configureDisplayRequestedForDraft.emit()

    def _resume_vkms_preset(self, *_args):
        if self._vkms_pending_preset is None or self.streaming._vkms_retiring or self.session.retiring or self._closing:
            return
        index = self._vkms_pending_preset
        def resume():
            if (self._vkms_pending_preset == index and not self._closing
                    and not self.streaming._vkms_retiring and not self.session.retiring):
                self._vkms_pending_preset = None
                self._launch_preset_checked(index)
        QTimer.singleShot(0, resume)

    def _launch_preset_checked(self, index, checked=False):
        if getattr(self, "remoteLoginEnabled", False) or getattr(getattr(self,'_remote_login',None),'compositor_variant',None):
            self._set_preset_launch_status("Disable remote login at boot before starting a manual preset.")
            return
        if self._closing:
            return
        if index < 0 or index >= len(self._presets):
            self._set_preset_launch_status("Preset no longer exists.")
            return
        candidate = self._presets[index]
        target_client = candidate.get("primary", {}).get("use_client_display_settings", False) or (
            candidate.get("second", {}).get("enabled", False)
            and candidate.get("second", {}).get("use_client_display_settings", False))
        target_client = target_client or candidate.get('display_behavior', 'extend') != 'extend'
        if ((self.session.client_runtime and self.session.client_runtime.active)
                or (self.streaming.streaming and (target_client or self.streaming.virtual_display_creator == "vkms"))):
            self.session.stop()
        if self.streaming._vkms_retiring or self.session.retiring:
            self._vkms_pending_preset = index
            self._set_preset_launch_status("Stopping the previous VKMS session…")
            return
        if self.sunshineChoicesSaving:
            self._set_preset_launch_status("Wait for Sunshine settings to finish saving.")
            return
        if self.virtualDisplayCleanupRunning:
            self._set_preset_launch_status("Wait for virtual display setup to finish.")
            return
        self._set_preset_launch_status("")
        preset = self._presets[index]
        import copy
        primary = preset["primary"]
        if (primary["display_type"] == "Extend"
                and primary.get("virtual_display_creator") == "vkms"):
            if not checked:
                self._vkms_pending_start = ("preset", index)
                self.refreshVkmsHelperAvailability()
                self.sessionChanged.emit()
                return
        self._sync_web_settings()
        if (primary["display_type"] == "Extend"
                and (primary.get("virtual_display_creator", "native") != "vkms"
                     or not self.vkmsCreatorAvailable)
                and not self.ensureNativeCompositor()):
            self._set_preset_launch_status("Select a supported desktop before starting this preset.")
            return
        self._cancel_settings_open()
        self.session.preset_configuration = copy.deepcopy(preset)
        self.session.count = 2 if preset.get("second", {}).get("enabled") else 1
        if self.session.uses_managed_runtime():
            self.session.start()
            return
        self.streaming.start(
            primary["resolution"],
            primary["fps"],
            primary["display_type"],
            primary["sunshine_encoder"],
            primary["sunshine_codec"],
            primary["sunshine_native_pen_touch"],
            primary["enable_audio"],
            {"second": preset["second"]},
            gpu_id=primary.get("sunshine_gpu", ""),
            mirror_output=primary.get("mirror_output", ""),
            virtual_display_creator=(
                primary.get("virtual_display_creator", "native")
                if self.vkmsCreatorAvailable else "native"
            ),
            capture=primary.get("sunshine_capture", "auto"),
        )

    @pyqtSlot(int, str, result=str)
    def renamePreset(self, index, name):
        name = name.strip()
        if index < 0 or index >= len(self._presets):
            return "Preset no longer exists."
        if not name or len(name) > 32:
            return "Enter a preset name of at most 32 characters."
        if any(
            preset["name"].casefold() == name.casefold()
            for preset_index, preset in enumerate(self._presets)
            if preset_index != index
        ):
            return "A preset with this name already exists."
        self._presets[index]["name"] = name
        save_presets(self._presets)
        self._presets = load_presets()
        self.presetsChanged.emit()
        return ""

    @pyqtSlot(int)
    def deletePreset(self, index):
        if 0 <= index < len(self._presets):
            self._presets.pop(index)
            save_presets(self._presets)
            self.presetsChanged.emit()

    def _set_preset_launch_status(self, value):
        if self._preset_launch_status != value:
            self._preset_launch_status = value
            self.presetLaunchStatusChanged.emit(value)

    def should_minimize_to_tray(self):
        return load_general_settings().get("minimize_to_tray", False)

    def _check_network_ip(self):
        if not self._firewall_scope_poll_paused:
            if not self._firewall_scope_monitor and self._system_setup_decided:
                from monitorize.platform.firewall_scope import saved_scope
                try:
                    self._firewall_scope_monitor = saved_scope() is not None
                except (OSError, ValueError):
                    self._firewall_scope_monitor = True
            if self._firewall_scope_monitor and not self.systemSetupRunning:
                self._refresh_firewall_scope()
        current = get_local_ip()
        if current != self._local_ip:
            self._local_ip = current
            self.localIpChanged.emit(current)
            self.streaming.update_ip(current)

    def close(self):
        if getattr(self, '_vkms_management', None) is not None and self._vkms_management.busy:return
        if getattr(self,'_operations',None) is not None:self._operations.cancel()
        self._incoming_pairing.close()
        self._kms_authorization.cancel()
        if getattr(self,'_live_setup',None) is not None:self._live_setup.cancel()
        if hasattr(self, "_restart"):
            self._restart.cancel()
        self._vkms_pending_preset = None
        self._vkms_pending_start = None
        self._closing = True
        from monitorize.platform.kde_helper import stop_helper
        with self._independent_display_lock:
            owners = list(self._independent_display_owners.values())
            self._independent_display_owners.clear()
        for owner in owners:
            stop_helper(owner)
        if self._remote_login is not None:
            self._remote_login.close()
        if self._boot_wifi_client is not None:
            self._boot_wifi_client.close()
        self._background_executor.shutdown(wait=False, cancel_futures=True)
        self._update_executor.shutdown(wait=False, cancel_futures=True)
        if self._system_setup_process is not None:
            self._leave_system_setup_running()
        self._cancel_settings_open()
        self.network_timer.stop()
        self.session.stop()
