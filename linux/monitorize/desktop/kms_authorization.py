"""User-requested capture and VKMS authorization; background listeners never prompt."""
import os
from pathlib import Path

from PyQt6.QtCore import QObject, QProcess, QTimer, pyqtSignal

from monitorize.platform.polkit_agent import can_retry_agent, start_agent
from monitorize.platform.sunshine_service import get_sunshine_kms_setup_status
from monitorize.platform.system_setup import (
    flatpak_kms_bridge_setup_command,
    kms_setup_command,
    vkms_authorization_command,
    parse_system_setup_result,
)
from monitorize.platform.monitorize_vkms_dbus import MonitorizeVkmsClient, VkmsServiceUnavailableError


def capture_requirements(bundle, desktop, remote=False):
    """Resolve Auto the same way as capture startup, retaining per-instance scope."""
    from monitorize.desktop.streaming_controller import _sunshine_capture_method
    if bundle.get("streaming_backend") != "sunshine":
        return []
    if remote:
        return [(1, "/usr/libexec/monitorize/sunshine")]
    result = []
    for instance, raw in ((1, bundle["primary"]), (2, bundle["second"])):
        if instance == 2 and (not raw.get("enabled") or bundle["primary"].get("display_type") == "Mirror"):
            continue
        requested = raw.get("sunshine_capture", "auto")
        capture = (_sunshine_capture_method(desktop, vkms=raw.get("virtual_display_creator", bundle["primary"].get("virtual_display_creator")) == "vkms")
                   if requested == "auto" else requested)
        if capture == "kms":
            result.append((instance, None))
    return result


