#!/usr/bin/python3 -I
"""Fixed installed entry point. Never execute a user-writable checkout as root."""
import os
import sys

TERMINAL_SETUP_PROTOCOL = 1
FLATPAK_CONTROLLER_PROTOCOL = 1
REMOTE_LOGIN_PROFILE_PROTOCOL = 1
sys.path.insert(0,'/usr/lib/monitorize-remote-login')
if sys.argv[1:2] == ['--terminal']:
    def main():
        if os.geteuid() != 0 or not os.environ.get('PKEXEC_UID', '').isdigit():
            raise SystemExit('Use Monitorize terminal authorization.')
        if len(sys.argv) != 3 or sys.argv[2] not in ('--recover-networkmanager', '--recover-host', '--restart-host'):
            raise SystemExit('Terminal recovery requires a single recovery command. Update the Monitorize client.')
        helper = '/usr/libexec/monitorize/monitorize-system-setup'
        os.execv(helper, [helper, *sys.argv[1:]])
elif sys.argv[1:] in (['setup-status'], ['setup-status-compositor'], ['setup-enrollment']):
    import json
    from monitorize.remote_login import setup_status

    def main():
        if sys.argv[1] == 'setup-status-compositor':
            print(json.dumps(setup_status.status(requested_desktop_backend='compositor')))
            return
        probe = setup_status.status if sys.argv[1] == 'setup-status' else setup_status.enrollment
        print(json.dumps(probe()))
elif len(sys.argv) == 5 and sys.argv[1] == 'setup-controller':
    from monitorize.remote_login.controller import dispatch

    def main():
        if os.geteuid() == 0:
            raise SystemExit('Run the desktop controller operation as the desktop user.')
        return dispatch(*sys.argv[2:])
elif len(sys.argv) >= 3 and sys.argv[1] == 'setup-terminal':
    from monitorize.remote_login.terminal import dispatch

    def main():
        return dispatch(sys.argv[2:])
elif sys.argv[1:]==['service']:
    from monitorize.remote_login.daemon import main
elif sys.argv[1:]==['boot']:
    from monitorize.remote_login.runner import boot_main as main
elif sys.argv[1:]==['desktop']:
    from monitorize.remote_login.runner import desktop_main as main
elif sys.argv[1:] in (['setup-enable'],['setup-enable-live'],['setup-enable-flatpak'],['setup-enable-live-flatpak'],
                     ['setup-enable-compositor'],['setup-enable-compositor-flatpak'],
                     ['setup-disable'],['setup-recover'],['setup-recover-disable'],['setup-recover-host'],
                     ['setup-restart-host'],['setup-remove'],['setup-fallback'],['setup-primary-on'],
                     ['setup-primary-off'],['setup-login-virtual-on'],['setup-login-virtual-off']):
    from monitorize.remote_login.enrollment import main as setup
    def main():return setup(sys.argv[1].removeprefix('setup-'))
elif len(sys.argv)==3 and sys.argv[1]=='setup-timeout' and sys.argv[2].isdigit() and 1<=int(sys.argv[2])<=600:
    from monitorize.remote_login.enrollment import main as setup
    def main():return setup('timeout',int(sys.argv[2]))
else:
    raise SystemExit('Use the installed systemd unit.')
raise SystemExit(main())
