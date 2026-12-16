"""Native and Flatpak clients for the per-user Remote Login controller."""

from pathlib import Path

from monitorize.remote_login import controller
from monitorize.remote_login.controller import ControllerConflict, MARKER, UNIT, unit_content


def _flatpak():
    return Path('/.flatpak-info').is_file()


def _remote(action, payload=None):
    from monitorize.platform.flatpak_remote_login import controller_request

    result = controller_request(action, payload)
    if not result.get('success'):
        exception = ControllerConflict if result.get('controller_conflict') else RuntimeError
        raise exception(result.get('message', 'Could not configure the Flatpak desktop controller.'))
    return result


def controller_snapshot(**kwargs):
    if _flatpak():
        return _remote('snapshot')['snapshot']
    return controller.controller_snapshot(**kwargs)


def restore_controller_snapshot(snapshot, **kwargs):
    if _flatpak():
        return _remote('restore-snapshot', snapshot)
    return controller.restore_controller_snapshot(snapshot, **kwargs)


def configure(enabled, **kwargs):
    if _flatpak():
        return _remote('enable' if enabled else 'disable')
    return controller.configure(enabled, **kwargs)


def restore_managed(enabled, **kwargs):
    if _flatpak():
        return _remote('restore-enabled' if enabled else 'restore-disabled')
    return controller.restore_managed(enabled, **kwargs)
