import unittest
from monitorize.remote_login.login_primary import select_hyprland_primary


class HyprlandGreeterSelectionTests(unittest.TestCase):
    def test_single_active_display_is_selected(self):
        output = dict(name='Virtual-1', disabled=False, width=1280, height=800,
                      refreshRate=60.0, mirrorOf='none')
        self.assertEqual(select_hyprland_primary([output])['output_name'], 'Virtual-1')

    def test_ambiguous_or_malformed_displays_are_rejected(self):
        output = dict(name='Virtual-1', disabled=False, width=1280, height=800,
                      refreshRate=60.0, mirrorOf='none')
        for outputs in ([], [output, dict(output, name='DP-1')],
                        [dict(output, mirrorOf='DP-1')], [output, {}]):
            with self.subTest(outputs=outputs), self.assertRaises(ValueError):
                select_hyprland_primary(outputs)
