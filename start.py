#!/usr/bin/env python3
"""One-click launcher for HaoOS 3.0.

Boots the way the machine will really be used: UEFI by default, through the
ISO's own boot chain, so the thing that starts is the thing that ships.

  * default: build haoos.iso, then start q35 + OVMF and let the firmware run
    /EFI/BOOT/BOOTX64.EFI (HaoBoot, the native UEFI boot manager in
    boot/uefi/loader.c) off the CD, exactly as a UEFI machine would.
  * --bios: the same ISO, started by qemu's own BIOS instead of OVMF, which
    runs HaoBoot's own BIOS stage (boot/bios/) -> kernel. Not `-kernel`:
    qemu's built-in multiboot loader refuses the x86-64 kernel.

Either way what starts is the chain the disc ships, and the launcher types
the `gui` shell command for you, unless --shell is given, so the machine
lands on the desktop by itself. It selects the boot menu's default as soon
as the menu appears, too: the countdown exists for a human at the keyboard,
and there is nobody there on a scripted launch.

The launcher exposes QEMU's monitor on TCP because that is how it drives the
guest's keyboard while the kernel comes up. Kernel output goes to
build/qemu_boot.log over the serial port. That log is both the boot progress
report and the feedback signal used to decide whether the shell is ready and
whether the desktop really started - which is the display service's own
heartbeat, `[display] present=`, printed by the kernel's broker once the
compositor is live and presenting.

Usage:
  python start.py                      open the graphical launcher (no arguments)
  python start.py --gui                the same, spelled out
  python start.py --bios               CLI: build the ISO and boot it via BIOS
  python start.py --arch 32            (--bios only) build and boot the 32 bit kernel
  python start.py --shell              boot, stop at the kernel text shell
  python start.py --disk-boot          boot the installed internal disk only
                                       (UEFI uses the FAT loader; with --bios
                                       the MBR + stage 2 read it through FAT32)
  python start.py --no-build           skip make, boot the existing ISO
  python start.py --no-net             boot without a NIC
  python start.py --ram 1024           RAM in MB (default 1024)
  python start.py --smp 4              CPU cores (default 1; the kernel takes up to 64)
  python start.py --bluetooth none     no Bluetooth controller
  python start.py --bt-send PATH       push a file (or every file in a dir)
  python start.py --bt-phone NAME      add a simulated phone to the pairing list
  python start.py --airdrop-device iPhone  add a simulated Apple device (隔空投送)
  python start.py --airdrop-send PATH  offer a file (or a dir) over 隔空投送
  python start.py --usb-kbd            keyboard on USB instead of PS/2
  python start.py --usb-mouse          a USB mouse (relative boot reports)
  python start.py --display none       headless QEMU (scripted checks)
  python start.py --monitor-port 4555  fixed monitor port (default 45678)

Any argument switches to the command line path; with no arguments the launcher
window opens, so the default start is the picker rather than an immediate build.
"""

import argparse
import hashlib
import locale
import os
import queue
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

# The graphical launcher is optional: tkinter ships with the Windows installer
# but a bare Python may lack it, and the command line has to keep working
# without one. The class below only touches these when --gui is asked for.
try:
    import tkinter as tk
    from tkinter import ttk
except Exception:  # pragma: no cover - tkinter is optional
    tk = None
    ttk = None

# The VPN tunnel's AES-256-GCM body needs a real AEAD. It is optional: the
# server still carries plaintext frames without it, and says so when an
# encrypted one arrives.
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except Exception:  # pragma: no cover - optional dependency
    AESGCM = None

ROOT = Path(__file__).resolve().parent

# Where the kernel's boot log is written. The Makefile gives each
# architecture its own object tree, but the log follows the ISO, and the ISO
# is always written to the same place.
BUILD32 = ROOT / "build"
BOOT_LOG = BUILD32 / "qemu_boot.log"
BOOT_LOG_REL = "build/qemu_boot.log"

# The UEFI path boots the ISO, so what runs is what the ISO ships.
ISO = ROOT / "haoos.iso"
OVMF_CODE = r"C:\Program Files\qemu\share\edk2-x86_64-code.fd"
OVMF_VARS = BUILD32 / "ovmf_vars.fd"
#: A separate NVRAM store for --disk-boot. The launcher's normal store has
#: accumulated boot entries from disc runs (including the EFI shell), and a
#: machine started without the disc would follow that stale order instead of
#: the installed disk. A fresh store lets OVMF enumerate the disk and create
#: its default boot option. Created from QEMU's template on first use.
OVMF_VARS_DISK = BUILD32 / "ovmf_vars_disk.fd"

# The machine's persistent data disk: a raw image on the host, attached as an
# IDE drive. The kernel formats it FAT32 on first boot and mounts it at /disk,
# so what the user saves outlives the machine. Reused across runs - only
# --disk-fresh recreates it.
DATA_DISK = BUILD32 / "haoos_disk.img"


#: One qemu binary serves both architectures: x86_64 emulates the 32 bit
#: machine just as well, and the kernel is booted from the ISO either way.
QEMU_BIN = "qemu-system-x86_64"

SHELL_READY_MARK = "root@haoos"          # the shell prompt in the boot log
# The display service's first-frame proof, not the kernel's own desktop loop:
# while the service runs, the kernel is parked in disp_broker_run() and its
# desktop loop has not started. `[display] service is composing` is the broker
# saying the compositor painted its first frame, and `[display] present=` is
# the heartbeat that follows it - watching for either is enough, and the proof
# is the earlier of the two.
DESKTOP_READY_MARKS = ("[display] service is composing", "[display] present=")
BOOT_TIMEOUT = 240.0                     # seconds to reach the shell prompt
# The first frame maps three full-screen surfaces and materialises the
# console fonts, and on software emulation (TCG) with a disk attached those
# maps contend with the other vCPUs and the block layer: the same 8 MB map
# measured anywhere from 24 ms to 6.4 s. A bound that fits the fast case
# turns a slow machine into "could not enter the desktop" even though the
# desktop appears a couple of minutes later. This is only a bound - the wait
# ends the moment the mark shows up - so a generous value costs a healthy
# machine nothing.
DESKTOP_TIMEOUT = 240.0                  # seconds for `gui` to take effect

#: How often the boot log is re-read while waiting for a milestone. The log
#: is a few dozen KB, so a tight poll is cheap - and it is the launcher's own
#: latency that used to sit between "the kernel printed the prompt" and
#: "the launcher noticed".
LOG_POLL = 0.2

#: The milestones the launch reports its time in. HaoBoot's banner is the
#: first thing printed after the firmware hands over, and the kernel's
#: banner is the first thing it prints - so the gap between them is the
#: boot manager's own work, and the gap before the first one is the firmware.
LOADER_BANNER = "HaoBoot 1.1"
KERNEL_BANNER = "HaoOS 3.0 Server Edition"

#: The boot menu's countdown line. Pressing Enter as soon as it is on screen
#: selects the default immediately instead of sitting out its 3 s.
MENU_COUNTDOWN_MARK = "booting the default entry in"

#: The shell's own echo of `gui`, printed before the desktop has done any
#: work. It proves the keystroke landed, which is what lets a lost one be
#: retried quickly instead of after the whole desktop timeout.
GUI_START_MARKS = ("Launching HaoOS GUI Desktop", "[DBG] gui_desktop_run: start")

#: The first-boot graphical installer drew its first frame. On a machine
#: whose data disk has not been through setup, `gui` shows the installer
#: before the desktop, and that is a success - the person at the keyboard is
#: expected to finish the wizard, not the launcher.
INSTALLER_START_MARK = "[installer] ui ready"

#: Set by enter_desktop() when this launch landed in the installer instead of
#: the desktop, so main() can report the right outcome.
INSTALLER_STARTED = False


# ---------------------------------------------------------------
# Battery supply
#
# The guest is a virtual machine: QEMU provides no ACPI battery and no
# embedded controller, so the kernel's EC probe finds nothing. The pack
# that does exist is the one in the machine QEMU is running on, so that
# is what gets reported - read on the host and handed over the guest's
# second serial port. The guest reads COM2 like any other 16550, so its
# side of the channel is the same path a real EC reading takes; the
# number is measured, never invented.
#
# A machine with no pack of its own (a desktop) can be given a simulated
# curve instead, with `--battery <percent>`.
# ---------------------------------------------------------------

#: Ports this launch has already handed to a channel. Two listeners may never
#: be given the same number: on Windows the second binder takes the port away
#: from the first, and QEMU then dies at startup with "Failed to find an
#: available port" - which is exactly what happened when the WiFi picker
#: wandered onto the Bluetooth channel's default.
_claimed_ports = set()


def port_in_use(port):
    """True when something already listens on 127.0.0.1:port."""
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", port))
    except OSError:
        return True
    finally:
        probe.close()
    return False


def pick_socket_port(preferred=4556, avoid=()):
    """A port QEMU can listen on: probe a few, return the first free one.

    QEMU owns the listening socket (`server=on`), so this only asks the
    OS whether the port is available and gives it straight back. `avoid`
    names the ports the rest of the launch is going to use, and anything
    handed out earlier is skipped too, so no two channels collide.
    """
    for port in range(preferred, preferred + 40):
        if port in avoid or port in _claimed_ports or port_in_use(port):
            continue
        _claimed_ports.add(port)
        return port
    return preferred


def reserved_ports(args, mine=0):
    """The port numbers the rest of this launch is going to listen on: the
    monitor and its QMP twin, the VPN endpoint, and the two feeds' own
    channels. `mine` is the number the caller would like for itself and is
    never in the answer - otherwise a channel would skip its own default."""
    ports = {args.monitor_port, args.vpn_port,
             args.battery_port, args.bluetooth_port}
    qmp = getattr(args, "qmp_port", 0)
    if qmp:
        ports.add(qmp)
    ports.discard(0)
    ports.discard(mine)
    return ports


# ---------------------------------------------------------------
# WiFi access point
#
# The kernel's 802.11 station sends real 802.11 frames to a peer over its
# wired transport, tagged with the local-experimental EtherType 0x88B5.
# That peer is a host-side access point: tools/wifi_ap_sim.py, an
# independent WPA2 implementation. Nothing answers the station without it,
# so its scan list comes back empty - QEMU's user-mode NAT NIC drops a
# non-IP EtherType, which is what the default launch used to have.
#
# QEMU therefore gets a second NIC on a socket netdev that connects to
# this process, leaving the NAT NIC the browser uses untouched. The AP is
# started before QEMU because a socket netdev in connect mode needs the
# peer already listening.
# ---------------------------------------------------------------

WIFI_AP_SCRIPT = ROOT / "tools" / "wifi_ap_sim.py"


class WifiAccessPoint:
    def __init__(self, port, ssid, psk, apple=False, group_ms=0):
        self.port = port
        self.ssid = ssid
        self.psk = psk
        self.apple = apple
        self.group_ms = group_ms
        self.proc = None
        self.log_path = BUILD32 / "wifi_ap.log"
        self._log = None

    def start(self, timeout=15.0):
        """Start the AP and wait until it is listening; False on failure."""
        try:
            self._log = open(self.log_path, "w", encoding="utf-8",
                             errors="replace")
        except OSError:
            self._log = None

        self.proc = subprocess.Popen(
            [sys.executable, str(WIFI_AP_SCRIPT),
             "--port", str(self.port), "--ssid", self.ssid, "--psk", self.psk]
            + (["--apple"] if self.apple else [])
            + (["--group-ms", str(self.group_ms)] if self.group_ms else []),
            cwd=str(ROOT),
            stdout=self._log if self._log else subprocess.DEVNULL,
            stderr=subprocess.STDOUT)

        # Readiness by log line, never by connecting: the AP accepts a single
        # connection, and a probe connect would consume the one QEMU needs.
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                return False          # exited: no pycryptodome, bind failed...
            try:
                with open(self.log_path, "r", encoding="utf-8",
                          errors="replace") as f:
                    if "listening on" in f.read():
                        return True
            except OSError:
                pass
            time.sleep(0.2)
        return False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self._log:
            self._log.close()
            self._log = None


def _parse_host_reading(text):
    """Parse the "<percent>:<status>" line the host query prints."""
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or ":" not in line:
            continue
        pct_s, _, status_s = line.partition(":")
        try:
            pct = int(pct_s)
            status = int(status_s)
        except ValueError:
            continue
        if 0 <= pct <= 100:
            # Win32_Battery: 1 = discharging, everything else (on AC,
            # charging, fully charged) means power is coming in.
            return pct, status != 1
    return None


def host_battery_reading():
    """(percent, charging) for the machine QEMU is running on, or None.

    This is the only real battery in the picture, so it is what the guest
    shows. Returns None when the host has no pack (a desktop) or the
    query is unavailable, and the guest then keeps its AC state.
    """
    if sys.platform == "win32":
        ps = ("$b = Get-CimInstance Win32_Battery | Select-Object -First 1;"
              " if ($b) { \"$($b.EstimatedChargeRemaining):"
              "$($b.BatteryStatus)\" }")
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return _parse_host_reading(out.stdout)

    if sys.platform.startswith("linux"):
        import glob
        try:
            for cap in sorted(glob.glob("/sys/class/power_supply/BAT*/capacity")):
                pct = int(open(cap).read().strip())
                charging = False
                try:
                    with open(cap.replace("capacity", "status")) as f:
                        charging = f.read().strip().lower() in ("charging", "full")
                except OSError:
                    pass
                if 0 <= pct <= 100:
                    return pct, charging
        except (OSError, ValueError):
            return None
    return None


class BatteryFeed(threading.Thread):
    """Publishes a charge reading to the guest's second serial port.

    With `source == "host"` every line is the host's own battery, re-read
    as it goes, so the guest shows the real charge of the machine running
    it. A numeric source instead walks a discharge/charge curve - down one
    point per `step` seconds to 15%, then up to 80%, and round again - for
    a host that has no pack to report.
    """

    def __init__(self, port, source="host", step=3):
        super().__init__(daemon=True)
        self.port = port
        self.step = max(1, step)
        self.host = str(source).lower() in ("host", "auto")
        self.percent = 85
        self.charging = False

        if not self.host:
            spec = str(source).split(":")
            try:
                self.percent = max(1, min(100, int(spec[0])))
                self.charging = len(spec) > 1 and int(spec[1]) != 0
            except ValueError:
                self.host = True      # unrecognised: fall back to the real one

        # A host query shells out; one every few seconds is plenty for a
        # charge indicator. A simulated curve ticks once a second.
        self.interval = 5.0 if self.host else 1.0
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def _connect(self):
        deadline = time.time() + 30
        while time.time() < deadline and not self._stop.is_set():
            try:
                return socket.create_connection(("127.0.0.1", self.port),
                                                timeout=2)
            except OSError:
                time.sleep(0.5)
        return None

    def _reading(self):
        if self.host:
            return host_battery_reading()
        return self.percent, self.charging

    def _advance(self):
        if self.charging:
            self.percent = min(100, self.percent + 1)
            if self.percent >= 80:
                self.charging = False
        else:
            self.percent = max(0, self.percent - 1)
            if self.percent <= 15:
                self.charging = True

    def run(self):
        sock = self._connect()
        if sock is None:
            return

        tick = 0
        try:
            while not self._stop.is_set():
                reading = self._reading()
                if reading is not None:
                    pct, charging = reading
                    sock.sendall(("%d%s\n" % (pct, ":1" if charging else ""))
                                 .encode())

                if self._stop.wait(self.interval):
                    break

                if not self.host:
                    tick += 1
                    if tick % self.step == 0:
                        self._advance()
        except OSError:
            pass
        finally:
            sock.close()


