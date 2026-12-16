import tempfile
from pathlib import Path
import unittest
from monitorize.desktop.remote_login_controller import configure,UNIT,unit_content
from monitorize.remote_login.controller import flatpak_controller
from monitorize.remote_login import controller as controller_host


class ControllerTests(unittest.TestCase):
    def test_enable_and_disable_restore_existing_autostart_without_stopping_gui(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);desktop=root/'autostart/monitorize.desktop';desktop.parent.mkdir();desktop.write_bytes(b'original autostart')
            calls=[];configure(True,config_home=root,run=calls.append)
            self.assertFalse(desktop.exists())
            self.assertIn(('enable',UNIT),[tuple(c) for c in calls])
            unit=root/'systemd/user'/UNIT;self.assertIn('Restart=on-failure',unit.read_text())
            self.assertNotIn('After=graphical-session.target',unit.read_text())
            configure(False,config_home=root,run=calls.append)
            self.assertEqual(desktop.read_bytes(),b'original autostart');self.assertFalse(unit.exists())
            self.assertFalse(any('--now' in call or 'stop' in call for call in calls))

    def test_custom_unit_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);unit=root/'systemd/user'/UNIT;unit.parent.mkdir(parents=True);unit.write_text('custom')
            with self.assertRaises(ValueError):configure(True,config_home=root,run=lambda args:None)
            self.assertEqual(unit.read_text(),'custom')

    def test_unit_arguments_escape_percent_and_quotes(self):
        content=unit_content('/path/with % and "quote/python','/source %/linux')
        self.assertIn('%%',content);self.assertIn('\\"quote',content)
        with self.assertRaises(ValueError):unit_content('/bad\npath')

    def test_flatpak_controller_preserves_native_autostart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / 'autostart/monitorize.desktop'
            flatpak = root / 'autostart/com.vinnavan.monitorize.desktop'
            native.parent.mkdir()
            native.write_text('native startup')
            flatpak.write_text('flatpak startup')
            spec = flatpak_controller('x86_64', 'beta')
            calls = []
            controller_host.configure(True, config_home=root, controller=spec, run=calls.append)
            self.assertFalse(flatpak.exists())
            self.assertEqual(native.read_text(), 'native startup')
            self.assertIn('/usr/bin/flatpak run --arch=x86_64 --branch=beta com.vinnavan.monitorize --start-in-tray',
                          (root / spec.unit_path).read_text())
            self.assertIn(['enable', spec.unit], calls)
            controller_host.configure(False, config_home=root, controller=spec, run=calls.append)
            self.assertEqual(flatpak.read_text(), 'flatpak startup')
            self.assertFalse((root / spec.unit_path).exists())

    def test_flatpak_reference_validation_rejects_exec_injection(self):
        with self.assertRaises(ValueError):
            flatpak_controller('x86_64', 'beta\nExecStart=/usr/bin/foo')
