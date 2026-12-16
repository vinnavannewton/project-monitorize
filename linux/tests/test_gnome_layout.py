import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from monitorize.platform.gnome_layout import GnomeLayout
from monitorize.platform.session_layout import LayoutTransaction


def monitor(name,primary=False,width=1920,scale=1):
    return ((name,'vendor','product',name),[('mode',width,1080,60.,scale,[scale],{'is-current':True,'is-preferred':True})],{})


class Mutter:
    def __init__(self):
        self.serial=1;self.allowed=True;self.calls=[]
        self.monitors=[monitor('eDP-1',scale=1.25),monitor('Virtual-1')]
        self.logical=[(0,0,1.25,0,True,[self.monitors[0][0]],{}),(1536,0,1.,0,False,[self.monitors[1][0]],{})]
    def GetCurrentState(self,**kwargs):return self.serial,self.monitors,self.logical,{'layout-mode':1,'supports-changing-layout-mode':True}
    def Get(self,*args,**kwargs):return self.allowed
    def ApplyMonitorsConfig(self,serial,method,groups,options,**kwargs):
        if int(serial)!=self.serial:raise RuntimeError('stale')
        self.calls.append((int(method),copy.deepcopy(groups)))
        self.logical=[(int(x),int(y),float(scale),int(transform),bool(primary),
            [next(m[0] for m in self.monitors if m[0][0]==name) for name,_mode,_props in members],{})
            for x,y,scale,transform,primary,members in groups]
        self.serial+=1


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.mutter=Mutter();self.layout=GnomeLayout(self.mutter)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.transaction=LayoutTransaction(self.layout,Path(self.temp.name)/'journal','virtual_only')
    def attach(self):self.transaction.reserve(1,('Virtual-1',));self.transaction.ready(1,'Virtual-1')
    def test_virtual_only_and_guardian_restore_original_scale_primary(self):
        self.attach();self.transaction.stream(1,True)
        self.assertEqual([o['name'] for o in self.layout.outputs() if o['enabled']],['Virtual-1'])
        self.transaction.release(1)
        outputs={o['name']:o for o in self.layout.outputs()}
        self.assertTrue(outputs['eDP-1']['enabled']);self.assertEqual(outputs['eDP-1']['priority'],1)
        self.assertEqual(outputs['eDP-1']['scale'],1.25)
        self.assertTrue(all(call[0]==1 for call in self.mutter.calls))
    def test_primary_retains_physical(self):
        self.transaction.mode='primary';self.attach();self.transaction.stream(1,True)
        outputs={o['name']:o for o in self.layout.outputs()}
        self.assertTrue(outputs['eDP-1']['enabled']);self.assertEqual(outputs['Virtual-1']['priority'],1)

    def test_dynamic_dbus_proxy_keeps_explicit_apply_signature(self):
        mutter = self.mutter
        wire_signatures = []

        class DynamicMutter:
            def __getattr__(self, name):
                if name == '_native_adapter':
                    return lambda: None
                return getattr(mutter, name)

            def ApplyMonitorsConfig(self, serial, method, groups, options, **kwargs):
                wire_signatures.append(kwargs.get('signature'))
                mutter.ApplyMonitorsConfig(serial, method, groups, options, **kwargs)

        self.layout.interface = DynamicMutter()
        self.attach()
        self.transaction.stream(1, True)
        self.assertEqual(wire_signatures, ['uua(iiduba(ssa{sv}))a{sv}'])
    def test_crash_journal_preserves_clone_group(self):
        extra=monitor('HDMI-1',scale=1.25);self.mutter.monitors.append(extra)
        self.mutter.logical[0][5].append(extra[0])
        self.attach();self.transaction.stream(1,True)
        LayoutTransaction(self.layout,self.transaction.journal,'primary').recover()
        physical=[g for g in self.mutter.logical if g[4]][0]
        self.assertEqual({s[0] for s in physical[5]},{'eDP-1','HDMI-1'})
    def test_denied_configuration_makes_no_changes(self):
        self.attach();self.mutter.allowed=False
        with self.assertRaisesRegex(RuntimeError,'does not permit'):self.transaction.stream(1,True)
        self.assertEqual(self.mutter.calls,[])
    def test_unplugged_physical_preserves_virtual_and_journal(self):
        self.attach();self.transaction.stream(1,True)
        self.mutter.monitors=[self.mutter.monitors[1]]
        with self.assertRaisesRegex(RuntimeError,'retaining virtual'):self.transaction.release(1)
        self.assertTrue(self.transaction.journal.exists())
    def test_invalid_saved_scale_cannot_remove_virtual(self):
        self.attach();self.transaction.stream(1,True)
        self.transaction.snapshot[0]['layout_group']['scale']=9
        with self.assertRaisesRegex(RuntimeError,'scale'):self.transaction.release(1)
        self.assertEqual([o['name'] for o in self.layout.outputs() if o['enabled']],['Virtual-1'])

    def test_changed_coordinate_mode_blocks_geometry_replay(self):
        self.attach();self.transaction.stream(1,True)
        self.transaction.snapshot[0]['layout_mode']=2
        with self.assertRaisesRegex(RuntimeError,'coordinate layout mode'):
            self.transaction.release(1)
        self.assertTrue(self.transaction.journal.exists())

    def test_compositor_refusing_primary_is_detected_and_restored(self):
        self.transaction.mode='primary';self.attach()
        original=self.mutter.ApplyMonitorsConfig
        def ignore_once(serial,method,groups,options,**kwargs):
            if not self.mutter.calls:
                self.mutter.calls.append(('ignored',[]));return
            return original(serial,method,groups,options,**kwargs)
        self.mutter.ApplyMonitorsConfig=ignore_once
        with self.assertRaisesRegex(RuntimeError,'could not be verified'):
            self.transaction.stream(1,True)
        self.assertTrue(self.layout.outputs()[0]['enabled'])
        self.assertEqual(self.layout.outputs()[0]['priority'],1)