# ---------------------------------------------------------------
# Bluetooth controller
#
# QEMU has no Bluetooth: the -bt option went away with the whole
# subsystem in 5.1, and there is no emulated radio in -device either.
# What a guest can have is HCI - the host controller interface every
# Bluetooth stack is built on - so that is what is supplied here: a
# controller that answers the HCI commands and events the kernel's
# hci.c exchanges, speaking H4 over the guest's third serial port. The
# transport and everything above it (command set, inquiry, the EIR
# parse, the device list) are the kernel's own code; only the radio in
# front of it is this program.
#
# The devices it reports are the real ones the host machine knows
# about, with their real addresses, class-of-device and names - on
# Windows from the paired-device registry
# (BTHPORT\Parameters\Devices), on Linux from bluetoothctl. The host
# also supplies the signal strength, which for a device that is not
# connected it does not have; the inquiry mode the kernel asks for
# carries the specification's "RSSI not available" value instead, so
# the guest shows no reading rather than an invented one.
#
# A host with no Bluetooth reports no devices, which is the truth.
# ---------------------------------------------------------------

#: The emulated controller's own address. It belongs to this program,
#: not to the host's radio - and the host radio's address is not
#: readable without SYSTEM rights on current Windows - so it is a
#: locally administered one (the 0x02 first octet is the flag for that)
#: spelling "HAOS" in its middle four bytes.
BT_ADAPTER_ADDR = "02:00:48:41:4F:53"

#: How long the controller waits between the inquiry results it sends.
#: A real radio staggers them the same way; sending the whole list in
#: one burst is not something an inquiry does.
BT_RESULT_INTERVAL = 0.18


def _addr_to_bytes(addr, lsb_first=True):
    """Hex address string -> 6 bytes, the order the wire uses."""
    parts = [int(p, 16) for p in addr.split(":")]
    return bytes(reversed(parts)) if lsb_first else bytes(parts)


def _windows_bt_devices():
    """[(address, class_of_device, name)] for the host's known devices.

    Windows keeps every paired device under
    BTHPORT\\Parameters\\Devices\\<12 hex digits>, the key name being the
    device's own address and its values holding what an inquiry would
    report. Reading the key needs no elevation; a machine with no
    Bluetooth or no paired device simply yields nothing.
    """
    import winreg

    found = []
    try:
        root = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices")
    except OSError:
        return found

    try:
        index = 0
        while True:
            try:
                sub = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1

            # the key name is the BD_ADDR, lower case and without colons
            if len(sub) != 12:
                continue
            try:
                int(sub, 16)
            except ValueError:
                continue

            try:
                with winreg.OpenKey(root, sub) as dev:
                    try:
                        cod = int(winreg.QueryValueEx(dev, "COD")[0])
                    except OSError:
                        cod = 0
                    try:
                        name = winreg.QueryValueEx(dev, "Name")[0]
                    except OSError:
                        name = b""
            except OSError:
                continue

            if isinstance(name, bytes):
                # the value is a fixed-size buffer, so it arrives NUL
                # padded to whatever the name's old length was
                name = name.decode("utf-8", "replace")
            addr = ":".join(sub[i:i + 2] for i in range(0, 12, 2)).upper()
            found.append((addr, cod, str(name).rstrip("\x00")))
    finally:
        root.Close()

    found.sort()
    return found


