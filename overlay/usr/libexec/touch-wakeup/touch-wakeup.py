#!/usr/bin/python3
"""Wake the VOP display up on touch input.

DPMS off is an atomic commit that sets crtc.active = false.  On RK3588 that
powers VOP2 down (standby, dclk/aclk/hclk off, RK3588_PD_VOP released), so
only the DRM master -- the compositor -- can submit the DPMS_ON commit that
powers it back up.  Neither the kernel input subsystem nor a touch
"wakeup-source" does that: those only matter for suspend-to-RAM.

This daemon watches touch evdev devices and, when a connected DRM connector
reports DPMS != On, asks the compositor to wake up.  It works with GNOME
(Wayland or Xorg), Weston and any other compositor because it injects a
synthetic KEY_WAKEUP keyboard event through /dev/uinput, which every
compositor's idle/DPMS state machine treats as user activity.  Additional
session-specific actions are attempted as a fallback.

Only the display is restored.  The daemon deliberately does not deactivate
the screen saver / lock screen: a touch wakeup must behave like a USB mouse,
keyboard or power button wakeup and leave the session locked.
"""

import fcntl
import glob
import os
import select
import struct
import subprocess
import sys
import time

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_TRACKING_ID = 0x39
ABS_MT_POSITION_X, ABS_MT_POSITION_Y = 0x35, 0x36
TOUCH_ABS_CODES = (ABS_X, ABS_Y, ABS_MT_TRACKING_ID,
                   ABS_MT_POSITION_X, ABS_MT_POSITION_Y)
KEY_POWER = 116
KEY_WAKEUP = 143
BUS_VIRTUAL = 0x06

# A device exposing only KEY_WAKEUP is tagged ID_INPUT_KEY by udev's input_id,
# not ID_INPUT_KEYBOARD, so logind may not hand it to the Wayland seat.
# Register a normal key range as well; only KEY_WAKEUP is ever emitted.
# KEY_POWER (116) is deliberately left out so logind never sees a power key.
KEYBOARD_KEYS = tuple(range(1, 60)) + (KEY_WAKEUP,)

INPUT_EVENT = struct.Struct('=qqHHi')
UINPUT_SETUP = struct.Struct('=HHHH80sI')

MIN_WAKE_INTERVAL = 2.0
RESCAN_INTERVAL = 3.0
WESTON_DRM_CONFIG = '/tmp/.weston_drm.conf'
DEVNULL = subprocess.DEVNULL


def _ioc(direction, type_, nr, size):
    return (direction << 30) | (size << 16) | (type_ << 8) | nr


def _eviocgbit(ev, size):
    return _ioc(2, ord('E'), 0x20 + ev, size)


UI_SET_EVBIT = _ioc(1, ord('U'), 100, 4)
UI_SET_KEYBIT = _ioc(1, ord('U'), 101, 4)
UI_DEV_SETUP = _ioc(1, ord('U'), 3, UINPUT_SETUP.size)
UI_DEV_CREATE = _ioc(0, ord('U'), 1, 0)
UI_DEV_DESTROY = _ioc(0, ord('U'), 2, 0)


def log(msg):
    print('touch-wakeup: ' + msg, flush=True)


def has_bit(bitmap, bit):
    return bool((int.from_bytes(bitmap, 'little') >> bit) & 1)


def is_touch_device(fd):
    try:
        evbits = fcntl.ioctl(fd, _eviocgbit(0, 8), bytes(8))
        if has_bit(evbits, EV_ABS):
            absbits = fcntl.ioctl(fd, _eviocgbit(EV_ABS, 16), bytes(16))
            if any(has_bit(absbits, code) for code in TOUCH_ABS_CODES):
                return True
        if has_bit(evbits, EV_KEY):
            keybits = fcntl.ioctl(fd, _eviocgbit(EV_KEY, 64), bytes(64))
            if has_bit(keybits, BTN_TOUCH):
                return True
    except OSError:
        pass
    return False


def is_touch_activity(type_, code, value):
    # KEY_POWER is what the gt9xx gesture/double-tap wakeup reports.
    if type_ == EV_KEY and code in (BTN_TOUCH, KEY_POWER) and value == 1:
        return True
    if type_ == EV_ABS and code in TOUCH_ABS_CODES:
        return True
    return False


def display_is_off():
    """True / False, or None when the state cannot be determined."""
    seen = False
    for path in glob.glob('/sys/class/drm/card*-*/dpms'):
        base = path[:-len('/dpms')]
        try:
            with open(base + '/status') as f:
                if f.read().strip() != 'connected':
                    continue
            with open(path) as f:
                state = f.read().strip().lower()
        except OSError:
            continue
        seen = True
        if state != 'on':
            return True
    if seen:
        return False
    try:
        with open('/sys/class/graphics/fb0/blank') as f:
            return f.read().strip() != '0'
    except OSError:
        return None