class KmsAuthorization(QObject):
    """Serialize fixed helper actions and verify the selected files before resuming."""
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = None
        self.request = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)

    @property
    def busy(self):
        return self.request is not None or self.process is not None

    def ensure(self, bundle, desktop, remote, completed, *, interactive=True):
        """Return immediately when ready; otherwise report or repair through completed."""
        if self.busy:
            return False
        requirements = capture_requirements(bundle, desktop, remote)
        primary = bundle.get("primary", {})
        vkms = (not remote and bundle.get("streaming_backend") == "sunshine"
                and primary.get("display_type") == "Extend"
                and primary.get("virtual_display_creator") == "vkms")
        targets = {}
        if vkms:
            try:
                enabled = self._vkms_enabled()
                if not enabled:
                    command, error = vkms_authorization_command(True)
                    if error:
                        raise RuntimeError(error["message"])
                    targets["vkms"] = (1, command)
            except Exception as exc:
                completed(False, str(exc), 1)
                return False
        identities = {}
        in_flatpak = os.path.isfile("/.flatpak-info")
        for instance, binary in requirements:
            status = get_sunshine_kms_setup_status(instance, binary)
            if in_flatpak and binary is None:
                if status["code"] == "ready":
                    continue
                if status["code"] not in ("missing_bridge", "missing_capability", "outdated_bridge", "unsafe_bridge"):
                    completed(False, status["message"], instance)
                    return False
                if "flatpak_kms_bridge" not in targets:
                    command, error = flatpak_kms_bridge_setup_command()
                    if error:
                        completed(False, error["message"], instance)
                        return False
                    targets["flatpak_kms_bridge"] = (instance, command)
                continue
            try:
                path = Path(status["binary"]).resolve(strict=True)
                info = path.stat()
                identities[str(path)] = (info.st_dev, info.st_ino)
            except OSError as exc:
                completed(False, status["message"] or str(exc), instance)
                return False
            if status["code"] == "ready":
                continue
            if status["code"] != "missing_capability":
                completed(False, status["message"], instance)
                return False
            path = str(Path(status["binary"]).resolve())
            if path not in targets:
                command, error = kms_setup_command(path)
                if error:
                    completed(False, error["message"], instance)
                    return False
                targets[path] = (instance, command)
        if not targets:
            return True
        if not interactive:
            if in_flatpak:
                completed(
                    False,
                    "Capture authorization is required. Authorize the host KMS capture bridge or VKMS from the Monitorize window and retry.",
                    1,
                )
                return False
            flags = []
            if "vkms" in targets:
                flags.append("--vkms")
            if any(target != "vkms" for target in targets):
                flags.append("--kms")
            setup = "monitorize setup " + " ".join(flags)
            completed(False, f"Capture authorization is required. Run {setup} from this terminal and retry.", 1)
            return False
        self.request = {"targets": list(targets.items()), "requirements": requirements,
                        "completed": completed, "identities": identities, "vkms": vkms,
                        "flatpak": in_flatpak}
        self.changed.emit()
        self._next()
        return False

    @staticmethod
    def _vkms_enabled():
        client = MonitorizeVkmsClient()
        try:
            try:
                state = client.get_authorization_state()
            except VkmsServiceUnavailableError:
                state = client.get_authorization_state()
            return state["unattended_enabled"]
        finally:
            client.close()

    def _next(self):
        request = self.request
        if not request:
            return
        if not request["targets"]:
            if request["vkms"]:
                try:
                    if not self._vkms_enabled():
                        raise RuntimeError("Passwordless Display Creation could not be verified. Retry Start or Apply.")
                except Exception as exc:
                    self._complete(False, str(exc), 1)
                    return
            for instance, binary in request["requirements"]:
                status = get_sunshine_kms_setup_status(instance, binary)
                if status["code"] != "ready":
                    self._complete(False, status["message"], instance)
                    return
                if request.get("flatpak") and binary is None:
                    continue
                path = Path(status["binary"]).resolve()
                try:
                    info = path.stat()
                    expected = request["identities"].get(str(path))
                    if expected is None or (info.st_dev, info.st_ino) != expected:
                        raise OSError("The Sunshine executable changed during authorization. Click Start again.")
                except OSError as exc:
                    self._complete(False, str(exc), instance)
                    return
            self._complete(True, "", 1)
            return
        path, (instance, command) = request["targets"].pop(0)
        request["active_target"] = (path, (instance, command))
        request["instance"] = instance
        if path not in ("vkms", "flatpak_kms_bridge"):
            request["identities"][path] = (int(command[-3]), int(command[-1]))
        process = QProcess(self)
        self.process = process
        process.finished.connect(lambda code, _status: self._finished(process, code))
        process.errorOccurred.connect(lambda error: self._finished(process, -1)
                                     if error == QProcess.ProcessError.FailedToStart else None)
        process.start(command[0], command[1:])
        # The fixed root helper completes its transaction without a GUI timeout.

    def _finished(self, process, code):
        if self.process is not process:
            return
        self.timer.stop()
        self.process = None
        stdout=bytes(process.readAllStandardOutput()).decode(errors="replace")
        stderr=bytes(process.readAllStandardError()).decode(errors="replace")
        expected_request_id = None
        if self.request and self.request.get("active_target"):
            active_cmd = self.request["active_target"][1][1]
            if "--request-id" in active_cmd:
                idx = active_cmd.index("--request-id")
                if idx + 1 < len(active_cmd):
                    expected_request_id = active_cmd[idx + 1]
        result = parse_system_setup_result(code, stdout, stderr, expected_request_id)
        process.deleteLater()
        if not self.request:
            self.changed.emit();return
        attempts = self.request.get('agent_attempts', 0)
        if attempts < 3 and can_retry_agent(code, stdout, stderr):
            self.request['agent_attempts'] = attempts + 1
            if start_agent():
                self.request['targets'].insert(0,self.request['active_target'])
                QTimer.singleShot(500,self._next)
                return
        if not result["success"]:
            self._complete(False, result["message"], self.request["instance"])
        else:
            self._next()

    def _timeout(self):
        # Do not terminate an authorized helper while it commits root assets.
        self.cancel()

    def _complete(self, success, message, instance):
        request, self.request = self.request, None
        self.changed.emit()
        if request:
            request["completed"](success, message, instance)

    def cancel(self):
        """Stop and shutdown invalidate the continuation even if authorization finishes."""
        self.timer.stop()
        self.request = None
        # Discard only the desktop continuation. _finished drains the one active
        # helper and releases busy state, preventing overlapping authorization.
        self.changed.emit()