def _linux_bt_devices():
    """The same list from bluetoothctl: "Device AA:BB:CC:DD:EE:FF Name"."""
    found = []
    try:
        out = subprocess.run(["bluetoothctl", "devices"],
                             capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return found

    for line in out.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or parts[0] != "Device":
            continue
        addr = parts[1].strip()
        if len(addr) != 17:
            continue
        # bluetoothctl does not report the class of device, so the guest
        # shows the address without a kind rather than a guessed one
        found.append((addr.upper(), 0, parts[2].strip()))

    found.sort()
    return found


def host_bluetooth_devices():
    """What the machine QEMU runs on can see, or [] if it has no radio."""
    if sys.platform == "win32":
        return _windows_bt_devices()
    if sys.platform.startswith("linux"):
        return _linux_bt_devices()
    return []


#: A phone's Class of Device. Its major device class is 2 - the middle bits
#: the guest reads as "手机" - with a minor class that says "smart phone".
BT_PHONE_COD = 0x5A020C


def bt_phone_devices(specs):
    """[(address, class_of_device, name)] for each `--bt-phone`.

    A simulated phone, for a caller with no real handset paired to the
    machine: it appears in the guest's inquiry results and is sent to and
    received from exactly like a paired one. The value is a name, or
    NAME=AA:BB:CC:DD:EE:FF to fix its address (the default puts the flag for
    a locally administered address first, like the adapter's).
    """
    found = []
    for i, spec in enumerate(specs or []):
        name, _, addr = spec.partition("=")
        name = name.strip() or f"Phone {i + 1}"
        addr = addr.strip().upper() or f"02:00:48:41:50:{(0x50 + i):02X}"
        found.append((addr, BT_PHONE_COD, name))
    return found


#: An Apple device's Class of Device: major class 1 (computer) with the minor
#: bits a Mac reports, so the guest's window labels it as a computer.
BT_APPLE_COD = 0x0A0104

#: The OUIs this program stamps on a simulated Apple device's address. Each
#: is one of the Apple OUIs the guest's kernel knows - the kernel's list is
#: the IEEE MA-L registry's Apple, Inc. entries (include/kernel/bt_apple_oui.h),
#: a superset of these - so the guest flags the emulated peer as Apple and
#: offers "隔空投送" for it.
BT_APPLE_OUI = ("F0:18:98", "AC:BC:32", "00:1B:63",
                "3C:07:54", "D0:81:7A", "F0:98:9D")


def bt_cod_for_name(name):
    """The Class of Device a simulated Apple device reports.

    The guest's Bluetooth stack classifies an Apple device from this (and
    from the name when the class is ambiguous), so naming a simulated
    device "iPhone" is what makes the guest's badge say iPhone instead of
    the generic Mac class.
    """
    low = (name or "").lower()
    if "airpod" in low or "beats" in low:
        return 0x240418                  # audio, headphones
    if "watch" in low:
        return 0x7A0704                  # wearable, wristwatch
    if "ipad" in low:
        return 0x0A0102                  # computer, tablet
    if "iphone" in low or "phone" in low:
        return 0x7A020C                  # phone, smartphone
    return BT_APPLE_COD                  # computer, desktop (Mac)


def is_apple_addr(addr):
    """Whether a printed BD_ADDR begins with one of the Apple OUIs above."""
    up = (addr or "").upper()
    return any(up.startswith(oui) for oui in BT_APPLE_OUI)


def apple_continuity_type(name):
    """The Continuity message type a simulated Apple device advertises."""
    low = (name or "").lower()
    if "airpod" in low or "beats" in low:
        return 0x07                      # proximity pairing
    if "iphone" in low or "phone" in low:
        return 0x0D                      # hotspot source
    return 0x10                          # nearby info


def bt_airdrop_devices(specs):
    """[(address, class_of_device, name)] for each `--airdrop-device`.

    A simulated Apple device, for a caller with no real one: its address
    begins with an Apple OUI so the guest's kernel flags it as Apple and
    offers "隔空投送" for it. The value is a name, or NAME=AA:BB:CC:DD:EE:FF
    to fix the address.
    """
    found = []
    for i, spec in enumerate(specs or []):
        name, _, addr = spec.partition("=")
        name = name.strip() or f"Apple Device {i + 1}"
        addr = addr.strip().upper()
        if not addr:
            oui = BT_APPLE_OUI[i % len(BT_APPLE_OUI)]
            addr = f"{oui}:{0x10 + i:02X}:{0x20 + i:02X}:{0x30 + i:02X}"
        found.append((addr, bt_cod_for_name(name), name))
    return found


def expand_bt_sends(paths):
    """The files `--bt-send` named, in order: a directory means the files in it.

    A file is one object; a directory stands for every file directly inside
    it, sorted so the order is stable. A path that is neither is reported and
    skipped rather than failing the boot.
    """
    out = []
    for raw in paths or []:
        path = Path(raw)
        try:
            if path.is_dir():
                out.extend(sorted(p for p in path.iterdir() if p.is_file()))
            elif path.is_file():
                out.append(path)
            else:
                print(f"  蓝牙：--bt-send 找不到 {path}")
        except OSError as exc:
            print(f"  蓝牙：--bt-send 读取 {path} 失败：{exc}")
    return out


def default_bt_recv_dir():
    """Where a file the guest sends over Bluetooth lands on this machine.

    The desktop, so the file turns up where it is looked for rather than in
    the build tree. A machine without a desktop folder keeps the old spot.
    """
    desk = Path.home() / "Desktop"
    return desk if desk.is_dir() else (BUILD32 / "bt_received")


def default_ad_recv_dir():
    """Where a file the guest sends over "隔空投送" lands on this machine.

    Its own folder beside the Bluetooth one, so what arrives by AirDrop is
    not mixed with what arrives by Object Push.
    """
    desk = Path.home() / "Desktop"
    return (desk / "AirDrop") if desk.is_dir() else (BUILD32 / "airdrop_received")


class BluetoothController(threading.Thread):
    """A Bluetooth controller, as far as the guest can tell.

    Implements the commands hci.c issues - Reset, Read_BD_ADDR,
    Set_Event_Mask, Write_Scan_Enable, Write_Inquiry_Mode and the
    Inquiry pair - and reports each known device once per inquiry with
    an Extended Inquiry Result carrying its name in the EIR.
    """

    #: HCI commands (OGF << 10 | OCF)
    CMD_INQUIRY = 0x0401
    CMD_INQUIRY_CANCEL = 0x0402
    CMD_CREATE_CONNECTION = 0x0405
    CMD_DISCONNECT = 0x0406
    CMD_REMOTE_NAME_REQ = 0x0419

    #: H4 packet types the guest puts on the wire
    H4_ACL = 0x02

    #: The ACL link this controller reports. One link is enough for the one
    #: object-push session the kernel's profile layer runs.
    ACL_HANDLE = 0x0001

    #: L2CAP: the signalling channel, the two profile channels this side opens,
    #: the PSMs the guest asks for, and the two signalling codes the handshake
    #: uses.
    L2CAP_CID_SIG = 0x0001
    L2CAP_CID_OBEX = 0x0041
    L2CAP_CID_AIRDROP = 0x0042
    L2CAP_PSM_OBEX = 0x0003
    L2CAP_PSM_AIRDROP = 0x1001
    L2CAP_CONN_REQ = 0x02
    L2CAP_CONN_RSP = 0x03

    #: AirDrop: the profile's own frame opcodes, matching opp.c. Not OBEX -
    #: the offer carries the object's name and size, the body follows in
    #: acknowledged chunks, and a done ends the session.
    AD_OFFER = 0x01
    AD_ACCEPT = 0x02
    AD_REJECT = 0x03
    AD_DATA = 0x10
    AD_DATA_END = 0x11
    AD_ACK = 0x12
    AD_DONE = 0x13
    AD_ERROR = 0x1F

    #: OBEX verbs and the headers the object arrives under.
    OBEX_CONNECT = 0x80
    OBEX_DISCONNECT = 0x81
    OBEX_PUT = 0x02
    OBEX_PUT_FINAL = 0x82
    OBEX_OK = 0xA0
    OBEX_CONTINUE = 0x90
    OBEX_BAD_REQUEST = 0xC0

    HDR_NAME = 0x01
    HDR_BODY = 0x48
    HDR_BODY_END = 0x49
    HDR_LENGTH = 0xC3

    #: How much of an object one PUT carries, matching the kernel's chunk.
    CHUNK = 256

    def __init__(self, port, devices, adapter=BT_ADAPTER_ADDR,
                 send_files=None, recv_dir=None,
                 airdrop_send=None, airdrop_dir=None):
        super().__init__(daemon=True)
        self.port = port
        self.devices = list(devices)
        self.adapter = adapter
        self._stop = threading.Event()
        self._tx = bytearray()
        self._rx = bytearray()
        self._queue = []            # devices left to report, this inquiry
        self._next = 0.0
        self._inquiry = False

        # ---- object push (the file-transfer profile) ----
        #: The objects this controller pushes to the guest, in the order they
        #: were named (`--bt-send`, repeatable; a directory means its files).
        #: They go out once the guest opens an OBEX session, which is what
        #: "接收" in the guest's Bluetooth window does - the guest asks, this
        #: side pushes. All of them ride that one session, back to back, the
        #: way a phone queues up a batch of photos and hands them over at once.
        self._send_queue = []       # [(name, bytes)], objects still to push
        for path in expand_bt_sends(send_files):
            try:
                self._send_queue.append((path.name, path.read_bytes()))
            except OSError as exc:
                print(f"  蓝牙：无法读取 {path}：{exc}")
        #: how many objects the batch holds, for the startup report
        self._send_total = len(self._send_queue)
        if send_files and not self._send_queue:
            print("  蓝牙：--bt-send 指定了路径，但没解析出任何文件"
                  "（路径不存在？目录是空的？）—— guest 点“接收”将收不到文件")

        #: Where a pushed object from the guest is written: this machine's own
        #: desktop, so a file a phone sends over Bluetooth lands where it is
        #: looked for. A machine without a desktop folder keeps the old spot.
        self._recv_dir = Path(recv_dir) if recv_dir else default_bt_recv_dir()
        try:
            self._recv_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        self._obex_open = False     # an OBEX session is up
        self._obj_name = ""         # the object the guest is pushing
        self._obj = bytearray()
        self._push_name = ""        # the object being pushed right now
        self._push_bytes = None
        self._push_off = 0          # how much of it has gone out
        self._push_started = False

        # ---- air drop (the Apple-to-Apple profile) ----
        #: The objects this controller offers over "隔空投送", in the order they
        #: were named (`--airdrop-send`, repeatable; a directory means its
        #: files). They go out once the guest opens an AirDrop session, which
        #: is what "接收" in the AirDrop half of the guest's window does - the
        #: guest asks, this side offers. One object per session, so they go one
        #: after another rather than in a single session like Object Push.
        self._ad_send_queue = []    # [(name, bytes)], objects still to offer
        for path in expand_bt_sends(airdrop_send):
            try:
                self._ad_send_queue.append((path.name, path.read_bytes()))
            except OSError as exc:
                print(f"  隔空投送：无法读取 {path}：{exc}")
        #: how many objects the batch holds, for the startup report
        self._ad_send_total = len(self._ad_send_queue)

        #: Where a file the guest offers over AirDrop is written: its own
        #: folder beside the Bluetooth one, so the two are not mixed.
        self._ad_dir = Path(airdrop_dir) if airdrop_dir else default_ad_recv_dir()
        try:
            self._ad_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        self._ad_open = False       # an AirDrop session is up
        self._ad_name = ""          # the object being offered
        self._ad_bytes = None
        self._ad_off = 0            # how much of it has gone out
        self._ad_obj_name = ""      # the object the guest is offering
        self._ad_obj = bytearray()

    def stop(self):
        self._stop.set()

    def _connect(self):
        deadline = time.time() + 30
        while time.time() < deadline and not self._stop.is_set():
            try:
                return socket.create_connection(("127.0.0.1", self.port),
                                                timeout=2)
            except OSError:
                time.sleep(0.5)
        return None

    # ---- events the controller sends ------------------------------
    @staticmethod
    def _opcode(op):
        return bytes((op & 0xFF, (op >> 8) & 0xFF))

    def _event(self, code, params=b""):
        self._tx += bytes((0x04, code, len(params))) + params

    def _cmd_complete(self, opcode, ret=b"\x00"):
        # [Num_HCI_Command_Packets][Command_Opcode:2][Return_Parameters]
        self._event(0x0E, b"\x01" + self._opcode(opcode) + ret)

    def _cmd_status(self, opcode, status=0x00):
        # [Status][Num_HCI_Command_Packets][Command_Opcode:2]
        self._event(0x0F, bytes((status, 0x01)) + self._opcode(opcode))

    # ---- ACL link events -----------------------------------------
    def _connection_complete(self, handle, addr, status=0x00):
        # [Status][Connection_Handle:2][BD_ADDR:6][Link_Type][Encryption]
        self._event(0x03, bytes((status,)) + struct.pack("<H", handle) +
                    bytes(reversed(addr)) + bytes((0x01, 0x00)))

    def _disconnection_complete(self, handle, reason):
        # [Status][Connection_Handle:2][Reason]
        self._event(0x05, bytes((0x00,)) + struct.pack("<H", handle) +
                    bytes((reason,)))

    # ---- ACL data: the L2CAP channel and the OBEX session on it ---
    #
    # The kernel's Object Push (kernel/net/bt/opp.c) runs OBEX over an L2CAP
    # channel; this is the other end. The layering is the kernel's, mirrored
    # here: an L2CAP frame per ACL packet (nothing in an object push is large
    # enough to fragment), the signalling handshake that opens the channel,
    # then the OBEX verbs. RFCOMM, which on a real radio sits between them, is
    # left out the same way the kernel leaves it out - see opp.c.

    def _acl_send(self, cid, payload):
        """One L2CAP frame as a single ACL packet."""
        handle = self.ACL_HANDLE & 0x0FFF       # PB = 0b00: first fragment
        self._tx += bytes((self.H4_ACL,))
        self._tx += struct.pack("<H", handle)
        self._tx += struct.pack("<H", len(payload) + 4)
        self._tx += struct.pack("<H", len(payload))
        self._tx += struct.pack("<H", cid)
        self._tx += payload

    def _obex_send(self, packet):
        self._acl_send(self.L2CAP_CID_OBEX, packet)

    def _obex_reply(self, code):
        self._obex_send(bytes((code, 0x00, 0x03)))

    def _handle_acl(self, handle, pb, data):
        # This controller never fragments, so one packet is one L2CAP frame.
        del pb
        if (handle & 0x0FFF) != self.ACL_HANDLE or len(data) < 4:
            return
        length = data[0] | (data[1] << 8)
        cid = data[2] | (data[3] << 8)
        body = data[4:4 + length]

        if cid == self.L2CAP_CID_SIG:
            self._handle_sig(body)
        elif cid == self.L2CAP_CID_OBEX:
            self._handle_obex(body)
        elif cid == self.L2CAP_CID_AIRDROP:
            self._handle_airdrop(body)

    def _handle_sig(self, body):
        if len(body) < 4:
            return
        code, ident = body[0], body[1]
        if code == self.L2CAP_CONN_REQ and len(body) >= 8:
            psm = body[4] | (body[5] << 8)
            scid = body[6] | (body[7] << 8)
            # The PSM the guest asks for names the profile: Object Push's
            # (RFCOMM's) or AirDrop's own. The channel this side opens answers
            # with the matching one, so the frames on it are never ambiguous.
            air = (psm == self.L2CAP_PSM_AIRDROP)
            dcid = self.L2CAP_CID_AIRDROP if air else self.L2CAP_CID_OBEX
            # [Code][Id][Length:2][DCID:2][SCID:2][Result:2][Status:2]
            resp = bytes((self.L2CAP_CONN_RSP, ident))
            resp += struct.pack("<H", 8)
            resp += struct.pack("<H", dcid)
            resp += struct.pack("<H", scid)
            resp += struct.pack("<H", 0x0000)   # result: success
            resp += struct.pack("<H", 0x0000)   # status: no further information
            self._acl_send(self.L2CAP_CID_SIG, resp)

            if air:
                # The AirDrop session is up. If the host named files to offer,
                # this is where they go: the guest asked ("接收"), this side
                # offers - one object per session, unlike Object Push's batch.
                self._ad_open = True
                self._ad_off = 0
                self._ad_bytes = None
                if self._ad_send_queue:
                    print(f"  隔空投送：guest 打开了投送会话，待投送 "
                          f"{len(self._ad_send_queue)} 个文件")
                    self._ad_offer_next()
                else:
                    print("  隔空投送：guest 打开了投送会话，但本机没有要投送的文件"
                          "（启动时用 --airdrop-send 指定）；等待 guest 投送过来")

    def _handle_obex(self, body):
        if not body:
            return
        code = body[0]

        if code == self.OBEX_CONNECT:
            self._obex_open = True
            self._obj_name = ""
            self._obj = bytearray()
            self._push_off = 0
            self._push_started = False
            self._obex_reply(self.OBEX_OK)
            # The session is up. If the host named files to push, this is
            # where they go: the guest asked ("接收"), this side sends - the
            # whole batch, one object after another, on the one session.
            if self._send_queue:
                print(f"  蓝牙：guest 打开了接收会话，待推送 "
                      f"{len(self._send_queue)} 个文件")
                self._push_take_next()
            else:
                print("  蓝牙：guest 打开了接收会话，但本机没有要推送的文件"
                      "（启动时用 --bt-send 指定）")
            return

        if code == self.OBEX_DISCONNECT:
            self._obex_reply(self.OBEX_OK)
            self._obex_open = False
            return

        if code in (self.OBEX_PUT, self.OBEX_PUT_FINAL):
            self._handle_put(body)
            return

        # otherwise it answers what this side pushed
        if self._push_started:
            if code == self.OBEX_CONTINUE:
                self._obex_put_next()
            elif code == self.OBEX_OK:
                self._push_started = False
                print(f"  蓝牙：已向 guest 发送 {self._push_name}"
                      f"（{len(self._push_bytes)} 字节）")
                # done with that one: the next object rides the same session,
                # and the session closes once the batch is through.
                if self._send_queue:
                    self._push_take_next()
                else:
                    self._obex_disconnect()
            else:
                self._push_started = False
                print(f"  蓝牙：guest 拒绝了对象（0x{code:02X}）")
                self._obex_disconnect()

    def _obex_disconnect(self):
        """Close the session once the batch is done, and hang up the link.

        OBEX DISCONNECT ends the object-push session; the link under it comes
        down after it, which is what a controller reports as a Disconnection
        Complete - the guest is listening for exactly that event.
        """
        if self._obex_open:
            self._obex_send(bytes((self.OBEX_DISCONNECT, 0x00, 0x03)))
            self._obex_open = False
        self._disconnection_complete(self.ACL_HANDLE, 0x13)

    @staticmethod
    def _hdr(id_, value):
        """One OBEX header: id, a big-endian length that counts itself, value."""
        return bytes((id_,)) + struct.pack(">H", len(value) + 3) + value

    def _push_take_next(self):
        """Start the next object in the batch: its bytes, then its first PUT."""
        self._push_name, self._push_bytes = self._send_queue.pop(0)
        self._push_off = 0
        self._obex_put_next()

    def _obex_put_next(self):
        """Send the next chunk of the object being pushed."""
        data = self._push_bytes
        if data is None:
            return

        off = self._push_off
        chunk = data[off:off + self.CHUNK]
        last = (off + len(chunk) >= len(data))

        packet = bytearray(b"\x00\x00\x00")
        if off == 0:
            packet += self._hdr(self.HDR_NAME,
                                self._push_name.encode("utf-16-be"))
            packet += self._hdr(self.HDR_LENGTH, struct.pack(">I", len(data)))
        packet += self._hdr(self.HDR_BODY_END if last else self.HDR_BODY, chunk)
        packet[0] = self.OBEX_PUT_FINAL if last else self.OBEX_PUT
        packet[1:3] = struct.pack(">H", len(packet))

        self._push_off = off + len(chunk)
        self._push_started = True
        self._obex_send(bytes(packet))

    def _handle_put(self, body):
        """A PUT from the guest: the object is collected and written to disk."""
        final = (body[0] == self.OBEX_PUT_FINAL)
        i = 3
        chunk = b""
        end = False

        while i + 3 <= len(body):
            id_ = body[i]
            if id_ in (self.HDR_NAME, self.HDR_BODY, self.HDR_BODY_END):
                hlen = (body[i + 1] << 8) | body[i + 2]
                if hlen < 3 or i + hlen > len(body):
                    break
                val = body[i + 3:i + hlen]
                if id_ == self.HDR_NAME and not self._obj_name:
                    self._obj_name = val.decode("utf-16-be", "replace")
                elif id_ == self.HDR_BODY:
                    chunk = val
                else:                            # HDR_BODY_END
                    chunk = val
                    end = True
                i += hlen
            elif id_ == self.HDR_LENGTH:
                # the object's size: a fixed four-byte value, so the whole
                # header is seven bytes (id + length field + value). Step past
                # all of it rather than trusting the length field, which some
                # senders write short.
                if i + 7 > len(body):
                    break
                i += 7
            else:
                break

        self._obj += chunk

        if final or end:
            self._obex_reply(self.OBEX_OK)
            self._save_object()
            self._obex_open = False
        else:
            self._obex_reply(self.OBEX_CONTINUE)

    def _save_object(self):
        # A name from the wire is a name, not a path: keep the last component.
        name = self._obj_name.replace("\\", "/").split("/")[-1] or "received.bin"
        try:
            target = self._recv_dir / name
            target.write_bytes(bytes(self._obj))
            print(f"  蓝牙：已接收 {name}（{len(self._obj)} 字节）-> {target}")
        except OSError as exc:
            print(f"  蓝牙：保存接收文件失败：{exc}")
        self._obj = bytearray()
        self._obj_name = ""

    # ---- air drop (the Apple-to-Apple profile) --------------------
    def _ad_send(self, payload):
        self._acl_send(self.L2CAP_CID_AIRDROP, payload)

    def _ad_simple(self, op):
        self._ad_send(bytes((op,)))

    def _ad_offer_next(self):
        """Offer the next queued object - its name and size - and wait for the
        guest to accept."""
        if not self._ad_send_queue:
            return
        self._ad_name, self._ad_bytes = self._ad_send_queue.pop(0)
        self._ad_off = 0
        p = bytearray((self.AD_OFFER, 0x00))
        p += struct.pack(">I", len(self._ad_bytes))
        p += self._ad_name.encode("utf-8")
        self._ad_send(bytes(p))
        print(f"  隔空投送：向 guest 提供 {self._ad_name}"
              f"（{len(self._ad_bytes)} 字节）")

    def _ad_put_next(self):
        """Send the next chunk of the object being offered. The last one is
        marked, so the guest knows where the object ends."""
        data = self._ad_bytes
        if data is None:
            return
        off = self._ad_off
        chunk = data[off:off + self.CHUNK]
        last = (off + len(chunk) >= len(data))
        p = bytearray((self.AD_DATA_END if last else self.AD_DATA,))
        p += struct.pack(">I", off)
        p += chunk
        self._ad_off = off + len(chunk)
        self._ad_send(bytes(p))

    def _ad_handle(self, body):
        """Everything the guest puts on the AirDrop channel, split by which
        half of the exchange this side is."""
        if not body:
            return
        op = body[0]

        if op == self.AD_OFFER:
            self._ad_recv_offer(body)
        elif op in (self.AD_DATA, self.AD_DATA_END):
            self._ad_recv_data(body)
        elif op == self.AD_ACCEPT:
            # the guest took the offer: the body starts
            if self._ad_bytes is not None:
                self._ad_put_next()
        elif op == self.AD_REJECT:
            print(f"  隔空投送：guest 拒绝了 {self._ad_name}")
            self._ad_bytes = None
            self._ad_disconnect()
        elif op == self.AD_ACK:
            if self._ad_bytes is None:
                return
            if self._ad_off >= len(self._ad_bytes):
                print(f"  隔空投送：已向 guest 投送 {self._ad_name}"
                      f"（{len(self._ad_bytes)} 字节）")
                self._ad_bytes = None
                self._ad_simple(self.AD_DONE)
                self._ad_disconnect()
            else:
                self._ad_put_next()
        elif op == self.AD_DONE:
            # the guest finished taking the object
            self._ad_bytes = None
            self._ad_disconnect()

    def _ad_recv_offer(self, body):
        """The guest is offering an object: take it."""
        if len(body) < 6:
            self._ad_simple(self.AD_REJECT)
            return
        size = struct.unpack(">I", body[2:6])[0]
        name = body[6:].decode("utf-8", "replace")
        # a name is a name, not a path: keep the last component
        name = name.replace("\\", "/").split("/")[-1] or "received.bin"
        self._ad_obj_name = name
        self._ad_obj = bytearray()
        self._ad_simple(self.AD_ACCEPT)
        print(f"  隔空投送：guest 要投送 {name}（{size} 字节）")

    def _ad_recv_data(self, body):
        """A chunk of the offered object landed: write it, acknowledge the
        bytes that are in, and finish when the last one arrives."""
        if len(body) < 5:
            return
        self._ad_obj += body[5:]
        ack = bytearray((self.AD_ACK,))
        ack += struct.pack(">I", len(self._ad_obj))
        self._ad_send(bytes(ack))
        if body[0] == self.AD_DATA_END:
            name = self._ad_obj_name or "received.bin"
            try:
                target = self._ad_dir / name
                target.write_bytes(bytes(self._ad_obj))
                print(f"  隔空投送：已接收 {name}"
                      f"（{len(self._ad_obj)} 字节）-> {target}")
            except OSError as exc:
                print(f"  隔空投送：保存失败：{exc}")
            self._ad_obj = bytearray()
            self._ad_obj_name = ""
            self._ad_simple(self.AD_DONE)
            self._ad_disconnect()

    def _ad_disconnect(self):
        """AirDrop has no session to close the way OBEX does, so the link
        simply comes down - which is what the guest is listening for."""
        self._ad_open = False
        self._disconnection_complete(self.ACL_HANDLE, 0x13)

    # ---- commands the guest sends ---------------------------------
    def _handle_cmd(self, opcode, params):
        if opcode == 0x0C03:                       # Reset
            self._cmd_complete(opcode)
        elif opcode == 0x1009:                     # Read_BD_ADDR
            self._cmd_complete(opcode,
                               b"\x00" + _addr_to_bytes(self.adapter))
        elif opcode in (0x0C01, 0x0C1A, 0x0C45):
            # Set_Event_Mask, Write_Scan_Enable, Write_Inquiry_Mode:
            # accepted and remembered by doing nothing with them, which
            # is honest here - this controller always answers inquiries
            # and always asks its devices for their name.
            self._cmd_complete(opcode)
        elif opcode == self.CMD_INQUIRY:
            self._cmd_status(opcode)
            self._queue = list(self.devices)
            self._next = 0.0
            self._inquiry = True
        elif opcode == self.CMD_INQUIRY_CANCEL:
            # the specification has the cancel acknowledged with a
            # command complete, and no inquiry complete after it
            self._queue = []
            self._inquiry = False
            self._cmd_complete(opcode)
        elif opcode == self.CMD_REMOTE_NAME_REQ:
            # The guest asks a device it discovered to name itself. A real
            # controller pages it and reports the result as event 0x07; the
            # peer here is one of the devices this program publishes, so the
            # answer is its own name.
            self._cmd_status(opcode)
            name = ""
            if len(params) >= 6:
                for addr, _cod, dev_name in self.devices:
                    if _addr_to_bytes(addr) == params[:6]:
                        name = dev_name
                        break
            raw = name.encode("utf-8", "replace")[:247] + b"\x00"
            # [Status][BD_ADDR:6][Remote_Name:248]
            self._event(0x07, bytes((0x00,)) + params[:6] +
                        raw.ljust(248, b"\x00"))
        elif opcode == self.CMD_CREATE_CONNECTION:
            # An ACL link the guest asked for (Object Push). A real controller
            # pages the peer first and reports the result in a Connection
            # Complete event, so that is what this answers with - accepted at
            # once, since the peer here is this program.
            addr = bytes(reversed(params[:6])) if len(params) >= 6 else b"\x00" * 6
            self._cmd_status(opcode)
            self._connection_complete(self.ACL_HANDLE, addr)
        elif opcode == self.CMD_DISCONNECT:
            handle = params[0] | (params[1] << 8) if len(params) >= 2 else self.ACL_HANDLE
            reason = params[2] if len(params) >= 3 else 0x13
            self._cmd_status(opcode)
            self._disconnection_complete(handle, reason)
            self._obex_open = False
            self._ad_open = False
        else:
            # Unknown HCI Command. Nothing else is implemented, and
            # saying so is what a controller does with an opcode it
            # does not know.
            self._cmd_status(opcode, status=0x01)

    def _parse(self):
        """Split the byte stream the guest sent into H4 packets.

        Two types arrive: commands (0x01), which the controller answers, and
        ACL data (0x02), which carries the L2CAP/OBEX exchange of an Object
        Push session. Anything else is dropped a byte at a time, which is
        what a controller does with a packet type it does not serve."""
        while len(self._rx) >= 4:
            ptype = self._rx[0]

            if ptype == 0x01:                      # HCI command
                plen = self._rx[3]
                if len(self._rx) < 4 + plen:
                    return
                opcode = self._rx[1] | (self._rx[2] << 8)
                params = bytes(self._rx[4:4 + plen])
                del self._rx[:4 + plen]
                self._handle_cmd(opcode, params)

            elif ptype == self.H4_ACL:             # ACL data
                if len(self._rx) < 5:
                    return
                handle = self._rx[1] | (self._rx[2] << 8)
                dlen = self._rx[3] | (self._rx[4] << 8)
                if len(self._rx) < 5 + dlen:
                    return
                data = bytes(self._rx[5:5 + dlen])
                del self._rx[:5 + dlen]
                self._handle_acl(handle, (handle >> 4) & 0x03, data)

            else:
                del self._rx[0]
                continue

    # ---- inquiry results ------------------------------------------
    def _eir(self, name, addr):
        """Extended Inquiry Response: length/type/value records, padded
        to the 240 bytes the event reserves. The local-name record is
        the one the guest reads; an Apple device also carries its company
        identifier, which is how the guest recognises a radio whose
        address uses a randomised OUI."""
        data = bytes((0x02, 0x01, 0x06))           # flags, LE + BR/EDR
        raw = name.encode("utf-8", "replace")[:200]
        if raw:
            data += bytes((len(raw) + 1, 0x09)) + raw
        if is_apple_addr(addr):
            # [len][0xFF manufacturer][company 0x004C][Continuity type][0]
            data += bytes((0x05, 0xFF, 0x4C, 0x00,
                           apple_continuity_type(name), 0x00))
        return data[:240].ljust(240, b"\x00")

    def _report(self, device):
        addr, cod, name = device
        entry = bytearray()
        entry += _addr_to_bytes(addr)               # least significant first
        entry += b"\x00"                            # page scan repetition mode
        entry += b"\x00"                            # reserved
        entry += bytes((cod & 0xFF, (cod >> 8) & 0xFF, (cod >> 16) & 0xFF))
        entry += b"\x00\x00"                        # clock offset
        entry += bytes((0x7F,))                     # RSSI: not available
        self._event(0x2F, b"\x01" + bytes(entry) + self._eir(name, addr))

    def _tick(self):
        """Report the next device when its turn comes, and end the
        inquiry once the list is exhausted - which is what a controller
        does when it has nothing new to say, rather than waiting out
        the full inquiry length."""
        if not self._inquiry:
            return
        now = time.time()
        if self._queue:
            if now >= self._next:
                self._report(self._queue.pop(0))
                self._next = now + BT_RESULT_INTERVAL
            return
        self._inquiry = False
        self._event(0x01, b"\x00")                  # Inquiry Complete

    def run(self):
        sock = self._connect()
        if sock is None:
            return

        sock.setblocking(False)
        try:
            while not self._stop.is_set():
                self._tick()

                if select.select([sock], [], [], 0.02)[0]:
                    try:
                        chunk = sock.recv(1024)
                    except BlockingIOError:
                        chunk = b""
                    except OSError:
                        break
                    if not chunk:
                        break
                    self._rx += chunk
                    self._parse()

                if self._tx:
                    try:
                        sock.sendall(bytes(self._tx))
                    except OSError:
                        break
                    self._tx.clear()
        except OSError:
            pass
        finally:
            sock.close()


# ---------------------------------------------------------------
# VPN tunnel server
#
# The kernel's VPN client (include/kernel/vpn.h) wraps every outbound
# IPv4 datagram in a small UDP encapsulation and sends it here; the host
# answers so the tunnel can be exercised end to end. The guest reaches
# this side through QEMU's user-mode NAT: it sends to 10.0.2.2:<port>
# (SLIRP's virtual gateway), which lands on the server bound at
# 127.0.0.1:<port>. No hostfwd is needed for that direction.
#
# The header, the control frames and the AES-256-GCM body are the
# kernel's bytes, mirrored field for field - the layout in vpn.h is the
# contract. This side replies in the clear (flags ENC=0) so nothing has
# to agree on a nonce across the two directions: the client accepts a
# plaintext datagram per frame.
# ---------------------------------------------------------------

class VpnServer(threading.Thread):
    """The host end of the kernel's IP-over-UDP tunnel."""

    MAGIC_0 = 0x48          # 'H'
    MAGIC_1 = 0x56          # 'V'
    VERSION = 1
    HDR_LEN = 10

    F_ENC = 0x01            # body sealed with AES-256-GCM
    F_CTRL = 0x02           # body is a control frame (never sealed)

    C_HELLO = 0x01          # client -> server
    C_HELLO_ACK = 0x02      # server -> client
    C_BYE = 0x03
    C_KEEPALIVE = 0x04
    C_KEEPALIVE_ACK = 0x05

    def __init__(self, port, key=None, encrypt=False, reflect=True):
        super().__init__(daemon=True)
        self.port = port
        self.key = key
        # The AES-256-GCM key is SHA-256 of the passphrase; a profile with
        # no key never seals a frame, so the digest stays None too.
        self._key = hashlib.sha256(key.encode()).digest() if key else None
        self.encrypt = encrypt
        self.reflect = reflect
        self._gcm_obj = None
        self._stop = threading.Event()
        self._sock = None
        self._tx_seq = 0
        self._rx_ctrl = 0
        self._rx_data = 0
        self._replies = 0
        self._warned_enc = False
        self._warned_lib = False

    def stop(self):
        self._stop.set()

    def stats(self):
        return {
            "rx_ctrl": self._rx_ctrl,
            "rx_data": self._rx_data,
            "replies": self._replies,
            "tx_seq": self._tx_seq,
        }

    def _gcm(self):
        if self._gcm_obj is None:
            self._gcm_obj = AESGCM(self._key)
        return self._gcm_obj

    @staticmethod
    def _checksum(data):
        """The internet checksum: one's complement of the 16-bit sum."""
        if len(data) & 1:
            data = data + b"\x00"
        total = 0
        for i in range(0, len(data), 2):
            total += (data[i] << 8) | data[i + 1]
            total = (total & 0xFFFF) + (total >> 16)
        return (~total) & 0xFFFF

    def _frame(self, flags, body):
        """One outer datagram: the 10-byte header, then the body."""
        hdr = bytes((self.MAGIC_0, self.MAGIC_1, self.VERSION, flags))
        hdr += struct.pack(">H", 0)                  # key_id
        hdr += struct.pack(">I", self._tx_seq)       # seq, network order
        return hdr + body

    def _send_ctrl(self, addr, ctype):
        """A control frame: flags = CTRL, body = the one type byte."""
        self._tx_seq = (self._tx_seq + 1) & 0xFFFFFFFF
        payload = self._frame(self.F_CTRL, bytes((ctype,)))
        try:
            self._sock.sendto(payload, addr)
        except OSError:
            pass

    def _send_data(self, addr, ip_pkt):
        """A fresh plaintext (ENC=0) data frame carrying an inner datagram."""
        self._tx_seq = (self._tx_seq + 1) & 0xFFFFFFFF
        payload = self._frame(0x00, ip_pkt)
        try:
            self._sock.sendto(payload, addr)
        except OSError:
            pass

    def _icmp_reply(self, ip_pkt):
        """An ICMP Echo Reply for an Echo Request, else None.

        The inner datagram's src/dst are swapped and both checksums
        recomputed, so a guest's `ping` gets a real answer back through
        the tunnel - the both-ways proof.
        """
        if len(ip_pkt) < 20 or (ip_pkt[0] >> 4) != 4:
            return None
        ihl = (ip_pkt[0] & 0x0F) * 4
        if ihl < 20 or len(ip_pkt) < ihl + 8:
            return None
        if ip_pkt[9] != 1:                           # IP proto ICMP
            return None
        icmp = bytearray(ip_pkt[ihl:])
        if icmp[0] != 8:                             # Echo Request only
            return None
        icmp[0] = 0                                  # becomes Echo Reply
        icmp[2] = icmp[3] = 0
        csum = self._checksum(bytes(icmp))
        icmp[2] = (csum >> 8) & 0xFF
        icmp[3] = csum & 0xFF

        hdr = bytearray(ip_pkt[:ihl])
        src = ip_pkt[12:16]
        dst = ip_pkt[16:20]
        hdr[12:16] = dst                             # swap, so it returns
        hdr[16:20] = src
        hdr[10] = hdr[11] = 0
        csum = self._checksum(bytes(hdr))
        hdr[10] = (csum >> 8) & 0xFF
        hdr[11] = csum & 0xFF
        return bytes(hdr) + bytes(icmp)

    def _on_datagram(self, data, addr):
        # NB: not `_handle` - threading.Thread owns that name for its own
        # OS thread handle, and would shadow this method at runtime.
        if len(data) < self.HDR_LEN:
            return
        if data[0] != self.MAGIC_0 or data[1] != self.MAGIC_1:
            return
        if data[2] != self.VERSION:
            return
        flags = data[3]
        hdr = data[:self.HDR_LEN]
        body = data[self.HDR_LEN:]

        if flags & self.F_CTRL:
            self._rx_ctrl += 1
            if not body:
                return
            ctype = body[0]
            if ctype == self.C_HELLO:
                print(f"[vpn] HELLO from {addr[0]}")
                self._send_ctrl(addr, self.C_HELLO_ACK)
            elif ctype == self.C_KEEPALIVE:
                self._send_ctrl(addr, self.C_KEEPALIVE_ACK)
            elif ctype == self.C_BYE:
                print(f"[vpn] BYE from {addr[0]}")
            return

        # ---- a data frame: the body carries an inner IPv4 datagram ----
        self._rx_data += 1
        plain = body
        if flags & self.F_ENC:
            if self._key is None or not self.encrypt:
                if not self._warned_enc:
                    print("[vpn] 收到加密帧但没有密钥/未启用加密，丢弃"
                          "（用 --vpn-key 口令 --vpn-encrypt 打开）")
                    self._warned_enc = True
                return
            if AESGCM is None:
                if not self._warned_lib:
                    print("[vpn] 缺少 cryptography 库，仅支持明文；丢弃加密帧")
                    self._warned_lib = True
                return
            # body = nonce(12) || tag(16) || ciphertext; AAD = the header.
            try:
                nonce = bytes(body[:12])
                tag = bytes(body[12:28])
                ct = bytes(body[28:])
                plain = self._gcm().decrypt(nonce, ct + tag, bytes(hdr))
            except Exception as exc:
                print(f"[vpn] 解密失败：{exc}")
                return

        proto = plain[9] if len(plain) >= 20 else 0
        print(f"[vpn] data in {len(plain)} bytes proto={proto}")

        if not self.reflect:
            return
        reply = self._icmp_reply(plain)
        if reply is None:
            return
        self._send_data(addr, reply)
        self._replies += 1
        print("[vpn] echo-reply sent")

    def run(self):
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", self.port))
        except OSError as exc:
            print(f"[vpn] 无法监听 127.0.0.1:{self.port}：{exc}")
            self._sock = None
            return
        self._sock.settimeout(0.5)
        try:
            while not self._stop.is_set():
                try:
                    data, addr = self._sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._on_datagram(data, addr)
        finally:
            self._sock.close()
            self._sock = None


def find_make():
    for name in ("make", "mingw32-make"):
        path = shutil.which(name)
        if path:
            return path
    return None


def build_iso(arch="64"):
    """`make iso`：内核、UEFI 引导器和 ISO 一起出来。

    ARCH=32 的 ISO 只有 BIOS 链（引导器是 x86-64 的 PE32+ 映像），所以它只
    配 --bios 用。
    """
    make = find_make()
    if not make:
        print("找不到 make / mingw32-make，无法编译（可用 --no-build 跳过）")
        return False

    print(f"== 编译并打包 ISO (ARCH={arch}) ==")
    started = time.time()
    result = subprocess.run([make, f"ARCH={arch}", "iso"], cwd=str(ROOT))
    if result.returncode != 0:
        print(f"打包失败（exit {result.returncode}）")
        return False

    size_mb = ISO.stat().st_size / 1024 / 1024 if ISO.exists() else 0
    print(f"打包完成：{ISO.name} ({size_mb:.1f} MB, {time.time() - started:.1f}s)\n")
    return True


def read_log():
    try:
        return BOOT_LOG.read_text(errors="replace")
    except OSError:
        return ""


def serial_backend(args):
    """QEMU's backend for the kernel's COM1.

    A file is what a person running the machine wants, but qemu's file
    chardev buffers on Windows: a scripted run that reads the log while the
    guest is alive can be tens of seconds behind, which is long enough to
    miss a one-line event such as a background freeze. `--serial-tcp` points
    COM1 at a socket instead and this process mirrors the stream into the
    same log file unpuffered, so every readiness check below still reads
    BOOT_LOG and now sees each line as it is printed.
    """
    if getattr(args, "serial_tcp", 0):
        return f"tcp:127.0.0.1:{args.serial_tcp},server,nowait"
    return f"file:{BOOT_LOG_REL}"


def start_serial_mirror(port, path):
    """Connect to COM1's TCP chardev and copy it into `path` as it arrives."""
    def run():
        sock = None
        deadline = time.time() + 30.0
        while time.time() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                break
            except OSError:
                time.sleep(0.05)
        if sock is None:
            return
        # create_connection's timeout also applies to recv; a quiet guest
        # (the desktop between frames) must not be mistaken for a closed one.
        sock.settimeout(None)
        out = open(path, "ab", buffering=0)
        try:
            while True:
                try:
                    data = sock.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                out.write(data)
        finally:
            try:
                sock.close()
            except OSError:
                pass
            out.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def wait_for_log(mark, timeout, proc=None):
    """Wait for `mark` to appear in the boot log.

    `mark` is a string, or a tuple of them for "any of these counts" - the
    desktop is ready at the first-frame proof or at the heartbeat that follows
    it, and waiting for the proof alone on a machine that skips straight to the
    loop would sit out the whole timeout.

    With `proc`, a machine that has already gone ends the wait at once: a
    launch that failed on its own command line (a port it could not bind)
    should say so now, not four minutes later with the window already gone.
    """
    marks = (mark,) if isinstance(mark, str) else mark
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = read_log()
        if any(m in text for m in marks):
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(LOG_POLL)
    return False


def _stamp(journal, text, now):
    """Fill in the first sighting of every milestone still without one."""
    if journal is None:
        return
    for mark, at in journal.items():
        if at is None and mark in text:
            journal[mark] = now


def wait_for_boot(port, proc, journal, timeout):
    """Watch the machine from qemu's start until the shell prompt.

    Two things happen in one pass over the log, which is why this is not just
    wait_for_log(SHELL_READY_MARK): the boot menu's 3 s countdown is cut short
    by pressing Enter the moment it appears (the default entry is what the
    launcher was going to boot anyway), and every milestone on the way is
    timestamped into `journal` so the launch can report where the time went.

    Returns False when qemu exits before the prompt - the machine failed on
    its own command line, and the caller says so at once instead of waiting
    out the timeout.
    """
    deadline = time.monotonic() + timeout
    menu_pressed = False
    while time.monotonic() < deadline:
        text = read_log()
        now = time.monotonic()
        _stamp(journal, text, now)

        if not menu_pressed and MENU_COUNTDOWN_MARK in text:
            # The monitor may not be listening yet on a cold start; the next
            # poll tries again rather than losing the skip. 
            try:
                hmp(port, ["sendkey ret"])
                menu_pressed = True
            except OSError:
                pass

        if SHELL_READY_MARK in text:
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(LOG_POLL)
    return False


def _drain(sock):
    try:
        while sock.recv(65536):
            pass
    except OSError:
        pass


def hmp(port, commands):
    """Send monitor commands; each one is followed by a short settle time.

    Settle times are deliberately small: `sendkey` only queues an event, and
    the guest is told to type long before it gets around to it. Draining the
    monitor's replies is enough to keep the socket from backing up, and the
    old 0.2 s + 0.12 s per command added up to nearly a second of pure
    waiting between `gui` reaching the shell and the desktop starting.
    """
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.settimeout(0.05)
        _drain(sock)
        for cmd in commands:
            sock.sendall((cmd + "\n").encode())
            time.sleep(0.04)
            _drain(sock)


def usb_args(args, machine):
    """A USB controller, and the input devices that were asked for.

    A controller is always attached. QEMU's `pc` and `q35` machines expose
    no USB controller of their own (confirmed with `info pci`), so without
    one the kernel's USB stack has nothing to bind: every boot reported
    "none on the PCI bus" and a machine whose only keyboard is a USB one
    would have no input at all. The keyboard and mouse stay behind their
    flags, because they sit alongside the emulated PS/2 pair rather than
    replacing it.

    With --usb3 the controller is instead a qemu-xhci (USB 3.0). The
    machine's built-in UHCI/EHCI companions are turned off in that case
    (see machine_arg), so the xHCI really is the controller the kernel
    finds - the only way to exercise the xHCI driver and not the UHCI one.
    """
    if args.usb3:
        cmd = ["-device", "qemu-xhci,id=xhci"]
        if args.usb_kbd:
            cmd += ["-device", "usb-kbd,bus=xhci.0"]
        if args.usb_mouse:
            cmd += ["-device", "usb-mouse,bus=xhci.0"]
        return cmd

    controller = "ich9-usb-uhci1" if machine == "q35" else "piix3-usb-uhci"
    cmd = ["-device", controller + ",id=usb"]
    if args.usb_kbd:
        cmd += ["-device", "usb-kbd,bus=usb.0"]
    if args.usb_mouse:
        cmd += ["-device", "usb-mouse,bus=usb.0"]
    return cmd


def machine_arg(name, args):
    """The machine type, with its built-in USB companions off under --usb3.

    q35 and pc both wire up a UHCI (and, on q35, an EHCI) by default. The
    kernel's probes pick a controller by walking the PCI bus, so leaving
    those in place would put an xHCI and its legacy companions on the same
    bus; disabling them is what makes `--usb3` a test of the xHCI driver.
    """
    return name + ",usb=off" if args.usb3 else name


def device_args(args):
    """Everything both boot paths want: NIC, battery feed, bluetooth, display."""
    cmd = []
    if args.net:
        # user-mode NAT: the guest gets 10.0.2.15 with DNS at 10.0.2.3, which
        # is what the in-kernel browser needs to reach real sites
        # hostfwd is what makes the guest reachable from this machine: the
        # kernel's sshd listens on 22 inside, and the host's 2222 is forwarded
        # to it, so `ssh -p 2222 user@127.0.0.1` talks to the guest.  9090 is
        # published for the reverse-forward test: a client's -R binds 9090 in
        # the guest, and this mapping is what lets the host reach it.
        cmd += ["-device", f"{args.nic},netdev=net0",
                "-netdev", "user,id=net0,hostfwd=tcp::2222-:22,hostfwd=tcp::9090-:9090"]
        if args.wifi != "none" and getattr(args, "wifi_port", 0):
            # A second NIC on its own segment: QEMU connects it to the AP
            # simulator so wlan0's 802.11 frames have somewhere to go. The
            # kernel's wifi tunnel rides this NIC - the last wired interface -
            # which leaves the NAT NIC above free for the browser.
            cmd += ["-device", "rtl8139,netdev=wifi0",
                    "-netdev", f"socket,connect=127.0.0.1:{args.wifi_port},id=wifi0"]
    if args.battery and args.battery.lower() != "none":
        # A live reading rather than a startup constant. The feed thread
        # walks a charge curve and writes it to this socket; QEMU attaches
        # the socket to the guest's second 16550, and the kernel reads
        # COM2 like any other hardware. Nothing is invented in the kernel,
        # and the value moves, which a fixed fw_cfg string cannot.
        cmd += [
            "-chardev",
            f"socket,id=batt,host=127.0.0.1,port={args.battery_port},"
            f"server=on,wait=off",
            "-device", "isa-serial,chardev=batt,index=1",
        ]
    if args.bluetooth and args.bluetooth.lower() != "none":
        # The HCI transport: the same arrangement as the battery, on the
        # guest's third 16550 (COM3). The controller answering on it is
        # BluetoothController in this process - QEMU has no Bluetooth of
        # its own, so this is the only way a guest gets a controller.
        cmd += [
            "-chardev",
            f"socket,id=bt,host=127.0.0.1,port={args.bluetooth_port},"
            f"server=on,wait=off",
            "-device", "isa-serial,chardev=bt,index=2",
        ]
    if args.display:
        cmd += ["-display", args.display]

    # Sound: an Intel HDA controller with one duplex codec, which is what
    # nearly every real machine has. The guest's sound layer probes AC'97,
    # HDA and USB audio and plays through whichever output is selected - so
    # this device is what makes the startup chime (and the browser, and the
    # music player) audible on the emulated machine. The BIOS path adds an
    # AC'97 codec as well; there the layer picks AC'97, and this is a second
    # codec on the same machine.
    #
    # No -audiodev: QEMU's default backend is used, so the host's speakers
    # hear the guest. A host with no audio device only makes QEMU complain
    # about the backend; the controller and codec still exist for the guest.
    cmd += ["-device", "ich9-intel-hda", "-device", "hda-duplex"]
    return cmd


def qmp_args(args):
    """An optional QMP monitor alongside the HMP one.

    The verification driver in tools/gui_eicar_test.py walks the desktop with
    the HMP monitor alone: `mouse_move` there is 1:1 with guest pixels on this
    QEMU build, and `mouse_button`/`sendkey` cover presses and keys. QMP stays
    available for scripted checks that want structured events or an absolute
    pointer device.
    """
    if not args.qmp_port:
        return []
    return ["-qmp", f"tcp:127.0.0.1:{args.qmp_port},server,nowait"]


def prepare_disk_boot_vars():
    """The writable UEFI variable store used by --disk-boot.

    A store from ordinary disc runs carries boot entries for the disc and the
    internal shell; with the disc removed, the firmware follows the next entry
    (the shell) instead of the freshly installed disk. A clean store makes
    BdsDxe enumerate what is actually attached and add the disk's
    \\EFI\\BOOT\\BOOTX64.EFI as the default. QEMU ships the blank template
    next to the code image; a zeroed file of the same size is the fallback.
    """
    if OVMF_VARS_DISK.exists():
        return OVMF_VARS_DISK

    share = Path(OVMF_CODE).parent
    for name in ("edk2-i386-vars.fd", "ovmf_vars.fd"):
        template = share / name
        if template.exists():
            shutil.copyfile(template, OVMF_VARS_DISK)
            return OVMF_VARS_DISK

    with open(OVMF_VARS_DISK, "wb") as f:
        f.truncate(540672)
    return OVMF_VARS_DISK


def prepare_data_disk(args):
    """Make sure the data-disk image exists, and only rebuild it when asked.

    A missing or --disk-fresh image is created empty - every byte zero, which
    is exactly the state the kernel looks for before it will format a disk.
    An existing image is left byte for byte alone: that is what the user's
    files live in, and truncating it would be losing them.
    """
    if args.no_disk:
        return None

    path = Path(args.disk)
    if not path.is_absolute():
        path = ROOT / path

    if path.exists() and not args.disk_fresh:
        return path

    path.parent.mkdir(parents=True, exist_ok=True)
    size = max(1, args.disk_size) * 1024 * 1024
    with open(path, "wb") as f:
        f.seek(size - 1)
        f.write(b"\x00")
    print(f"  数据盘：新建 {path.name}（{args.disk_size} MB，全零）")
    return path


def disk_args(args):
    """The data disk as an IDE drive on the primary channel.

    bus=ide.0 pins it to the primary master, which is the drive the kernel's
    IDE scan reports first and the one its formatter writes. The optical drive
    sits on the secondary channel, so the two do not compete.

    cache=writeback, not cache=none: the kernel writes FAT in 512-byte
    clusters, and with cache=none every one of them waited for a synchronous
    host write - a 6 MB screenshot took tens of seconds. The host page cache
    absorbs the small writes, so saving a capture is a burst of memory writes
    instead of thousands of round trips.
    """
    if args.no_disk:
        return []
    return [
        "-drive", f"file={args.disk},format=raw,if=none,id=hao0,cache=writeback",
        "-device", "ide-hd,drive=hao0,bus=ide.0",
    ]


def vga_args(args):
    """The display adapter, and the VRAM its largest modes need.

    `std` is the default: it is what the existing boot chain and the
    Resolution row were built around. `vmware` gives the guest a VMware
    SVGA II, whose 2D engine kernel/drivers/vmware_svga.c drives; `virtio`
    and `qxl` are there for compatibility testing of the probe layer.
    """
    cmd = ["-vga", args.vga]
    # A second panel is a second display adapter. QEMU gives each adapter its
    # own graphic console (GTK shows them as tabs, and "View / Detach tab"
    # puts them side by side), and the kernel's bochs_display driver programs
    # the extra one through its MMIO DISPI block while the firmware keeps the
    # first. bochs-display is the clean secondary: a linear framebuffer with
    # no legacy VGA decode.
    extra = max(0, min(int(getattr(args, "monitors", 1) or 1), 2) - 1)
    if args.vga != "none":
        for _ in range(extra):
            cmd += ["-device", "bochs-display"]
    if args.vga == "vmware":
        # 64 MB: the desktop surface plus room for the compositor's own
        # buffers, and the largest modes the Resolution row offers.
        cmd += ["-global", "vmware-svga.vgamem_mb=64"]
    elif args.vga == "std":
        # 64 MB of VRAM: the largest modes the Resolution row offers
        # (2560x1440 and 3840x2160) are past the std VGA's 16 MB default and
        # the hardware would refuse them (gui_state.c reads the mode back and
        # fails the switch) without this.
        cmd += ["-global", "VGA.vgamem_mb=64"]
    return cmd


# qemu 11 programs the Hyper-V in-kernel LAPIC and nested virtualisation
# through WHPX; this Windows build answers hr=80370302 and the accelerator
# then refuses to start. Turning the in-kernel irqchip off makes qemu
# emulate the interrupt controllers itself, which initialises cleanly and
# costs nothing measurable on a single-core guest.
WHPX_ACCEL = "whpx,kernel-irqchip=off"


def resolve_accel(args):
    """The accelerator this run will use: "whpx" or "tcg".

    `auto` stays on TCG. Measured on this machine, WHPX is not the faster
    choice for the boot this kernel has: the firmware loads the kernel
    through port I/O (int13h PIO on the BIOS chain, ATA PIO behind OVMF),
    the kernel writes every serial byte through port 0x3F8, and it paints
    through the legacy VGA window - each of those becomes a VM exit under
    WHPX. The BIOS chain goes from about 15 s to over 250 s; on the UEFI
    chain the two run close enough that the safer default is worth keeping.

    WHPX wins once the guest is running CPU-bound code and leaves the ports
    alone, so it stays available as an explicit `--accel whpx`.
    """
    return args.accel if args.accel != "auto" else "tcg"


def cpu_args(args):
    """The CPU line: native execution where the host offers it.

    WHPX runs the guest on the real processor, so there is no model to pick
    (qemu 11 ignores `-cpu` there anyway) and the only line that matters is
    the accelerator: `WHPX_ACCEL` carries the `kernel-irqchip=off` the backend
    needs on this Windows build.

    `qemu64` is the compatibility baseline the software path has always used
    and stays that way. That path also gets a larger translation buffer. TCG
    caches translated guest code per page, and the default 32 MB is small next
    to this kernel's footprint (the boot touches a few hundred KB of code
    spread over a dozen subsystems), so boot was spending time re-translating
    blocks it had already thrown away. 256 MB holds the whole boot working
    set.
    """
    if args.accel_eff == "whpx":
        return ["-accel", WHPX_ACCEL]
    return ["-accel", "tcg,tb-size=256", "-cpu", "qemu64"]


def numa_args(args):
    """Split the CPUs and the RAM across N NUMA nodes.

    QEMU only emits a SRAT when the machine has more than one node, and the
    SRAT is what tells the kernel which processors share a socket and where
    each node's memory is. Without this option the guest is a single-node
    machine, which is also the kernel's default when no SRAT exists.
    """
    nodes = getattr(args, "numa", 0) or 0
    if nodes <= 1 or args.smp < 1:
        return []
    if nodes > args.smp:
        nodes = args.smp

    out = []
    base = 0

    # Memory is handed out through explicit backends: this QEMU refuses
    # "-numa node,mem=" on q35 and asks for memdev, and node 0 carries the
    # remainder so the sizes add up to -m exactly.
    per = max(1, args.ram // nodes)
    mem = [per] * nodes
    mem[0] += args.ram - per * nodes

    for n in range(nodes):
        # Contiguous CPUs; the earlier nodes take the remainder of a division
        # that does not come out even.
        count = args.smp // nodes + (1 if n < args.smp % nodes else 0)
        cpus = f"{base}-{base + count - 1}" if count > 1 else str(base)
        out += ["-object", f"memory-backend-ram,id=numa{n},size={mem[n]}M"]
        out += ["-numa", f"node,nodeid={n},cpus={cpus},memdev=numa{n}"]
        base += count
    return out


def qemu_command_uefi(qemu, args):
    """q35 + OVMF, booting the ISO - or the installed disk with --disk-boot.

    With --disk-boot there is no `-cdrom` at all: the firmware enumerates the
    internal disk, finds /EFI/BOOT/BOOTX64.EFI on its FAT32 volume, and
    HaoBoot reads /BOOT/HAOOS.BIN from that same volume. That is exactly the
    machine the installer leaves behind, with the installation medium taken
    away.
    """
    vars_path = (prepare_disk_boot_vars()
                 if getattr(args, "disk_boot", False) else OVMF_VARS)
    cmd = [
        qemu,
        "-m", str(args.ram),
        "-smp", str(args.smp),
        *numa_args(args),
        "-M", machine_arg("q35", args),
        *cpu_args(args),
        *vga_args(args),
        # One free PCIe root port, so a display adapter can be hot-added from
        # the monitor ("device_add bochs-display,id=disp2,bus=hotplug0"). The
        # kernel's display broker polls for new heads and brings the desktop
        # onto the new panel; q35's root bus itself refuses hotplug.
        "-device", "pcie-root-port,id=hotplug0,slot=0x10",
        "-rtc", "base=localtime",
        # OVMF needs both halves: the code image (read-only) and a writable
        # variable store. A shared variable store would keep one machine's
        # boot order in the next one's way.
        "-drive", f"if=pflash,format=raw,unit=0,file={OVMF_CODE},readonly=on",
        "-drive", f"if=pflash,format=raw,unit=1,file={vars_path}",
        # Under UEFI the log comes over the serial port: the firmware's
        # console goes away at ExitBootServices and the kernel's own COM1
        # driver carries the boot report from there.
        "-serial", serial_backend(args),
    ]
    if getattr(args, "disk_boot", False):
        cmd += ["-boot", "order=c"]
    else:
        cmd += ["-cdrom", str(ISO)]
    cmd += ["-monitor", f"tcp:127.0.0.1:{args.monitor_port},server,nowait"]
    return cmd + disk_args(args) + qmp_args(args) + usb_args(args, "q35") + device_args(args)


def qemu_command_bios(qemu, args):
    """The BIOS path: the same ISO, started by qemu's own BIOS.

    Not `-kernel`. That path goes through qemu's built-in multiboot loader,
    which reads the ELF container class and refuses an x86-64 image
    ("Cannot load x86-64 image, give a 32bit one") - and the kernel is a
    genuine ELF64 now. Booting the ISO instead runs the chain that actually
    ships: SeaBIOS -> HaoBoot BIOS -> kernel, which is also what a BIOS
    machine would do with this disc.
    """
    cmd = [
        qemu,
        "-m", str(args.ram),
        "-smp", str(args.smp),
        *numa_args(args),
        "-M", machine_arg("pc", args),
        *cpu_args(args),
        *vga_args(args),
        # the guest reads the CMOS clock directly, so hand it local time
        # instead of QEMU's UTC default or the taskbar shows a shifted date
        "-rtc", "base=localtime",
        # AC'97 codec: the system volume slider programs its mixer through
        # the in-kernel ac97 driver, so QEMU needs to provide the device
        "-device", "AC97",
        # One log sink only: the kernel mirrors what it prints to COM1, so
        # -serial is enough. Adding -debugcon on the same file would give
        # two chardevs fighting over one path.
        "-serial", serial_backend(args),
    ]
    if getattr(args, "disk_boot", False):
        # No disc at all: SeaBIOS reads the installed MBR, which loads its
        # stage 2 from the reserved sectors and then /BOOT/HAOOS.BIN through
        # the FAT32 volume. Order `c` means the hard disk and nothing else.
        cmd += ["-boot", "order=c"]
    else:
        # Boot the disc, then the disk. The data disk, once the kernel has
        # formatted it, carries a FAT32 boot sector with the 0xAA55 signature
        # - enough for SeaBIOS to call it bootable and try to execute its
        # (empty) boot code, which hangs the machine. Without this the
        # machine boots once and then never again, and the guest's own
        # reboot lands in the same place.
        cmd += ["-boot", "order=dc", "-cdrom", str(ISO)]
    return cmd + [
        "-monitor", f"tcp:127.0.0.1:{args.monitor_port},server,nowait",
    ] + disk_args(args) + qmp_args(args) + usb_args(args, "pc") + device_args(args)


def enter_desktop(port):
    """Type `gui` at the shell prompt, retrying until the kernel reports it.

    The retry is bounded by the shell's own echo, not by the whole desktop
    timeout: a keystroke that never reached the shell leaves no trace, and
    waiting the full 240 s for a frame that was never asked for is the
    difference between a fast launch and a stalled one. Once `gui` is seen
    running, the long timeout is the right one - the first frame really can
    take minutes under emulation.
    """
    global INSTALLER_STARTED

    for attempt in range(1, 4):
        hmp(port, ["sendkey g", "sendkey u", "sendkey i", "sendkey ret"])
        if wait_for_log(GUI_START_MARKS + (INSTALLER_START_MARK,), 8.0):
            if INSTALLER_START_MARK in read_log():
                INSTALLER_STARTED = True
                return True
            if wait_for_log(DESKTOP_READY_MARKS, DESKTOP_TIMEOUT):
                return True
        print(f"  第 {attempt} 次发送 gui 未生效，重试…")
    return False


def print_boot_report(t_qemu, journal, t_shell, t_desktop):
    """One line saying where the launch's time went.

    The phases are the log's own milestones, timed on the host clock: the
    firmware until the boot manager speaks, the manager until the kernel
    speaks, the kernel until its shell, and the shell until the first frame.
    They add up to the total, which is the number the user actually feels -
    and the split is what makes further work measurable instead of guesswork.
    """
    loader_at = journal.get(LOADER_BANNER)
    kernel_at = journal.get(KERNEL_BANNER)
    if loader_at is None or kernel_at is None:
        print(f"  启动耗时：{t_desktop - t_qemu:.1f}s")
        return

    print(f"  启动耗时：固件 {loader_at - t_qemu:.1f}s · "
          f"引导器 {kernel_at - loader_at:.1f}s · "
          f"内核到 shell {t_shell - kernel_at:.1f}s · "
          f"桌面 {t_desktop - t_shell:.1f}s · "
          f"合计 {t_desktop - t_qemu:.1f}s")


# ======================================================================
# 图形启动器（--gui）
#
# 选择平台（x86 / ARM / RISC-V）与位数，打包并运行，构建输出实时进日志。
# x86 打包出 ISO，用同一条 CLI 路径启动（所以固件、数据盘、串口就绪检测
# 都和命令行完全一致）；ARM/RISC-V 没有 x86 的引导器，所以直接打包内核
# 并用各自的 qemu-system-* 以 -kernel 启动。所有输出同时写入
# build/launcher_gui.log，窗口关掉后还能查到失败原因。
# ======================================================================

#: 启动器自己的完整记录（构建 stdout/stderr 与 QEMU 输出都写进来）。
GUI_LOG = BUILD32 / "launcher_gui.log"

#: 每个平台能选的位数与内核对齐：ARMv7 只有 32 位，本内核的 RISC-V 移植是
#: RV64，x86 则两代都有。界面据此限制选择，而不是给一个会失败的组合。
TARGETS = {
    "x86":   {"label": "x86 (PC)"},
    "arm":   {"label": "ARM (virt)"},
    "riscv": {"label": "RISC-V (virt)"},
}

TARGET_ORDER = ("x86", "arm", "riscv")


def _free_port(preferred=45678):
    """A monitor port the next QEMU can bind; probes without claiming."""
    for port in range(preferred, preferred + 20):
        if not port_in_use(port):
            return port
    return preferred


def gui_build_cmd(platform, bits):
    """The make invocation for one target.

    x86 produces the ISO the CLI path boots. ARM and RISC-V have no ISO boot
    chain (the loaders are x86 only), so they build the FULL kernel - the one
    with the process model, display service and applications - and QEMU
    starts it with -kernel.
    """
    make = find_make()
    if not make:
        return None
    if platform == "x86":
        return [make, "ARCH=%s" % bits, "iso"]
    return [make, "ARCH=%s" % platform, "FULL=1"]


def gui_kernel_path(platform):
    """The ELF a FULL=1 build of the non-x86 target leaves behind."""
    if platform == "arm":
        return ROOT / "buildarm-full" / "haoos-arm.elf"
    return ROOT / "buildriscv-full" / "haoos-riscv.elf"


def gui_serial_log(platform):
    return BUILD32 / ("gui_serial_%s.log" % platform)


def gui_boot_log(bits):
    return "build/gui_boot_x86%s.log" % bits


def gui_run_cmd(platform, bits, boot):
    """The command that starts the machine for one selection."""
    if platform == "x86":
        # Reuse the CLI: it owns the data disk, the monitor keystrokes, the
        # readiness checks and the auto "gui" command, so there is one launch
        # path to keep correct rather than two.
        py = sys.executable or "python"
        cmd = [py, str(ROOT / "start.py"), "--no-build", "--arch", bits,
               "--boot-log", gui_boot_log(bits),
               "--monitor-port", str(_free_port())]
        if bits == "32" or boot == "BIOS":
            cmd.append("--bios")
        if bits == "32":
            # The i386 kernel has no ring 3 context switch yet (see
            # mc_scheduler.c: "nothing has written the 32 bit half"), so the
            # in-kernel GUI that the compositor migration removed cannot be
            # replaced. Stop at the text shell instead of hanging in `gui`.
            cmd.append("--shell")
        return cmd

    qemu = "qemu-system-arm" if platform == "arm" else "qemu-system-riscv64"
    cpu = "cortex-a15" if platform == "arm" else "rv64"
    # No -nographic: the QEMU window is what shows ramfb, and the guest
    # console goes to the log file the launcher can open.
    return [qemu, "-M", "virt", "-cpu", cpu, "-m", "1024",
            "-device", "ramfb",
            "-global", "virtio-mmio.force-legacy=false",
            "-device", "virtio-keyboard-device,bus=virtio-mmio-bus.0",
            "-device", "virtio-mouse-device,bus=virtio-mmio-bus.1",
            "-serial", "file:%s" % gui_serial_log(platform).relative_to(ROOT).as_posix(),
            "-kernel", str(gui_kernel_path(platform))]


class LauncherGui:
    """Tk front end: one target, one log, build and run as child processes."""

    def __init__(self, root, initial_bits="64"):
        self.root = root
        self.initial_bits = initial_bits
        self._x86_bits = "32" if initial_bits == "32" else "64"
        self.proc = None
        self.busy = False
        self.started = 0.0
        self.task = ""
        self.then = None
        self._packed = None          # (platform, bits) of the last success
        self._q = queue.Queue()
        self._file = None
        self._build_ui()
        self._sync_platform()
        self._pump()

    # ---- 界面 ----------------------------------------------------------
    def _build_ui(self):
        self.root.title("HaoOS 3.0 启动器")
        self.root.geometry("1040x680")
        self.root.minsize(880, 560)

        bar = ttk.Frame(self.root, padding=(12, 10, 12, 4))
        bar.pack(fill="x")

        ttk.Label(bar, text="平台").grid(row=0, column=0, padx=(0, 6), sticky="w")
        self.platform = ttk.Combobox(
            bar, state="readonly", width=16,
            values=[TARGETS[k]["label"] for k in TARGET_ORDER])
        self.platform.current(0)
        self.platform.grid(row=0, column=1, padx=(0, 18), sticky="w")
        self.platform.bind("<<ComboboxSelected>>",
                           lambda e: self._sync_platform())

        ttk.Label(bar, text="位数").grid(row=0, column=2, padx=(0, 6), sticky="w")
        self.bits = ttk.Combobox(bar, state="readonly", width=10)
        self.bits.grid(row=0, column=3, padx=(0, 18), sticky="w")

        ttk.Label(bar, text="引导").grid(row=0, column=4, padx=(0, 6), sticky="w")
        self.boot = ttk.Combobox(bar, state="readonly", width=14,
                                 values=("UEFI", "BIOS"))
        self.boot.current(0)
        self.boot.grid(row=0, column=5, padx=(0, 18), sticky="w")

        act = ttk.Frame(self.root, padding=(12, 4, 12, 4))
        act.pack(fill="x")
        self.btn_build = ttk.Button(act, text="打包", command=self.on_build)
        self.btn_run = ttk.Button(act, text="运行", command=self.on_run)
        self.btn_both = ttk.Button(act, text="打包并运行",
                                   command=lambda: self.on_build(then_run=True))
        self.btn_stop = ttk.Button(act, text="停止", command=self.on_stop,
                                   state="disabled")
        for b in (self.btn_build, self.btn_run, self.btn_both, self.btn_stop):
            b.pack(side="left", padx=(0, 8))
        ttk.Button(act, text="清空日志", command=self.on_clear) \
            .pack(side="left", padx=(20, 8))
        ttk.Button(act, text="打开启动器日志",
                   command=lambda: self.on_open(GUI_LOG)) \
            .pack(side="left", padx=(0, 8))
        ttk.Button(act, text="打开内核日志",
                   command=self.on_open_kernel) \
            .pack(side="left")

        self.status = ttk.Label(self.root, text="就绪", padding=(14, 2, 12, 6))
        self.status.pack(fill="x")

        body = ttk.Frame(self.root, padding=(12, 0, 12, 12))
        body.pack(fill="both", expand=True)
        self.text = tk.Text(body, wrap="none", state="disabled",
                            bg="#14161a", fg="#d8dee9",
                            insertbackground="#d8dee9",
                            selectbackground="#3b4252",
                            font=("Consolas", 9), relief="flat")
        ys = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        xs = ttk.Scrollbar(body, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)

        self._log("HaoOS 3.0 启动器：选择平台和位数，点“打包并运行”。")
        self._log("x86 出 ISO（UEFI/BIOS 可选）；ARM / RISC-V 直接打包内核并用 QEMU 启动。")
        self._log("全部输出同时写入：%s" % GUI_LOG)

    def _platform_key(self):
        return TARGET_ORDER[self.platform.current()]

    def _bits(self):
        text = self.bits.get()
        return text.split()[0] if text else "64"

    def _sync_platform(self):
        key = self._platform_key()
        if key == "x86":
            self.bits.configure(values=("64 位", "32 位"), state="readonly")
            self.bits.set(self._x86_bits + " 位")
            self.bits.bind("<<ComboboxSelected>>",
                           lambda e: self._on_bits())
            self._sync_boot()
        elif key == "arm":
            self.bits.configure(values=("32 位",), state="disabled")
            self.bits.set("32 位")
            self.boot.configure(values=("直接内核启动",), state="disabled")
            self.boot.set("直接内核启动")
        else:
            self.bits.configure(values=("64 位",), state="disabled")
            self.bits.set("64 位")
            self.boot.configure(values=("直接内核启动",), state="disabled")
            self.boot.set("直接内核启动")

    def _on_bits(self):
        """Remember the x86 width across platform switches, then re-lock the
        boot picker to what that width can actually use."""
        if self._platform_key() == "x86":
            self._x86_bits = self._bits()
        self._sync_boot()

    def _sync_boot(self):
        if self._bits() == "32":
            self.boot.configure(values=("BIOS",), state="disabled")
            self.boot.set("BIOS")
        else:
            self.boot.configure(values=("UEFI", "BIOS"), state="readonly")
            if self.boot.get() not in ("UEFI", "BIOS"):
                self.boot.set("UEFI")

    # ---- 进程与日志 ----------------------------------------------------
    def _log(self, line):
        line = line.replace("\r", "")
        self.text.configure(state="normal")
        self.text.insert("end", line + "\n")
        # Keep the window bounded; the file keeps everything.
        if int(self.text.index("end-1c").split(".")[0]) > 4000:
            self.text.delete("1.0", "1500.0")
        self.text.see("end")
        self.text.configure(state="disabled")
        if self._file:
            try:
                self._file.write(line + "\n")
                self._file.flush()
            except OSError:
                pass

    def _set_buttons(self):
        state = "disabled" if self.busy else "normal"
        for b in (self.btn_build, self.btn_run, self.btn_both):
            b.configure(state=state)
        self.btn_stop.configure(state="normal" if self.busy else "disabled")

    def _start(self, cmd, title, then=None):
        self.busy = True
        self.task = title
        self.then = then
        self.proc = None
        self.started = time.monotonic()
        self._set_buttons()
        self.status.configure(text="%s…" % title)
        self._log("")
        self._log("=" * 78)
        self._log("%s  $ %s" % (title, " ".join(str(c) for c in cmd)))
        try:
            self._file = open(GUI_LOG, "a", encoding="utf-8")
            self._file.write("\n===== %s %s =====\n$ %s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), title,
                " ".join(str(c) for c in cmd)))
            self._file.flush()
        except OSError as exc:
            self._log("无法写日志文件：%s" % exc)
            self._file = None

        # The child's Chinese must reach the window intact. A Windows Python
        # writes its pipe in the ANSI codepage (cp936) unless told otherwise,
        # which used to arrive here as mojibake; PYTHONUTF8 makes the child
        # speak UTF-8, and _decode() still falls back for native tools that
        # print in the local codepage.
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        popen = {"cwd": str(ROOT), "stdout": subprocess.PIPE,
                 "stderr": subprocess.STDOUT, "env": env, "bufsize": 0}
        if os.name == "nt":
            popen["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            popen["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(cmd, **popen)
        except OSError as exc:
            self._log("启动失败：%s" % exc)
            self._finish(255)
            return
        threading.Thread(target=self._read, args=(self.proc,),
                         daemon=True).start()
        self._tick()

    @staticmethod
    def _decode(raw):
        """One line of child output, with the codepage of the tool that
        printed it: UTF-8 first (the launcher's own child), then the ANSI
        codepage a native Windows program still writes."""
        for enc in ("utf-8", "gbk", locale.getpreferredencoding(False)):
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode("utf-8", "replace")

    def _read(self, proc):
        try:
            for raw in iter(proc.stdout.readline, b""):
                self._q.put(("line", self._decode(raw.rstrip(b"\r\n"))))
        finally:
            self._q.put(("done", proc.wait()))

    def _pump(self):
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "line":
                    self._log(payload)
                else:
                    self._finish(payload)
        except queue.Empty:
            pass
        self.root.after(80, self._pump)

    def _tick(self):
        if not self.busy:
            return
        self.status.configure(
            text="%s… %.0fs" % (self.task, time.monotonic() - self.started))
        self.root.after(500, self._tick)

    def _finish(self, rc):
        self._log("（进程结束，退出码 %s）" % rc)
        if rc != 0:
            self._log("  排查：日志里第一条 error 就是原因；"
                      "完整输出见“打开启动器日志”。")
        self._log("")
        self.busy = False
        self.proc = None
        if self._file:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None
        self._set_buttons()
        then = self.then
        self.then = None
        if rc == 0 and then:
            self.status.configure(text="就绪")
            then()
        else:
            self.status.configure(
                text="%s（退出码 %s）" % ("完成" if rc == 0 else "失败", rc))

    # ---- 动作 ----------------------------------------------------------
    def on_build(self, then_run=False):
        if self.busy:
            return
        key = self._platform_key()
        bits = self._bits()
        cmd = gui_build_cmd(key, bits)
        if cmd is None:
            self._log("找不到 make / mingw32-make，请先把它放进 PATH。")
            return

        def after():
            self._packed = (key, bits)
            if then_run:
                self.on_run()
            else:
                self.status.configure(text="打包完成")

        self._start(cmd, "打包 %s %s 位" % (TARGETS[key]["label"], bits), after)

    def on_run(self):
        if self.busy:
            return
        key = self._platform_key()
        bits = self._bits()
        if key == "x86":
            if not ISO.exists():
                self._log("haoos.iso 不存在：请先点“打包”。")
                return
            if self._packed != (key, bits):
                # One ISO file for both widths: booting it without packing in
                # this session may start whatever was last written there.
                self._log("提示：本次会话还没有打包 x86 %s 位，"
                          "将启动磁盘上现有的 haoos.iso；"
                          "若刚切换了位数，请先点“打包”。" % bits)
            if bits == "32":
                self._log("说明：32 位内核目前在文本 shell 运行——该架构的 "
                          "ring 3 上下文切换尚未实现，图形桌面（displayd）"
                          "只在 64 位镜像上可用。打包本身是完整的。")
            cmd = gui_run_cmd(key, bits, self.boot.get())
        else:
            kernel = gui_kernel_path(key)
            if not kernel.exists():
                self._log("找不到 %s：请先点“打包”。"
                          % kernel.relative_to(ROOT))
                return
            cmd = gui_run_cmd(key, bits, None)
            if not shutil.which(cmd[0]):
                self._log("找不到 %s，请先安装 QEMU 并加入 PATH。" % cmd[0])
                return
        self._start(cmd, "运行 %s %s 位" % (TARGETS[key]["label"], bits))

    def on_stop(self):
        proc = self.proc
        if not proc or proc.poll() is not None:
            return
        self._log("（正在停止，等价于关闭 QEMU 窗口…）")
        try:
            if os.name == "nt":
                # The build and the x86 run both have children (compiler,
                # qemu); kill the tree so no orphan keeps a port or the disk.
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                proc.terminate()
        except OSError as exc:
            self._log("停止失败：%s" % exc)

    def on_clear(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def on_open(self, path):
        path = Path(path)
        if not path.exists():
            self._log("日志还不存在：%s" % path)
            return
        try:
            if os.name == "nt":
                os.startfile(str(path))
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            self._log("打开日志失败：%s" % exc)

    def on_open_kernel(self):
        key = self._platform_key()
        if key == "x86":
            self.on_open(ROOT / gui_boot_log(self._bits()))
        else:
            self.on_open(gui_serial_log(key))


def launch_gui(args=None):
    """Open the graphical launcher (what --gui does)."""
    if tk is None:
        print("无法启动图形界面：当前 Python 没有 tkinter。\n"
              "请安装带 Tk 的 Python，或继续使用命令行参数。")
        return 1
    root = tk.Tk()
    seed = getattr(args, "arch", "64") if args is not None else "64"
    LauncherGui(root, seed)
    root.mainloop()
    return 0


def main():
    global BOOT_LOG, BOOT_LOG_REL

    # keep progress visible even when stdout is a pipe (piped/redirected runs)
    sys.stdout.reconfigure(line_buffering=True)

    parser = argparse.ArgumentParser(
        description="编译并启动 HaoOS 3.0",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="例如：python start.py            # 编译 + 启动 + 自动进桌面\n"
               "      python start.py --shell    # 停在文本 shell",
    )
    parser.add_argument("--no-build", action="store_true", help="跳过编译")
    parser.add_argument("--gui", action="store_true",
                        help="打开图形启动器：选择平台（x86 / ARM / RISC-V）与位数，"
                             "打包并运行；构建与 QEMU 输出实时显示，"
                             "同时写入 build/launcher_gui.log")
    parser.add_argument("--bios", action="store_true",
                        help="走传统 BIOS：SeaBIOS -> HaoBoot BIOS 引导器 -> 内核，"
                             "不经过 UEFI")
    parser.add_argument("--arch", choices=("32", "64"), default="64",
                        help="内核架构：64（x86-64 长模式，默认）或 32（i686）；"
                             "只对 --bios 有效，UEFI 链是 x86-64 的")
    parser.add_argument("--shell", action="store_true",
                        help="停在文本 shell，不自动进入图形桌面")
    parser.add_argument("--disk-boot", action="store_true",
                        help="只从已安装的内部磁盘启动，不挂载 ISO；"
                             "用于验证移除安装介质后的直接磁盘引导"
                             "（UEFI 走 FAT 上的 BOOTX64.EFI，"
                             "BIOS 走 MBR + stage2 的 FAT32 读取；"
                             "默认不启动 WiFi AP 模拟器，需要时显式加 --wifi lab）")
    parser.add_argument("--no-net", dest="net", action="store_false",
                        help="不挂网卡")
    parser.add_argument("--nic", choices=("e1000", "e1000e", "rtl8139"),
                        default="e1000",
                        help="主网卡型号：e1000（默认，Intel 82540EM）、"
                             "e1000e（Intel 82574L，验证 e1000e 分支与双队列/RSS）"
                             "或 rtl8139（Realtek 8139，用来验证螃蟹网卡驱动；"
                             "8168/8169 需要真实硬件，QEMU 不模拟）")
    parser.add_argument("--ram", type=int, default=1024,
                        help="内存 MB（默认 1024）。浏览器引擎在 ring 3 里给"
                             "页面留 96 MB 地址空间，512 MB 的机器放不下它的"
                             "堆，固定宽度的门户页（4399）会加载到一半就 OOM")
    parser.add_argument("--smp", type=int, default=1,
                        help="CPU 核心数（默认 1）。内核最多认 64 个（MAX_CPUS），"
                             "启动时 [26/34] 会报出实际上线的核数")
    parser.add_argument("--numa", type=int, default=0,
                        help="NUMA 节点数（默认 0 = 不模拟）。大于 1 时把 --smp 的核与"
                             "--ram 的内存均分到各节点，QEMU 会生成 SRAT；内核据此报告"
                             "NUMA 拓扑，并在放置任务时优先同节点")
    parser.add_argument("--battery", type=str, default="host",
                        help="任务栏电池读数：host（默认，读本机真实电量）、"
                             "none（不显示）、或数字如 85（模拟曲线，供没有电池的机器用）")
    parser.add_argument("--battery-step", type=int, default=3,
                        help="模拟曲线每多少秒变化 1%%（默认 3，仅模拟模式有效）")
    # Internal: the port QEMU listens on for the battery feed. Chosen at
    # startup (first free one), not something a caller sets by hand.
    parser.add_argument("--battery-port", type=int, default=4556,
                        help=argparse.SUPPRESS)
    parser.add_argument("--bluetooth", type=str, default="host",
                        help="蓝牙控制器：host（默认，把宿主机已知的蓝牙设备"
                             "作为附近设备上报）或 none（不提供控制器）")
    parser.add_argument("--bluetooth-port", type=int, default=4558,
                        help=argparse.SUPPRESS)
    parser.add_argument("--wifi", type=str, default="lab",
                        help="无线接入点：lab（默认，在宿主机起一个本地 AP 模拟器"
                             "tools/wifi_ap_sim.py，guest 的 WiFi 扫描/连接才有对端）"
                             "或 none（不提供，设置里扫不到任何网络）")
    parser.add_argument("--wifi-ssid", type=str, default="haos-lab",
                        help="AP 模拟器的 SSID（默认 haos-lab）")
    parser.add_argument("--wifi-psk", type=str, default="haosos123",
                        help="AP 模拟器的 WPA2 口令（默认 haosos123；在设置里连接"
                             "该网络时输入，至少 8 位）")
    parser.add_argument("--wifi-apple", action="store_true",
                        help="把 AP 模拟器做成 Apple 设备：BSSID 使用苹果 OUI，"
                             "guest 的 WiFi 列表会把它标为 Apple（AirPort / "
                             "iPhone 热点）")
    parser.add_argument("--wifi-group-ms", type=int, default=0, metavar="MS",
                        help="AP 连接建立后每隔 MS 毫秒发一个 GTK 组播帧，"
                             "用于验证 Bonjour 一类组播（默认 0 不发）")
    parser.add_argument("--wifi-port", type=int, default=4557,
                        help=argparse.SUPPRESS)
    parser.add_argument("--bt-send", action="append", default=None, metavar="PATH",
                        help="蓝牙：等 guest 在蓝牙窗口点“接收”后，把这个文件推送给 "
                             "guest（Object Push）。可重复指定，也可给一个目录"
                             "（取目录里的文件）；它们在同一次会话里依次发完。"
                             "guest 收到的文件写在 guest 桌面的 Bluetooth 文件夹里")
    parser.add_argument("--bt-recv-dir", default=None, metavar="DIR",
                        help="蓝牙：guest 通过蓝牙发来的文件保存目录"
                             "（默认：本机桌面；没有桌面则退回 build/bt_received）")
    parser.add_argument("--bt-phone", action="append", default=None, metavar="NAME",
                        help="蓝牙：把一个模拟手机加进扫描结果（可重复；Class of "
                             "Device 标为手机，guest 的蓝牙窗口显示为“手机”）。"
                             "可写 NAME=AA:BB:CC:DD:EE:FF 指定地址，默认自动分配")
    parser.add_argument("--airdrop-device", action="append", default=None, metavar="NAME",
                        help="隔空投送：把一个模拟 Apple 设备加进扫描结果（可重复；"
                             "地址用苹果 OUI，guest 的内核才会把它标为 Apple，"
                             "并在“隔空投送”模式下允许选择它）。可写 "
                             "NAME=AA:BB:CC:DD:EE:FF 指定地址")
    parser.add_argument("--airdrop-send", action="append", default=None, metavar="PATH",
                        help="隔空投送：等 guest 在“隔空投送”里点“接收”后，把这个"
                             "文件投送给 guest（可重复，也可给一个目录）；guest "
                             "收到的文件写在 guest 桌面的 AirDrop 文件夹里")
    parser.add_argument("--airdrop-dir", default=None, metavar="DIR",
                        help="隔空投送：guest 投送过来的文件保存目录"
                             "（默认：本机桌面/AirDrop；没有桌面则退回 "
                             "build/airdrop_received）")
    parser.add_argument("--vpn", action="store_true",
                        help="起 VPN 隧道服务端：在宿主机 127.0.0.1 上监听，"
                             "guest 的内核 VPN 客户端连到 10.0.2.2:<port> "
                             "即打到它（IP over UDP，可用 ping 验证双向）")
    parser.add_argument("--vpn-port", type=int, default=51820,
                        help="VPN 隧道端口（默认 51820，与内核 VPN_DEFAULT_PORT 一致）")
    parser.add_argument("--vpn-key", default=None,
                        help="VPN 口令：给出后即可解密 guest 的 AES-256-GCM 帧"
                             "（密钥 = SHA-256(口令)）")
    parser.add_argument("--vpn-encrypt", action="store_true",
                        help="接受/解密加密数据帧（需配合 --vpn-key；缺库或缺口令时只支持明文）")
    parser.add_argument("--display", type=str, default=None,
                        help="QEMU -display 参数，如 none / gtk / sdl")
    parser.add_argument("--vga", type=str, default="std",
                        choices=["std", "vmware", "virtio", "qxl", "cirrus", "none"],
                        help="显卡型号（默认 std）。vmware 会挂 VMware SVGA II，"
                             "内核的 2D 引擎驱动可对它做硬件加速（填充/拷贝）")
    parser.add_argument("--monitors", type=int, default=1,
                        help="显示器数量（1 或 2）。2 会额外挂一个 bochs-display，"
                             "内核把它作为扩展屏（桌面向右延伸）；GTK 里可用 "
                             "View / Detach tab 把两个画面并排看")
    parser.add_argument("--usb-kbd", action="store_true",
                        help="给虚拟机挂一个 USB 键盘（内核的第二个键盘驱动就是为"
                             "这种机器写的：键从 USB 来，PS/2 口是空的）")
    parser.add_argument("--usb-mouse", action="store_true",
                        help="给虚拟机挂一个 USB 鼠标（相对报文的 boot 鼠标，"
                             "可驱动；USB 数位板的绝对报文仍不支持）")
    parser.add_argument("--usb3", action="store_true",
                        help="用 qemu-xhci（USB 3.0）当控制器，并关掉机器自带的 "
                             "UHCI/EHCI 伴生控制器：验证内核的 xHCI 驱动。"
                             "常与 --usb-kbd / --usb-mouse 一起用")
    parser.add_argument("--monitor-port", type=int, default=45678,
                        help="QEMU monitor 端口（默认 45678）")
    parser.add_argument("--accel", choices=("auto", "whpx", "tcg"), default="auto",
                        help="虚拟机加速：auto 用 TCG（实测引导最快）；"
                             "whpx 交给 Windows 硬件虚拟化（guest 内 CPU 密集任务更快，"
                             "但引导阶段端口 I/O 变成 VM exit，BIOS 链会极慢）；"
                             "tcg 强制软件模拟")
    parser.add_argument("--qmp-port", type=int, default=0,
                        help="可选 QMP 端口（验证脚本用；默认关闭）")
    parser.add_argument("--boot-log", default=BOOT_LOG_REL,
                        help="内核串口日志路径（默认 build/qemu_boot.log）；"
                             "脚本化运行可指向私有文件，避免与另一台虚拟机争用")
    parser.add_argument("--serial-tcp", type=int, default=0, metavar="PORT",
                        help="内核串口改走 127.0.0.1:PORT 的 TCP，并由启动器实时转写到"
                             " --boot-log；脚本可在 guest 运行时读到最新日志"
                             "（默认 0 = QEMU 直接写文件，Windows 下会滞后）")
    parser.add_argument("--disk", default=str(DATA_DISK.relative_to(ROOT)),
                        help="持久化数据盘镜像路径（默认 build/haoos_disk.img）；"
                             "首次开机内核自动格式化为 FAT32 并挂到 /disk")
    parser.add_argument("--disk-size", type=int, default=512,
                        help="数据盘容量 MB（默认 512，仅在镜像不存在时使用）")
    parser.add_argument("--disk-fresh", action="store_true",
                        help="重建数据盘镜像（丢弃其中已有文件；仅用于首次格式化验证）")
    parser.add_argument("--no-disk", action="store_true",
                        help="不挂数据盘，回到纯内存运行（/disk 退化为 tmpfs 目录）")
    args = parser.parse_args()

    # No arguments means "open the launcher": the picker is the default start,
    # and any flag keeps the command line path. A Python without tkinter falls
    # back to the CLI so a bare run still builds instead of doing nothing.
    if args.gui or (len(sys.argv) == 1 and tk is not None):
        return launch_gui(args)

    # The boot log is how a scripted run watches the machine come up, so it
    # has to be wayable: two machines pointed at one path truncate each
    # other's output and both become unreadable.
    BOOT_LOG_REL = args.boot_log
    BOOT_LOG = Path(args.boot_log)
    if not BOOT_LOG.is_absolute():
        BOOT_LOG = ROOT / BOOT_LOG

    if args.disk_boot:
        if args.no_disk:
            print("--disk-boot 需要一块已安装的磁盘，不能和 --no-disk 一起用")
            return 1
        if args.disk_fresh:
            print("--disk-boot 不能和 --disk-fresh 一起用：那会把要启动的系统清空")
            return 1
        # The simulated WLAN is an rtl8139 on a raw socket netdev. Its UEFI
        # driver shares boot services with the firmware's FAT read, and a
        # disk boot with it attached can stall inside that read on this QEMU
        # build; the wired e1000 and the Bluetooth feed do not. Keep the
        # default disk boot reliable, and leave --wifi lab as an explicit
        # opt-in for the simulation.
        if not any(a == "--wifi" or a.startswith("--wifi=") for a in sys.argv):
            args.wifi = "none"

    # Both paths boot the ISO; they differ only in which firmware starts it,
    # so what runs is always the chain the disc actually ships.
    if args.arch != "64" and not args.bios:
        print("UEFI 引导链是 x86-64 的（引导器是 PE32+ 映像）：32 位内核请用 --bios")
        return 1

    if not args.disk_boot and not args.no_build and \
            not build_iso(args.arch if args.bios else "64"):
        return 1

    qemu = QEMU_BIN

    if not shutil.which(qemu):
        print(f"找不到 {qemu}，请先安装 QEMU 并加入 PATH")
        return 1

    if not args.disk_boot and not ISO.exists():
        print(f"{ISO.name} 不存在：请先打包（去掉 --no-build）")
        return 1

    # The data disk has to exist (or be deliberately absent) before the command
    # line is built, and its resolved path is what qemu is handed. A disk boot
    # never creates one: a fresh blank image has nothing to boot, and silently
    # making one would replace the click with a firmware error.
    if args.disk_boot:
        p = Path(args.disk)
        if not p.is_absolute():
            p = ROOT / p
        if not p.exists():
            print(f"找不到已安装的数据盘 {args.disk}；"
                  f"先运行 python start.py 完成一次安装")
            return 1
        args.disk = str(p)
    else:
        disk_path = prepare_data_disk(args)
        if disk_path is not None:
            args.disk = str(disk_path)

    # The monitor carries the keystrokes, and the two hostfwd ports are how
    # this machine reaches the guest's sshd and its 9090 listener. All three
    # are exclusive to one session, and qemu only says "Failed to find an
    # available port" (or a failed forwarding rule) after it has already
    # started working - so check them here, where the cause can be named.
    # In practice a busy one means another session was left running, and
    # that session is also holding the data disk.
    fixed_ports = [(args.monitor_port, "monitor")]
    if getattr(args, "serial_tcp", 0):
        fixed_ports.append((args.serial_tcp, "串口 TCP"))
    if args.net:
        fixed_ports += [(2222, "SSH 转发"), (9090, "9090 反向转发")]
    for port, what in fixed_ports:
        if port_in_use(port):
            print(f"  127.0.0.1:{port}（{what}）已被占用：多半是另一个 "
                  f"QEMU 会话还在运行。\n"
                  f"  先关掉它再启动；只是 monitor 端口被别的程序占了，"
                  f"可以用 --monitor-port 换一个。")
            return 1

    # The WiFi AP simulator listens, and QEMU's second NIC connects out to
    # it, so it has to be up before the machine starts - and its port has to
    # be known before the command line is built. A failed start leaves the
    # NIC unattached, which is the empty-scan symptom this wiring exists to
    # fix, so it is reported plainly rather than silently skipped.
    ap = None
    wifi_pref = args.wifi_port
    args.wifi_port = 0
    if args.net and args.wifi != "none":
        # The WiFi picker runs first, so it is told which numbers the other
        # channels are going to ask for; the ones handed out here are then
        # remembered for theirs.
        wifi_port = pick_socket_port(wifi_pref, avoid=reserved_ports(args))
        ap = WifiAccessPoint(wifi_port, args.wifi_ssid, args.wifi_psk,
                             apple=args.wifi_apple,
                             group_ms=args.wifi_group_ms)
        if ap.start():
            args.wifi_port = wifi_port
        else:
            print(f"  无线接入点模拟器未能在 127.0.0.1:{wifi_port} 上监听"
                  f"（缺 pycryptodome？见 {ap.log_path.relative_to(ROOT)}）"
                  f"\n   —— 本次 WiFi 扫描将没有可用网络")
            ap.stop()
            ap = None

    # The accelerator is part of the CPU line, so it has to be decided before
    # the command is built.
    args.qemu = qemu
    args.accel_eff = resolve_accel(args)

    if args.bios:
        cmd = qemu_command_bios(qemu, args)
    else:
        if not Path(OVMF_CODE).exists():
            print(f"找不到 OVMF 固件：{OVMF_CODE}\n"
                  f"（它随 QEMU 一起安装，通常在 QEMU 的 share 目录里）")
            return 1
        if not OVMF_VARS.exists():
            print(f"找不到可写的 UEFI 变量存储：{OVMF_VARS.relative_to(ROOT)}")
            return 1
        cmd = qemu_command_uefi(qemu, args)

    # a stale log would make the readiness checks fire on old lines
    try:
        BOOT_LOG.unlink(missing_ok=True)
    except PermissionError:
        # Windows: qemu holds the serial log open for the life of the
        # session, so a log we cannot delete means another machine is still
        # running on it. Two writers on one path is exactly the case the
        # --boot-log flag exists for.
        print(f"无法清空 {BOOT_LOG_REL}：它正被另一个进程占用。\n"
              f"（多半是另一个 QEMU 会话还在运行；关掉它，"
              f"或用 --boot-log 指定别的日志文件）")
        return 1

    # Both feeds own the ports QEMU will listen on, so settle those
    # before the command line is built.
    feed = None
    if args.battery and args.battery.lower() != "none":
        args.battery_port = pick_socket_port(
            args.battery_port, avoid=reserved_ports(args, args.battery_port))
        feed = BatteryFeed(args.battery_port, args.battery, args.battery_step)

    controller = None
    if args.bluetooth and args.bluetooth.lower() != "none":
        args.bluetooth_port = pick_socket_port(
            args.bluetooth_port, avoid=reserved_ports(args, args.bluetooth_port))
        devices = host_bluetooth_devices() + bt_phone_devices(args.bt_phone) \
            + bt_airdrop_devices(args.airdrop_device)
        controller = BluetoothController(args.bluetooth_port,
                                         devices,
                                         send_files=args.bt_send,
                                         recv_dir=args.bt_recv_dir,
                                         airdrop_send=args.airdrop_send,
                                         airdrop_dir=args.airdrop_dir)

    # The VPN server binds its own UDP port; the guest reaches it through
    # QEMU's user NAT as 10.0.2.2, so it only needs the network up. It is
    # constructed here and started alongside the other peer threads below.
    vpn = None
    if args.net and args.vpn:
        vpn = VpnServer(args.vpn_port, args.vpn_key, args.vpn_encrypt)

    print("== 启动 QEMU ==")
    print("  " + " ".join(cmd))
    if args.accel_eff == "whpx":
        print("  加速：WHPX（guest 原生执行；引导阶段的端口 I/O 会变慢）")
        if args.bios:
            print("        注意：BIOS 链在 WHPX 下读盘极慢（int13 PIO 每次都是 VM exit），"
                  "实测 250s 以上，请改用 --accel tcg")
    else:
        print("  加速：TCG 软件模拟（引导最快的选择；guest 内跑 CPU 密集任务时"
              "可用 --accel whpx 换原生执行）")

    # The reader starts first and retries until QEMU's serial port listens,
    # so firmware output is not lost to the race.
    if getattr(args, "serial_tcp", 0):
        start_serial_mirror(args.serial_tcp, BOOT_LOG)

    proc = subprocess.Popen(cmd, cwd=str(ROOT))
    # The launch's own clock starts here: everything qemu does from now on is
    # boot time the user waits for, firmware included.
    t_qemu = time.monotonic()
    boot_journal = {LOADER_BANNER: None, KERNEL_BANNER: None}

    if feed:
        feed.start()
        if feed.host:
            print("  电池读数：来自本机（宿主机）的真实电池")
        else:
            print(f"  电池曲线：{feed.percent}% 起步，每 {feed.step} 秒变化 1%")

    if controller:
        controller.start()
        print(f"  蓝牙控制器：宿主机已知 {len(controller.devices)} 个蓝牙设备，"
              f"扫描时上报（控制器地址 {controller.adapter}）")
        print(f"  蓝牙文件互传：guest 发来的文件保存到 {controller._recv_dir}")
        if controller._send_total:
            first = controller._send_queue[0][0] if controller._send_queue else "—"
            print(f"  蓝牙：guest 点“接收”后在一次会话里推送 "
                  f"{controller._send_total} 个文件（{first} 起）")
        else:
            print("  蓝牙：本机没有要推给 guest 的文件；guest 点“接收”会收不到东西"
                  "——用 --bt-send 文件（可重复）指定")
        print(f"  隔空投送：guest 投送来的文件保存到 {controller._ad_dir}")
        if controller._ad_send_total:
            first = controller._ad_send_queue[0][0] if controller._ad_send_queue else "—"
            print(f"  隔空投送：guest 点“接收”后投送 "
                  f"{controller._ad_send_total} 个文件（{first} 起）")
        if not args.airdrop_device:
            print("  隔空投送：本机没有模拟 Apple 设备；guest 的列表里不会有可投送"
                  "的对象——用 --airdrop-device 名字 添加")

    if vpn:
        vpn.start()
        note = ""
        if vpn._key:
            note = ("，加密开启" if vpn.encrypt
                    else "，有口令但未加 --vpn-encrypt（仅明文）")
        elif vpn.encrypt:
            note = "，已要求加密但没有 --vpn-key（加密帧会被丢弃）"
        print(f"  VPN: tunnel server on 127.0.0.1:{vpn.port}"
              f"  (guest connects to 10.0.2.2:{vpn.port}){note}")

    if args.wifi_port:
        print(f"  无线接入点：SSID \"{args.wifi_ssid}\"，"
              f"设置里连接该网络时输入口令 \"{args.wifi_psk}\""
              + ("（Apple BSSID）" if args.wifi_apple else ""))

    try:
        if not args.shell:
            print("\n等待内核启动到 shell…")
            if not wait_for_boot(args.monitor_port, proc, boot_journal,
                                 BOOT_TIMEOUT):
                if proc.poll() is not None:
                    print(f"  QEMU 以 exit {proc.returncode} 退出了，内核没有起来"
                          f"（上面那行 qemu-system 的报错就是原因）")
                else:
                    print("  超时未看到 shell 提示符，请在 QEMU 窗口里手动输入 gui")
            else:
                t_shell = time.monotonic()
                if enter_desktop(args.monitor_port):
                    if INSTALLER_STARTED:
                        print("  首次启动：安装程序已启动，请在 QEMU 窗口中完成安装流程。")
                    else:
                        print("  已进入图形桌面")
                else:
                    print("  未能自动进入桌面，请在 QEMU 窗口里手动输入 gui")
                print_boot_report(t_qemu, boot_journal, t_shell,
                                  time.monotonic())

        print(f"\n（内核日志：{BOOT_LOG_REL}，monitor：127.0.0.1:{args.monitor_port}）")
        print("关闭 QEMU 窗口或按 Ctrl+C 结束。\n")
        proc.wait()
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，关闭 QEMU…")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    finally:
        if feed:
            feed.stop()
        if controller:
            controller.stop()
        if vpn:
            vpn.stop()
        if ap:
            ap.stop()
        if proc.poll() is None:
            proc.terminate()
        print("HaoOS 会话结束。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
# ⁠​⁠‌​​​​​​​​​​​​​​​​​​​​​​​​​​‌‌​‌​​​‌‌​‌​​​​‌‌​​​​‌​‌‌​‌‌‌‌​‌‌​‌‌‌‌​‌‌‌​​‌‌​‌‌‌‌‌​​​‌‌​‌​​​​‌‌​​​​‌​‌‌​‌‌‌‌​‌‌​‌‌‌‌​‌‌‌​​‌‌​​‌​‌‌​‌​‌‌‌​‌‌‌​‌‌​‌‌​‌​​‌​‌‌‌‌​​‌‌​​​‌​‌‌‌‌‌​​​‌‌​‌​​​​‌‌​​​​‌​‌‌​‌‌‌‌​‌‌​‌‌‌‌​‌‌‌​​‌‌​​‌​‌‌​‌​​‌‌​​‌‌​​‌​‌‌‌​​​‌‌​​​​​‌‌‌‌‌​​​‌‌‌​​‌‌​‌‌‌​‌​​​‌‌​​​​‌​‌‌‌​​‌​​‌‌‌​‌​​​​‌​‌‌‌​​‌‌‌​​​​​‌‌‌‌​​‌​‌‌‌‌‌​​​‌‌​​​​‌​​‌‌​​​​​​‌‌‌​​‌​​‌‌​‌‌​​‌‌​​​‌​​​‌‌​‌​​​​‌‌​​​‌​​‌‌​​​​​​‌‌​​‌‌​​‌‌​​​‌​​‌‌​‌‌‌​‌‌​​​‌​​‌‌​​​​‌​​‌‌​​​​​‌‌​​​​‌​‌‌​​‌​​​​​‌​​‌‌​‌​‌‌​​​‌​‌​​​‌​​‌‌​‌‌​​​‌‌​‌​​​​‌‌‌‌​​‌​​​‌​‌‌​​‌‌‌​​​‌⁠​⁠​
