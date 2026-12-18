import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch
from monitorize.remote_login.enrollment import configure_next_boot,configure_disabled,NEW_UNITS,OLD_UNITS,start_compositor_supervisor
from monitorize.remote_login.root_files import RootFiles


class Commands:
    def __init__(self,fail=False):self.states={name:True for name in OLD_UNITS};self.events=[];self.fail=fail
    def enabled(self,name):return self.states.get(name,False)
    def enable(self,name):
        self.events.append(('enable',name))
        if self.fail and name==NEW_UNITS[-1]:self.fail=False;raise RuntimeError('fixture')
        self.states[name]=True
    def disable(self,name):self.events.append(('disable',name));self.states[name]=False
    def reload(self):self.events.append(('reload',))


class EnrollmentTests(unittest.TestCase):
    values=dict(uid=1000,encoder='software',adapter='',schema_version=1,enabled=True)

    def test_compositor_supervisor_is_started_immediately_and_reports_partial_failure(self):
        commands = Mock()
        result = start_compositor_supervisor(commands, 'flatpak')
        self.assertTrue(result['success'])
        self.assertTrue(result['reboot_required'])
        self.assertEqual(commands.run.call_args_list[0].args[0][-1], 'ReloadConfig')
        self.assertEqual(commands.run.call_args_list[1].args[0],
                         ['/usr/bin/systemctl', 'start', 'monitorize-remote-login.service'])
        commands.run.side_effect = RuntimeError('failed to start')
        result = start_compositor_supervisor(commands, 'flatpak')
        self.assertFalse(result['success'])
        self.assertTrue(result['configured'])
        self.assertTrue(result['partial'])

    def test_enable_is_next_boot_only_and_boot_config_is_restricted(self):
        with tempfile.TemporaryDirectory() as d:
            commands=Commands();files=RootFiles(Path(d),os.getuid())
            configure_next_boot(self.values,'Same PC',[39,104],files=files,commands=commands)
            root=Path(d)
            boot=(root/'etc/monitorize/remote-login/boot.conf').read_text()
            self.assertIn('capture = kms',boot)
            self.assertIn('file_apps = /usr/share/monitorize/remote-login/apps.json',boot)
            self.assertIn('log_path = /var/lib/monitorize/remote-login/1000/logs/boot.log',boot)
            self.assertIn('stream_audio = disabled',boot)
            self.assertEqual(json.loads((root/'etc/monitorize/remote-login.json').read_text()),self.values)
            self.assertTrue(all(commands.states[name] for name in NEW_UNITS))
            self.assertFalse(any(commands.states[name] for name in OLD_UNITS))
            self.assertTrue(all(event[0] in ('enable','disable','reload') for event in commands.events))

    def test_partial_failure_restores_prior_configs_and_enablement(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);original=RootFiles(root,os.getuid())
            original.write('etc/monitorize/remote-login.json','original',0o600)
            commands=Commands(fail=True)
            with self.assertRaisesRegex(RuntimeError,'rollback'):
                configure_next_boot(self.values,'PC',[],files=RootFiles(root,os.getuid()),commands=commands)
            self.assertEqual((root/'etc/monitorize/remote-login.json').read_text(),'original')
            self.assertEqual((root/'etc/monitorize/remote-login.json').stat().st_mode & 0o777,0o600)
            self.assertFalse((root/'etc/monitorize/remote-login/boot.conf').exists())
            self.assertTrue(all(commands.states[name] for name in OLD_UNITS))
            self.assertFalse(any(commands.states[name] for name in NEW_UNITS))

    def test_compositor_enrollment_only_enables_vkms_when_virtual_greeter_is_selected(self):
        for virtual in (False, True):
            with self.subTest(virtual=virtual), tempfile.TemporaryDirectory() as directory:
                commands = Commands()
                values = dict(self.values, desktop_backend='compositor', create_login_virtual_display=virtual)
                configure_next_boot(values, 'PC', [], files=RootFiles(Path(directory),os.getuid()),commands=commands)
                self.assertTrue(commands.states[NEW_UNITS[1]])
                self.assertEqual(commands.states.get(NEW_UNITS[0], False), virtual)

    def test_disable_failure_restores_configuration_and_enablement_without_starting(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);files=RootFiles(root,os.getuid())
            files.write('etc/monitorize/remote-login.json','original',0o600)
            commands=Commands()
            commands.states={name:True for name in NEW_UNITS}
            original_disable=commands.disable
            def fail_once(name):
                if name==NEW_UNITS[-1] and not getattr(commands,'failed',False):
                    commands.failed=True;raise RuntimeError('fixture')
                original_disable(name)
            commands.disable=fail_once
            with self.assertRaisesRegex(RuntimeError,'rollback'):
                configure_disabled(dict(self.values,enabled=False),files=RootFiles(root,os.getuid()),commands=commands)
            self.assertEqual((root/'etc/monitorize/remote-login.json').read_text(),'original')
            self.assertTrue(all(commands.states[name] for name in NEW_UNITS))
            self.assertTrue(all(event[0] in ('enable','disable','reload') for event in commands.events))

    def test_disable_preserves_old_experiment_enablement(self):
        with tempfile.TemporaryDirectory() as d:
            commands=Commands();commands.states.update({name:True for name in NEW_UNITS})
            configure_disabled(dict(self.values,enabled=False),files=RootFiles(Path(d),os.getuid()),commands=commands)
            self.assertFalse(any(commands.states[name] for name in NEW_UNITS))
            self.assertTrue(all(commands.states[name] for name in OLD_UNITS))