class NativeLayoutTests(LayoutTests):
    def setUp(self):
        super().setUp()
        virtual = self.mutter.monitors[1]
        self.mutter.monitors[1] = (('Meta-0', 'MetaVendor', 'Virtual remote monitor', '0x000001'), virtual[1], virtual[2])
        self.mutter.logical[1][5][:] = [self.mutter.monitors[1][0]]
        self.mutter.power = 0
        self.mutter.power_calls = []
        self.mutter.physical_off = False
        def get(_interface, key, **kwargs):
            return self.mutter.power if key == 'PowerSaveMode' else self.mutter.allowed
        def set_property(_interface, key, value, **kwargs):
            self.assertEqual(key, 'PowerSaveMode')
            self.mutter.power = int(value)
            self.mutter.power_calls.append(int(value))
            if int(value) == 3:
                self.mutter.physical_off = True
        self.mutter.Get = get
        self.mutter.Set = set_property
        off = patch.object(self.layout, '_physical_outputs_off', side_effect=lambda names: self.mutter.physical_off)
        off.start(); self.addCleanup(off.stop)
        delay = patch('monitorize.platform.gnome_layout.time.sleep')
        delay.start(); self.addCleanup(delay.stop)

    def attach(self):
        self.transaction.reserve(1, ('Meta-0',))
        self.transaction.ready(1, 'Meta-0')

    def test_virtual_only_and_guardian_restore_original_scale_primary(self):
        self.attach(); self.transaction.stream(1, True)
        self.assertEqual([o['name'] for o in self.layout.outputs() if o['enabled']], ['Meta-0'])
        self.assertEqual(self.mutter.power_calls, [3, 0])
        self.assertTrue(self.mutter.physical_off)
        self.transaction.release(1)
        self.assertTrue(self.layout.outputs()[0]['enabled'])
        self.assertEqual(self.layout.outputs()[0]['priority'], 1)
        self.assertEqual(self.layout.outputs()[0]['scale'], 1.25)
        self.assertTrue(all(call[0] == 1 for call in self.mutter.calls))

    def test_no_power_cycle_if_scanout_already_off(self):
        self.mutter.physical_off = True
        self.attach(); self.transaction.stream(1, True)
        self.assertEqual(self.mutter.power_calls, [])

    def test_primary_retains_physical(self):
        self.transaction.mode = 'primary'
        self.attach(); self.transaction.stream(1, True)
        self.assertTrue(self.layout.outputs()[0]['enabled'])
        self.assertEqual(self.layout.outputs()[1]['priority'], 1)
        self.assertEqual(self.mutter.power_calls, [])

    def test_cycle_failure_restores_physical_layout(self):
        self.attach()
        self.layout._physical_outputs_off.side_effect = lambda names: False
        with self.assertRaisesRegex(RuntimeError, 'remain active'):
            self.transaction.stream(1, True)
        self.assertEqual(self.mutter.power_calls, [3, 0])
        self.assertTrue(self.layout.outputs()[0]['enabled'])
        self.assertEqual(self.layout.outputs()[0]['priority'], 1)

    def test_power_on_attempted_on_power_off_error(self):
        self.attach()
        original = self.mutter.Set
        def fail_off(interface, key, value, **kwargs):
            original(interface, key, value, **kwargs)
            if int(value) == 3:
                raise RuntimeError('power-off error')
        self.mutter.Set = fail_off
        with self.assertRaisesRegex(RuntimeError, 'power-off error'):
            self.transaction.stream(1, True)
        self.assertEqual(self.mutter.power_calls, [3, 0])
        self.assertTrue(self.layout.outputs()[0]['enabled'])

    def test_invalid_saved_scale_cannot_remove_virtual(self):
        self.attach(); self.transaction.stream(1, True)
        self.transaction.snapshot[0]['layout_group']['scale'] = 9
        with self.assertRaisesRegex(RuntimeError, 'scale'):
            self.transaction.release(1)
        self.assertEqual([o['name'] for o in self.layout.outputs() if o['enabled']], ['Meta-0'])

    def test_recovery_restores_power_after_interrupted_cycle(self):
        self.attach(); self.transaction.stream(1, True)
        self.mutter.power = 3
        LayoutTransaction(self.layout, self.transaction.journal, 'primary').recover()
        self.assertEqual(self.mutter.power, 0)
        self.assertTrue(self.layout.outputs()[0]['enabled'])
        self.assertEqual(self.layout.outputs()[0]['priority'], 1)

    def test_repeated_restore_is_noop_if_geometry_already_restored(self):
        self.attach(); self.transaction.stream(1, True)
        self.transaction.prepare_release(1)
        count = len(self.mutter.calls)
        self.transaction.release(1)
        self.assertEqual(len(self.mutter.calls), count)

    def test_stale_serial_uses_fresh_state(self):
        self.attach()
        class Stale(RuntimeError):
            def get_dbus_name(self):
                return 'org.freedesktop.DBus.Error.AccessDenied'
        original = self.mutter.ApplyMonitorsConfig
        attempts = []
        def stale_twice(serial, *args, **kwargs):
            attempts.append(int(serial))
            if len(attempts) <= 2:
                self.mutter.serial += 1
                raise Stale('The requested configuration is based on stale information')
            return original(serial, *args, **kwargs)
        self.mutter.ApplyMonitorsConfig = stale_twice
        self.transaction.stream(1, True)
        self.assertEqual(attempts, [1, 2, 3])


class PhysicalOutputsOffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.drm_root = Path(self.temp.name)
        drm_patch = patch.object(GnomeLayout, 'DRM_ROOT', self.drm_root)
        drm_patch.start()
        self.addCleanup(drm_patch.stop)

    def _make_connector(self, card_connector, enabled, dpms):
        connector = self.drm_root / card_connector
        connector.mkdir(parents=True, exist_ok=True)
        (connector / 'enabled').write_text(enabled + '\n')
        (connector / 'dpms').write_text(dpms + '\n')

    def test_all_physical_connectors_disabled_and_dpms_off_returns_true(self):
        self._make_connector('card0-eDP-1', 'disabled', 'Off')
        self._make_connector('card0-HDMI-A-1', 'disabled', 'Off')
        self.assertTrue(GnomeLayout._physical_outputs_off({'eDP-1', 'HDMI-A-1'}))

    def test_any_active_scanout_or_dpms_on_returns_false(self):
        self._make_connector('card0-eDP-1', 'disabled', 'Off')
        for enabled, dpms in (('enabled', 'Off'), ('disabled', 'On'), ('enabled', 'On')):
            with self.subTest(enabled=enabled, dpms=dpms):
                self._make_connector('card0-DP-1', enabled, dpms)
                self.assertFalse(GnomeLayout._physical_outputs_off({'eDP-1', 'DP-1'}))

    def test_missing_or_ambiguous_connector_raises(self):
        with self.assertRaisesRegex(RuntimeError, 'Cannot verify physical DRM connector: eDP-1'):
            GnomeLayout._physical_outputs_off({'eDP-1'})
        self._make_connector('card0-DP-1', 'disabled', 'Off')
        self._make_connector('card1-DP-1', 'disabled', 'Off')
        with self.assertRaisesRegex(RuntimeError, 'Cannot verify physical DRM connector: DP-1'):
            GnomeLayout._physical_outputs_off({'DP-1'})
