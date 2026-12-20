#!/usr/bin/env python3
# ---------------------------------------------------------------------------
# test_maxmix_startup.py - what the daemon does while it has no device.
#
#   - single instance: a second daemon must not fight the first one for the
#     port. It reports the other one, waits, and takes over once it is gone.
#   - a serial chip that is enumerated but got no port (the kernel driver
#     failed to initialise it at boot) is reported with the fix instead of
#     a silent "device not found".
#
# No hardware, no audio server, no display needed.
# Run:  .venv/bin/python test_maxmix_startup.py
# ---------------------------------------------------------------------------

import argparse
import logging
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import maxmix
from maxmix import RECONNECT_INTERVAL, MaxMixDaemon


class PrivateLock:
    """Point MAXMIX_LOCK_FILE at a fresh file for the duration, so the test
    never collides with a real daemon running on this machine."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="maxmix-lock-test-")
        self._old = os.environ.get("MAXMIX_LOCK_FILE")
        os.environ["MAXMIX_LOCK_FILE"] = os.path.join(self.dir, "maxmixd.lock")
        return self

    def __exit__(self, *_exc):
        if self._old is None:
            os.environ.pop("MAXMIX_LOCK_FILE", None)
        else:
            os.environ["MAXMIX_LOCK_FILE"] = self._old
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self):
        return os.environ["MAXMIX_LOCK_FILE"]

    def content(self):
        try:
            with open(self.path(), encoding="ascii") as fh:
                return fh.read()
        except OSError:
            return None


class LogCapture:
    """Collect what the daemon logs while active."""

    def __init__(self):
        self.records = []

    def __enter__(self):
        self.logger = logging.getLogger("maxmix")
        self._level = self.logger.level
        self.logger.setLevel(logging.INFO)  # no basicConfig here: INFO would be dropped
        self.handler = logging.Handler()
        self.handler.emit = lambda record: self.records.append((record.levelno, record.getMessage()))
        self.logger.addHandler(self.handler)
        self.null = logging.NullHandler()  # keeps warnings off stderr
        self.logger.addHandler(self.null)
        return self

    def __exit__(self, *_exc):
        self.logger.removeHandler(self.handler)
        self.logger.removeHandler(self.null)
        self.logger.setLevel(self._level)

    def messages(self, level):
        return [text for lvl, text in self.records if lvl == level]


def make_daemon():
    # A port that can never exist: the daemon never touches a real device.
    args = argparse.Namespace(
        port="/dev/maxmix-startup-test-none", mode="output", sleep_after=5, acceleration=60,
        continuous_scroll=True, volume_min_color=0x0000FF, volume_max_color=0xFF0000,
        channel_a_color=0x0000FF, channel_b_color=0xFF00FF, volume_step=1.0, force=False,
        verbose=False,
    )
    return MaxMixDaemon(args)


# --- single instance --------------------------------------------------------


def test_lock_path():
    saved = {name: os.environ.get(name) for name in ("MAXMIX_LOCK_FILE", "XDG_RUNTIME_DIR")}
    os.environ.pop("MAXMIX_LOCK_FILE", None)
    try:
        runtime = tempfile.mkdtemp(prefix="maxmix-runtime-test-")
        os.environ["XDG_RUNTIME_DIR"] = runtime
        expected = "maxmixd-%d.lock" % os.getuid()
        assert maxmix.instance_lock_path() == os.path.join(runtime, expected), maxmix.instance_lock_path()
        # without a runtime dir (cron, ssh without a session): /tmp, still per uid
        os.environ.pop("XDG_RUNTIME_DIR", None)
        assert maxmix.instance_lock_path() == os.path.join(tempfile.gettempdir(), expected)
        shutil.rmtree(runtime, ignore_errors=True)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_second_daemon_waits_for_the_lock():
    with PrivateLock() as lock, LogCapture() as logs:
        first, second = make_daemon(), make_daemon()
        assert first.acquire_instance_lock(), "free lock was not taken"
        assert lock.content() == str(os.getpid()), lock.content()

        assert not second.acquire_instance_lock(), "second daemon took a held lock"
        assert second.blocked_by_pid == os.getpid(), second.blocked_by_pid
        assert second.instance_lock is None

        # owned stays owned; releasing frees it for the next daemon
        assert first.acquire_instance_lock()
        first.release_instance_lock()
        assert first.instance_lock is None
        assert second.acquire_instance_lock(), "lock still held after release"
        assert second.blocked_by_pid is None
        assert second.acquire_instance_lock()  # no-op once owned
        second.release_instance_lock()
        assert not logs.messages(logging.WARNING), logs.records


def test_unwritable_lock_file_does_not_stop_the_daemon():
    with PrivateLock() as lock, LogCapture() as logs:
        daemon = make_daemon()
        os.environ["MAXMIX_LOCK_FILE"] = os.path.join(lock.path(), "no", "such", "dir", "maxmixd.lock")
        assert daemon.acquire_instance_lock(), "daemon refused to run without a lock file"
        assert daemon.lock_unavailable and daemon.instance_lock is None
        assert daemon.acquire_instance_lock()  # decided once, not retried
        warnings = logs.messages(logging.WARNING)
        assert len(warnings) == 1 and "single-instance protection" in warnings[0], warnings


def test_run_reports_the_other_daemon_and_takes_over():
    with PrivateLock(), LogCapture() as logs:
        holder = make_daemon()
        assert holder.acquire_instance_lock()

        waiter = make_daemon()
        thread = threading.Thread(target=lambda: waiter.run(install_signals=False), daemon=True)
        thread.start()
        try:
            # while the other daemon lives: no device traffic, one clear warning
            time.sleep(RECONNECT_INTERVAL + 0.5)
            assert waiter.blocked_by_pid == os.getpid(), waiter.blocked_by_pid
            assert not waiter.connected and waiter.ser is None
            warnings = logs.messages(logging.WARNING)
            assert len(warnings) == 1, warnings
            assert "Another MaxMix daemon is already running (pid %d)" % os.getpid() in warnings[0], warnings[0]

            holder.release_instance_lock()
            deadline = time.monotonic() + RECONNECT_INTERVAL * 2 + 0.5
            while waiter.instance_lock is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert waiter.instance_lock is not None, "waiter never took over"
            assert waiter.blocked_by_pid is None
            assert any("taking over" in text for text in logs.messages(logging.INFO)), logs.records
        finally:
            waiter.stop()
            thread.join(timeout=3)
        assert not thread.is_alive()
        assert waiter.instance_lock is None, "lock not released on exit"


def test_stop_while_waiting_exits_quickly():
    with PrivateLock():
        holder = make_daemon()
        assert holder.acquire_instance_lock()
        waiter = make_daemon()
        thread = threading.Thread(target=lambda: waiter.run(install_signals=False), daemon=True)
        thread.start()
        time.sleep(0.5)
        assert waiter.blocked_by_pid == os.getpid()
        waiter.stop()
        thread.join(timeout=3)
        assert not thread.is_alive(), "run() ignored stop() while waiting for the lock"


# --- serial chip without a port ---------------------------------------------


def fake_sysfs(root, chips):
    """Lay out /sys as udev sees it: bus/usb/devices/<port> for every device
    and class/tty/<tty>/device -> .../<port>/<port>:1.0/<tty> for its ports.

    chips: [(vendor, product, port, tty-or-None)]"""
    devices = os.path.join(root, "bus", "usb", "devices")
    ttys = os.path.join(root, "class", "tty")
    os.makedirs(devices)
    os.makedirs(ttys)
    for vendor, product, port, tty in chips:
        device = os.path.join(devices, port)
        os.makedirs(device)
        with open(os.path.join(device, "idVendor"), "w") as fh:
            fh.write(vendor + "\n")
        with open(os.path.join(device, "idProduct"), "w") as fh:
            fh.write(product + "\n")
        # the interface of the device sits next to it and must be skipped
        os.symlink(port, os.path.join(devices, port + ":1.0"))
        if tty:
            link = os.path.join(ttys, tty)
            os.makedirs(link)
            os.symlink(
                os.path.join(root, "devices", port, port + ":1.0", tty),
                os.path.join(link, "device"),
            )


def test_stalled_chip_detection():
    root = tempfile.mkdtemp(prefix="maxmix-sysfs-test-")
    try:
        # a healthy CH340 next to unrelated devices and a non-MaxMix chip
        fake_sysfs(root, [
            ("1d6b", "0002", "usb1", None),       # root hub
            ("1a86", "7523", "1-2.2", "ttyUSB0"),  # the MaxMix, working
            ("10c4", "ea60", "1-2.3", None),       # CP210x, not a MaxMix, portless
        ])
        assert maxmix.stalled_serial_chips(root) == [], maxmix.stalled_serial_chips(root)

        # the boot failure: the CH340 is enumerated, but no port exists
        shutil.rmtree(os.path.join(root, "class", "tty", "ttyUSB0"))
        stalled = maxmix.stalled_serial_chips(root)
        assert stalled == [("1a86:7523", "1-2.2")], stalled

        # product ids are only checked for vendors that list them
        for vendor, product, expected in (
            ("0403", "6001", "0403:6001"),  # FT232: a MaxMix chip
            ("0403", "6010", None),         # another FTDI part: not one
            ("2341", "8036", "2341:8036"),  # Leonardo: any product
            ("046d", "c52b", None),         # unrelated
        ):
            device = os.path.join(root, "bus", "usb", "devices", "9-1")
            os.makedirs(device, exist_ok=True)
            for name, value in (("idVendor", vendor), ("idProduct", product)):
                with open(os.path.join(device, name), "w") as fh:
                    fh.write(value + "\n")
            found = [ids for ids, _ in maxmix.stalled_serial_chips(root) if ids.startswith(vendor)]
            assert found == ([expected] if expected else []), (vendor, product, found)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    assert maxmix.stalled_serial_chips("/nonexistent-sysfs") == []


def test_stall_is_reported_once_it_persists():
    with PrivateLock(), LogCapture() as logs:
        stalled = [("1a86:7523", "1-2.2")]
        original = maxmix.stalled_serial_chips
        maxmix.stalled_serial_chips = lambda: list(stalled)
        try:
            daemon = make_daemon()
            # every failed connect attempt checks the chips
            daemon.try_connect(time.monotonic())
            assert daemon.stall_count == 1, daemon.stall_count

            def check(times):
                for _ in range(times):
                    daemon.check_stalled_chips()

            # a chip that was just plugged in has no port for a moment: the
            # state must persist before it is reported
            check(maxmix.STALL_WARN_ATTEMPTS - 2)
            assert not logs.messages(logging.WARNING), logs.records

            check(1)  # the attempt that reaches the threshold reports it
            warnings = logs.messages(logging.WARNING)
            assert len(warnings) == 1, warnings
            assert "1a86:7523" in warnings[0] and "USB port 1-2.2" in warnings[0], warnings[0]
            assert "/sys/bus/usb/devices/1-2.2/authorized" in warnings[0], warnings[0]

            check(3)  # still broken: said once is enough
            assert len(logs.messages(logging.WARNING)) == 1

            # the device came back (or was unplugged): the next stall is news again
            stalled.clear()
            check(1)
            assert daemon.stall_count == 0 and not daemon.stall_hint_shown
            stalled.append(("1a86:7523", "1-2.2"))
            check(maxmix.STALL_WARN_ATTEMPTS - 1)
            assert len(logs.messages(logging.WARNING)) == 1
            check(1)
            assert len(logs.messages(logging.WARNING)) == 2
        finally:
            maxmix.stalled_serial_chips = original


def main():
    # The daemon under test logs a warning while it waits; keep it off stderr.
    logging.getLogger("maxmix").addHandler(logging.NullHandler())
    for name, test in sorted(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
            print("ok  %s" % name)
    print("STARTUP TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
