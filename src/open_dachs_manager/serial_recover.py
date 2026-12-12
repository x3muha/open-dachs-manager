"""Adapter-side recovery helpers for a lost serial device (never the controller).

``wait_for_device_node`` waits until a device path exists as a character
device again.  ``usb_reset_adapter`` issues ``USBDEVFS_RESET`` for the USB
adapter behind a tty node.  It resets only the USB adapter chip, uses no
shell or subprocess, no unbind and no helper process, and fails soft.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import stat
from pathlib import Path
from typing import Callable

USB_RESET_ENV = "OPEN_DACHS_SERIAL_USB_RESET"
USBDEVFS_RESET = 0x5514  # _IO('U', 20)
_TTY_NAME = re.compile(r"tty(?:USB|ACM)[0-9]+")


def usb_reset_enabled() -> bool:
    return os.environ.get(USB_RESET_ENV, "").strip() == "1"


def is_char_device(path: str) -> bool:
    try:
        return stat.S_ISCHR(os.stat(path).st_mode)
    except OSError:
        return False


def wait_for_device_node(
    path: str,
    timeout: float,
    *,
    wait: Callable[[float], bool],
    check: Callable[[str], bool] = is_char_device,
    interval: float = 0.25,
) -> bool:
    """True once ``path`` is a character device; ``wait`` returns True to abort."""
    waited = 0.0
    while True:
        if check(path):
            return True
        if waited >= timeout or wait(interval):
            return False
        waited += interval


def usb_reset_adapter(
    device_path: str,
    *,
    sys_root: str = "/sys",
    dev_root: str = "/dev",
    ioctl: Callable = fcntl.ioctl,
) -> str:
    """Reset the USB adapter behind ``device_path``.

    Returns "done", "no_permission" or "unavailable"; never raises for these.
    """
    try:
        name = os.path.basename(os.path.realpath(device_path))
        if not _TTY_NAME.fullmatch(name):
            return "unavailable"
        sys_root_path = Path(sys_root).resolve()
        node = (sys_root_path / "class" / "tty" / name).resolve()
        found = None
        for parent in (node, *node.parents):
            if parent == sys_root_path or sys_root_path not in parent.parents:
                break
            bus_file, dev_file = parent / "busnum", parent / "devnum"
            if bus_file.is_file() and dev_file.is_file():
                found = (int(bus_file.read_text().strip()), int(dev_file.read_text().strip()))
                break
        if found is None or not all(0 < number < 1000 for number in found):
            return "unavailable"
        bus, dev = found
        usb_node = os.path.join(dev_root, "bus", "usb", f"{bus:03d}", f"{dev:03d}")
        descriptor = os.open(usb_node, os.O_WRONLY | os.O_CLOEXEC)
        try:
            ioctl(descriptor, USBDEVFS_RESET, 0)
        finally:
            os.close(descriptor)
        return "done"
    except PermissionError:
        return "no_permission"
    except OSError as exc:
        return "no_permission" if exc.errno in (errno.EACCES, errno.EPERM) else "unavailable"
    except ValueError:
        return "unavailable"
