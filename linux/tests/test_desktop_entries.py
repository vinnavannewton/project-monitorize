"""Unit tests for automatic cleanup of stale user source .desktop entries."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitorize.platform import desktop_entries


class DesktopEntriesCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.user_apps = self.home / ".local" / "share" / "applications"
        self.user_apps.mkdir(parents=True)
        self.sys_apps = self.root / "usr" / "share" / "applications"
        self.sys_apps.mkdir(parents=True)
        (self.sys_apps / "monitorize.desktop").write_text(
            "[Desktop Entry]\nType=Application\nName=Monitorize\nExec=monitorize\n",
            encoding="utf-8",
        )
        self.packaged_dir = Path("/usr/lib/python3.14/site-packages/monitorize")
        self.env = {"XDG_DATA_DIRS": "/usr/share"}

    def tearDown(self):
        self._tmp.cleanup()

    def _run_cleanup(self, **kwargs):
        with (
            patch.object(desktop_entries, "SYSTEM_APPLICATIONS_DIR", self.sys_apps),
            patch.object(desktop_entries, "FLATPAK_INFO", self.root / "no-flatpak-info"),
            patch.object(desktop_entries.os, "geteuid", return_value=1000),
            patch.object(desktop_entries, "refresh_desktop_caches") as refresh_mock,
        ):
            removed = desktop_entries.cleanup_stale_source_desktop_entries(
                package_dir=kwargs.get("package_dir", self.packaged_dir),
                home=kwargs.get("home", self.home),
                env=kwargs.get("env", self.env),
            )
            return removed, refresh_mock

    def test_removes_existing_source_venv_desktop_entry_and_refreshes_caches(self):
        fake_repo = self.home / "project-monitorize" / "linux"
        venv_py = fake_repo / "venv" / "bin" / "python3"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

        stale = self.user_apps / "monitorize.desktop"
        stale.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Monitorize\n"
            f'Exec="{venv_py}" -m monitorize\n'
            f"Path={fake_repo}\n",
            encoding="utf-8",
        )
        helper = self.user_apps / "monitorize-source-kde-virtual-output.desktop"
        helper.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            f'Exec="{fake_repo / "venv" / "bin" / "monitorize-kde-virtual-output"}"\n',
            encoding="utf-8",
        )
        legacy = self.user_apps / "monitorize-udp.desktop"
        legacy.write_text(
            "[Desktop Entry]\nType=Application\nExec=/opt/old/monitorize-udp\n",
            encoding="utf-8",
        )

        removed, refresh_mock = self._run_cleanup()
        self.assertEqual(set(removed), {stale, helper, legacy})
        self.assertFalse(stale.exists())
        self.assertFalse(helper.exists())
        self.assertFalse(legacy.exists())
        refresh_mock.assert_called_once_with([self.user_apps])

    def test_removes_broken_deleted_source_desktop_entry(self):
        stale = self.user_apps / "monitorize.desktop"
        stale.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Monitorize\n"
            'Exec="/home/gone/Monitorize/linux/venv/bin/python3" -m monitorize\n'
            "Path=/home/gone/Monitorize/linux\n",
            encoding="utf-8",
        )

        removed, refresh_mock = self._run_cleanup()
        self.assertEqual(removed, [stale])
        self.assertFalse(stale.exists())
        refresh_mock.assert_called_once_with([self.user_apps])

    def test_removes_dangling_symlink_desktop_entry(self):
        stale = self.user_apps / "monitorize.desktop"
        stale.symlink_to(self.home / "deleted" / "monitorize.desktop")

        removed, refresh_mock = self._run_cleanup()
        self.assertEqual(removed, [stale])
        self.assertFalse(stale.is_symlink())
        refresh_mock.assert_called_once_with([self.user_apps])

    def test_preserves_custom_user_override_for_packaged_monitorize(self):
        custom = self.user_apps / "monitorize.desktop"
        custom.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Monitorize\n"
            "Exec=env QT_SCALE_FACTOR=1.25 monitorize --start-in-tray\n",
            encoding="utf-8",
        )

        removed, refresh_mock = self._run_cleanup()
        self.assertEqual(removed, [])
        self.assertTrue(custom.exists())
        refresh_mock.assert_not_called()

    def test_skips_when_running_from_source_checkout(self):
        stale = self.user_apps / "monitorize.desktop"
        stale.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            'Exec="/home/dev/Monitorize/linux/venv/bin/python3" -m monitorize\n',
            encoding="utf-8",
        )

        removed, refresh_mock = self._run_cleanup(
            package_dir=self.home / "Monitorize" / "linux" / "monitorize"
        )
        self.assertEqual(removed, [])
        self.assertTrue(stale.exists())
        refresh_mock.assert_not_called()

    def test_skips_in_flatpak_and_as_root(self):
        stale = self.user_apps / "monitorize.desktop"
        stale.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            'Exec="/home/dev/Monitorize/linux/venv/bin/python3" -m monitorize\n',
            encoding="utf-8",
        )
        flatpak_marker = self.root / ".flatpak-info"
        flatpak_marker.write_text("[Application]\nname=com.vinnavan.monitorize\n", encoding="utf-8")

        with (
            patch.object(desktop_entries, "SYSTEM_APPLICATIONS_DIR", self.sys_apps),
            patch.object(desktop_entries, "FLATPAK_INFO", flatpak_marker),
            patch.object(desktop_entries.os, "geteuid", return_value=1000),
            patch.object(desktop_entries, "refresh_desktop_caches") as refresh_mock,
        ):
            self.assertEqual(
                desktop_entries.cleanup_stale_source_desktop_entries(
                    package_dir=self.packaged_dir, home=self.home, env=self.env
                ),
                [],
            )
            refresh_mock.assert_not_called()

        with (
            patch.object(desktop_entries, "SYSTEM_APPLICATIONS_DIR", self.sys_apps),
            patch.object(desktop_entries, "FLATPAK_INFO", self.root / "no-flatpak-info"),
            patch.object(desktop_entries.os, "geteuid", return_value=0),
            patch.object(desktop_entries, "refresh_desktop_caches") as refresh_mock,
        ):
            self.assertEqual(
                desktop_entries.cleanup_stale_source_desktop_entries(
                    package_dir=self.packaged_dir, home=self.home, env=self.env
                ),
                [],
            )
            refresh_mock.assert_not_called()

        self.assertTrue(stale.exists())

    def test_supports_nixos_xdg_data_dirs_packaged_runtime(self):
        nix_share = self.root / "run" / "current-system" / "sw" / "share"
        (nix_share / "applications").mkdir(parents=True)
        (nix_share / "applications" / "monitorize.desktop").write_text(
            "[Desktop Entry]\nType=Application\nExec=monitorize\n",
            encoding="utf-8",
        )
        stale = self.user_apps / "monitorize.desktop"
        stale.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            'Exec="/home/user/src/linux/venv/bin/python3" -m monitorize\n',
            encoding="utf-8",
        )
        with (
            patch.object(desktop_entries, "SYSTEM_APPLICATIONS_DIR", self.root / "missing-usr-apps"),
            patch.object(desktop_entries, "FLATPAK_INFO", self.root / "no-flatpak-info"),
            patch.object(desktop_entries.os, "geteuid", return_value=1000),
            patch.object(desktop_entries, "refresh_desktop_caches") as refresh_mock,
        ):
            removed = desktop_entries.cleanup_stale_source_desktop_entries(
                package_dir=Path("/nix/store/abc-monitorize/lib/python3.14/site-packages/monitorize"),
                home=self.home,
                env={"XDG_DATA_DIRS": f"{nix_share}:/usr/share"},
            )
        self.assertEqual(removed, [stale])
        self.assertFalse(stale.exists())
        refresh_mock.assert_called_once_with([self.user_apps])

    def test_refresh_desktop_caches_runs_xdg_and_kde6_or_kde5_fallback(self):
        # KDE Plasma 6 + update-desktop-database
        def which_kde6(name):
            return {
                "update-desktop-database": "/usr/bin/update-desktop-database",
                "kbuildsycoca6": "/usr/bin/kbuildsycoca6",
            }.get(name)

        with (
            patch.object(desktop_entries.shutil, "which", side_effect=which_kde6),
            patch.object(desktop_entries.subprocess, "run") as run_mock,
        ):
            desktop_entries.refresh_desktop_caches([self.user_apps])
        commands = [call.args[0] for call in run_mock.call_args_list]
        self.assertEqual(
            commands,
            [
                ["/usr/bin/update-desktop-database", str(self.user_apps)],
                ["/usr/bin/kbuildsycoca6", "--noincremental"],
            ],
        )

        # Non-KDE DE (e.g. GNOME / Hyprland / Sway / COSMIC) with only update-desktop-database
        def which_gnome(name):
            return {
                "update-desktop-database": "/usr/bin/update-desktop-database",
            }.get(name)

        with (
            patch.object(desktop_entries.shutil, "which", side_effect=which_gnome),
            patch.object(desktop_entries.subprocess, "run") as run_mock,
        ):
            desktop_entries.refresh_desktop_caches([self.user_apps])
        commands = [call.args[0] for call in run_mock.call_args_list]
        self.assertEqual(commands, [["/usr/bin/update-desktop-database", str(self.user_apps)]])

        # KDE Plasma 5 fallback
        def which_kde5(name):
            return {"kbuildsycoca5": "/usr/bin/kbuildsycoca5"}.get(name)

        with (
            patch.object(desktop_entries.shutil, "which", side_effect=which_kde5),
            patch.object(desktop_entries.subprocess, "run") as run_mock,
        ):
            desktop_entries.refresh_desktop_caches([self.user_apps])
        commands = [call.args[0] for call in run_mock.call_args_list]
        self.assertEqual(commands, [["/usr/bin/kbuildsycoca5"]])


if __name__ == "__main__":
    unittest.main()