class RetryIdentityTests(unittest.TestCase):
    def test_retry_uses_root_pending_record_and_preserves_retained_identity(self):
        from monitorize.remote_login.enrollment import provision_identity
        from unittest.mock import Mock,patch
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);source=root/'source';source.mkdir();destination=root/'identity'
            record=RootFiles(root,os.getuid())
            def migrate(source,destination,uid):(destination / "identity").mkdir(parents=True)
            with patch('monitorize.remote_login.enrollment.migrate_identity',side_effect=migrate) as copy:
                provision_identity(source,destination,1000,files=record)
                provision_identity(source,destination,1000,files=RootFiles(root,os.getuid()))
                self.assertEqual(copy.call_count,1)
            with self.assertRaisesRegex(RuntimeError,'retained identity'):
                provision_identity(root/'other',destination,1000,files=RootFiles(root,os.getuid()))
    def test_unmarked_retained_directory_is_never_adopted(self):
        from monitorize.remote_login.enrollment import provision_identity
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);destination=root/'identity';destination.mkdir()
            with self.assertRaisesRegex(RuntimeError,'retained identity'):
                provision_identity(root/'source',destination,1000,files=RootFiles(root,os.getuid()))

    def test_rollback_only_discards_an_unmodified_new_identity(self):
        from monitorize.platform.remote_login_identity import identity_paths
        from monitorize.remote_login.enrollment import discard_unmodified_identity, provision_identity
        import json

        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                uid = os.getuid()
                files = RootFiles(root, uid)
                source = root / 'source'
                source.mkdir()
                (source / 'sunshine_state.json').write_text(json.dumps(
                    {'root': {'uniqueid': 'existing-host', 'named_devices': []}}))
                (source / 'cacert.pem').write_bytes(b'cert')
                (source / 'cakey.pem').write_bytes(b'key')
                destination = root / 'var/lib/monitorize/remote-login' / str(uid)
                destination.parent.mkdir(parents=True)
                provision_identity(source, destination, uid, files=files)
                if changed:
                    identity_paths(destination).state.write_text(json.dumps(
                        {'root': {'uniqueid': 'existing-host', 'named_devices': [{'uuid': 'new-client'}]}}))
                discard_unmodified_identity(uid, files=files)
                self.assertEqual(destination.exists(), changed)
                self.assertTrue((source / 'sunshine_state.json').exists())


