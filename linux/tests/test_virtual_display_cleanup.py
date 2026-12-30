import unittest
from pathlib import Path
import tempfile
from unittest.mock import Mock, call, patch

from monitorize.platform import virtual_display_cleanup as cleanup


class VirtualDisplayCleanupTest(unittest.TestCase):
    def setUp(self):
        lookup=patch.object(cleanup.shutil,'which',return_value=None)
        lookup.start();self.addCleanup(lookup.stop)

    def test_exact_helper_matching(self):
        self.assertTrue(cleanup._is_display_owner(['/usr/bin/python3', '-m', 'monitorize.streaming.headless_virtual_display', '1920']))
        self.assertTrue(cleanup._is_display_owner(['/opt/monitorize-kde-virtual-output', 'Monitorize-1']))
        self.assertFalse(cleanup._is_display_owner(['/usr/bin/python3', '-m',
            'monitorize.streaming.headless_virtual_display', '1920', '1080', '60', 'independent-3', 'sway']))
        self.assertFalse(cleanup._is_display_owner(['/opt/monitorize-kde-virtual-output', 'Monitorize-Independent-3']))
        self.assertFalse(cleanup._is_display_owner(['/bin/sh', '-c', 'python3 -m monitorize.streaming.headless_virtual_display']))
        self.assertFalse(cleanup._is_display_owner(['/usr/bin/python3', '-c', 'print("monitorize.streaming.headless_virtual_display")']))
        self.assertFalse(cleanup._is_display_owner(['/usr/bin/gnome-shell']))

    def test_app_uninstall_never_contacts_standalone_vkms(self):
        # A missing configfs or a broken/slow companion cannot block uninstall.
        with patch.object(cleanup, '_close_display_owners', return_value=(0, [])), \
             patch.object(cleanup, 'DisplayController') as controller, \
             patch.object(cleanup.shutil, 'which') as lookup, \
             patch.object(cleanup.subprocess, 'run') as command, \
             patch.object(cleanup, 'MonitorizeVkmsClient') as client:
            controller.return_value.remove_stagnant_virtual_displays.return_value = 1
            result = cleanup.remove_virtual_displays('kde', include_vkms=False)
        self.assertTrue(result['success'])
        controller.return_value.remove_stagnant_virtual_displays.assert_called_once_with()
        lookup.assert_not_called()
        command.assert_not_called()
        client.assert_not_called()

    def test_app_uninstall_still_reports_its_own_layout_failure(self):
        with patch.object(cleanup, '_close_display_owners', return_value=(0, [])), \
             patch.object(cleanup, 'DisplayController', side_effect=RuntimeError('layout failed')):
            result = cleanup.remove_virtual_displays('kde', include_vkms=False)
        self.assertFalse(result['success'])
        self.assertIn('layout failed', result['message'])

    def run_cleanup(self, desktop, connected=True, removal=None, owner_result=None, native=0):
        client = Mock()
        client.is_available.return_value = True
        client.get_status.return_value = {'displays': {'mon1': {'connector_connected': connected}, 'mon2': {'connector_connected': connected}}}
        client.remove_all.return_value = removal or {'success': True, 'results': {'mon1': {'changed': True}, 'mon2': {'changed': True}}}
        with (patch.object(cleanup, '_close_display_owners', return_value=owner_result or (0, [])),
              patch.object(cleanup, 'DisplayController') as controller,
              patch.object(cleanup, 'MonitorizeVkmsClient', return_value=client)):
            controller.return_value.remove_stagnant_virtual_displays.return_value = native
            result = cleanup.remove_virtual_displays(desktop)
            controller.assert_called_once_with(desktop)
        return result, client

    def test_vkms_cleanup_runs_on_every_desktop(self):
        for desktop in ('gnome', 'kde', 'hyprland', 'sway', ''):
            with self.subTest(desktop=desktop):
                result, client = self.run_cleanup(desktop)
                self.assertTrue(result['success'])
                client.remove_all.assert_called_once()

    def test_disconnected_vkms_does_not_request_authorization(self):
        result, client = self.run_cleanup('gnome', connected=False)
        client.remove_all.assert_not_called()
        self.assertEqual(result, {'success': True, 'message': 'No virtual displays found'})

    def test_compositor_owner_cleanup_is_reported_without_vkms(self):
        result, _ = self.run_cleanup('kde', connected=False, owner_result=(1, []))
        self.assertEqual(result['message'], 'Removed virtual displays')

    def test_partial_failure_is_not_reported_as_success(self):
        result, _ = self.run_cleanup('hyprland', native=2, removal={'success': False, 'message': 'Authorization cancelled'})
        self.assertFalse(result['success'])
        self.assertIn('Authorization cancelled', result['message'])

    def test_missing_vkms_package_still_cleans_compositor(self):
        with (patch.object(cleanup, '_close_display_owners', return_value=(1, [])),
              patch.object(cleanup, 'DisplayController') as controller,
              patch.object(cleanup, 'MonitorizeVkmsClient') as client):
            client.return_value.is_available.return_value = False
            controller.return_value.remove_stagnant_virtual_displays.return_value = 0
            result = cleanup.remove_virtual_displays('gnome')
        self.assertTrue(result['success'])
        client.return_value.get_status.assert_not_called()

    def test_legacy_stock_recovery_is_reported_without_touching_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / '.config' / 'monitorize' / 'stock-vkms-recovery.json'
            record.parent.mkdir(parents=True)
            record.write_text('{}')
            with patch.object(cleanup.Path, 'home', return_value=Path(tmp)):
                result, client = self.run_cleanup('kde', connected=False)
        self.assertFalse(result['success'])
        self.assertIn('legacy stock VKMS recovery record', result['message'])
        client.remove_all.assert_not_called()

    def test_cli_removes_reserved_output_in_addition_to_compositor_cleanup(self):
        import subprocess
        with patch.object(cleanup.shutil,'which',return_value='/usr/bin/monitorize-vkms'), \
             patch.object(cleanup.subprocess,'run',return_value=subprocess.CompletedProcess([],0,
                 '{"success":true,"removed":true}')) as run:
            result,client=self.run_cleanup('kde',native=1)
        self.assertTrue(result['success'])
        self.assertEqual(run.call_args.args[0],['/usr/bin/monitorize-vkms','remove','--managed','--json'])
        client.remove_all.assert_not_called()

    def test_explicit_cleanup_includes_independent_compositor_owners(self):
        independent = ['/opt/monitorize-kde-virtual-output', 'Monitorize-Independent-3']
        self.assertTrue(cleanup._is_display_owner(independent, include_independent=True))
        with patch.object(cleanup, '_close_display_owners', return_value=(1, [])) as close, \
             patch.object(cleanup, 'DisplayController') as controller:
            controller.return_value.remove_stagnant_virtual_displays.return_value = 0
            result = cleanup.remove_virtual_displays('kde', include_vkms=False, include_independent=True)
        close.assert_called_once_with(True)
        self.assertTrue(result['success'])
        self.assertEqual(result['message'], 'Removed virtual displays')

    def test_sandbox_cleanup_includes_named_displays_without_host_cli(self):
        with (patch.object(cleanup, '_close_display_owners', return_value=(0, [])),
              patch.object(cleanup, 'DisplayController') as controller,
              patch.object(cleanup.shutil, 'which', return_value=None),
              patch.object(cleanup, 'MonitorizeVkmsClient') as host):
            controller.return_value.remove_stagnant_virtual_displays.return_value = 0
            client = host.return_value
            client.is_available.return_value = True
            client.get_status.return_value = {'displays': {}}
            client.list_named_displays.return_value = [
                {'name': 'Monitorize Display 4', 'managed': False},
                {'name': 'Personal', 'managed': False},
            ]
            result = cleanup.remove_virtual_displays('gnome', include_independent=True)
            self.assertEqual(result['removed_independent_ids'], [4])
            client.remove_named_display.assert_called_once_with('Monitorize Display 4')
            client.remove_all.assert_not_called()
            client.close.assert_called_once()

    def test_settings_removes_managed_and_named_displays_through_host_service(self):
        with (patch.object(cleanup, '_close_display_owners', return_value=(0, [])),
              patch.object(cleanup, 'DisplayController') as controller,
              patch.object(cleanup.shutil, 'which', return_value='/usr/bin/monitorize-vkms'),
              patch.object(cleanup.subprocess, 'run') as command,
              patch.object(cleanup, 'MonitorizeVkmsClient') as host):
            controller.return_value.remove_stagnant_virtual_displays.return_value = 0
            client = host.return_value
            client.get_status.return_value = {'displays': {'mon1': {'connector_connected': True}}}
            client.remove_all.return_value = {
                'success': True, 'results': {'mon1': {'changed': True}, 'mon2': {'changed': False}},
            }
            client.list_named_displays.return_value = [
                {'name': 'Monitorize mon1', 'managed': True},
                {'name': 'Monitorize Display 3', 'managed': False},
                {'name': 'Unrelated display', 'managed': False},
            ]
            result = cleanup.remove_virtual_displays('gnome', include_independent=True)
            self.assertEqual(result, {'success': True, 'message': 'Removed virtual displays',
                                      'removed_managed_ids': [1], 'removed_independent_ids': [3]})
            self.assertEqual(client.mock_calls, [
                call.get_status(), call.list_named_displays(),
                call.remove_named_display('Monitorize Display 3'), call.remove_all(), call.close(),
            ])
            command.assert_not_called()

    def test_settings_routes_protected_remote_login_output_through_cli(self):
        import subprocess
        with (patch.object(cleanup, '_close_display_owners', return_value=(0, [])),
              patch.object(cleanup, 'DisplayController') as controller,
              patch.object(cleanup.shutil, 'which', return_value='/usr/bin/monitorize-vkms'),
              patch.object(cleanup.subprocess, 'run', return_value=subprocess.CompletedProcess(
                  [], 0, '{"success":true,"removed":true,"results":{"mon1":{"changed":true}}}'
              )) as command,
              patch.object(cleanup, 'MonitorizeVkmsClient') as host):
            controller.return_value.remove_stagnant_virtual_displays.return_value = 0
            client = host.return_value
            client.get_status.return_value = {'displays': {'mon1': {'protected': True}}}
            client.list_named_displays.return_value = []
            result = cleanup.remove_virtual_displays('gnome', include_independent=True)
            self.assertTrue(result['success'])
            self.assertEqual(result['removed_managed_ids'], [1])
            self.assertEqual(command.call_args.args[0],
                             ['/usr/bin/monitorize-vkms', 'remove', '--managed', '--json'])
            client.remove_all.assert_not_called()

    def test_cli_permission_failure_is_reported(self):
        import subprocess
        with patch.object(cleanup.shutil,'which',return_value='/usr/bin/monitorize-vkms'), \
             patch.object(cleanup.subprocess,'run',return_value=subprocess.CompletedProcess([],1,
                 '{"success":false,"message":"Authorization cancelled"}')):
            result,_=self.run_cleanup('kde',native=1)
        self.assertFalse(result['success'])
        self.assertIn('Authorization cancelled',result['message'])

    def test_old_cli_retries_without_managed_flag_only_on_parser_rejection(self):
        import subprocess
        old=subprocess.CompletedProcess([],2,'','unrecognized arguments: --managed')
        ok=subprocess.CompletedProcess([],0,'{"success":true,"removed":true}','')
        with patch.object(cleanup.shutil,'which',return_value='/usr/bin/monitorize-vkms'), \
             patch.object(cleanup.subprocess,'run',side_effect=[old,ok]) as run:
            result,_=self.run_cleanup('kde')
        self.assertTrue(result['success'])
        self.assertEqual(run.call_count,2)
        self.assertEqual(run.call_args.args[0],['/usr/bin/monitorize-vkms','remove','--json'])