class VirtualKeyboard:
    """A persistent uinput keyboard used to signal user activity."""

    def __init__(self):
        self.fd = None
        fd = -1
        try:
            fd = os.open('/dev/uinput', os.O_WRONLY | os.O_NONBLOCK)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for code in KEYBOARD_KEYS:
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            setup = UINPUT_SETUP.pack(BUS_VIRTUAL, 1, 1, 1,
                                      b'touch-wakeup', 0)
            fcntl.ioctl(fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, UI_DEV_CREATE, 0)
            self.fd = fd
            log('created virtual wakeup keyboard on /dev/uinput')
        except OSError as e:
            log('cannot create uinput device (%s), using session fallbacks' % e)
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def emit(self, type_, code, value):
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1000000)
        os.write(self.fd, INPUT_EVENT.pack(sec, usec, type_, code, value))

    def pulse(self):
        if self.fd is None:
            return False
        try:
            self.emit(EV_KEY, KEY_WAKEUP, 1)
            self.emit(EV_SYN, SYN_REPORT, 0)
            self.emit(EV_KEY, KEY_WAKEUP, 0)
            self.emit(EV_SYN, SYN_REPORT, 0)
            return True
        except OSError as e:
            log('uinput write failed: %s' % e)
            return False


def run(cmd, env=None, timeout=2):
    try:
        subprocess.run(cmd, env=env, timeout=timeout,
                       stdout=DEVNULL, stderr=DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def wake_gnome():
    # SimulateUserActivity only resets the idle timer and lights the screen.
    # Do NOT call ScreenSaver.SetActive(false): that deactivates the lock
    # screen and would let a touch wakeup bypass authentication, unlike a
    # USB mouse/keyboard or power button wakeup.
    for bus in glob.glob('/run/user/*/bus'):
        uid = bus.split('/')[3]
        env = os.environ.copy()
        env['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=' + bus
        env['XDG_RUNTIME_DIR'] = '/run/user/' + uid
        args = [
            'dbus-send', '--session', '--dest=org.gnome.ScreenSaver',
            '--type=method_call', '/org/gnome/ScreenSaver',
            'org.gnome.ScreenSaver.SimulateUserActivity'
        ]
        # Some session buses reject a root client, so also try as owner.
        run(['setpriv', '--reuid=' + uid, '--regid=' + uid,
             '--clear-groups'] + args, env)
        run(args, env)


def wake_xorg():
    auths = (glob.glob('/run/user/*/gdm/Xauthority') +
             glob.glob('/home/*/.Xauthority'))
    for auth in auths:
        env = os.environ.copy()
        env['DISPLAY'] = ':0'
        env['XAUTHORITY'] = auth
        run(['xset', 'dpms', 'force', 'on'], env)
        # No "xset s reset": that would dismiss an active screen saver/lock.


def wake_weston():
    if not os.path.exists(WESTON_DRM_CONFIG):
        return
    try:
        with open(WESTON_DRM_CONFIG, 'a') as f:
            f.write('compositor:state:on\n')
    except OSError:
        pass


def wake_display(keyboard):
    keyboard.pulse()
    wake_gnome()
    wake_xorg()
    wake_weston()


def rescan(devices):
    paths = set(glob.glob('/dev/input/event*'))
    for fd, path in list(devices.items()):
        if path not in paths:
            try:
                os.close(fd)
            except OSError:
                pass
            del devices[fd]
    known = set(devices.values())
    for path in sorted(paths - known):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            if is_touch_device(fd):
                devices[fd] = path
                log('watching touch device %s' % path)
                continue
            os.close(fd)
        except OSError:
            pass


def main():
    keyboard = VirtualKeyboard()
    devices = {}
    last_scan = 0.0
    last_wake = 0.0

    while True:
        now = time.monotonic()
        if now - last_scan >= RESCAN_INTERVAL:
            rescan(devices)
            last_scan = now

        ready = []
        if devices:
            try:
                ready = select.select(list(devices), [], [], RESCAN_INTERVAL)[0]
            except (OSError, ValueError):
                ready = []

        activity = False
        for fd in ready:
            try:
                data = os.read(fd, INPUT_EVENT.size * 64)
            except OSError:
                devices.pop(fd, None)
                try:
                    os.close(fd)
                except OSError:
                    pass
                continue
            if not data:
                continue
            for offset in range(0, len(data) - INPUT_EVENT.size + 1,
                                INPUT_EVENT.size):
                _, _, type_, code, value = INPUT_EVENT.unpack_from(data, offset)
                if is_touch_activity(type_, code, value):
                    activity = True
                    break

        now = time.monotonic()
        if not activity or now - last_wake < MIN_WAKE_INTERVAL:
            continue
        state = display_is_off()
        if state is False:
            continue
        wake_display(keyboard)
        last_wake = time.monotonic()
        log('touch while display off (dpms=%s) -> wakeup requested' %
            ('off' if state else 'unknown'))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
