import unittest
from dataclasses import FrozenInstanceError
from monitorize.platform.recovery_actions import RecoveryRequest


class RecoveryRequestTests(unittest.TestCase):
    def test_disable_is_immutable_and_preserved_in_results(self):
        request=RecoveryRequest('boot_startup',1,False)
        with self.assertRaises(FrozenInstanceError):request.enabled=True
        result=request.result({'success':True,'configured':False,'requested_enabled':True})
        self.assertIs(result['requested_enabled'],False)
        self.assertEqual(result['outcome'],'success')
        self.assertEqual(result['request_id'],request.request_id)

    def test_invalid_or_ambiguous_intent_is_rejected(self):
        for enabled in (None,0,1,'false'):
            with self.assertRaises(ValueError):RecoveryRequest('boot_startup',0,enabled)
        with self.assertRaises(ValueError):RecoveryRequest('shell',0,False)

    def test_partial_and_cancelled_results_do_not_report_success(self):
        request=RecoveryRequest('maintenance_resume',0)
        self.assertEqual(request.result({'success':False,'cleanup_pending':True})['outcome'],'partial')
        self.assertEqual(request.result({'success':False,'cancelled':True})['outcome'],'cancelled')

    def test_restore_asset_upgrades_historical_hash_with_backup_and_preserves_custom(self):
        import hashlib, importlib.util, json, tempfile
        from pathlib import Path
        from unittest.mock import patch

        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location('sys_recovery_test', root / 'packaging/common/system_recovery.py')
        sr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sr)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            assets = base / 'assets'
            assets.mkdir()
            new_data = b'[Monitorize]\ntitle=Monitorize\nports=50084/tcp\n'
            old_data = b'old-template-bytes'
            old_hash = hashlib.sha256(old_data).hexdigest()
            (assets / 'ufw.profile').write_bytes(new_data)
            (assets / 'manifest.json').write_text(json.dumps({'ufw.profile': hashlib.sha256(new_data).hexdigest()}))
            target = base / 'ufw-monitorize'
            target.write_bytes(old_data)
            backups = base / 'backups'
            written = []

            def fake_write(path, data, mode=0o644):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                written.append((path, data))

            with patch.object(sr, 'ASSETS', assets), \
                 patch.object(sr, 'TARGETS', {'ufw.profile': target}), \
                 patch.object(sr, 'BACKUP_ROOT', backups), \
                 patch.object(sr, 'HISTORICAL_HASHES', {'ufw.profile': frozenset({old_hash})}), \
                 patch.object(sr, 'read_safe', side_effect=lambda p: p.read_bytes()), \
                 patch.object(sr, 'owner', return_value=''), \
                 patch.object(sr, 'write_owned', side_effect=fake_write):
                self.assertTrue(sr.restore_asset('ufw.profile'))
            self.assertEqual(target.read_bytes(), new_data)
            self.assertTrue(any(p.parent == backups and d == old_data for p, d in written))

            # Custom edit not in HISTORICAL_HASHES must be preserved.
            target.write_bytes(b'user-custom-edit')
            with patch.object(sr, 'ASSETS', assets), \
                 patch.object(sr, 'TARGETS', {'ufw.profile': target}), \
                 patch.object(sr, 'BACKUP_ROOT', backups), \
                 patch.object(sr, 'HISTORICAL_HASHES', {'ufw.profile': frozenset({old_hash})}), \
                 patch.object(sr, 'read_safe', side_effect=lambda p: p.read_bytes()), \
                 patch.object(sr, 'owner', return_value=''):
                with self.assertRaisesRegex(ValueError, 'modified'):
                    sr.restore_asset('ufw.profile')
            self.assertEqual(target.read_bytes(), b'user-custom-edit')

    def test_start_networkmanager_allows_iwd_backend_and_handles_disabled_nm(self):
        import importlib.util, subprocess, tempfile
        from pathlib import Path
        from unittest.mock import patch

        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location('sys_recovery_nm_test', root / 'packaging/common/system_recovery.py')
        sr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sr)

        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = Path(tmp) / 'etc/NetworkManager/conf.d'
            conf_dir.mkdir(parents=True)
            (conf_dir / 'wifi.conf').write_text('[device]\nwifi.backend=iwd\n')
            self.assertTrue(sr._nm_uses_iwd(Path(tmp)))

        # Disabled NetworkManager must raise ValueError cleanly (not CalledProcessError).
        def fake_subproc(cmd, **_kwargs):
            if 'is-active' in cmd:
                return subprocess.CompletedProcess(cmd, 3, '', '')
            if 'is-enabled' in cmd:
                return subprocess.CompletedProcess(cmd, 1, 'disabled\n', '')
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with patch.object(sr, '_nm_uses_iwd', return_value=True), \
             patch.object(sr.subprocess, 'run', side_effect=fake_subproc):
            with self.assertRaisesRegex(ValueError, 'not the configured network manager'):
                sr.start_networkmanager(lambda cmd: 'loaded\n')