class SwitchProfileTests(unittest.TestCase):
    def setUp(self):
        from monitorize.remote_login.settings import profile_path
        from monitorize.platform.remote_login_identity import identity_paths

        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        self.files=RootFiles(self.root,os.getuid())
        self.uid=os.getuid() or 1000
        self.backend=Mock()
        self.backend.state.return_value=(None,False)
        self.profile=profile_path(self.root/'account','flatpak')
        self.profile.mkdir(parents=True)
        self.write_owned(self.profile/'sunshine.conf',b'sunshine_name = PC\n')
        self.identity=identity_paths(self.root/'managed')
        self.identity.directory.mkdir(mode=0o700,parents=True)
        self.identity.lock.parent.chmod(0o700)
        if os.geteuid()==0:
            for path in (self.profile,self.identity.directory,self.identity.lock.parent):
                os.chown(path,self.uid,-1)
        self.paired={'root': {'uniqueid':'shared-host','named_devices':[{'uuid':'existing-client'}]}}
        self.write_owned(self.identity.state,json.dumps(self.paired).encode())
        self.write_owned(self.identity.cert,b'cert')
        self.write_owned(self.identity.key,b'key')
        self.settings=SimpleNamespace(uid=self.uid,enabled=False,home=str(self.root/'account'),
                                     profile_variant='native',directory=self.identity.lock.parent)
        self.relative='etc/monitorize/remote-login.json'
        self.files.write(self.relative,json.dumps({'uid': self.uid,'enabled':False,'profile_variant':'native'}),0o640)

    def write_owned(self,path,data):
        path.write_bytes(data)
        path.chmod(0o600)
        if os.geteuid()==0:
            os.chown(path,self.uid,-1)

    def switch(self,uid=None):
        from monitorize.remote_login.enrollment import switch_profile
        with patch('monitorize.remote_login.enrollment.read_settings',return_value=self.settings), \
             patch('monitorize.remote_login.enrollment._no_engines'):
            return switch_profile(self.uid if uid is None else uid,'flatpak',files=self.files,backend=self.backend)

    def test_switch_updates_only_the_disabled_profile_record(self):
        before=self.identity.state.read_bytes()
        result=self.switch()
        self.assertEqual(result['profile_variant'],'flatpak')
        values=json.loads(self.files._path(self.relative).read_text())
        self.assertEqual(values,{'uid':self.uid,'enabled':False,'profile_variant':'flatpak','profile':str(self.profile)})
        self.assertEqual(self.files._path(self.relative).stat().st_mode&0o777,0o640)
        self.assertEqual(self.identity.state.read_bytes(),before)
        self.assertEqual(list(self.profile.iterdir()),[self.profile/'sunshine.conf'])

    def test_switch_refuses_other_account_enabled_enrollment_and_protected_display(self):
        with self.assertRaisesRegex(PermissionError,'enrolled account'):
            self.switch(self.uid+1)
        self.settings.enabled=True
        with self.assertRaisesRegex(RuntimeError,'Disable Remote Login'):
            self.switch()
        self.settings.enabled=False
        self.backend.state.return_value=(None,True)
        with self.assertRaisesRegex(RuntimeError,'Release'):
            self.switch()
        self.backend.require_stopped.assert_not_called()

    def test_switch_refuses_a_conflicting_existing_pairing(self):
        state=self.profile/'sunshine_state.json'
        paired={'root': {'uniqueid':'different-host','named_devices':[{'uuid':'other-client'}]}}
        self.write_owned(state,json.dumps(paired).encode())
        before=self.files._path(self.relative).read_bytes()
        with self.assertRaisesRegex(ValueError,'different Moonlight pairing'):
            self.switch()
        self.assertEqual(self.files._path(self.relative).read_bytes(),before)
        self.assertEqual(json.loads(state.read_text()),paired)

    def test_switch_accepts_existing_pairings_that_the_shared_identity_covers(self):
        self.write_owned(self.profile/'sunshine_state.json',json.dumps(self.paired).encode())
        (self.profile/'credentials').mkdir()
        if os.geteuid()==0:
            os.chown(self.profile/'credentials',self.uid,-1)
        self.write_owned(self.profile/'credentials/cacert.pem',b'cert')
        self.write_owned(self.profile/'credentials/cakey.pem',b'key')
        self.assertTrue(self.switch()['success'])
