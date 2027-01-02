#!/usr/bin/env python3
"""base-builder/build.py - single-process builder, driving QEMU directly.

Replaces build.sh + vbox.sh + vbox.py. Self-contained: everything the previous
vbox.py exposed as a CLI subcommand is now a module-level function in this
file, and the build pipeline (formerly build.sh) is main() below.

Hooks live in hooks/<name>.py and are run via exec() in this module's
namespace, so they can call any of the VM-abstraction functions directly
(string, enter, waitForText, ...). This mirrors the old `. hooks/<name>.sh`
source semantics.

Key win: every step runs in this one Python process, so the console daemon
that used to need a detached subprocess (so it could survive across many short
`python3 vbox.py xxx` CLI calls) is now just a thread inside ConsoleSession.
No fork; no IPC; no shim.

Usage: python3 build.py conf/<name>.conf
"""

import base64
import concurrent.futures
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import platform
import urllib.error
import urllib.request
import zipfile

HOME = os.path.expanduser("~")
HOST_ARCH = platform.machine()
SLIRP_PREFIX = "192.168.122."
DEVNULL = subprocess.DEVNULL


# ============================================================================
# (A) Small helpers
# ============================================================================

def env(name, default=""):
    v = os.environ.get(name)
    return v if v is not None else default


def is_linux():
    return platform.system() == "Linux"


def is_darwin():
    return platform.system() == "Darwin"


def log(msg):
    sys.stdout.write(str(msg) + "\n")
    sys.stdout.flush()


def run(cmd, **kw):
    """Run a command list; never raises on non-zero. Returns CompletedProcess."""
    return subprocess.run(cmd, **kw)


def sh(cmdstr):
    """Run a shell command string; returns exit code."""
    return subprocess.call(cmdstr, shell=True)


def must_run(cmd, what=None):
    """run() a command list but ABORT the build (clear FATAL + exit 1) on a
    non-zero exit, instead of silently continuing on a half-done/corrupt result.
    Use for irrecoverable pipeline steps (decompress, image convert, export)."""
    cp = subprocess.run(cmd)
    if cp.returncode != 0:
        log("FATAL: %s (exit %d): %s" % (
            what or "command failed", cp.returncode, " ".join(str(c) for c in cmd)))
        sys.exit(1)
    return cp


def must_sh(cmdstr, what=None):
    """sh() that ABORTS the build (FATAL + exit 1) on a non-zero exit."""
    rc = subprocess.call(cmdstr, shell=True)
    if rc != 0:
        log("FATAL: %s (exit %d): %s" % (what or "command failed", rc, cmdstr))
        sys.exit(1)
    return 0


def _run_quiet(cmd, **kw):
    """Run a noisy command (apt/brew/pip/etc.) silently; on non-zero exit dump
    the captured output so failures are still debuggable."""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        log("FAILED (rc=%d): %s" % (r.returncode, " ".join(map(str, cmd))))
        if r.stdout: log(r.stdout)
        if r.stderr: log(r.stderr)
    return r


def _sh_quiet(cmdstr):
    """Shell-string variant of _run_quiet."""
    r = subprocess.run(cmdstr, shell=True, capture_output=True, text=True)
    if r.returncode != 0:
        log("FAILED (rc=%d): %s" % (r.returncode, cmdstr))
        if r.stdout: log(r.stdout)
        if r.stderr: log(r.stderr)
    return r.returncode


def _run_loud(cmd, **kw):
    """Like _run_quiet, but echo the command and let whatever it prints stream
    straight to our stdout/stderr instead of capturing it. setup() uses this
    (via a local alias) so each host-dependency step is announced in the log
    as it starts -- a slow or hung install is then obvious from which command
    was echoed last, instead of the whole phase sitting silent."""
    log("setup: + " + " ".join(map(str, cmd)))
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        log("FAILED (rc=%d): %s" % (r.returncode, " ".join(map(str, cmd))))
    return r


def _sh_loud(cmdstr):
    """Shell-string variant of _run_loud (output streams live)."""
    log("setup: + " + cmdstr)
    rc = subprocess.call(cmdstr, shell=True)
    if rc != 0:
        log("FAILED (rc=%d): %s" % (rc, cmdstr))
    return rc


# Most build-GENERATED files -- state (pid/ports/cmdline), logs, the working
# qcow2, download intermediates, and the final release artifacts
# (<output>.qcow2.zst + sidecars) -- live under WORKDIR so the builder repo
# root stays clean. INPUTS (conf/, hooks/, files/, .github/, the conf's VM_*
# paths) stay at the repo root and are read from there; they are never routed
# through wf(). The CI upload step (base-builder/.github/tpl/build.tpl.yml)
# picks the release artifacts up from this same WORKDIR -- keep the two in
# lock-step.
# EXCEPTION: the web-console files (index.html / screen.png / screen.txt /
# _screenText.txt / _stopvnc.txt) stay at the repo root, because the same
# http.server that publishes them ALSO serves guests their INPUT files during
# install (e.g. ghostbsd fetches conf/pcinstall.cfg from it). Serving WORKDIR
# would 404 those repo-root inputs, so the console files live alongside them.
WORKDIR = "build"


def wf(name):
    """Path of a build-generated file, kept under WORKDIR."""
    return os.path.join(WORKDIR, name)


def state(osname, suffix):
    return wf("%s.%s" % (osname, suffix))


def read_state(osname, suffix, default=""):
    try:
        with open(state(osname, suffix)) as f:
            return f.read().strip()
    except OSError:
        return default


def write_state(osname, suffix, value):
    with open(state(osname, suffix), "w") as f:
        f.write(str(value))


def read_pid(osname):
    try:
        return int(read_state(osname, "pid"))
    except ValueError:
        return 0


def pid_alive(pid):
    """True iff `pid` is a live process (NOT a zombie). `os.kill(pid, 0)`
    alone returns success for zombies (the PID stays in the table until its
    parent waits on it), which would make isRunning() insist a crashed/
    exited QEMU is still up and _wait_vm_down() loop forever. Reap our own
    zombie child if we can, then re-check via /proc/<pid>/status which
    exposes the actual state (R/S/D/Z/...)."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False  # PID doesn't exist at all
    # Reap if this is our own zombie child (no-op otherwise).
    try:
        gone, _status = os.waitpid(pid, os.WNOHANG)
        if gone:
            return False
    except OSError:
        pass  # not our child or already reaped
    # Linux /proc/<pid>/status -- State is Z (zombie), X (dead), or a live state.
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("State:"):
                    parts = line.split()
                    state = parts[1] if len(parts) > 1 else ""
                    return state not in ("Z", "X")
    except OSError:
        pass
    return True


def free_port(start, end):
    for p in range(start, end + 1):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    return 0


def vnc_server():
    """vncdotool '-s' target for this VM's VNC port. build_qemu_args picks a
    free 5900-5999 port per VM (write_state 'vncport') and binds QEMU's VNC
    display to it; we fall back to 5900 (display :0) when it isn't allocated
    yet. Pointing every vncdotool call at the right port lets several
    builders run on one host without colliding on the default VNC port."""
    osname = env("VM_OS_NAME")
    port = (read_state(osname, "vncport") if osname else "") or "5900"
    return ["-s", "127.0.0.1::%s" % port]


def tail_file(path, n):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


# ============================================================================
# (B) QEMU HMP monitor over TCP (was vbox.py:qmon)
# ============================================================================

def qmon(command, timeout=2.0):
    """Send one HMP command, return reply text or None. Ported from
    anyvm.py:_qmon_send. Never send 'quit' -- it terminates QEMU; we close the
    socket from our side and the server,nowait monitor keeps listening."""
    osname = env("VM_OS_NAME")
    if not osname:
        return None
    port = read_state(osname, "monport")
    if not port:
        return None
    try:
        port = int(port)
    except ValueError:
        return None
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    except OSError:
        return None
    chunks = []
    try:
        s.settimeout(timeout)
        s.sendall((command + "\n").encode("utf-8"))
        while True:
            try:
                data = s.recv(4096)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
    finally:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        s.close()
    text = b"".join(chunks).decode("utf-8", "ignore")
    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text)
    return text.replace("\b", "").replace("\r", "")


# Pin slirp DHCP to a single address. The slirp built-in DHCP server hands
# out leases from `dhcpstart` up through .254; setting `dhcpstart=.254`
# leaves the guest exactly ONE address to take (.254 itself), so a fresh
# boot always gets the same IP regardless of any stale lease that might
# survive in the guest's /var. We then bake `-192.168.122.254:22` directly
# into every hostfwd entry instead of leaving the guest part blank
# (otherwise slirp forwards to the *first* address it saw, which can race
# with the guest's actual DHCP completion early in boot).
SLIRP_EXPECTED_GUEST_IP = SLIRP_PREFIX + "254"


def parse_usernet_ip(text):
    """Parse 'info usernet' output for the guest IP. Ported from
    anyvm.py:get_vm_ip_from_monitor (anyvm.py:3192-3222).

    Returns the slirp-net IP that originated the most outbound flows, or
    None if the usernet table has no outbound traffic from the guest yet
    (idle / not booted enough / headless arch with sleeping NIC)."""
    pat = re.compile(r'^\s*\w+\[[^\]]+\]\s+\d+\s+(\S+)\s+\d+\s+(\S+)\s+\d+', re.M)
    reserved = {0, 1, 2, 3, 255}
    cand = {}
    for m in pat.finditer(text):
        src, dst = m.group(1), m.group(2)
        if src.startswith(SLIRP_PREFIX) and not dst.startswith(SLIRP_PREFIX):
            try:
                last = int(src.rsplit(".", 1)[1])
            except ValueError:
                continue
            if last in reserved:
                continue
            cand[src] = cand.get(src, 0) + 1
    if cand:
        return max(cand.items(), key=lambda kv: kv[1])[0]
    return None


def parse_serial_log_ip(serial_path):
    """Detect the guest's DHCP-assigned IP by grepping the serial console log.
    Mirrors anyvm.py:get_vm_ip_from_serial (anyvm.py:3250-3283).

    Many BSDs print their lease on the console during boot (dhclient's
    "bound to <ip> -- renewal in ..."; rc.d/network's "inet <ip>"). This
    catches stale-lease cases on headless / -display none arches (riscv64,
    aarch64 console-build) where slirp's usernet table is still empty
    during boot-wait. Returns the most recent plausible IP or None."""
    if not serial_path or not os.path.exists(serial_path):
        return None
    try:
        with open(serial_path, "rb") as f:
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    reserved = {0, 1, 2, 3, 255}
    prefix_re = re.escape(SLIRP_PREFIX)
    found = None
    for m in re.finditer(r"(?:bound to|inet)\s+(" + prefix_re + r"\d+)", data):
        ip = m.group(1)
        try:
            last = int(ip.rsplit(".", 1)[1])
        except ValueError:
            continue
        if last in reserved:
            continue
        found = ip
    return found


def rewrite_hostfwd_target(host_port, new_guest_ip, guest_port=22,
                           host_addr="127.0.0.1", proto="tcp"):
    """Rebind one hostfwd entry to point at a new guest IP via the QEMU
    monitor. Mirrors anyvm.py:rewrite_hostfwd_target (anyvm.py:3224-3248).

    The QEMU monitor returns no body on success and "Error" / "could not" on
    failure. Returns True only if both remove + add land cleanly."""
    rem = qmon("hostfwd_remove %s:%s:%s" % (proto, host_addr, host_port)) or ""
    add = qmon("hostfwd_add %s:%s:%s-%s:%s" % (
        proto, host_addr, host_port, new_guest_ip, guest_port)) or ""
    rem_ok = "Error" not in rem and "not found" not in rem.lower()
    add_ok = "Error" not in add and "could not" not in add.lower()
    return rem_ok and add_ok


def detect_guest_ip(osname=None):
    """Return the guest's actual DHCP-assigned IP, trying multiple detection
    methods in order. Returns '' if nothing is found yet.

    1. `info usernet` via the QEMU monitor -- works once the guest makes any
       outbound TCP connection (the strongest signal once boot's underway).
    2. Serial console log -- catches the dhclient "bound to <ip>" line which
       appears before any outbound traffic. Critical for headless / console
       arches where the usernet table is empty during boot-wait.

    Mirrors the layered probe in anyvm.py:6105-6118."""
    if osname is None:
        osname = env("VM_OS_NAME")
    if not osname:
        return ""
    ip = parse_usernet_ip(qmon("info usernet") or "") or ""
    if ip:
        return ip
    ip = parse_serial_log_ip(serial_log(osname)) or ""
    return ip


# ============================================================================
# (C) QEMU command construction (was vbox.py:build_qemu_args)
# ============================================================================

def qemu_bin_name():
    a = env("VM_ARCH") or "x86_64"
    if a == "aarch64": return "qemu-system-aarch64"
    # 32-bit ARM: QEMU spells the binary "arm", not after the profile, so the
    # generic "qemu-system-" + arch fallback below would miss it.
    if a in ("armv7", "arm"): return "qemu-system-arm"
    if a == "riscv64": return "qemu-system-riscv64"
    if a == "sparc64": return "qemu-system-sparc64"
    if a == "s390x": return "qemu-system-s390x"
    # 32-bit PowerPC (NetBSD/macppc on the mac99 machine).
    if a == "powerpc": return "qemu-system-ppc"
    # QEMU ships powerpc64 (big-endian) and powerpc64le (little-endian) under
    # the same binary; the -M pseries machine + -cpu pickselect the mode.
    if a in ("powerpc64", "powerpc64le", "ppc64", "ppc64le"):
        return "qemu-system-ppc64"
    if a in ("x86_64", "amd64"): return "qemu-system-x86_64"
    return "qemu-system-" + a


def resolve_qemu_bin():
    # VM_QEMU_BIN lets a conf swap in a different QEMU build (extracted by
    # setup() from a VM_QEMU_TAR tarball committed in the builder repo).
    # Needed when the distro QEMU is too old for a guest: Ubuntu 26.04
    # riscv64 needs QEMU >= 9.1 (see the riscv64 -cpu comment below).
    # QEMU locates its datadir relative to the binary (<bindir>/../share/
    # qemu), so an extracted bin/ + share/qemu tree works from any path.
    if env("VM_QEMU_BIN"):
        return os.path.abspath(env("VM_QEMU_BIN"))
    n = qemu_bin_name()
    return shutil.which(n) or n


_qemu_versions = {}


def qemu_version(qemu_bin):
    """(major, minor) of a QEMU binary, read from `--version`, or None."""
    if qemu_bin not in _qemu_versions:
        ver = None
        try:
            out = subprocess.run([qemu_bin, "--version"], capture_output=True,
                                 text=True, timeout=30).stdout
            m = re.search(r"version (\d+)\.(\d+)", out)
            if m:
                ver = (int(m.group(1)), int(m.group(2)))
        except Exception:
            pass
        _qemu_versions[qemu_bin] = ver
    return _qemu_versions[qemu_bin]


# NetBSD releases whose kernel overflows its FPU save area when the guest
# sees Intel AMX state; see netbsd_amx_mask().
NETBSD_AMX_XSAVE_RELEASES = ("8.0", "8.1", "8.2", "9.0", "9.1", "9.2", "9.3",
                             "9.4", "10.0", "10.1")


def netbsd_amx_mask(osname, release):
    """Returns ",-amx-tile" to append to a KVM "-cpu host" string, or "".

    Same rule as anyvm.py's netbsd_amx_mask(): NetBSD before 9.5 / 10.2
    sizes its FPU save area from CPUID leaf 0xD ECX, which on an Intel AMX
    host includes the 8 KB TILEDATA area; the save area overflows the PCB
    and the kernel (installer included) panics while forking init. Fixed
    upstream by "PR 57661: limit extended CPU state save to supported
    features" (netbsd-9 pullup #1954, netbsd-10 #1118). "-amx-tile" drops
    only the AMX state from the guest's leaf 0xD (61 of 62 first-try boots
    on AMX GitHub runners, 0 of 8 without). The property exists since QEMU
    7.0; older QEMU rejects it and never exposes AMX state anyway, so it is
    skipped there and on an unknown version. Masking a feature the host
    lacks is a no-op. The version is probed only for affected releases.
    8.x sizes the area the same way (netbsd-8 identcpu.c reads leaf 0xD
    ECX) and was never fixed; its confs are shelved, listed from the source.
    """
    if osname != "netbsd" or release not in NETBSD_AMX_XSAVE_RELEASES:
        return ""
    ver = qemu_version(resolve_qemu_bin())
    if ver is None or ver < (7, 0):
        return ""
    return ",-amx-tile"


def hvf_supported():
    if not is_darwin():
        return False
    try:
        out = subprocess.check_output(["sysctl", "-n", "kern.hv_support"], stderr=DEVNULL)
        return out.strip() == b"1"
    except Exception:
        return False


def kvm_ok():
    return os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)


def host_nested_amd_with_avx512():
    """True if the host is an AMD CPU that exposes AVX512 AND is itself
    running under a hypervisor (nested virtualization). Mirrors
    anyvm.py:host_nested_amd_with_avx512 (same rationale): nested AMD-V --
    e.g. KVM inside WSL2 / Hyper-V -- mishandles the L2 guest's AVX512
    XSAVE state, so a guest whose glibc selects the AVX512 string/memory
    routines randomly SIGSEGVs. The x86 KVM branch drops just avx512f from
    -cpu host in that exact case; bare-metal hosts have no 'hypervisor'
    flag and keep full AVX512."""
    if platform.system() != "Linux":
        return False
    try:
        with open("/proc/cpuinfo") as f:
            info = f.read()
    except Exception:
        return False
    return ("AuthenticAMD" in info
            and "hypervisor" in info
            and "avx512f" in info)


def qemu_accel():
    # VM_ACCEL pins the accelerator (kvm / hvf / tcg) instead of the host-aware
    # pick below. Meant for debugging a guest that misbehaves under one
    # accelerator (libernt BSODs under nested AMD KVM in WSL2 while TCG and
    # WHPX boot it fine) -- set it in the environment for a local run, or in
    # a conf when a guest must never use hardware acceleration. An unknown
    # value is fatal rather than silently falling back.
    forced = env("VM_ACCEL")
    if forced:
        if forced not in ("kvm", "hvf", "tcg"):
            log("FATAL: VM_ACCEL=%s is not one of kvm, hvf, tcg" % forced)
            sys.exit(1)
        return forced
    a = env("VM_ARCH") or "x86_64"
    if a in ("riscv64", "s390x", "loongarch64", "powerpc", "alpha"):
        return "tcg"
    if a == "aarch64":
        if HOST_ARCH in ("aarch64", "arm64"):
            if kvm_ok(): return "kvm"
            if hvf_supported(): return "hvf"
        return "tcg"
    if a in ("powerpc64", "powerpc64le", "ppc64", "ppc64le"):
        # KVM-HV / KVM-PR is only available when the host is also ppc64
        # (POWER8/POWER9 bare metal). On amd64 runners we always fall back
        # to TCG; pseries + power9 runs acceptably in TCG.
        if HOST_ARCH in ("ppc64", "ppc64le", "powerpc64", "powerpc64le"):
            if kvm_ok(): return "kvm"
        return "tcg"
    if HOST_ARCH in ("x86_64", "amd64"):
        if kvm_ok(): return "kvm"
        if hvf_supported(): return "hvf"
    return "tcg"


# OpenBSD releases whose aarch64/amd64 install media drive e1000 reliably but
# not virtio. After 7.6 the OpenBSD aarch64 builds switched to virtio-net.
# Mirrors anyvm.py:OPENBSD_E1000_RELEASES (anyvm.py:110).
OPENBSD_E1000_RELEASES = {"7.3", "7.4", "7.5", "7.6"}


def netbsd_ctrl_vq_off(dev):
    """Withdraw the virtio-net control virtqueue for NetBSD guests.

    NetBSD's vioif(4) wedges FOREVER on a control-queue command whose
    completion it never sees. if_vioif.c waits like this:

        mutex_enter(&ctrlq->ctrlq_wait_lock);
        while (ctrlq->ctrlq_inuse != DONE)
                cv_wait(&ctrlq->ctrlq_wait, &ctrlq->ctrlq_wait_lock);

    -- a cv_wait with NO timeout and no retry, woken only by the vq interrupt.
    Miss that wakeup once and the interface is dead for the whole boot with
    the interface lock held: dhcpcd (promisc for BPF -> CTRL_RX_PROMISC) and
    mdnsd (multicast -> CTRL_MAC_TABLE_SET) sit in state D on wchan
    "ctrl_vq", everything that touches the network afterwards queues up
    behind them on "tstile", and even `ifconfig vioif0` never returns.

    The guest still boots and runs rc, which is what makes it so confusing:
    no DHCP lease, no address for the hostfwd to reach, zero guest-originated
    packets, and rc stops at whichever service touches the network first. For
    a BUILD that means _wait_ssh never connects -- it looks exactly like a
    slow or hung boot, gets a reroll, and eventually times out.

    Measured on netbsd 10.0-aarch64 v2.1.7 under QEMU 8.2.2 TCG: 14 hangs in
    34 boots (41%).

    vioif only compiles that path in when BOTH CTRL_VQ and CTRL_RX are
    negotiated:

        if ((features & VIRTIO_NET_F_CTRL_VQ) &&
            (features & VIRTIO_NET_F_CTRL_RX)) { sc->sc_has_ctrl = true; ...

    so withholding CTRL_VQ makes the wedge unreachable instead of merely
    rarer: 10/10 clean boots with the knob vs 3/10 hangs without it in the
    same interleaved run. Cost is only that the guest cannot program its RX
    filters, so the NIC runs PROMISC,ALLMULTI and receives everything -- on a
    private slirp segment that costs nothing. Verified working afterwards:
    DHCP lease, default route, DNS, scp both directions.

    Knobs that do NOT fix it, all measured -- do not "simplify" this into one
    of them: event_idx=off (7 green/5 hang, same as baseline) and
    -cpu cortex-a72 vs max (7/5 vs 6/6). -smp 1 makes it WORSE (7/10 hang).

    Mirrors the same decoration in anyvm.py; the two must stay in step, and
    the exported .qemu recipe inherits it because it is built from these args.
    """
    if (env("VM_OS_NAME") == "netbsd"
            and dev.startswith("virtio-net")
            and "ctrl_vq" not in dev):
        return dev + ",ctrl_vq=off"
    return dev


def net_card():
    """Network device for -device.

    Mirrors anyvm.py:5185-5214 exactly. An explicit VM_NIC in the conf
    (libvirt-style model name like `virtio` / `e1000`) wins; otherwise the
    default is arch-aware (aarch64 -> virtio, else e1000), with per-OS
    overrides for guests whose installed kernel only ships the other driver:

      * openbsd 7.3..7.6  -> e1000  (older arm64 kernels lack vio(4))
      * openbsd >=7.7     -> virtio-net-pci
      * dragonflybsd != 6.4.0 -> virtio-net-pci
      * riscv64           -> virtio-net-pci  (RISC-V virt has no e1000 PCI BAR)
      * loongarch64       -> virtio-net-pci  (loongarch virt is a virtio machine)
      * netbsd aarch64    -> virtio-net-pci  (evbarm GENERIC has vioif, not wm)
      * freebsd           -> virtio-net-pci  (cloud images: vtnet0 baked in)
      * ubuntu            -> virtio-net-pci  (cloud-init/netplan pinned to virtio)
      * s390x             -> virtio-net-ccw  (s390-ccw-virtio has a CCW bus,
                             not PCI; `virtio` in a conf maps to -ccw too)
    """
    arch = env("VM_ARCH") or "x86_64"
    n = env("VM_NIC")
    if n:
        if n in ("virtio", "virtio-net"):
            return netbsd_ctrl_vq_off(
                "virtio-net-ccw" if arch == "s390x" else "virtio-net-pci")
        return netbsd_ctrl_vq_off(n)

    osname = env("VM_OS_NAME")
    release = env("VM_RELEASE")

    if arch == "s390x":
        return "virtio-net-ccw"
    if arch == "armv7":
        # raspi2b has no PCI bus, so the e1000 default below would abort QEMU
        # at launch. The board's real NIC is an SMSC LAN9512 behind the
        # on-chip USB hub, which is also the only model RISC OS can drive.
        return "usb-net-smsc95xx"
    nic = "virtio-net-pci" if arch == "aarch64" else "e1000"
    if osname == "openbsd" and release:
        release_base = release.split("-")[0]
        nic = "e1000" if release_base in OPENBSD_E1000_RELEASES else "virtio-net-pci"
    elif osname == "dragonflybsd":
        if release != "6.4.0":
            nic = "virtio-net-pci"
    elif arch in ("riscv64", "loongarch64"):
        nic = "virtio-net-pci"
    elif osname == "netbsd" and arch == "aarch64":
        nic = "virtio-net-pci"
    elif osname == "freebsd":
        nic = "virtio-net-pci"
    elif osname == "ubuntu":
        nic = "virtio-net-pci"
    return netbsd_ctrl_vq_off(nic)


# OpenBSD/amd64 release suffixes that imply a desktop image (X11). Mirrors
# anyvm.py:4437. These releases get -vga cirrus because xenocara's only
# working QEMU driver on amd64 is xf86-video-cirrus.
_OPENBSD_DESKTOP_SUFFIXES = (
    "-xfce", "-gnome", "-kde", "-kde6", "-mate",
    "-lxqt", "-lumina", "-enlightenment", "-cinnamon",
)


def vga_type():
    """Decide the QEMU video device. Mirrors anyvm.py:4430-4458, plus
    anyvm.py:5304-5306 (aarch64 virtio -> virtio-gpu-pci) and 5441-5444
    (x86 -> -vga argument).

    The conf can pin a value via VM_VGA (libvirt-style: std / virtio /
    cirrus / virtio-gpu / qxl); when unset the OS-aware default is:

      * netbsd amd64           -> std   (NetBSD has no DRM for virtio-gpu)
      * haiku                  -> std   (its driver doesn't match virtio-vga)
      * openbsd amd64 desktop  -> cirrus (xenocara only ships xf86-video-cirrus)
      * else                   -> virtio

    `virtio` is normalized to `virtio-vga` on x86 and `virtio-gpu-pci` on
    aarch64 by the caller that emits `-vga` vs `-device`.
    """
    v = env("VM_VGA")
    if v:
        return v
    osname = env("VM_OS_NAME")
    arch = env("VM_ARCH") or "x86_64"
    release = env("VM_RELEASE") or ""
    if osname == "netbsd" and arch != "aarch64":
        return "std"
    if osname == "haiku":
        return "std"
    if (osname == "openbsd" and arch != "aarch64"
            and any(release.endswith(s) for s in _OPENBSD_DESKTOP_SUFFIXES)):
        return "cirrus"
    return "virtio"


def disk_if():
    """Disk bus for -drive if=. VM_DISK may carry extra attrs; keep only the
    leading bus token (so 'virtio,discard=unmap' -> 'virtio').

    When VM_DISK is unset, the OS-aware default mirrors anyvm.py:5058-5081 so a
    builder whose conf forgets VM_DISK still gets the right enumeration in the
    guest:

      * dragonflybsd -> ide  (guest BIOS bootloader pinned to ad0)
      * ghostbsd     -> ide  (pc-sysinstall + ada0 + SeaBIOS)
      * tribblix     -> sata (live_install.sh installs to c2t0d0 via AHCI)
      * else         -> virtio
    """
    raw = env("VM_DISK")
    if raw:
        d = raw.split(",", 1)[0]
        return d or "virtio"
    osname = env("VM_OS_NAME")
    if osname in ("dragonflybsd", "ghostbsd"):
        return "ide"
    if osname == "tribblix":
        return "sata"
    return "virtio"


def obsd_acpi_off():
    """openbsd aarch64 install needs acpi=off (force FDT / device-tree mode).
    The libvirt-era builder that successfully installed every openbsd aarch64
    release (vbox.sh: virt-install ... --machine virt --noacpi) disabled ACPI
    for ALL aarch64, not just < 7.4: OpenBSD's bsd.rd installer kernel
    boot-loops under ACPI on the QEMU virt machine (kernel resets right after
    BOOTAA64 loads it -- reproduced on CI). anyvm.py only needs acpi=off for
    < 7.4 because it RUNS finished images (the installed kernel is fine under
    ACPI); the INSTALL path is what needs FDT. So: all openbsd aarch64."""
    return env("VM_OS_NAME") == "openbsd" and env("VM_ARCH") == "aarch64"


def netbsd9_acpi_off():
    """NetBSD 9.x aarch64 boots with acpi=off, from the device tree. Through
    ACPI it hangs on QEMU 10.2.1 (the ubuntu-26.04 runners' build) right
    after its interrupt controller attaches -- the same with its=off, with
    gic-version=2 and with the virt-8.2 / virt-9.2 machine types -- while
    8.2.2 boots it either way, so there is no QEMU version gate. NetBSD
    10.x and 11.0 are not affected. Mirrors anyvm.py's netbsd 9.x rule, so
    the image is built the way anyvm.py launches it."""
    return (env("VM_OS_NAME") == "netbsd" and env("VM_ARCH") == "aarch64"
            and env("VM_RELEASE").split(".")[0] == "9")


def freebsd_riscv64_sstc_off():
    """FreeBSD 13.2 - 14.3 riscv64 need the Sstc extension off on QEMU 10.1
    and later. On 10.2.1 (the ubuntu-26.04 runners' build) they hang right
    after the last PCI device attaches, before "Timecounters tick", with
    OpenSBI 1.3, 1.7 or 1.8.1 alike; with sstc=off they boot to login.
    14.4, 14.5 and 15.x boot with Sstc, and 8.2.2 boots all of them. 10.1 is
    where QEMU reworked the Sstc timer (dff5f51540 and its series). Without
    Sstc the kernel sets its timer through SBI, as on hardware that lacks
    the extension. Mirrors anyvm.py's freebsd rule (same release bound, same
    QEMU gate). The guest profile keeps plain rv64: the gate is a property
    of the host's QEMU, not of the guest."""
    if env("VM_OS_NAME") != "freebsd" or env("VM_ARCH") != "riscv64":
        return False
    try:
        rel = tuple(int(x) for x in env("VM_RELEASE").split(".")[:2])
    except ValueError:
        return False
    if len(rel) < 2 or rel >= (14, 4):
        return False
    return (qemu_version(resolve_qemu_bin()) or (0, 0)) >= (10, 1)


def make_blank(path, mb):
    # Write real zero bytes (NOT f.truncate(), which makes a sparse file).
    # Mirrors anyvm.py:create_sized_file. The aarch64 virt machine treats the
    # pflash images as a fixed 64MB raw flash device; a sparse-holed image can
    # make EDK2 misread the firmware and the guest resets in a boot loop (seen
    # on OpenBSD arm64). Fully-allocated zeros match anyvm.py's validated path.
    chunk = b"\0" * (1024 * 1024)
    with open(path, "wb") as f:
        for _ in range(mb):
            f.write(chunk)


def copy_into(src, dst):
    # Overwrite the start of dst without truncating it (like dd conv=notrunc).
    # Mirrors anyvm.py:copy_content_to_file.
    with open(src, "rb") as s: data = s.read()
    with open(dst, "r+b") as d: d.write(data)


def _aarch64_efi_search_dirs(qemu_bin=None):
    """Mirrors anyvm.py:5224-5231. Search next to the qemu binary first
    (relocated qemu installs honored), then the system paths."""
    dirs = []
    if qemu_bin:
        try:
            qpref = os.path.dirname(os.path.dirname(os.path.realpath(qemu_bin)))
            dirs.append(os.path.join(qpref, "share"))
        except Exception:
            pass
    dirs += ["/usr/share", "/opt/homebrew/share", "/usr/local/share"]
    return dirs


# Relative paths under each search dir where aarch64 EDK2 CODE firmware lives.
# anyvm.py:5232-5238 lists the MERGED QEMU_EFI.fd first, and that is fine for
# its use case (RUNNING a finished image: the installed kernel never calls UEFI
# runtime services, so a CODE/VARS build mismatch is harmless). But we INSTALL
# from bsd.rd, whose installer kernel DOES call EFI runtime services -- with a
# merged CODE paired against AAVMF_VARS.fd (the only VARS the merged image can
# fall back to, from a different EDK2 build) the NVRAM/runtime layer desyncs and
# bsd.rd resets in a boot loop the moment it jumps to the kernel (reproduced on
# CI: bsd.rd loads, VM resets, forever). So prefer SPLIT firmware whose VARS
# companion sits in the same dir / same build (edk2-aarch64-code.fd ->
# edk2-aarch64-vars.fd, AAVMF_CODE.fd -> AAVMF_VARS.fd); keep merged images only
# as last-resort fallbacks.
_AARCH64_EFI_CODE_RELNAMES = [
    os.path.join("qemu", "edk2-aarch64-code.fd"),       # -> edk2-aarch64-vars.fd
    os.path.join("AAVMF", "AAVMF_CODE.fd"),             # -> AAVMF_VARS.fd
    os.path.join("edk2", "aarch64", "QEMU_EFI.fd"),     # merged (fallback)
    os.path.join("qemu-efi-aarch64", "QEMU_EFI.fd"),    # merged (fallback)
    os.path.join("edk2", "aarch64", "QEMU_EFI-pflash.raw"),
]


def _find_aarch64_efi_code(qemu_bin=None):
    """Locate the aarch64 EDK2 CODE firmware. Returns full path or ''.

    $VM_EFI_CODE overrides the search entirely -- per-conf knob for guests
    that need a non-default firmware (e.g. Ubuntu 26.04 aarch64 boots with
    AAVMF_CODE.secboot.fd + AAVMF_VARS.ms.fd because its shim is signed by
    Microsoft's Canonical sub-CA)."""
    override = env("VM_EFI_CODE")
    if override:
        if os.path.exists(override):
            return override
        log("VM_EFI_CODE=%s not found; falling back to autodetect" % override)
    for d in _aarch64_efi_search_dirs(qemu_bin):
        for rn in _AARCH64_EFI_CODE_RELNAMES:
            p = os.path.join(d, rn)
            if os.path.exists(p):
                return p
    return ""


def _find_loongarch64_efi_code(qemu_bin=None):
    """Locate the EDK2 LoongArch CODE firmware. Returns full path or ''.

    QEMU bundles the pair edk2-loongarch64-code.fd / edk2-loongarch64-vars.fd
    in its datadir since 9.2 (docs/system/loongarch/virt.rst boots the virt
    machine with this UEFI firmware); noble's stock 8.2 does NOT ship it, so
    confs pin a newer QEMU via VM_QEMU_TAR and the search below finds the
    firmware relative to that extracted binary first. $VM_EFI_CODE overrides
    the search entirely (same knob as aarch64)."""
    override = env("VM_EFI_CODE")
    if override:
        if os.path.exists(override):
            return override
        log("VM_EFI_CODE=%s not found; falling back to autodetect" % override)
    for d in _aarch64_efi_search_dirs(qemu_bin):
        p = os.path.join(d, "qemu", "edk2-loongarch64-code.fd")
        if os.path.exists(p):
            return p
    return ""


def _find_aarch64_efi_vars(code_src, qemu_bin=None):
    """Find a VARS template matching the given CODE firmware.

    $VM_EFI_VARS overrides the search entirely -- per-conf knob for guests
    that need a non-default firmware (e.g. Ubuntu 26.04 aarch64 boots with
    AAVMF_CODE.secboot.fd + AAVMF_VARS.ms.fd because its shim is signed by
    Microsoft's Canonical sub-CA).

    Search CODE's own directory first (matching same-vendor pair) and then
    fall back to **all** EFI search dirs -- on Debian/Ubuntu the
    `qemu-efi-aarch64` package ships CODE as `/usr/share/qemu-efi-aarch64/
    QEMU_EFI.fd` but the only working VARS template is in a different
    directory `/usr/share/AAVMF/AAVMF_VARS.fd`; staying inside CODE's dir
    finds nothing and we fall back to a blank vars region, which crashes
    NetBSD evbarm + some other guests with SetVariable-NVRAM-init failures
    that present as a tight reboot loop at the [1.000xxx] kernel mark.

    A blank vars region is **always wrong on aarch64** -- if no template is
    found anywhere we return '' and the caller logs a warning.
    """
    override = env("VM_EFI_VARS")
    if override:
        if os.path.exists(override):
            return override
        log("VM_EFI_VARS=%s not found; falling back to autodetect" % override)
    if not code_src:
        return ""
    base = os.path.basename(code_src)

    def _name_guesses_in(d):
        gs = []
        # 1) Substituted-name pairs in the same directory (CODE/VARS, etc.)
        for a, b in [("QEMU_EFI", "QEMU_VARS"), ("_CODE", "_VARS"),
                     ("-code", "-vars"), ("CODE", "VARS")]:
            if a in base:
                gs.append(os.path.join(d, base.replace(a, b)))
        # 2) Common template basenames anywhere we look.
        gs += [
            os.path.join(d, "QEMU_VARS.fd"),
            os.path.join(d, "vars-template-pflash.raw"),
            os.path.join(d, "AAVMF_VARS.fd"),
        ]
        return gs

    # First pass: CODE's own directory (best chance of a matching pair).
    for g in _name_guesses_in(os.path.dirname(code_src)):
        if g != code_src and os.path.exists(g):
            return g
    # Second pass: every aarch64 EFI search directory + its known
    # subdirectories (AAVMF, edk2/aarch64, qemu, qemu-efi-aarch64).
    for d in _aarch64_efi_search_dirs(qemu_bin):
        for sub in ("", "AAVMF", os.path.join("edk2", "aarch64"),
                    "qemu", "qemu-efi-aarch64"):
            for g in _name_guesses_in(os.path.join(d, sub)):
                if g != code_src and os.path.exists(g):
                    return g
    return ""


# edk2 builds from edk2-stable202508 (where the LPA2 code landed) through
# 202604 hang under QEMU -cpu max right after the firmware banner
# (tianocore/edk2#11962), and Ubuntu 26.04's qemu-efi-aarch64 is a 2025.11
# build, so on an ubuntu-26.04 runner every aarch64 build on -cpu max would
# stop there. When the CODE image found above carries such a build stamp, the
# build boots the one an ubuntu-24.04 runner finds there instead:
# /usr/share/AAVMF/AAVMF_CODE.no-secboot.fd (what AAVMF/AAVMF_CODE.fd links
# to) from qemu-efi-aarch64 2024.02-2ubuntu0.9. The VARS template stays the
# host's AAVMF_VARS.fd, which is byte-identical in the 2024.02 and 2025.11
# packages, so the aarch64 builds keep the exact CODE/VARS pair they had on
# 24.04.
#
# anyvm.py swaps by the same build-stamp rule but boots that package's
# QEMU_EFI.fd: a different build of the same release, and the one this file
# stopped preferring because OpenBSD's bsd.rd resets in a loop on it (see
# _AARCH64_EFI_CODE_RELNAMES). anyvm-org/firmware publishes both; its fetch.sh
# copies each out of the Ubuntu package with the package and the image
# sha256-pinned, and the image is pinned again here, so a build only ever
# boots these bytes.
FIRMWARE_VERSION = "0.0.3"
PINNED_AARCH64_CODE_ASSET = "AAVMF_CODE.no-secboot-2024.02-2ubuntu0.9.fd"
PINNED_AARCH64_CODE_URL = ("https://github.com/anyvm-org/firmware/releases/download/"
                           "v%s/%s" % (FIRMWARE_VERSION, PINNED_AARCH64_CODE_ASSET))
PINNED_AARCH64_CODE_SHA256 = "4a4cb7f6d8106bb2a7dd8c763fab14b1810152136fc4304e5b728f0043e84f12"
# YYYYMM build stamp of the first edk2 stable release with the LPA2 code.
FIRST_BAD_AARCH64_FIRMWARE_BUILD = 202508

# The edk2 version string (PcdFirmwareVersionString, e.g. "2025.11-3ubuntu7.2")
# is stored as UTF-16LE. Mirrors anyvm.py's _AARCH64_FW_BUILD_RE.
_AARCH64_FW_BUILD_RE = re.compile(
    br"(2\x000\x00[2-9]\x00[0-9]\x00)(?:\.\x00)?(0\x00[1-9]\x00|1\x00[0-2]\x00)")


def _aarch64_firmware_build(path):
    """YYYYMM edk2 build stamp of an aarch64 UEFI CODE image, or None when
    there is none to find (the image is then used as found). Only the first
    8 MiB are read: the stamp sits in the leading volume, and a 64 MiB
    AAVMF_CODE.fd is mostly padding. Mirrors anyvm.py:aarch64_firmware_build."""
    try:
        with open(path, "rb") as f:
            data = f.read(8 << 20)
    except (IOError, OSError):
        return None
    m = _AARCH64_FW_BUILD_RE.search(data)
    if not m:
        return None
    return int((m.group(1) + m.group(2)).replace(b"\x00", b""))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _aarch64_code_for_build(code_src):
    """The CODE image to boot: code_src, or the pinned 2024.02 image when
    code_src is an edk2 build from FIRST_BAD_AARCH64_FIRMWARE_BUILD on. A
    VM_EFI_CODE override is used as given. The pinned image is downloaded
    into WORKDIR on first use and its sha256 checked on every use; when it
    cannot be had the build stops here, since booting the host image instead
    would only trade this error for a boot timeout."""
    if not code_src or (env("VM_EFI_CODE") and code_src == env("VM_EFI_CODE")):
        return code_src
    build = _aarch64_firmware_build(code_src)
    if build is None or build < FIRST_BAD_AARCH64_FIRMWARE_BUILD:
        return code_src
    pinned = wf(PINNED_AARCH64_CODE_ASSET)
    if not (os.path.isfile(pinned)
            and _sha256_file(pinned) == PINNED_AARCH64_CODE_SHA256):
        part = pinned + ".part"
        download(PINNED_AARCH64_CODE_URL, part)   # exits the build on failure
        actual = _sha256_file(part)
        if actual != PINNED_AARCH64_CODE_SHA256:
            log("FATAL: %s has sha256 %s, expected %s" % (
                PINNED_AARCH64_CODE_URL, actual, PINNED_AARCH64_CODE_SHA256))
            sys.exit(1)
        os.replace(part, pinned)
    log("aarch64 UEFI CODE: %s is an edk2 %d.%02d build (builds from 2025.08 on "
        "hang -cpu max at the banner); booting %s, the ubuntu-24.04 image, "
        "instead" % (code_src, build // 100, build % 100,
                     PINNED_AARCH64_CODE_ASSET))
    return pinned


# Legacy alias kept for any in-tree references.
AARCH64_EFI_CANDIDATES = []


def _fetch_kernel(link, what):
    """Download a kernel a conf names by URL (gunzipped if it ends in .gz) once
    per build, and return its local path. Used by guests whose firmware cannot
    boot from the installed disk (alpha: no SRM).

    The file is named after the release, the arch and the URL, so a local
    build never boots a kernel that a build of another release, or of the
    same conf before its URL changed, left in WORKDIR. It is written through
    a .part file renamed into place, so a download or gunzip cut short
    leaves nothing that the exists() check would reuse, and an empty result
    stops the build instead of booting nothing."""
    if not link:
        log("FATAL: VM_ARCH=%s needs a %s kernel URL in the conf"
            % (env("VM_ARCH"), what))
        sys.exit(1)
    out = wf("%s-%s-%s-kernel-%s-%s" % (
        env("VM_OS_NAME"), env("VM_RELEASE"), env("VM_ARCH"), what,
        hashlib.sha256(link.encode("utf-8")).hexdigest()[:12]))
    if not os.path.exists(out):
        part = out + ".part"
        if link.endswith(".gz"):
            download(link, part + ".gz")   # exits the build on failure
            with gzip.open(part + ".gz", "rb") as fi, open(part, "wb") as fo:
                shutil.copyfileobj(fi, fo)
            os.remove(part + ".gz")
        else:
            download(link, part)
        if os.path.getsize(part) == 0:
            os.remove(part)
            log("FATAL: the %s kernel from %s is empty" % (what, link))
            sys.exit(1)
        os.replace(part, out)
    return out


def build_qemu_args(media_kind=None, media_path=None):
    """Build the full QEMU argv. media_kind is None / 'cdrom' / 'disk'."""
    osname = env("VM_OS_NAME")
    arch = env("VM_ARCH") or "x86_64"
    qcow = wf("%s.qcow2" % osname)
    sshport = read_state(osname, "sshport") or "22"

    monport = free_port(4444, 4544); write_state(osname, "monport", monport)
    serport = free_port(7000, 9000); write_state(osname, "serport", serport)
    vncport = free_port(5900, 5999); write_state(osname, "vncport", vncport)
    serlog = serial_log(osname)
    try: os.remove(serlog)
    except OSError: pass

    accel = qemu_accel()
    nic = net_card()
    dif = disk_if()
    console = bool(env("VM_USE_CONSOLE_BUILD"))

    a = []
    a += ["-chardev", "socket,id=serial0,host=127.0.0.1,port=%s,server=on,wait=off,logfile=%s" % (serport, serlog)]
    a += ["-serial", "chardev:serial0"]
    a += ["-monitor", "tcp:127.0.0.1:%s,server,nowait,nodelay" % monport]
    # RTC: `driftfix=slew` matches libvirt's `<timer name='rtc' tickpolicy='catchup'/>`
    # -- when KVM drops RTC interrupts under load, slew the guest clock forward
    # instead of dropping ticks (illumos / older BSDs hate ticks vanishing).
    # Haiku, Windows and ReactOS (an NT reimplementation, same convention)
    # read the RTC as local time, not UTC; using UTC there offsets the wall
    # clock by the timezone (TLS / cert breakage). Mirrors anyvm.py:5173-5176.
    # LiberNT is a ReactOS fork and follows the same NT convention.
    rtc_base = ("localtime" if osname in ("windows", "reactos", "libernt",
                                          "haiku")
                else "utc")
    # ReactOS is the one guest that must NOT get driftfix. Its HAL sizes every
    # busy-wait from the loop iterations counted between two RTC (IRQ8)
    # periodic interrupts (HalpCalibrateStallExecution,
    # hal/halx86/generic/systimer.S). driftfix=slew replays interrupts the
    # guest was too slow to take, so without full hardware virtualisation the
    # two calibration interrupts land back to back, StallScaleFactor is stored
    # as 0, and KeStallExecutionProcessor's `sub eax,1 / jnz` starts from 0 and
    # wraps to 2^32 iterations -- ~8.7 s for every stall, so the guest never
    # finishes booting. Measured on the released image under pure TCG:
    # slew -> factor 0, never booted; no driftfix -> factor 1011, booted in
    # 68 s. The build itself runs under KVM (where the factor comes out fine
    # either way), but the exported .qemu recipe is replayed by users on
    # hosts that have no KVM, so it must not carry driftfix.
    # RISC OS is excluded too, for the same class of reason as ReactOS: the
    # Raspberry Pi has no mc146818 RTC for driftfix to act on, and RISC OS
    # calibrates its own delay loops from timer interrupts. Every boot that
    # has been verified for this guest ran without driftfix, so do not start
    # adding it on the strength of it "probably being a no-op".
    # LiberNT is a ReactOS fork with the same HAL lineage, and every boot
    # verified for it (TCG, WHPX) ran without driftfix -- keep it that way.
    rtc_opts = ("base=%s,clock=host" % rtc_base
                if osname in ("reactos", "libernt", "riscos") or arch == "alpha"
                else "base=%s,clock=host,driftfix=slew" % rtc_base)
    # VM_MEMORY honours per-conf overrides; the default 6144 covers the
    # bulk of guests. RISC-V virt machines place the FDT blob near the top
    # of RAM, and Ubuntu 22.04 riscv64's u-boot puts it right at the 8 GB
    # boundary -- with -m 6144 the FDT lands BEYOND our allocated RAM and
    # u-boot bails with "Failed to reserve memory for fdt". Per-conf
    # VM_MEMORY=8192 (or similar) sidesteps that without bumping every
    # other guest's footprint.
    a += ["-name", osname, "-m", env("VM_MEMORY") or "6144",
          "-smp", env("VM_CPU") or "2",
          "-rtc", rtc_opts]
    # slirp DHCP pinned to .254 (see SLIRP_EXPECTED_GUEST_IP for rationale).
    # hostfwd target is the explicit guest IP so port forwarding never races
    # the guest's DHCP-bound state.
    #
    # VM_TRANSPORT=telnet (plan9): the guest has no sshd, the build drives it
    # over telnetd instead, so the "ssh" hostfwd points at guest port 23. An
    # optional VM_9P_PORT adds a second forward to the guest's exportfs 9P
    # listener on 564 (used to move files in/out without scp).
    guest_ctl_port = "23" if env("VM_TRANSPORT") == "telnet" else "22"
    netdev = ("user,id=net0,net=192.168.122.0/24,host=192.168.122.1,"
              "dhcpstart=192.168.122.254,ipv6=off,"
              "hostfwd=tcp:127.0.0.1:%s-192.168.122.254:%s"
              % (sshport, guest_ctl_port))
    if env("VM_9P_PORT"):
        netdev += (",hostfwd=tcp:127.0.0.1:%s-192.168.122.254:564"
                   % env("VM_9P_PORT"))
    a += ["-netdev", netdev]
    # virtio-rng-pci for all guests EXCEPT solaris, reactos, sparc64 and
    # s390x -- Solaris does not have a virtio-rng driver and the unrecognized
    # device disrupts early boot; ReactOS has no virtio-rng driver either and
    # reacts by popping a MODAL "New Hardware Wizard" on the desktop, which
    # in an unattended build nobody is there to dismiss; the QEMU sun4u
    # (sparc64) machine has no free PCI slot for it ("PCI: no slot/function
    # available for virtio-rng-pci") and NetBSD/sparc64 has no virtio bus on
    # sun4u anyway, so QEMU would abort at launch; s390x devices live on the
    # CCW bus (its branch adds virtio-rng-ccw instead). Mirrors anyvm.py:5627.
    # armv7 (raspi2b) is excluded for a blunter reason than the others: the
    # Raspberry Pi has no PCI bus at all, so QEMU aborts at launch rather than
    # merely confusing the guest. LiberNT (a ReactOS fork) inherits the same
    # New Hardware Wizard, and every boot verified for it ran without the
    # device, so it is skipped there too.
    if (osname not in ("solaris", "reactos", "libernt")
            and arch not in ("sparc64", "s390x", "armv7", "powerpc", "alpha")):
        a += ["-object", "rng-builtin,id=rng0",
              "-device", "virtio-rng-pci,rng=rng0,max-bytes=1024,period=1000"]

    # Optional firmware override. A conf can point VM_BIOS at a file
    # (relative to the repo root the pipeline runs in) to replace the
    # firmware QEMU would load for the machine type. Needed by
    # openbsd/sparc64: the OpenBIOS bundled with QEMU crashes every
    # OpenBSD >= 7.3 kernel on cold boot (call-method catch result stored
    # past the client's argument array when nreturns == 0) and names the
    # IDE channel nodes "ide" instead of OBP's "ata", which breaks the
    # kernel's root-device autodetection. openbsd-builder vendors a
    # patched blob; see its bios/README.md for provenance and rebuild
    # instructions.
    if env("VM_BIOS"):
        a += ["-bios", env("VM_BIOS")]

    if arch == "aarch64":
        efi = wf("%s-QEMU_EFI.fd" % osname)
        varsf = wf("%s-QEMU_EFI_VARS.fd" % osname)
        code_src = _find_aarch64_efi_code(resolve_qemu_bin())
        if not os.path.exists(efi):
            code_src = _aarch64_code_for_build(code_src)
            if not code_src:
                log("aarch64 UEFI CODE firmware not found "
                    "(install edk2-aarch64 / qemu-efi-aarch64)")
            make_blank(efi, 64)
            if code_src:
                copy_into(code_src, efi)
        if not os.path.exists(varsf):
            make_blank(varsf, 64)
            # Crucial: NetBSD evbarm + (sometimes) other aarch64 guests reboot
            # in a 3-second loop on a completely blank vars pflash because EDK2
            # cannot initialize NVRAM. Copy the matching VARS template instead.
            vars_src = _find_aarch64_efi_vars(code_src, resolve_qemu_bin())
            if vars_src:
                log("aarch64 vars template: %s" % vars_src)
                copy_into(vars_src, varsf)
            else:
                log("aarch64 UEFI VARS template not found; using blank store "
                    "(this can cause guest reboot loops on NetBSD evbarm)")
        mopts = "virt,accel=%s,gic-version=3,usb=on" % accel
        if obsd_acpi_off() or netbsd9_acpi_off(): mopts += ",acpi=off"
        if accel in ("kvm", "hvf"): cpu = "host"
        elif env("VM_OS_NAME") == "openbsd": cpu = "neoverse-n1"
        else: cpu = "max"
        # Per-conf override. Empirically -cpu max enables SVE/SME features
        # that newer shim/grub binaries (Ubuntu 26.04 resolute aarch64)
        # mishandle -- the EFI hangs right after BdsDxe "starting Boot0003
        # Ubuntu" with no further output. -cpu cortex-a72 lacks those
        # features and boots straight to userspace. VM_CPU_MODEL lets a
        # single conf opt out of -cpu max without rewriting the default
        # for every other guest.
        if env("VM_CPU_MODEL"):
            cpu = env("VM_CPU_MODEL")
        a += ["-machine", mopts, "-cpu", cpu]
        a += ["-device", "qemu-xhci", "-device", "%s,netdev=net0" % nic]
        a += ["-drive", "if=pflash,format=raw,readonly=on,file=%s" % efi]
        a += ["-drive", "if=pflash,format=raw,file=%s,unit=1" % varsf]
        # VGA device. anyvm.py:5304-5306 -- 'virtio' / 'virtio-gpu' normalize
        # to 'virtio-gpu-pci' on aarch64 (the only working PCI VGA model on
        # the virt machine). std on aarch64 has no QEMU implementation.
        vga = vga_type()
        if vga in ("virtio", "virtio-gpu", "std", ""):
            vga = "virtio-gpu-pci"
        a += ["-device", vga]
        a += ["-drive", "file=%s,format=qcow2,if=none,id=disk0,discard=unmap,detect-zeroes=unmap" % qcow]
        # Main disk device. virtio-blk unless the conf asks for NVMe
        # (VM_DISK=nvme): LiberNT's arm64 build has no virtio-blk driver --
        # on virtio-blk its kernel bug-checks in IopMarkBootPartition -- but
        # ships stornvme.sys and boots from an NVMe disk. The serial is
        # required by QEMU's nvme device.
        if dif == "nvme":
            disk_dev = "nvme,drive=disk0,serial=anyvm-disk0"
        else:
            disk_dev = "virtio-blk-pci,drive=disk0"
        if media_kind == "disk":
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0" % media_path]
            a += ["-device", "virtio-blk-pci,drive=inst0,bootindex=0"]
            a += ["-device", "%s,bootindex=1" % disk_dev]
        elif media_kind == "cdrom":
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0,media=cdrom" % media_path]
            a += ["-device", "usb-storage,drive=inst0,bootindex=0"]
            a += ["-device", "%s,bootindex=1" % disk_dev]
        else:
            a += ["-device", "%s,bootindex=0" % disk_dev]
        if not console:
            a += ["-device", "usb-kbd", "-device", "virtio-tablet-pci"]

    elif arch == "riscv64":
        # -cpu rv64 (plain RV64GC) covers most guests. VM_CPU_MODEL lets a
        # conf pick a richer model: Ubuntu 26.04 riscv64 userspace is built
        # for the RVA23 profile baseline, so init dies with SIGILL
        # (do_trap_insn_illegal) under rv64 -- it needs -cpu rva23s64,
        # which only exists in QEMU >= 9.1 (pair it with VM_QEMU_BIN /
        # VM_QEMU_TAR; the runner's stock QEMU 8.2 additionally cannot
        # boot 26.04's kernel 7.0 at all -- it hangs at entry with zero
        # output).
        rcpu = env("VM_CPU_MODEL") or "rv64"
        if not env("VM_CPU_MODEL") and freebsd_riscv64_sstc_off():
            rcpu = "rv64,sstc=off"
        a += ["-machine", "virt,accel=tcg,usb=on,acpi=off", "-cpu", rcpu]
        # NetBSD/riscv GENERIC64 drives virtio over MMIO, not PCI: virtio-blk-pci
        # enumerates "not configured" so the kernel can't find root ("boot
        # device: <unknown>" -> root device prompt). Use the MMIO virtio-*-device
        # variants for NetBSD; Ubuntu riscv64 keeps PCI.
        # netbsd_ctrl_vq_off() applies here too: this branch builds the MMIO
        # device name itself instead of going through net_card(), and NetBSD
        # riscv64 runs the very same vioif(4) that wedges on the control queue.
        nb = env("VM_OS_NAME") == "netbsd"
        netdev = "%s,netdev=net0" % (
            netbsd_ctrl_vq_off("virtio-net-device") if nb else nic)
        a += ["-device", "qemu-xhci", "-device", netdev]
        if not nb:
            a += ["-device", "virtio-balloon-pci"]
        # Use uboot.elf (ELF with proper entry point + segments), NOT the raw
        # u-boot.bin -- Ubuntu's official RISC-V QEMU docs recommend the ELF
        # variant.
        #
        # VM_UBOOT lets a conf swap in a different u-boot build (a file
        # committed in the builder repo, e.g. under files/ -- no download).
        # Needed for Ubuntu 22.04 jammy: its riscv64 cloud image boots via
        # u-boot's extlinux/sysboot path (/boot on the root partition, EMPTY
        # ESP -- no grub at all), and u-boot >= 2024.10's LMB rework made the
        # in-place FDT reservation fail there ("Failed to reserve memory for
        # fdt at 0x<RAM-top-ish> / FDT creation failed! hanging..."): the
        # qemu-riscv default env pins fdt_high=0xffffffffffffffff (never
        # relocate the FDT), and the working FDT lives inside u-boot's own
        # pre-reserved region, so lmb_reserve() now returns -EEXIST at ANY
        # -m size. The noble GA u-boot 2024.01 predates the rework and boots
        # the same image unattended (empirically verified). 24.04/26.04
        # images boot via the EFI grub path instead and never run that code.
        uboot = env("VM_UBOOT") or "/usr/lib/u-boot/qemu-riscv64_smode/uboot.elf"
        a += ["-kernel", uboot]
        if media_kind == "disk":
            if nb:
                a += ["-drive", "file=%s,format=raw,if=none,id=inst0" % media_path,
                      "-device", "virtio-blk-device,drive=inst0"]
            else:
                a += ["-drive", "file=%s,format=raw,if=virtio" % media_path]
        elif media_kind == "cdrom":
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0,media=cdrom" % media_path]
            a += ["-device", "usb-storage,drive=inst0"]
        if nb:
            a += ["-drive", "file=%s,format=qcow2,if=none,id=disk0,discard=unmap,detect-zeroes=unmap" % qcow,
                  "-device", "virtio-blk-device,drive=disk0"]
        else:
            a += ["-drive", "file=%s,format=qcow2,if=virtio,discard=unmap,detect-zeroes=unmap" % qcow]

    elif arch == "loongarch64":
        # QEMU loongarch virt machine (docs/system/loongarch/virt.rst):
        # -cpu la464 + the bundled EDK2 UEFI firmware loaded via -bios (the
        # boot path the QEMU docs document for this machine). NVRAM vars are
        # not persisted with -bios, so the guest image must boot via the EFI
        # removable/fallback path -- the openEuler loongarch64 qcow2 does.
        # The firmware is bundled only in QEMU >= 9.2 (noble's stock 8.2
        # lacks it), hence the VM_QEMU_TAR pin in the conf; the search below
        # looks next to the resolved QEMU binary first so the pinned
        # tarball's share/qemu tree wins. Console-only build: the conf sets
        # VM_USE_CONSOLE_BUILD=1 (serial UART) and no VGA device is added.
        lcpu = env("VM_CPU_MODEL") or "la464"
        a += ["-machine", "virt,accel=%s" % accel, "-cpu", lcpu]
        if not env("VM_BIOS"):
            la_fw = _find_loongarch64_efi_code(resolve_qemu_bin())
            if la_fw:
                a += ["-bios", la_fw]
            else:
                log("loongarch64 EDK2 firmware (edk2-loongarch64-code.fd) "
                    "not found; relying on QEMU's default firmware search")
        a += ["-device", "%s,netdev=net0" % nic]
        a += ["-drive", "file=%s,format=qcow2,if=none,id=disk0,discard=unmap,detect-zeroes=unmap" % qcow]
        if media_kind == "disk":
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0" % media_path]
            a += ["-device", "virtio-blk-pci,drive=inst0,bootindex=0"]
            a += ["-device", "virtio-blk-pci,drive=disk0,bootindex=1"]
        elif media_kind == "cdrom":
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0,media=cdrom" % media_path]
            a += ["-device", "virtio-scsi-pci,id=scsi0"]
            a += ["-device", "scsi-cd,bus=scsi0.0,drive=inst0,bootindex=0"]
            a += ["-device", "virtio-blk-pci,drive=disk0,bootindex=1"]
        else:
            a += ["-device", "virtio-blk-pci,drive=disk0,bootindex=0"]

    elif arch == "s390x":
        # QEMU s390-ccw-virtio (IBM Z). The bundled s390-ccw.img firmware
        # reads the zipl boot map straight off the virtio-blk disk, so a
        # cloud image boots with no external bootloader file. Every device
        # sits on the CCW bus (virtio-*-ccw), not PCI. The machine has no
        # VGA and no USB; the guest console is the SCLP line console
        # (ttysclp0), which QEMU routes through -serial -- i.e. our
        # serial0 chardev -- so the standard console-build flow works
        # unchanged (confs set VM_USE_CONSOLE_BUILD=1 / VM_NO_VNC_BUILD=1).
        # TCG only on x86 runners; the default 'qemu' CPU model boots
        # Ubuntu 24.04 to the login prompt (empirically verified), use
        # VM_CPU_MODEL to override (e.g. 'max').
        scpu = env("VM_CPU_MODEL") or "qemu"
        a += ["-machine", "s390-ccw-virtio,accel=tcg", "-cpu", scpu]
        a += ["-device", "%s,netdev=net0" % nic]
        a += ["-object", "rng-builtin,id=rng0",
              "-device", "virtio-rng-ccw,rng=rng0,max-bytes=1024,period=1000"]
        if media_kind == "disk":
            a += ["-drive", "file=%s,format=raw,if=virtio" % media_path]
        elif media_kind == "cdrom":
            # No IDE/USB on this machine; attach install ISOs as scsi-cd
            # on a virtio-scsi-ccw controller.
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0,media=cdrom" % media_path]
            a += ["-device", "virtio-scsi-ccw,id=scsi0"]
            a += ["-device", "scsi-cd,bus=scsi0.0,drive=inst0,bootindex=0"]
        a += ["-drive", "file=%s,format=qcow2,if=virtio,discard=unmap,detect-zeroes=unmap" % qcow]

    elif arch == "sparc64":
        # QEMU sun4u (UltraSPARC IIi + OpenBIOS). NetBSD/sparc64 GENERIC drives
        # the onboard CMD646 PCI IDE (disk -> wd0, cdrom -> cd0) and a Sun Happy
        # Meal Ethernet (hme0); it has NO virtio at all, so the old virtio-based
        # branch never worked. Three sun4u-specific facts shape this:
        #
        #   * Console: OpenBIOS sends the console to the VGA framebuffer whenever
        #     a video device is present, and the framebuffer cannot be driven
        #     for a text build. `-vga none` removes the default VGA so OpenBIOS
        #     and the kernel fall back to ttya == com0 == our -serial chardev.
        #     (Hence sparc64 confs set VM_USE_CONSOLE_BUILD=1 / VM_NO_VNC_BUILD=1.)
        #
        #   * Memory: the sparc64 kernel's early OpenFirmware pmap bootstrap
        #     fails to claim memory above ~2 GB ("panic: Can't claim two pages
        #     of memory" -> Unhandled Exception 0x30) under OpenBIOS. The conf
        #     pins VM_MEMORY=2048; this branch never touches -m.
        #
        #   * NIC placement: the machine's onboard hme sits on the (full)
        #     primary PCI bus, so QEMU cannot auto-place a netdev-backed NIC
        #     there ("no slot/function available for sunhme"). We put our hme on
        #     the empty secondary Simba-bridge bus `pciB` and bind it to net0;
        #     the explicit -device suppresses the default onboard NIC, so the
        #     guest enumerates exactly one hme0.
        #
        # OpenBSD/sparc64 additionally needs:
        #   * a patched OpenBIOS via VM_BIOS (the bundled blob makes every
        #     >= 7.3 kernel crash on cold boot and breaks root autodetection;
        #     see openbsd-builder bios/README.md),
        #   * VM_NIC=e1000 (-> em0); ne2k_pci (-> ne0) also enumerates on
        #     pciB but wedges the cmd646 PCI-IDE into a "lost interrupt"
        #     write-timeout storm when net + disk DMA overlap, so e1000 is
        #     used instead (keeps boot clean under slow TCG),
        #   * usb=off to match the locally verified config -- OpenBIOS USB
        #     probing is dead weight on a serial-only machine. NetBSD was
        #     verified with the default usb=on, so only openbsd gets the
        #     flag.
        sparc_mopts = "sun4u"
        if osname == "openbsd":
            sparc_mopts += ",usb=off"
        a += ["-machine", sparc_mopts, "-vga", "none"]
        # NIC model defaults to the onboard sunhme (hme0); a conf may override
        # via VM_NIC (e.g. e1000 -> wm0). Either way it goes on the empty pciB.
        sparc_nic = env("VM_NIC") or "sunhme"
        a += ["-device", "%s,netdev=net0,bus=pciB" % sparc_nic]
        # Main disk on IDE primary master -> wd0. qcow2 rides the cmd646 fine.
        a += ["-drive", "file=%s,format=qcow2,if=ide,index=0" % qcow]
        if media_kind == "cdrom":
            # Install DVD on IDE secondary master -> cd0; boot from it.
            a += ["-drive", "file=%s,format=raw,if=ide,index=2,media=cdrom" % media_path]
            a += ["-boot", "order=d"]
            if osname == "openbsd":
                # Boot the install RAMDISK kernel (/bsd on the sparc64 CD) with
                # the -c flag so it stops in UKC before autoconfiguration. The
                # install hook (host_installOpts.py) then forces the root disk
                # to PIO/no-DMA there, so the install's concurrent CD-read +
                # disk-write does not wedge the cmd646 into a "lost interrupt"
                # write-timeout storm. CDROM-only: a disk boot must NOT carry
                # "-c" or every post-install boot would drop into UKC.
                a += ["-prom-env", "boot-file=bsd -c"]
        elif media_kind == "disk":
            a += ["-drive", "file=%s,format=raw,if=ide,index=2" % media_path]
            a += ["-boot", "order=c"]
        else:
            a += ["-boot", "order=c"]

    elif arch in ("powerpc64", "powerpc64le", "ppc64", "ppc64le"):
        # QEMU pseries (sPAPR / PAPR) machine + SLOF firmware (auto-loaded
        # by QEMU from its bundled /usr/share/qemu/slof.bin -- no -bios). This
        # is the FreeBSD / Linux guest target on ppc64; powernv* is OPAL
        # bare-metal and won't boot a stock distro install ISO.
        #
        # Wired-up guests on this machine:
        #  * FreeBSD/powerpc64 -- BIG-ENDIAN (ELFv1).
        #  * FreeBSD/powerpc64le (VM_ARCH=ppc64le) -- LITTLE-ENDIAN (ELFv2),
        #    14.5 and 15.1 only. SLOF before qemu-slof-20260627 (bundled
        #    from QEMU 11.1.0) loops one program header too far and
        #    byte-swaps the first 32 bytes of the LE loader's text, which
        #    then dies with a Program Exception. The loader is padded
        #    against it from 14.5 and 15.1 on (freebsd-src 424089a0fc);
        #    earlier releases and 15.0 do not boot on the runner's QEMU.
        #  * Ubuntu ppc64el (VM_ARCH=ppc64le) -- the Linux pseries kernel
        #    has no such problem; the cloud image boots via SLOF -> grub
        #    (PReP partition) -> kernel with console on the spapr-vty
        #    (hvc0), which -serial chardev:serial0 already routes.
        #
        # Console: -serial chardev:serial0 is routed by pseries to the SPAPR
        # virtual teletype (spapr-vty), which the guest enumerates as
        # /dev/ttyu0 on FreeBSD (uart(4) over vio). Same console-build
        # workflow as aarch64 / sparc64; the conf sets VM_USE_CONSOLE_BUILD=1
        # + VM_NO_VNC_BUILD=1 because pseries' VGA framebuffer (cirrus/std)
        # is not a real text console.
        #
        # CPU: power9 covers PowerISA 3.0, runs well under TCG, and matches
        # FreeBSD/powerpc64's POWER8+ baseline. Override with VM_CPU_MODEL.
        # cap-cfpc=broken,cap-sbbc=broken,cap-ibs=broken,cap-ccf-assist=off
        # silence harmless "TCG doesn't support requested feature" warnings
        # that pseries-noble emits for Spectre mitigations under TCG.
        mopts = ("pseries,accel=%s,usb=off"
                 ",cap-cfpc=broken,cap-sbbc=broken,cap-ibs=broken"
                 ",cap-ccf-assist=off") % accel
        cpu = env("VM_CPU_MODEL") or "power9"
        a += ["-machine", mopts, "-cpu", cpu]
        a += ["-device", "%s,netdev=net0" % nic]
        a += ["-drive", "file=%s,format=qcow2,if=none,id=disk0,discard=unmap,detect-zeroes=unmap" % qcow]
        if media_kind == "cdrom":
            # SLOF picks the bootable CDROM by bootindex. virtio-scsi-pci +
            # scsi-cd is the cleanest path (matches what the smoke-test boot
            # of FreeBSD 15.0 powerpc64 disc1.iso exercised).
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0,media=cdrom" % media_path]
            a += ["-device", "virtio-scsi-pci,id=scsi0"]
            a += ["-device", "scsi-cd,bus=scsi0.0,drive=inst0,bootindex=0"]
            a += ["-device", "virtio-blk-pci,drive=disk0,bootindex=1"]
        elif media_kind == "disk":
            a += ["-drive", "file=%s,format=raw,if=none,id=inst0" % media_path]
            a += ["-device", "virtio-blk-pci,drive=inst0,bootindex=0"]
            a += ["-device", "virtio-blk-pci,drive=disk0,bootindex=1"]
        else:
            a += ["-device", "virtio-blk-pci,drive=disk0,bootindex=0"]

    elif arch == "armv7":
        # RISC OS on a Raspberry Pi 2. The only 32-bit ARM guest here, and the
        # only one whose machine is a real board rather than QEMU's `virt`:
        # RISC OS drives BCM2835 peripherals directly and knows nothing about
        # PCI, virtio or UEFI. Everything the other branches reach for --
        # virtio-blk, a PCI NIC, a VGA adapter, pflash firmware -- has no bus
        # to sit on here, which is why this branch adds so little.
        #
        # Requires the patched QEMU riscos-builder publishes (VM_QEMU_TAR):
        # stock QEMU cannot boot RISC OS on any raspi machine.
        #
        # No -cpu and no accel option: raspi2b fixes the CPU at Cortex-A7 and
        # the board models are TCG-only. -m and -smp must match the board
        # exactly (1G, 4 cores) or QEMU refuses to start, so the conf pins
        # VM_MEMORY=1024 and VM_CPU=4.
        a += ["-machine", "raspi2b"]
        # The ROM arrives through -bios, added above from VM_BIOS -- the raspi
        # machines have no firmware of their own for QEMU to fall back on.
        #
        # SD card, not a disk controller: these boards boot off the SD
        # interface and RISC OS's SDFS is what reads it. QEMU's SD model also
        # insists on a power-of-two image, which is why the prepareImage hook
        # resizes (ROOL's is 1966080000 bytes).
        a += ["-drive", "file=%s,format=qcow2,if=sd" % qcow]
        # The NIC hangs off the on-chip USB hub. A real Pi 2 carries an SMSC
        # LAN9512, RISC OS has a driver for that and for nothing else QEMU
        # offers (no virtio-net, no e1000), so this is not a preference --
        # without it the guest has no networking at all and the build can
        # never reach its agent. The device model ships in the QEMU patch.
        # Taken from net_card() so the conf's VM_NIC stays authoritative,
        # the same as every other branch.
        a += ["-device", "%s,netdev=net0" % nic]
        # Video is the BCM2835 framebuffer via the mailbox, so no -vga and no
        # display device: the machine provides its own.
        if media_kind:
            # Nothing to attach it to, and no installer to run it -- this
            # guest is a prepared disc image. Fail loudly rather than boot a
            # VM that silently ignores the media.
            log("FATAL: armv7/raspi2b has nowhere to attach install media "
                "(%s); this guest installs offline, not from media" % media_kind)
            sys.exit(1)

    elif arch == "powerpc":
        # NetBSD/macppc on QEMU mac99 (G4 + OpenBIOS), TCG only.
        #
        #   * graphics=off puts OpenBIOS and the kernel console on the serial
        #     port (ttya). With a framebuffer present, the 9.4 GENERIC kernel
        #     stopped after "interpret font-adr failed" and never reached the
        #     root prompt.
        #   * Memory: above 256 MB the kernel takes a DSI inside OpenBIOS early
        #     in boot (11.1 and 10.2 install kernels: 128/256 boot, 512/1024
        #     panic), so the conf pins VM_MEMORY=256. mac99 has one CPU.
        #   * NIC: the mac99 default is sungem, and NetBSD's gem fails with
        #     "gem0: cannot reset receiver"; the conf sets VM_NIC=rtl8139,
        #     re(4) in GENERIC.
        #   * Boot: OpenBIOS cannot read FFS. The install boots ofwboot.xcf
        #     from the CD; the installed disk carries a small ISO9660 boot
        #     partition holding the kernel (added by the builder's
        #     afterInstall hook), which OpenBIOS loads directly. Booting from
        #     hd:3 gives the kernel a disk bootpath, so it finds root on wd0a
        #     by itself.
        #   * qemu_boot_hack: the kernel reads it from /options and then skips
        #     canonicalising the bootpath through OpenBIOS. The 11.1 INSTALL
        #     kernel needs that: without it, it takes a DSI inside OpenBIOS
        #     right after attaching openpic. The installed GENERIC must not
        #     have it, or it cannot match the bootpath and asks for root.
        a += ["-machine", "mac99,graphics=off"]
        a += ["-device", "%s,netdev=net0" % nic]
        a += ["-drive", "file=%s,format=qcow2,if=ide,index=0" % qcow]
        if media_kind == "cdrom":
            a += ["-drive", "file=%s,format=raw,if=ide,index=2,media=cdrom" % media_path]
            a += ["-prom-env", "boot-device=cd:,\\ofwboot.xcf",
                  "-prom-env", "boot-file=netbsd",
                  "-prom-env", "qemu_boot_hack=y"]
        else:
            a += ["-prom-env", "boot-device=hd:3,\\NETBSD."]

    elif arch == "alpha":
        # NetBSD/alpha on QEMU clipper (21264, built-in PALcode), TCG only.
        # There is no SRM console to boot from disk, so every boot loads the
        # kernel directly: the install kernel (VM_INSTALL_KERNEL_LINK) with
        # the CD attached, and afterwards GENERIC (VM_KERNEL_LINK) with
        # VM_KERNEL_APPEND naming the root. graphics=off tells the PALcode
        # (the HWRPB console type) to put the console on the serial port.
        # The VGA adapter stays: with -vga none the kernel takes a machine
        # check while probing the ISA bus, right after attaching com0.
        a += ["-machine", "clipper,graphics=off"]
        # The disk goes on a SCSI adapter (mpt(4), sd0) and not on the
        # clipper's own CMD646 IDE. NetBSD's cmdide(4) keeps the controller
        # claimed until a command's xfer is freed; a transfer queued while a
        # FLUSH CACHE runs is refused the controller when the flush ends, and
        # nothing starts it afterwards. All I/O on wd0 then stops for good,
        # with no timeout. sysinst sends one such flush once the sets are
        # extracted, and the installed system does on every cache sync, so
        # both the build and the image hung at random (the build before
        # "Changing local password", about one build in four).
        # mptsas1068 because the install kernel has to see the disk: INSTALL
        # and GENERIC carry siop and mpt but no virtio, NVMe or AHCI.
        # lsi53c810 (siop) installs and boots too; lsi53c895a ends in "scsi
        # bus reset" and am53c974 (pcscp) reports a zero-sized disk.
        # The controller is added before the NIC because anyvm.py attaches
        # the disk before its clipper branch adds the NIC, and QEMU assigns
        # PCI slots in -device order: built this way, the image runs on the
        # same slots it was installed on.
        a += ["-device", "mptsas1068,id=scsi0",
              "-drive", "file=%s,format=qcow2,if=none,id=disk0" % qcow,
              "-device", "scsi-hd,drive=disk0,bus=scsi0.0"]
        a += ["-device", "%s,netdev=net0" % nic]
        if media_kind == "cdrom":
            # The CD stays on the CMD646: ATAPI commands free their xfer
            # before the queue is restarted and do not hit the problem above.
            # Primary slave, where it has always been tested; the secondary
            # channel is disabled ("secondary channel ignored"), so a CD at
            # index=2 never attaches and sysinst finds no install medium.
            a += ["-drive", "file=%s,format=raw,if=ide,index=1,media=cdrom" % media_path]
            a += ["-kernel", _fetch_kernel(env("VM_INSTALL_KERNEL_LINK"), "install")]
            if env("VM_INSTALL_KERNEL_APPEND"):
                a += ["-append", env("VM_INSTALL_KERNEL_APPEND")]
        else:
            # The kernel cannot find its root on its own here: without
            # VM_KERNEL_APPEND it would boot with -append "" and ask for one,
            # and the profile would ship an empty kernel_append to anyvm
            # (which refuses a blank one too).
            if not env("VM_KERNEL_APPEND").strip():
                log("FATAL: VM_ARCH=alpha needs VM_KERNEL_APPEND "
                    "(the root device, e.g. root=/dev/sd0a)")
                sys.exit(1)
            a += ["-kernel", _fetch_kernel(env("VM_KERNEL_LINK"), "run"),
                  "-append", env("VM_KERNEL_APPEND")]

    else:
        # x86_64 (and any other PC-class arch).
        pc_mopts = "pc,accel=%s,hpet=off,smm=off,graphics=on,vmport=off,usb=on" % accel
        if osname == "hurd":
            # gnumach requires the HPET: hpet_init asserts hpet_addr != 0 and
            # panics the kernel when the machine is launched with hpet=off.
            # The amd64 build additionally needs the q35 machine: on i440fx
            # 'pc', rumpdisk's piix IDE DMA cannot address 64-bit physical
            # pages, so >= 3584 MB RAM fails root mounting with "ext2fs:
            # part:1:device:wd0: Input/output error" (bug-hurd 2025-11
            # msg00017; -M q35 is the upstream-confirmed fix). i386 keeps pc
            # (in-kernel gnumach IDE, 2 GB mem cap).
            hurd_mtype = "pc" if arch == "i386" else "q35"
            pc_mopts = ("%s,accel=%s,smm=off,graphics=on,vmport=off,usb=on"
                        % (hurd_mtype, accel))
        a += ["-machine", pc_mopts]
        # Mirrors anyvm.py:5413-5439. A per-conf VM_CPU_MODEL pin wins over
        # the host-aware pick below, so an old kernel can avoid host CPU
        # features it predates (freebsd-builder pins qemu64 for 10.4, whose
        # signal delivery panics on the full modern XSAVE set under -cpu
        # host). The pin is also what _profile_cpu_model() records; anyvm.py
        # does NOT read it back and keeps its own hand-mirrored branches.
        if env("VM_CPU_MODEL"):
            cpu = env("VM_CPU_MODEL")
        elif accel == "kvm":
            if osname == "dragonflybsd":
                # DragonFlyBSD's early-boot init writes to MSRs that vary by
                # runner CPU generation. -cpu host exposes too much; even
                # pmu=off was not enough to stop intermittent #GP-in-wrmsr
                # right after TSC calibration. Lock to a stable named model
                # so guest CPUID is identical across all runner hardware.
                # Note: named CPU models do NOT support `migratable` or
                # `l3-cache` properties (those are -cpu host only).
                cpu = "Broadwell-v4,+hypervisor,+invtsc"
            else:
                cpu = "host,kvm=on,l3-cache=on,+hypervisor,migratable=no,+invtsc"
                if host_nested_amd_with_avx512():
                    # See host_nested_amd_with_avx512(): nested AMD-V corrupts
                    # guest AVX512 XSAVE state. Dropping avx512f alone is NOT
                    # enough: QEMU does not cascade-disable the sub-features,
                    # and kernel code gates on them directly -- Rocky 10's
                    # chacha20poly1305 boot selftest checks avx512vl/bw and
                    # panicked in chacha_8block_xor_avx512vl with avx512f
                    # already masked (local build, 2026-08-24). Disable the
                    # whole family; every name below exists in QEMU >= 8.2
                    # (the fleet floor) and disabling a feature the guest
                    # would not get anyway is a no-op.
                    cpu += (",-avx512f,-avx512dq,-avx512ifma,-avx512cd"
                            ",-avx512bw,-avx512vl,-avx512vbmi,-avx512vbmi2"
                            ",-avx512vnni,-avx512bitalg,-avx512-vpopcntdq"
                            ",-avx512-bf16,-avx512-fp16,-avx512-vp2intersect")
                    log("Nested AMD KVM detected: dropping the AVX512 family "
                        "from -cpu host")
                # Pre-9.5/10.2 NetBSD panics on AMX hosts; see
                # netbsd_amx_mask(). A VM_CPU_MODEL pin overrides.
                cpu += netbsd_amx_mask(osname, env("VM_RELEASE"))
        elif accel == "hvf":
            cpu = "host,+rdrand,+rdseed"
        else:
            cpu = "qemu64,+rdrand,+rdseed"
        # Disable the guest PMU. Exposing the host PMU via -cpu host can
        # trigger intermittent #GP-in-wrmsr crashes during early guest boot
        # (notably DragonFlyBSD) when the runner CPU generation exposes PMU
        # MSRs that KVM refuses writes to.
        if accel in ("kvm", "hvf"):
            cpu += ",pmu=off"
        a += ["-cpu", cpu]
        # PIT lost-tick policy: libvirt-era XML carried
        # `<timer name='pit' tickpolicy='delay'/>`. Without it, QEMU's KVM
        # PIT backend drops lost interrupts, which illumos kernels (OmniOS,
        # OpenIndiana, Solaris) interpret as the system stalling and either
        # spin or hang. `delay` queues missed ticks instead. Cheap to set
        # for every x86 guest; only the KVM backend cares about the global,
        # so it's a no-op under TCG / HVF.
        if accel == "kvm":
            a += ["-global", "kvm-pit.lost_tick_policy=delay"]
        a += ["-device", "%s,netdev=net0" % nic]
        # ReactOS has no virtio-balloon driver, and an unclaimed PCI device
        # makes it pop a modal "New Hardware Wizard" over the desktop that an
        # unattended build has nobody to dismiss. Same reasoning as the
        # virtio-rng skip above (and the same for its fork, LiberNT).
        if osname not in ("reactos", "libernt"):
            a += ["-device", "virtio-balloon-pci"]
        # CDROM / disk IDE-slot placement -- two layouts depending on whether
        # the main disk itself sits on the IDE bus.
        #
        #  * Disk NOT on IDE (e.g. NetBSD, which has no VM_DISK and so defaults
        #    to virtio). Pin the install CDROM to IDE primary master (index=0),
        #    matching the libvirt-era release XML (`<target dev='hda'
        #    bus='ide'/>`) so the guest sees it as cd0a -- NetBSD sysinst's
        #    default mount path. QEMU's `-cdrom` shortcut would instead land it
        #    at index=2 (cd1a), which NetBSD fails to mount, looping in the
        #    "Distribution medium" menu. The virtio disk never shares the IDE
        #    bus, so this cannot disturb the disk's identity.
        #
        #  * Disk ON IDE (dragonflybsd / ghostbsd: VM_DISK=ide). The disk MUST
        #    stay on IDE primary master (index=0) so QEMU hands it the lowest
        #    auto serial (QM00001) in BOTH the install run (CDROM present) and
        #    the startVM reboot (CDROM gone). QEMU assigns `QM%05d` serials in
        #    IDE init order (index 0,1,2,3), independent of disk-vs-cdrom. If
        #    the CDROM stole index=0 the disk would be QM00003 during install
        #    but QM00001 on reboot, so DragonFly's recorded root device
        #    `serno/QM00003` would vanish -> "Root mount failed: 6" hang at
        #    mountroot>. So here the CDROM goes on secondary master via the
        #    `-cdrom` shortcut (index=2) and the disk keeps index=0.
        ide_disk = (dif == "ide")
        if dif == "sata":
            a += ["-drive", "file=%s,format=qcow2,if=none,id=disk0,discard=unmap,detect-zeroes=unmap" % qcow]
            a += ["-device", "ich9-ahci,id=ahci0", "-device", "ide-hd,bus=ahci0.0,drive=disk0"]
        else:
            a += ["-drive", "file=%s,format=qcow2,if=%s,discard=unmap,detect-zeroes=unmap" % (qcow, dif)]
        if media_kind == "cdrom":
            if ide_disk:
                # IDE disk already holds index=0; CDROM goes to secondary
                # master (index=2) so the disk keeps its stable serial.
                a += ["-cdrom", media_path, "-boot", "order=dc,menu=off"]
            else:
                a += ["-drive", "file=%s,format=raw,if=ide,index=0,media=cdrom" % media_path,
                      "-boot", "order=dc,menu=off"]
        elif media_kind == "disk":
            a += ["-drive", "file=%s,format=raw,if=ide" % media_path]
        # VGA device, anyvm.py:5441-5444. NetBSD/Haiku -> std,
        # OpenBSD desktop -> cirrus, default -> virtio (= virtio-vga on x86).
        a += ["-vga", vga_type()]

    # Optional cloud-init NoCloud seed: when VM_SEED_ISO names an existing
    # file (generated at build time by a prepareImage hook -- never committed
    # to git), attach it as a second CDROM on every boot so cloud-init in
    # BASIC-CLOUDINIT guest images can pick up its user-data on first boot.
    # No bootindex / not in -boot order: firmware keeps booting the disk; the
    # seed is data-only. Re-attaching on later boots is harmless (cloud-init
    # runs once per instance-id, and the hook's user-data disables cloud-init
    # in the final artifact anyway). Gated on the env var, so every conf that
    # does not set VM_SEED_ISO is completely unaffected.
    seed = env("VM_SEED_ISO")
    if seed and os.path.exists(seed):
        if arch == "aarch64":
            a += ["-drive", "file=%s,format=raw,if=none,id=seed0,media=cdrom" % seed,
                  "-device", "usb-storage,drive=seed0"]
        else:
            a += ["-drive", "file=%s,format=raw,if=ide,index=2,media=cdrom" % seed]

    # VM_QEMU_NO_REBOOT: end the ISO-install phase at the installer's own
    # reboot. Normally the installer is driven to a shutdown by the answer
    # file, but some installers (ReactOS usetup in unattended mode) finish
    # first stage by rebooting unconditionally -- and with "-boot order=dc"
    # that reboot lands back on the install CD and restarts setup in an
    # infinite reformat loop. "-no-reboot" makes QEMU exit instead, which is
    # exactly the signal main() already waits for right after the installOpts
    # hook (_wait_vm_down(what="install")). Only ever added for the cdrom
    # (install) launch: the later startVM boots the disk with no media and
    # must be free to reboot normally.
    if media_kind == "cdrom" and env("VM_QEMU_NO_REBOOT"):
        a += ["-no-reboot"]

    # VM_QEMU_INSTALL_ARGS: extra QEMU arguments for that same launch only,
    # e.g. the SMBIOS SKU that makes the NextBSD live ISO's loader count
    # down. The later boots, and so the exported .qemu recipe, never see them.
    if media_kind == "cdrom" and env("VM_QEMU_INSTALL_ARGS"):
        a += shlex.split(env("VM_QEMU_INSTALL_ARGS"))

    # VNC display number = port - 5900 (display :N <-> TCP 5900+N).
    a += ["-display", "vnc=127.0.0.1:%d" % (vncport - 5900)]
    if not console and arch != "aarch64":
        a += ["-device", "usb-tablet"]
    return a


# ----------------------------------------------------------------------------
# Guest hardware profile
# ----------------------------------------------------------------------------
#
# build_qemu_args() (above) and anyvm.py's launch path independently decide the
# guest's QEMU hardware shape -- machine type, CPU model, disk bus, NIC, VGA,
# RNG, firmware kind -- from the same per-(os,arch,release) facts. They were
# kept in lock-step BY HAND (every helper here and in build_qemu_args carries a
# "Mirrors anyvm.py:NNNN" note), and they silently drifted: an image would
# build + verify green here, then fail to boot under anyvm.py because the two
# argv assemblers disagreed on one device.
#
# build_guest_profile() captures those decisions ONCE, at build time, from the
# code that actually produced the image, and exportOVA() ships it beside the
# qcow2 as <output>.profile.json (a published release asset). anyvm.py reads it
# and drives its launch from this single source of truth, so a new guest only
# needs its conf + build.py -- never a parallel edit in anyvm.py.
#
# The profile records ONLY host-independent guest-shape facts. Everything that
# depends on the MACHINE RUNNING the VM stays owned by anyvm.py: the QEMU
# binary, acceleration (kvm/hvf/whpx/tcg) and the host-tied `-cpu host` model,
# firmware file discovery, ports, display/VNC, and every user --flag override.

GUEST_PROFILE_VERSION = 1


def _profile_machine():
    """(machine_type, machine_opts) with accel EXCLUDED -- the host picks the
    accelerator at run time. Mirrors the -machine strings build_qemu_args()
    assembles per arch."""
    arch = env("VM_ARCH") or "x86_64"
    osname = env("VM_OS_NAME")
    if arch == "aarch64":
        opts = "gic-version=3,usb=on"
        if obsd_acpi_off() or netbsd9_acpi_off():
            opts += ",acpi=off"
        return "virt", opts
    if arch == "riscv64":
        return "virt", "usb=on,acpi=off"
    if arch == "armv7":
        # A real board, not `virt`: RISC OS drives BCM2835 peripherals
        # directly. No options at all -- raspi2b fixes CPU, RAM and core count
        # itself, and it is TCG-only, so there is nothing here for the host to
        # vary.
        return "raspi2b", ""
    if arch == "loongarch64":
        return "virt", ""
    if arch == "s390x":
        return "s390-ccw-virtio", ""
    if arch == "sparc64":
        return "sun4u", ("usb=off" if osname == "openbsd" else "")
    if arch == "powerpc":
        return "mac99", "graphics=off"
    if arch == "alpha":
        return "clipper", "graphics=off"
    if arch in ("powerpc64", "powerpc64le", "ppc64", "ppc64le"):
        return "pseries", ("usb=off,cap-cfpc=broken,cap-sbbc=broken,"
                           "cap-ibs=broken,cap-ccf-assist=off")
    if osname == "hurd":
        # gnumach requires the HPET; amd64 additionally needs q35 (see the
        # hurd branch in build_qemu_args).
        return ("pc" if arch == "i386" else "q35",
                "smm=off,graphics=on,vmport=off,usb=on")
    if env("VM_MICROVM"):
        # QEMU 'microvm' machine: no PCI, no ACPI, virtio over MMIO, direct
        # kernel boot (PVH -kernel). The BUILD itself still runs on 'pc' --
        # the installer ISO needs a BIOS bootloader and the enablessh VNC
        # injection needs a VGA console -- so this machine type describes
        # only the published RUNTIME shape anyvm.py launches. The kernel
        # anyvm boots is a separate release asset (kernel_asset below),
        # published by the builder's release-files job, NOT by build.py.
        # Boot-to-ssh measured 4x faster than pc/GENERIC on netbsd 11.0
        # (7.4s vs 29.6s under KVM, 2026-08-31).
        return "microvm", "rtc=on,acpi=off,pic=off"
    return "pc", "hpet=off,smm=off,graphics=on,vmport=off,usb=on"


def _profile_cpu_model():
    """Guest-mandated CPU MODEL (the software model), or None to let anyvm.py
    pick a host-aware one. A VM_CPU_MODEL conf override wins. build_qemu_args()
    uses `host` under KVM/HVF, but that is host-specific and is NEVER recorded:
    anyvm.py keeps `host` under hardware accel and falls back to this model
    under TCG (the common case on an end user's machine)."""
    m = env("VM_CPU_MODEL")
    if m:
        return m
    arch = env("VM_ARCH") or "x86_64"
    osname = env("VM_OS_NAME")
    if arch == "aarch64":
        return "neoverse-n1" if osname == "openbsd" else "max"
    if arch == "riscv64":
        return "rv64"
    if arch == "loongarch64":
        # QEMU docs/system/loongarch/virt.rst: the virt machine's CPU type.
        return "la464"
    if arch == "s390x":
        return "qemu"
    if arch in ("powerpc64", "powerpc64le", "ppc64", "ppc64le"):
        return "power9"
    # sparc64 (sun4u carries no -cpu), armv7 (raspi2b fixes it at Cortex-A7)
    # and x86_64 (anyvm.py picks qemu64 under TCG, host/Broadwell-v4 under
    # KVM -- all host-aware) record no model.
    return None


def _profile_rng():
    """virtio-rng transport: 'pci', 'ccw' (s390x), or 'none'. Mirrors the
    build_qemu_args() rng gating (skipped for solaris and sparc64; CCW bus on
    s390x)."""
    arch = env("VM_ARCH") or "x86_64"
    if arch == "s390x":
        return "ccw"
    if env("VM_MICROVM"):
        # microvm has no PCI bus; the rng rides the MMIO virtio transport
        # (virtio-rng-device). Verified attaching as viornd0 on netbsd 11.0.
        return "mmio"
    if (env("VM_OS_NAME") in ("solaris", "reactos", "libernt")
            or arch in ("sparc64", "armv7", "powerpc", "alpha")):
        # armv7 is raspi2b, which has no PCI bus at all -- QEMU aborts at
        # launch rather than merely leaving the device unclaimed.
        return "none"
    return "pci"


def _profile_firmware_kind():
    """Firmware ROLE the guest needs (not a path -- anyvm.py discovers the
    actual file on the host): 'bios' (explicit -bios override, e.g. the patched
    OpenBIOS for openbsd/sparc64), 'edk2-pflash' (aarch64), 'uboot' (riscv64
    -kernel payload; anyvm.py may prefer EDK2 when present), or 'default'
    (firmware QEMU bundles for the machine -- SeaBIOS / SLOF / s390-ccw)."""
    arch = env("VM_ARCH") or "x86_64"
    if env("VM_BIOS"):
        return "bios"
    if arch == "aarch64":
        return "edk2-pflash"
    if arch == "riscv64":
        return "uboot"
    if arch == "loongarch64":
        # EDK2 CODE image loaded via -bios (no pflash vars store).
        return "edk2-bios"
    return "default"


def _profile_qemu_min_version():
    """Minimum QEMU version this guest needs ("X.Y[.Z]"), or None when the
    runner's stock QEMU sufficed. Parsed from the conf's VM_QEMU_TAR /
    VM_QEMU_BIN pin: the builder pins a newer QEMU for guests the distro's
    stock build cannot run (ubuntu ppc64le 22.04 / s390x all / riscv64 26.04 --
    TCG miscompiles or a missing CPU model). anyvm.py must apply the same floor
    (its ensure_pinned_qemu downloads a matching build) or the guest boots on a
    too-old QEMU and fails -- a classic build-green / run-broken split."""
    src = env("VM_QEMU_TAR") or env("VM_QEMU_BIN") or ""
    m = re.search(r"qemu-(\d+\.\d+(?:\.\d+)?)", src)
    return m.group(1) if m else None


def _profile_balloon():
    """Whether build_qemu_args() attaches virtio-balloon-pci. x86 always; riscv64
    except NetBSD (its GENERIC64 cannot drive the PCI balloon); never on aarch64
    / s390x / sparc64 / pseries."""
    arch = env("VM_ARCH") or "x86_64"
    if env("VM_MICROVM"):
        # No PCI bus on microvm, so no virtio-balloon-pci (and no MMIO
        # balloon is attached either -- keep the device set minimal).
        return False
    if env("VM_OS_NAME") in ("reactos", "libernt"):
        # No virtio-balloon driver; an unclaimed PCI device raises a modal
        # New Hardware Wizard over the desktop (LiberNT is a ReactOS fork).
        return False
    if arch in ("x86_64", "i386"):
        # i386 (hurd) runs through the same PC-class else-branch of
        # build_qemu_args(), which attaches the balloon unconditionally.
        return True
    if arch == "riscv64" and env("VM_OS_NAME") != "netbsd":
        return True
    return False


def build_guest_profile():
    """Normalized, host-independent description of the guest's QEMU hardware
    shape (see the section comment above). Reuses the same helpers
    build_qemu_args() calls -- net_card(), disk_if(), vga_type(),
    obsd_acpi_off(), netbsd9_acpi_off() -- so disk/NIC/VGA/ACPI carry ZERO
    drift; the rest mirrors build_qemu_args()'s per-arch blocks."""
    arch = env("VM_ARCH") or "x86_64"
    osname = env("VM_OS_NAME")
    mtype, mopts = _profile_machine()
    # NetBSD/riscv64 GENERIC64 has no PCI virtio bus, so build_qemu_args() drives
    # virtio over the MMIO transport there (virtio-blk-device / virtio-net-device).
    # The microvm machine has no PCI bus at all, so its runtime shape is MMIO
    # too (the BUILD still runs on pc -- see _profile_machine()).
    mmio = (osname == "netbsd" and arch == "riscv64") or bool(env("VM_MICROVM"))
    nic = net_card()
    if env("VM_MICROVM"):
        # The microvm machine has NO PCI bus, so the runtime NIC is always the
        # MMIO virtio device -- INDEPENDENT of whatever the build ran on. The
        # build uses the pc machine and whatever net_card() picks there (e1000
        # for netbsd/x86_64), and that is deliberately left alone: deriving the
        # profile's NIC from the build's would force a microvm conf to set
        # VM_NIC=virtio purely to steer this field, which makes the variant's
        # BUILD differ from the plain release's for no runtime reason. It does
        # not need to match: these guests configure the network by interface
        # discovery (netbsd runs a global dhcpcd), so an image installed with
        # wm0 brings up vioif0 at run time -- verified by booting the plain
        # e1000-built 11.0 image under microvm and watching vioif0 take a
        # lease. Keeps netbsd's ctrl_vq=off decoration (the vioif control-queue
        # wedge applies to the MMIO transport too).
        nic = netbsd_ctrl_vq_off("virtio-net-device")
    elif mmio and nic.startswith("virtio-net-pci"):
        # startswith, NOT ==: net_card() returns the model WITH option
        # flags ("virtio-net-pci,ctrl_vq=off" on netbsd), so an exact
        # match silently skipped the translation and the profile shipped
        # a PCI NIC name for a guest with no PCI virtio bus -- anyvm.py
        # took it verbatim and booted netbsd riscv64 with no NIC at all
        # (netbsd-vm run 30776357735, dhcpcd "no valid interfaces found").
        nic = nic.replace("virtio-net-pci", "virtio-net-device", 1)
    # disk bus. build_qemu_args()'s sparc64 (sun4u) branch hardwires the disk
    # to IDE (wd0) and never consults disk_if(), whose generic default would
    # say virtio -- record the real bus here.
    dif = "ide" if arch in ("sparc64", "powerpc") else disk_if()
    if arch == "alpha":
        dif = "scsi"           # mptsas1068 + scsi-hd, see build_qemu_args()
    # Effective VGA device, normalized the way build_qemu_args() emits it.
    if arch == "sparc64":
        vga = "none"
    elif arch == "powerpc":
        vga = None             # mac99,graphics=off: no framebuffer
    elif arch == "alpha":
        vga = "cirrus"         # clipper's own adapter, unused (graphics=off)
    elif arch in ("riscv64", "loongarch64", "s390x", "powerpc64",
                  "powerpc64le", "ppc64", "ppc64le"):
        vga = None             # console-only arches add no video device
    elif arch == "aarch64":
        v = vga_type()
        vga = "virtio-gpu-pci" if v in ("virtio", "virtio-gpu", "std", "") else v
    elif env("VM_MICROVM"):
        vga = None             # microvm has no PCI/ISA VGA; console is serial
    else:
        vga = vga_type()       # x86: std / cirrus / virtio
    # Hard guest limits. sun4u (sparc64) is uniprocessor and its early
    # OpenFirmware pmap bootstrap panics above ~2 GB (1 GB for openbsd).
    mem_cap = None
    cpu_cap = None
    if arch == "sparc64":
        mem_cap = 1024 if osname == "openbsd" else 2048
        cpu_cap = 1
    if arch == "powerpc":
        # mac99 has one CPU, and the macppc kernel panics inside OpenBIOS
        # with more than 256 MB (see build_qemu_args()).
        mem_cap = 256
        cpu_cap = 1
    if arch == "alpha":
        # One CPU. clipper takes up to 4 and NetBSD/alpha 11.1 GENERIC brings
        # all 4 online under TCG, but with more than one sshd now and then
        # rejects its own config at boot ("/etc/ssh/sshd_config line 32:
        # invalid time value", for LoginGraceTime 600) and the boot never
        # reaches ssh: 2 of about 20 boots with -smp 4, 0 of 12 with -smp 1.
        cpu_cap = 1
    if osname == "hurd":
        # Stock gnumach is uniprocessor (SMP is an experimental add-on
        # package), and the 32-bit i386 kernel cannot address big RAM.
        cpu_cap = 1
        if arch == "i386":
            mem_cap = 2048
    if osname == "libernt" and arch in ("", "x86_64"):
        # LiberNT's HAL bug-checks in HalAllocateAdapterChannel (NULL
        # spinlock in the map-register path) as soon as a 32-bit DMA device
        # -- its e1000 or UHCI driver -- gets a buffer above 4 GB. On the
        # `pc` machine RAM stays below the 4 GB line only up to 3.5 GB;
        # measured 2026-11-28 under TCG: 2048 and 3072 MB boot, 3584 MB
        # bug-checks every time. The conf's VM_MEMORY honours the same cap.
        mem_cap = 3072
    profile = {
        "anyvm_profile_version": GUEST_PROFILE_VERSION,
        "os": osname,
        "arch": arch,
        "release": env("VM_RELEASE"),
        "machine_type": mtype,
        "machine_opts": mopts,
        "cpu_model": _profile_cpu_model(),
        "disk_if": dif,
        "virtio_transport": "mmio" if mmio else "pci",
        "net_card": nic,
        "net_bus": "pciB" if arch == "sparc64" else None,
        "vga": vga,
        "rng": _profile_rng(),
        "firmware_kind": _profile_firmware_kind(),
        "qemu_min_version": _profile_qemu_min_version(),
        "balloon": _profile_balloon(),
        # RTC epoch the guest expects: windows/reactos/libernt/haiku read the
        # CMOS clock as local time, everything else as UTC. Mirrors
        # build_qemu_args()'s rtc_base and anyvm.py's.
        "rtc_base": ("localtime" if osname in ("windows", "reactos",
                                               "libernt", "haiku")
                     else "utc"),
        "console": bool(env("VM_USE_CONSOLE_BUILD")),
        # Remote-exec channel into the guest: "ssh" for everything except
        # VM_TRANSPORT=telnet guests (plan9: telnetd on 23, exportfs 9P on
        # 564, no sshd at all).
        "transport": "telnet" if env("VM_TRANSPORT") == "telnet" else "ssh",
        "mem_cap_mb": mem_cap,
        "cpu_cap": cpu_cap,
    }
    if arch == "powerpc":
        # Where OpenBIOS finds the kernel: the boot partition the builder's
        # afterInstall hook added to the disk (see build_qemu_args()).
        profile["prom_env"] = ["boot-device=hd:3,\\NETBSD."]
        if env("VM_BIOS"):
            # The OpenBIOS the conf builds on (QEMU < 11.1 bundles one that
            # cannot match the boot disk to the bootpath); netbsd-builder
            # publishes it beside the image under this name.
            profile["bios_asset"] = os.path.basename(env("VM_BIOS"))
    if arch == "alpha":
        # No SRM console to boot the disk from, so the kernel is a separate
        # release asset, as for microvm.
        suffix = "-" + arch
        profile["kernel_asset"] = "%s-%s%s-kernel" % (
            osname, env("VM_RELEASE"), suffix)
        profile["kernel_append"] = env("VM_KERNEL_APPEND")
    if env("VM_MICROVM"):
        # microvm boots by direct kernel load (-kernel), not a bootloader.
        # The kernel is a SEPARATE release asset published by this builder's
        # release-files job (uploadfiles.yml), named like the image sidecars
        # so anyvm.py fetches it from the same pinned release. The append
        # line is conf-owned (VM_MICROVM_APPEND): the root device is a
        # per-image fact (GPT wedge dk0 on netbsd, NOT the wiki's ld0a).
        append = env("VM_MICROVM_APPEND")
        if not append:
            # A microvm profile without an append line ships a broken
            # runtime shape; fail the profile write loudly (exportOVA logs
            # the exception; anyvm then falls back to the plain pc boot,
            # which this image also supports -- degraded, not broken).
            raise ValueError("VM_MICROVM is set but VM_MICROVM_APPEND is "
                             "empty; the conf must provide the kernel "
                             "append line (e.g. root=dk0 console=com rw)")
        suffix = "" if arch == "x86_64" else "-" + arch
        profile["kernel_asset"] = "%s-%s%s-kernel" % (
            osname, env("VM_RELEASE"), suffix)
        profile["kernel_append"] = append
    return profile


def _profile_sanity_check(profile, cmdline_path):
    """Best-effort same-file drift guard: warn (never fail) when a profile
    value is absent from the QEMU command line build_qemu_args() actually
    launched. Catches build_guest_profile() falling out of step with
    build_qemu_args() at CI time, where it is cheap to notice."""
    if env("VM_MICROVM"):
        # The profile deliberately describes a RUNTIME shape (microvm, MMIO
        # virtio, direct kernel boot) that differs from the pc machine the
        # build itself ran on, so every check below would cry drift. The
        # runtime shape is verified end to end by anyvm's testrun instead.
        return
    try:
        with open(cmdline_path) as f:
            cl = f.read()
    except OSError:
        return
    checks = [("machine_type", profile.get("machine_type")),
              ("cpu_model", profile.get("cpu_model")),
              ("net_card", profile.get("net_card"))]
    for name, val in checks:
        if val and val not in cl:
            log("WARNING: guest profile %s=%r not found in launched cmdline "
                "(build_guest_profile drifted from build_qemu_args?)" % (name, val))


def launch_qemu(media_kind=None, media_path=None):
    """Launch QEMU detached so it survives this Python process."""
    osname = env("VM_OS_NAME")
    qbin = resolve_qemu_bin()
    cmd = [qbin] + build_qemu_args(media_kind, media_path)
    with open(state(osname, "cmdline"), "w") as f:
        f.write(" ".join(cmd) + "\n")
    log("Launching QEMU for %s:" % osname)
    log(" ".join(cmd))
    qemulog = wf("%s.qemu.log" % osname)
    logf = open(qemulog, "ab")
    p = subprocess.Popen(cmd, stdin=DEVNULL, stdout=logf, stderr=logf,
                         start_new_session=True)
    write_state(osname, "pid", p.pid)
    time.sleep(1)
    if p.poll() is not None:
        log("QEMU failed to start for %s; tail of %s:" % (osname, qemulog))
        log(tail_file(qemulog, 50))
        return 1
    log("QEMU started: pid=%d vnc=127.0.0.1::%s monitor=%s serial=%s"
        % (p.pid, read_state(osname, "vncport"), read_state(osname, "monport"),
           read_state(osname, "serport")))
    return 0


# ============================================================================
# (D) Multi-threaded HTTP downloader (replaces axel)
# ============================================================================

DL_THREADS = 8
DL_CHUNK_MIN = 4 * 1024 * 1024
DL_BUF = 1024 * 1024
DL_CONN_TIMEOUT = 60
DL_READ_TIMEOUT = 600
DL_ATTEMPTS = 3
DL_USER_AGENT = "build.py/1 (+anyvm)"


def _http_probe(url):
    try:
        req = urllib.request.Request(
            url, headers={"Range": "bytes=0-0", "User-Agent": DL_USER_AGENT})
        with urllib.request.urlopen(req, timeout=DL_CONN_TIMEOUT) as resp:
            status = resp.getcode()
            cr = resp.headers.get("Content-Range")
            cl = resp.headers.get("Content-Length")
            if status == 206 and cr and "/" in cr:
                try: return int(cr.rsplit("/", 1)[1]), True
                except ValueError: pass
            if cl is not None:
                try: return int(cl), False
                except ValueError: pass
    except Exception:
        pass
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": DL_USER_AGENT})
        with urllib.request.urlopen(req, timeout=DL_CONN_TIMEOUT) as resp:
            cl = resp.headers.get("Content-Length")
            ar = (resp.headers.get("Accept-Ranges") or "").lower()
            size = int(cl) if cl is not None else None
            return size, (ar == "bytes")
    except Exception:
        return None, False


def _http_get_stream(url, start=None, end=None):
    headers = {"User-Agent": DL_USER_AGENT}
    if start is not None:
        headers["Range"] = "bytes=%d-" % start if end is None else "bytes=%d-%d" % (start, end)
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=DL_READ_TIMEOUT)


def _download_chunk(url, fpath, start, end):
    expected = end - start + 1
    last_err = None
    for attempt in range(DL_ATTEMPTS):
        try:
            written = 0
            with _http_get_stream(url, start, end) as resp, open(fpath, "r+b") as f:
                # A server that ignores Range answers 200 with the WHOLE file.
                # Written at `start` it runs past the chunk, and the clean
                # retry cannot shrink the file back: openindiana 202510 via
                # Cloudflare ended at 929996550 + 4 chunks = 1394994826 bytes.
                # Refuse the body unread and retry; never write past the chunk.
                # A 206 for some OTHER range is refused too: with the capped
                # read below it would land at `start` with the right length
                # and the wrong bytes.
                cr = resp.headers.get("Content-Range") or ""
                if resp.getcode() != 206 or not cr.startswith(
                        "bytes %d-%d/" % (start, end)):
                    raise IOError("range [%d-%d] not honoured: HTTP %d %s" % (
                        start, end, resp.getcode(), cr or "(no Content-Range)"))
                f.seek(start)
                while written < expected:
                    buf = resp.read(min(DL_BUF, expected - written))
                    if not buf: break
                    f.write(buf)
                    written += len(buf)
            # A short read (server/connection ends the range early without an
            # error) must NOT count as success: download() pre-truncates the file
            # to the full size, so a short chunk silently leaves zeros in its
            # region and corrupts the image undetectably (the final size check
            # always passes on the pre-sized file). Fail loudly so the retry loop
            # -- and ultimately download()'s rc -- catches it.
            if written != expected:
                raise IOError("short chunk [%d-%d]: got %d of %d bytes" % (
                    start, end, written, expected))
            return
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err if last_err else RuntimeError("download failed")


def _download_single(url, fpath):
    with _http_get_stream(url) as resp, open(fpath, "wb") as f:
        while True:
            buf = resp.read(DL_BUF)
            if not buf: break
            f.write(buf)


# Waits between whole-file attempts. A CDN answering 524 / 525 means its
# origin is overloaded or unreachable for a while (dlc.openindiana.org with
# six matrix jobs pulling at once), so seconds rarely help; minutes might.
DL_RETRY_WAITS = (30, 60, 120)


def _dl_transient(e):
    """Only a URL that does not exist (404 / 410) is final. Anything else
    -- 5xx, a timeout, a reset, or a 4xx a mirror throttles with
    (archive.netbsd.org's mid-transfer 402) -- is worth another attempt."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code not in (404, 410)
    return True


def _download_resume(url, fpath, total):
    """Single-connection download that RESUMES via Range after a dropped or
    short connection. Needed for mirrors like archive.netbsd.org that cap each
    connection at a few MB and reset it mid-transfer (seen as ~9 MiB then SSL
    UNEXPECTED_EOF / HTTP 402). Keeps re-requesting `Range: bytes=<got>-` until
    the full size arrives; gives up only after DL_ATTEMPTS rounds with no
    progress."""
    open(fpath, "wb").close()   # start from an empty file
    got = 0
    stalls = 0
    restarts = 0
    while got < total:
        start = got
        try:
            with _http_get_stream(url, got, None) as resp, open(fpath, "r+b") as f:
                cr = resp.headers.get("Content-Range") or ""
                if resp.getcode() == 206 and not cr.startswith("bytes %d-" % got):
                    raise IOError("resume at %d answered with %s" % (
                        got, cr or "no Content-Range"))
                if got and resp.getcode() != 206:
                    # Range ignored: this body starts at byte 0, not at
                    # `got`. Appending it would corrupt the image silently,
                    # so start over from this same response (bounded).
                    restarts += 1
                    if restarts > DL_ATTEMPTS:
                        raise IOError("range ignored %d times" % restarts)
                    log("download: range ignored at %d/%d (HTTP %d), "
                        "restarting from 0" % (got, total, resp.getcode()))
                    f.truncate(0)
                    got = start = 0
                f.seek(got)
                while True:
                    buf = resp.read(DL_BUF)
                    if not buf: break
                    f.write(buf)
                    got += len(buf)
        except Exception as e:
            if not _dl_transient(e):
                raise
            log("download stream error at %d/%d: %s (resuming)" % (got, total, e))
        if got > start:
            stalls = 0
        else:
            stalls += 1
            if stalls >= DL_ATTEMPTS:
                raise IOError("download stalled at %d/%d bytes" % (got, total))
            time.sleep(2 * stalls)


def _download_whole(url, fpath, size, resumable):
    """Single-stream download, retried on transient errors with bounded
    waits; exits the build on failure. `resumable` only when the probe saw
    Range work -- some servers refuse any Range but serve a plain GET. A
    plain stream that just ends early raises nothing, so a known size is
    checked here, where a short file can still be retried."""
    for attempt in range(len(DL_RETRY_WAITS) + 1):
        try:
            if resumable:
                _download_resume(url, fpath, size)
            else:
                _download_single(url, fpath)
            if size is not None and os.path.getsize(fpath) != size:
                raise IOError("got %d of %d bytes" % (
                    os.path.getsize(fpath), size))
            return
        except Exception as e:
            if attempt == len(DL_RETRY_WAITS) or not _dl_transient(e):
                log("FATAL: download failed: %s -- %s" % (url, e))
                sys.exit(1)
            log("download attempt %d failed: %s -- retrying in %ds" % (
                attempt + 1, e, DL_RETRY_WAITS[attempt]))
            time.sleep(DL_RETRY_WAITS[attempt])


def download(link=None, fileout=None):
    """Multi-threaded HTTP downloader. 8 parallel Range requests when the
    server supports byte ranges; single-stream otherwise."""
    if not fileout:
        log("Usage: download link localfile"); return 1
    log("Downloading %s" % link)
    size, ranges_ok = _http_probe(link)
    if size is None or not ranges_ok or size < DL_CHUNK_MIN:
        _download_whole(link, fileout, size, ranges_ok and size is not None)
        log("Download finished"); return 0
    with open(fileout, "wb") as f: f.truncate(size)
    chunk = (size + DL_THREADS - 1) // DL_THREADS
    pieces = []
    for i in range(DL_THREADS):
        s = i * chunk
        if s >= size: break
        e = min(s + chunk, size) - 1
        pieces.append((s, e))
    log("size=%d, %d threads, chunk=%d bytes" % (size, len(pieces), chunk))
    rc = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(pieces)) as ex:
        futs = [ex.submit(_download_chunk, link, fileout, s, e) for (s, e) in pieces]
        for fut in concurrent.futures.as_completed(futs):
            try: fut.result()
            except Exception as e:
                log("chunk failed: %s" % e); rc = 1
    if rc != 0:
        # Some mirrors (e.g. archive.netbsd.org) rate-limit / reject concurrent
        # Range requests -- observed as "HTTP 402 Payment Required" on 7 of 8
        # chunks, or each connection capped at ~9 MiB then reset. Retry the whole
        # file as a single stream WITH resume, which stays under the per-client
        # limit and reconnects through mid-transfer drops.
        log("multi-threaded download failed; retrying single-stream with resume...")
        _download_whole(link, fileout, size, True)
    try:
        actual = os.path.getsize(fileout)
        if actual != size:
            log("FATAL: download size mismatch for %s: expected %d, got %d" % (
                link, size, actual))
            sys.exit(1)
    except OSError:
        pass
    log("Download finished")
    return 0


# ============================================================================
# (E) Console session (was screen + nc; now an in-process thread)
# ============================================================================
#
# This is the central win of moving everything into one process:
# what used to be a detached daemon subprocess (so it could survive multiple
# `python3 vbox.py xxx` CLI calls) is now just a thread inside a
# ConsoleSession kept in a module-level dict, keyed by osname. The dict and
# the running QEMU socket live as long as this Python process does.
#
# Three roles the old `screen -dmLS NAME -L -Logfile FILE nc 127.0.0.1
# <serport>` covered:
#   (1) hold a long-lived TCP connection to QEMU's serial socket  -> self.ser
#   (2) record every byte the guest emits to a log file           -> reader thread
#   (3) provide a re-entrant input channel (`screen -X stuff`)    -> send()

def serial_log(osname):
    """The QEMU-written serial log file. Set up by build_qemu_args() via
    `-chardev socket,...,logfile=...` and truncated each launch_qemu()."""
    return wf("%s.serial.log" % osname)


_console_sessions = {}     # osname -> ConsoleSession
_console_sessions_lock = threading.Lock()


class ConsoleSession(object):
    """Holds the persistent host-side connection to QEMU's serial socket so
    string()/enter()/... can inject bytes whenever they want.

    QEMU writes the full serial byte stream to <osname>.serial.log on its own
    (chardev logfile=), so we don't persist it again. But we still need to
    *drain* the socket continuously: the chardev is full-duplex and QEMU will
    keep writing guest output to it; if no one reads, the host-side TCP buffer
    fills up and the guest console eventually blocks. The drain thread reads
    and discards."""

    def __init__(self, serport):
        self.ser = socket.create_connection(("127.0.0.1", serport), timeout=5.0)
        self.ser.settimeout(1.0)
        self._stop = threading.Event()
        self._send_lock = threading.Lock()
        self._t = threading.Thread(target=self._drain, daemon=True,
                                   name="console-drain-%s" % (env("VM_OS_NAME") or "vm"))
        self._t.start()

    def _drain(self):
        try:
            while not self._stop.is_set():
                try:
                    data = self.ser.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break  # QEMU closed (VM gone)
        finally:
            self._stop.set()

    def send(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        # Emit one byte at a time with a small inter-byte delay. Raw-burst
        # sendall() makes QEMU forward the whole string into the guest UART
        # within microseconds, which races getty/login on slow consoles
        # (NetBSD evbarm plcom0, OpenBSD wscons, ...) and the line discipline
        # silently drops the tail. The 40ms cadence matches what vncdotool
        # uses (--delay=40) and is empirically slow enough that every byte
        # is echoed and acted on by login. Override with VM_CONSOLE_DELAY
        # (ms) if some guest needs slower.
        try:
            delay = float(env("VM_CONSOLE_DELAY") or "40") / 1000.0
        except (TypeError, ValueError):
            delay = 0.040
        with self._send_lock:
            try:
                for b in data:
                    self.ser.sendall(bytes([b]))
                    if delay > 0:
                        time.sleep(delay)
            except OSError:
                self._stop.set()

    def close(self):
        self._stop.set()
        try:
            self.ser.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.ser.close()
        except OSError:
            pass
        self._t.join(timeout=2.0)


def _send_console(s):
    """Inject bytes into the guest's console (console-build mode only)."""
    osname = env("VM_OS_NAME")
    if not osname: return
    with _console_sessions_lock:
        sess = _console_sessions.get(osname)
    if sess:
        sess.send(s)


def openConsole():
    """Open the host-side serial connection used by string()/enter()/... in
    console-build mode. No-op in VNC mode -- QEMU already serves VNC on :0."""
    osname = _check_osname("openConsole")
    if not osname: return 1
    if env("VM_USE_CONSOLE_BUILD"):
        closeConsole()
        try:
            serport = int(read_state(osname, "serport"))
        except ValueError:
            log("openConsole: no serport for %s" % osname); return 1
        try:
            sess = ConsoleSession(serport)
        except OSError as e:
            log("openConsole: cannot connect to serial 127.0.0.1:%d (%s)" % (serport, e))
            return 1
        with _console_sessions_lock:
            _console_sessions[osname] = sess
    return 0


def closeConsole():
    osname = env("VM_OS_NAME")
    if not osname: return 0
    with _console_sessions_lock:
        sess = _console_sessions.pop(osname, None)
    if sess:
        sess.close()
    return 0


# ============================================================================
# (F) setup (apt/brew)
# ============================================================================

def setup(install_ocr=None):
    """Install host dependencies. Each package-manager step is echoed to the
    log as it starts (and whatever it prints streams live), so a slow or hung
    install is identifiable from the last command shown instead of the phase
    sitting silent. The apt -q / pip -q flags stay on, so the log is not
    flooded with per-package chatter -- only the step markers and any errors
    appear. Alias the quiet run-helpers to their loud variants for the length
    of this function so the call sites below need no change."""
    _run_quiet = _run_loud
    _sh_quiet = _sh_loud
    log("setup: installing host dependencies (each step echoed below)")
    if is_linux():
        apt_env = dict(os.environ)
        apt_env["DEBIAN_FRONTEND"] = "noninteractive"
        # Not `sudo -E`: ubuntu-26.04 ships sudo-rs, which ignores -E
        # ("preserving the entire environment is not supported"), so
        # DEBIAN_FRONTEND never reached apt-get. env(1) on the sudo command
        # line passes it under both sudo-rs and classic sudo.
        apt_cmd = ["sudo", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
        _run_quiet(apt_cmd + ["update", "-q"], env=apt_env)
        _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                    "zstd", "qemu-utils", "qemu-system-x86", "sshpass",
                    "netcat-openbsd"], env=apt_env)
        if install_ocr:
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "tesseract-ocr", "python3-pil",
                        "tesseract-ocr-eng", "python3-pip"], env=apt_env)
            # Use opencv-python-HEADLESS, not the full opencv-python wheel: the
            # full wheel needs libGL.so.1, which headless CI runners (GitHub
            # Actions) lack, so `import cv2` raises ImportError there. cv2 is
            # used by ocr_py and transitively by paddleocr, so a clean import
            # matters either way.
            pip = sys.executable + " -m pip install -q"
            if _sh_quiet(pip + " --break-system-packages "
                         "pytesseract opencv-python-headless vncdotool") != 0:
                _sh_quiet(pip + " pytesseract opencv-python-headless vncdotool")
            if env("VM_OCR") == "paddle":
                # Neural OCR (see ocr_paddle) for installer dialogs whose dim /
                # low-contrast text tesseract cannot read. Install the engine,
                # then warm it once so the PP-OCRv6 medium models download here
                # during setup rather than stalling the first waitForText poll.
                # Use `sys.executable -m pip`, not bare `pip3`: on GitHub
                # runners pip3 and the python3 running build.py can resolve to
                # different interpreters / site-packages.
                log("setup: installing PaddleOCR -- the paddlepaddle wheel is "
                    "hundreds of MB, expect this step to take a few minutes")
                if _sh_quiet(pip + " --break-system-packages "
                             "paddlepaddle 'paddleocr>=3.7'") != 0:
                    _sh_quiet(pip + " paddlepaddle 'paddleocr>=3.7'")
                # pip lands paddle in the user site-packages
                # (~/.local/lib/pythonX.Y/site-packages). On a fresh CI runner
                # that directory does not exist when this interpreter starts, so
                # site.py never puts it on sys.path; pip then creates it mid-run,
                # but this process's sys.path is already fixed, so every
                # `import paddleocr` fails with ModuleNotFoundError even though
                # pip returned 0 (exactly the CI failure: all OCR fell back to
                # tesseract and hung at the hostname dialog). Add the user site
                # to THIS process's path and clear the import caches so the
                # warm-up below and every later ocr_paddle in this same run can
                # import it.
                try:
                    import site, importlib
                    us = site.getusersitepackages()
                    if us:
                        site.addsitedir(us)        # process any .pth there
                        # Put user site at the FRONT, not the end: a stale apt
                        # dep already on sys.path (e.g. an old typing_extensions
                        # in dist-packages) would otherwise shadow the newer one
                        # pip just installed for paddle. This restores the
                        # priority site.py would have given it had the dir
                        # existed at interpreter startup.
                        if us in sys.path:
                            sys.path.remove(us)
                        sys.path.insert(0, us)
                    importlib.invalidate_caches()
                except Exception as e:
                    log("setup: could not add user site to sys.path (%s)" % e)
                try:
                    import importlib.util, cv2, numpy
                    cv2.imwrite("/tmp/_paddle_warm.png",
                                numpy.full((60, 200, 3), 255, numpy.uint8))
                    ocr_paddle("/tmp/_paddle_warm.png")
                    if importlib.util.find_spec("paddleocr") is not None:
                        log("setup: PaddleOCR ready (models cached)")
                    else:
                        log("setup: WARNING paddleocr not importable after "
                            "install; OCR falls back to tesseract")
                except Exception as e:
                    log("setup: PaddleOCR warm-up failed (%s)" % e)
            vp = os.path.join(HOME, ".local", "bin", "vncdotool")
            if os.path.exists(vp):
                _run_quiet(["sudo", "ln", "-sf", vp, "/usr/local/bin/vncdotool"])
        if env("VM_ARCH") == "riscv64":
            # qemu-system-riscv64 ships in qemu-system-misc up to Ubuntu 24.04
            # and in its own qemu-system-riscv package from Ubuntu 25.10 /
            # Debian 13 on, where misc no longer carries it (and the virtual
            # name qemu-system-riscv64 has two providers there, so apt
            # refuses it). Ask apt which one exists.
            rv_pkg = ("qemu-system-riscv"
                      if subprocess.run(["apt-cache", "show", "qemu-system-riscv"],
                                        stdout=DEVNULL, stderr=DEVNULL).returncode == 0
                      else "qemu-system-misc")
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        rv_pkg, "u-boot-qemu"], env=apt_env)
        if env("VM_ARCH") == "loongarch64":
            # qemu-system-loongarch64 ships in qemu-system-misc on Ubuntu.
            # Installing it also pulls the runtime libs the pinned
            # VM_QEMU_TAR binary needs (glib, pixman, slirp, fdt); the
            # stock 8.2 binary itself lacks the bundled EDK2 LoongArch
            # firmware, which is why confs pin QEMU >= 9.2 via VM_QEMU_TAR.
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-misc"], env=apt_env)
        if env("VM_ARCH") == "aarch64":
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-arm", "qemu-efi-aarch64"], env=apt_env)
        if env("VM_ARCH") == "s390x":
            # qemu-system-s390x ships in its own package on Ubuntu (NOT in
            # qemu-system-misc); its s390-ccw.img firmware comes with the
            # qemu-system-data dependency.
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-s390x"], env=apt_env)
        # A conf may ship its own QEMU build as a tarball (bin/ +
        # share/qemu layout, built against the runner's distro libs;
        # generated on the fly by hooks/host_beforeBuild.sh -- see
        # ubuntu-builder files/README.md and files/build-qemu10.sh) --
        # extract it here and the conf points VM_QEMU_BIN at the extracted
        # binary. Arch-independent: riscv64 (Ubuntu 26.04 needs QEMU >= 9.1
        # for -cpu rva23s64) and s390x (stock 8.2 TCG intermittently
        # freezes guest systemd) both use it. The apt qemu packages above
        # still provide the runtime libs (glib, pixman, slirp, fdt).
        if env("VM_QEMU_TAR"):
            _run_quiet(["tar", "--zstd", "-xf", env("VM_QEMU_TAR")])
        if env("VM_ARCH") == "sparc64":
            # qemu-system-sparc64 (sun4u + bundled OpenBIOS) ships in the
            # qemu-system-sparc package; no separate firmware package needed.
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-sparc"], env=apt_env)
        if env("VM_ARCH") == "powerpc":
            # qemu-system-ppc (mac99 + OpenBIOS) is in the same package.
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-ppc"], env=apt_env)
        if env("VM_ARCH") == "alpha":
            # qemu-system-alpha (clipper, built-in PALcode) is in qemu-system-misc.
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-misc"], env=apt_env)
        if env("VM_ARCH") in ("powerpc64", "powerpc64le", "ppc64", "ppc64le"):
            # qemu-system-ppc64 (pseries machine) ships in the qemu-system-ppc
            # package; its SLOF firmware (/usr/share/qemu/slof.bin) is bundled
            # with it, so no separate firmware package is needed. The GitHub
            # ubuntu runner image does NOT preinstall this, hence the explicit
            # apt-get (a local dev box may already have it from qemu-system).
            _run_quiet(apt_cmd + ["install", "-y", "-q", "--no-install-recommends",
                        "qemu-system-ppc"], env=apt_env)
        # Make /dev/kvm usable by the current shell user. On GitHub Actions
        # runners (and most desktop distros) the device is mode crw-rw----
        # root:kvm and the runner / login user is NOT in the kvm group, so
        # qemu_accel() falls back to tcg even when KVM is available. The
        # libvirt-era builder didn't hit this because virt-install ran the
        # guest as the libvirt-qemu / qemu system user which IS in kvm; raw
        # QEMU runs as us, so we have to open the device ourselves.
        #
        # Best-effort: a developer running build.py locally may not have
        # passwordless sudo (or any sudo at all). In that case we just warn
        # and let qemu_accel() fall back to tcg -- the build still works,
        # only slower. Use `sudo -n` so we never block on a password prompt.
        if os.path.exists("/dev/kvm") and not os.access("/dev/kvm",
                                                       os.R_OK | os.W_OK):
            try:
                r = subprocess.run(["sudo", "-n", "chmod", "666", "/dev/kvm"],
                                   capture_output=True, text=True, timeout=10)
                if r.returncode == 0 and os.access("/dev/kvm",
                                                   os.R_OK | os.W_OK):
                    log("setup: chmod 666 /dev/kvm -- KVM acceleration enabled")
                else:
                    log("setup: cannot relax /dev/kvm permissions "
                        "(no passwordless sudo, or user lacks privilege); "
                        "KVM unavailable, falling back to TCG. To enable KVM, "
                        "add this user to the 'kvm' group or run "
                        "`sudo chmod 666 /dev/kvm` manually before building.")
            except (subprocess.TimeoutExpired, OSError) as e:
                log("setup: chmod /dev/kvm attempt failed (%s); "
                    "KVM unavailable, falling back to TCG." % e)
    else:
        _run_quiet(["brew", "install", "tesseract", "qemu"])
        _sh_quiet("pip3 install -q pytesseract opencv-python-headless vncdotool")
        log("Reloading sshd services in the Host")
        _sh_quiet('sudo sh -c \'echo "" >>/etc/ssh/sshd_config; '
                  'echo "StrictModes no" >>/etc/ssh/sshd_config\'')
        _run_quiet(["sudo", "launchctl", "unload",
                    "/System/Library/LaunchDaemons/ssh.plist"])
        _run_quiet(["sudo", "launchctl", "load", "-w",
                    "/System/Library/LaunchDaemons/ssh.plist"])
    os.makedirs(os.path.join(HOME, ".ssh"), exist_ok=True)
    os.chmod(os.path.join(HOME, ".ssh"), 0o700)
    _run_quiet(["sudo", "chmod", "755", HOME])
    log("setup: done")
    return 0


# ============================================================================
# (G) VM lifecycle
# ============================================================================

def createVM(isolink=None, sshport=None, disklink=None):
    osname = _check_osname("createVM")
    if not osname: return 1
    vdi = wf("%s.qcow2" % osname)
    iso = wf("%s.iso" % osname)
    prebuilt = wf("%s.img" % osname)
    if os.path.exists(prebuilt):
        # A beforeBuild hook CONSTRUCTED the boot medium on the host rather
        # than naming one to download -- alpine-builder does this for
        # riscv64, where upstream ships no bootable image at all, only a
        # tarball of kernel + initramfs + extlinux.conf + u-boot that has to
        # be assembled into a disk first. Take it as the medium, and note
        # that the download below is then skipped because the file is
        # already there. Checking for the file rather than reading the URL
        # suffix means such a builder does not have to invent a URL that
        # ends in "img" for a medium it never downloads. Existing builders
        # are unaffected: this path only triggers when <os>.img is present
        # before createVM runs, and clearVM() (which now runs ahead of
        # beforeBuild) has just removed any left over from a previous run.
        iso = prebuilt
    elif isolink.endswith("img"):
        iso = prebuilt
    if not os.path.exists(iso):
        download(isolink, iso)
        if isolink.endswith("bz2"):
            os.rename(iso, iso + ".bz2")
            must_sh("bzip2 -dc %s > %s" % (shlex.quote(iso + ".bz2"), shlex.quote(iso)),
                    "bzip2 decompress (corrupt download?)")
    if disklink:
        if not os.path.exists(vdi):
            download(disklink, vdi)
    else:
        # Default disk is 200G (sparse), but a conf can pin a smaller size via
        # VM_DISK_SIZE. NetBSD/sparc64 needs this: the OpenFirmware FCode
        # bootblock mis-reads ofwboot from a large root FFS ("Inode not
        # directory", NetBSD PR 56363), so the sparc64 conf builds on a ~4G
        # disk. anyvm.py runs the image as-is (it never resizes), so the small
        # disk carries through to the runtime VM.
        run(["qemu-img", "create", "-f", "qcow2", "-o", "preallocation=off",
             vdi, env("VM_DISK_SIZE") or "200G"])
    try: os.chmod(vdi, 0o777)
    except OSError: pass
    write_state(osname, "sshport", sshport or "22")
    if iso.endswith("img"):
        return launch_qemu("disk", iso)
    return launch_qemu("cdrom", iso)


def createVMFromVHD(sshport=None):
    osname = _check_osname("createVMFromVHD")
    if not osname: return 1
    vhd = wf("%s.qcow2" % osname)
    # VM_VHD_NO_RESIZE: the builder's prepareImage hook already grew the disk
    # AND the partition/filesystem on it (libernt: its 1 GiB NTFS image is
    # grown offline with ntfsresize before the first boot). Growing the
    # virtual disk again here would only leave an unpartitioned tail.
    if env("VM_VHD_NO_RESIZE"):
        log("createVMFromVHD: VM_VHD_NO_RESIZE set, keeping %s as prepared"
            % vhd)
    else:
        must_run(["qemu-img", "resize", vhd, "+200G"], "qemu-img resize")
    write_state(osname, "sshport", sshport or "22")
    log("createVMFromVHD: %s prepared (sshport=%s). startVM will boot it."
        % (vhd, sshport))
    return 0


def startVM():
    if not _check_osname("startVM"): return 1
    return launch_qemu()


def shutdownVM():
    if not _check_osname("shutdownVM"): return 1
    qmon("system_powerdown")
    time.sleep(2)
    return 0


def destroyVM():
    osname = _check_osname("destroyVM")
    if not osname: return 1
    pid = read_pid(osname)
    if pid_alive(pid):
        try: os.kill(pid, signal.SIGTERM)
        except OSError: pass
        for _ in range(10):
            if not pid_alive(pid): break
            time.sleep(1)
        if pid_alive(pid):
            try: os.kill(pid, signal.SIGKILL)
            except OSError: pass
    try: os.remove(state(osname, "pid"))
    except OSError: pass
    time.sleep(2)
    return 0


def isRunning():
    """Silent check; returns 0 if VM running, 1 otherwise. Use _wait_vm_down()
    in pipelines so wait loops log periodic progress."""
    osname = env("VM_OS_NAME")
    if not osname: return 1
    return 0 if pid_alive(read_pid(osname)) else 1


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _serial_tail_line(window=4096):
    """Return (size, last_line) of the QEMU serial log: total bytes plus the
    last non-empty line (ANSI escape sequences and control bytes stripped).
    Used to show what the guest is actually doing during long waits."""
    osname = env("VM_OS_NAME")
    if not osname: return 0, ""
    path = serial_log(osname)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - window))
            buf = f.read()
    except OSError:
        return 0, ""
    text = buf.decode("utf-8", "replace")
    text = _ANSI_RE.sub("", text)
    text = _CTRL_RE.sub("", text)
    last = ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line:
            last = line
            break
    return size, last


def _wait_vm_down(what="VM", poll=20, max_seconds=600):
    """Block until isRunning() reports not-running. Every poll prints a one-
    line status: elapsed time, size of <osname>.serial.log, and the last non-
    empty line of the guest console -- so it's obvious whether the install is
    making progress or stuck.

    After max_seconds (default 600 = 10 min) without the VM going down, we
    force-kill the QEMU process via destroyVM() and return. This caps the
    blast radius when a guest ignores the ACPI shutdown request -- before
    the cap, FreeBSD 13.5 aarch64 sat at its login: prompt and burned the
    entire 6h CI budget in this loop."""
    osname = env("VM_OS_NAME") or "vm"
    monport = read_state(osname, "monport")
    serport = read_state(osname, "serport")
    vncport = read_state(osname, "vncport") or "5900"
    log("waiting for %s to power off (poll %ds, max %ds; vnc 127.0.0.1::%s, "
        "monitor 127.0.0.1:%s, serial 127.0.0.1:%s -> %s.serial.log)"
        % (what, poll, max_seconds, vncport, monport, serport, osname))
    elapsed = 0
    stalled = 0
    last_size = -1
    poweroff_ack = False   # guest printed a shutdown/poweroff ack (see below)
    while isRunning() == 0:
        time.sleep(poll)
        elapsed += poll
        size, tail = _serial_tail_line()
        mm, ss = divmod(elapsed, 60)
        log("[%dm%02ds] %s, serial=%dB | %s" % (mm, ss, what, size, tail[:140]))
        # Some guests cannot power off QEMU and HALT instead: NetBSD/riscv64 and
        # sparc64 have no working QEMU poweroff, so `shutdown -p` ends at "has
        # halted / press any key to reboot" with QEMU still running. Treat that
        # as down and force-kill at once rather than burning the full timeout.
        # "done halting" is plan9/9front's fshalt banner: hjfs has ended and
        # the CPU sits in a halt loop with QEMU still alive.
        if re.search(r"has halted|press any key to reboot|done halting", tail, re.I):
            log("%s: guest halted without powering off QEMU; force-killing" % what)
            destroyVM()
            return
        # Latch a shutdown/poweroff ACK. NetBSD sparc64's `shutdown -p` prints
        # "poweroff by root:" and then, on sun4u, sometimes HALTS without ever
        # printing the "has halted" banner above and without QEMU exiting --
        # the serial just goes silent on that line (seen 2026-07-25: a 10.0
        # build sat ~5 min in the generic silent cutoff below). Once the ack
        # is seen, a SHORT spell of serial silence means the guest finished
        # syncing and halted: a still-syncing guest keeps writing progress
        # (which resets `stalled`), so 60 s of dead-silence AFTER the ack is a
        # safe "it's down" signal -- force-kill then instead of waiting the
        # full 300 s. The ack gate makes this fire only on a genuine shutdown.
        #
        # ...EXCEPT on sparc64, where the premise is false: QEMU sun4u's cmd646
        # enters a lost-interrupt state in which each disk command times out
        # ~10 s and the guest syncs its disks SILENTLY, printing nothing for
        # minutes on end. There "silent" means "still writing", not "done", and
        # the shortcut force-killed a 10.1-sparc64 guest 65 s after the ack,
        # mid-sync: the next boot came up "/dev/rwd0a: UNEXPECTED INCONSISTENCY
        # ... ABORTING BOOT" with a corrupt root FFS and the build failed
        # (run 30207643849). That is precisely the premature-force-kill damage
        # VM_SHUTDOWN_MAX_SECONDS=1200 was added to those confs to avoid, and
        # the shortcut was bypassing it. On sparc64 only the "has halted"
        # banner or the full timeout may end the wait.
        if (env("VM_ARCH") or "") != "sparc64" and re.search(
                r"poweroff by root|shutdown:.*poweroff|Powering off",
                tail, re.I):
            poweroff_ack = True
        # Console builds only: the serial log IS the guest console there, so
        # a shutdown that stops writing to it has stopped making progress.
        # Empirically (NetBSD 10.1 sparc64): the cmd646 lost-interrupt storm
        # can wedge BEFORE "syncing disks..." ever prints and then go silent
        # forever -- the "has halted" banner never comes and the wait would
        # burn the whole max_seconds. 5 minutes of zero serial growth during
        # a shutdown means dead, not slow; force-kill right away. (VNC builds
        # are exempt: their guests console on the emulated VGA and a mute
        # serial log is normal.)
        if size != last_size:
            last_size = size
            stalled = 0
        else:
            stalled += poll
            if poweroff_ack and stalled >= 60:
                log("%s: guest acknowledged poweroff and serial silent %d s; "
                    "force-killing QEMU" % (what, stalled))
                destroyVM()
                return
            if env("VM_USE_CONSOLE_BUILD") and stalled >= 300:
                log("%s: serial console silent for %d s; force-killing QEMU"
                    % (what, stalled))
                destroyVM()
                return
        if elapsed >= max_seconds:
            log("%s did not power off in %d s; force-killing QEMU"
                % (what, max_seconds))
            destroyVM()
            return
    log("%s powered off after %d s" % (what, elapsed))


def clearVM():
    osname = _check_osname("clearVM")
    if not osname: return 1
    if isRunning() == 0:
        destroyVM()
    closeConsole()
    for f in [wf("%s.qcow2" % osname), wf("%s.img" % osname), wf("%s.pid" % osname),
              wf("%s.monport" % osname), wf("%s.serport" % osname), wf("%s.sshport" % osname),
              wf("%s.vncport" % osname),
              wf("%s.serial.log" % osname), wf("%s.qemu.log" % osname), wf("%s.cmdline" % osname),
              wf("%s-QEMU_EFI.fd" % osname), wf("%s-QEMU_EFI_VARS.fd" % osname)]:
        try: os.remove(f)
        except OSError: pass
    try: os.remove(os.path.join(HOME, ".ssh", "known_hosts"))
    except OSError: pass
    return 0


# ============================================================================
# (H) OCR + screenText + waitForText + startWeb
# ============================================================================

def ocr_tess(img):
    try:
        return subprocess.run(["tesseract", "-l", "eng", img, "-"],
                             capture_output=True, text=True).stdout
    except Exception:
        return ""


def ocr_py(img):
    try:
        import cv2, numpy, pytesseract
    except ImportError:
        return ocr_tess(img)
    im = cv2.imread(img)
    gray = cv2.cvtColor(im, cv2.COLOR_RGB2GRAY)
    _, img_bin = cv2.threshold(gray, 128, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    gray = cv2.bitwise_not(img_bin)
    kernel = numpy.ones((2, 1), numpy.uint8)
    im2 = cv2.erode(gray, kernel, iterations=1)
    im2 = cv2.dilate(im2, kernel, iterations=1)
    return pytesseract.image_to_string(im2)


_PADDLE_OCR = None


def ocr_paddle(img):
    """OCR via PaddleOCR (PP-OCRv6 medium det + rec). Used when a
    conf sets VM_OCR=paddle. PaddleOCR's neural recognizer reads dim / low-
    contrast installer dialog text that tesseract drops entirely (e.g. the
    OmniOS "Enter the system hostname" box), so no per-screen colour tricks
    are needed. The medium tier (not small/tiny) is deliberate: the lighter
    PP-OCRv6 tiers have a systematic g->q misread on the OmniOS console font
    (login->loqin, Configure->Confiqure, Copyright->Copyriqht) that breaks
    waitForText matching; medium reads them cleanly at the cost of a heavier
    predict -- on most runners, which is why _screen_has() still folds q to g
    for this engine. The engine is built once and reused. enable_mkldnn=False
    avoids a paddlepaddle 3.x oneDNN/PIR crash; the doc-orientation / unwarp /
    textline-orientation sub-models are disabled (a flat console screen needs
    none). Falls back to tesseract on any error / if PaddleOCR is not
    installed."""
    global _PADDLE_OCR
    try:
        if _PADDLE_OCR is None:
            # Cap CPU: paddlepaddle otherwise spins ~6 OpenMP threads per
            # predict, which on a 2-4 vCPU CI runner saturates the box and
            # starves the KVM guest's boot / sshd. cpu_threads=2 plus
            # OMP_NUM_THREADS hold the thread count down while staying in
            # budget (the medium model is heavier than mobile/small, so a
            # predict runs a few seconds rather than ~1s).
            os.environ.setdefault("OMP_NUM_THREADS", "2")
            from paddleocr import PaddleOCR
            _PADDLE_OCR = PaddleOCR(
                lang="en", enable_mkldnn=False, cpu_threads=2,
                text_detection_model_name="PP-OCRv6_medium_det",
                text_recognition_model_name="PP-OCRv6_medium_rec",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False)
        lines = []
        for r in _PADDLE_OCR.predict(img):
            try: lines.extend(r["rec_texts"])
            except Exception: pass
        return "\n".join(lines)
    except Exception as e:
        log("ocr_paddle failed (%s); falling back to tesseract" % e)
        return ocr_tess(img)


def ocr(img):
    mode = env("VM_OCR")
    if mode == "paddle":
        return ocr_paddle(img)
    if mode == "py":
        return ocr_py(img)
    return ocr_tess(img)


def vnc_capture(pngpath):
    while True:
        rc = subprocess.run(["vncdotool"] + vnc_server() + ["capture", pngpath],
                           stdout=DEVNULL, stderr=DEVNULL).returncode
        if rc == 0: return
        time.sleep(3)


# Public VNC helpers usable from hooks. These are thin wrappers over the
# vncdotool CLI so hook code never needs to subprocess directly. They are
# VNC-mode-only -- in console-build mode the keyboard helpers (string/enter/
# tab/...) talk to the serial socket and a serial console has no mouse, no
# super-alt-t, etc. Calling these in console mode will still try to drive
# vncdotool but typically have no effect on the guest.

def vncKey(key):
    """Send a key event over VNC. `key` is a vncdotool name like 'enter',
    'right', 'tab', 'super-alt-t', 'ctrl-c'."""
    return subprocess.run(["vncdotool"] + vnc_server() + ["key", str(key)]).returncode


def vncMove(x, y):
    """Move the VNC pointer to absolute (x, y)."""
    return subprocess.run(["vncdotool"] + vnc_server() + ["move", str(x), str(y)]).returncode


def vncClick(button=1):
    """Click a VNC mouse button (1=left, 2=middle, 3=right)."""
    return subprocess.run(["vncdotool"] + vnc_server() + ["click", str(button)]).returncode


def vncMoveClick(x, y, button=1):
    """Move the pointer to (x, y) and click `button`, in one vncdotool call
    (single TCP round trip to the VNC server)."""
    return subprocess.run(["vncdotool"] + vnc_server() + ["move", str(x), str(y),
                           "click", str(button)]).returncode


def vncType(text):
    """Type a literal string over VNC (with --force-caps for layout safety)."""
    return subprocess.run(["vncdotool"] + vnc_server() + ["--force-caps", "type", text]).returncode


def _write_index_html(text):
    head = ("<!DOCTYPE html>\n<html>\n<head>\n<title>%s %s</title>\n"
            "<meta http-equiv='refresh' content='1'>\n</head>\n"
            "<body onclick='stop()' style='background-color:grey;'>\n\n"
            "<img src='screen.png' alt='Screen'>\n\n<br>\n<pre>\n"
            % (env("VM_OS_NAME") or "", env("VM_RELEASE")))
    with open("index.html", "w") as f:
        f.write(head); f.write(text); f.write("</pre></body></html>\n")


def _screen_text_value(img=None):
    osname = env("VM_OS_NAME") or "vm"
    if env("VM_USE_CONSOLE_BUILD"):
        text = tail_file(serial_log(osname), 50)
    else:
        png = img if img else tempfile.mktemp(suffix=".png")
        vnc_capture(png)
        try: os.chmod(png, 0o666)
        except OSError: pass
        text = ocr(png)
        if not img:
            try: os.remove(png)
            except OSError: pass
    if img:
        with open("screen.txt", "w") as f:
            f.write(text)
        _write_index_html(text)
    return text


def screenText(img=None):
    if not _check_osname("screenText"): return 1
    text = _screen_text_value(img)
    if not img:
        sys.stdout.write(text)
    return 0


def screenTextValue():
    """Return the current OCR'd VNC screen (or tail of the serial log in
    console-build mode) as a string. For hooks doing text matching, e.g.
        while "Welcome to ..." not in screenTextValue(): vncKey("super-alt-t")
    osname comes from VM_OS_NAME just like all the other hook-facing helpers."""
    if not _check_osname("screenTextValue"): return ""
    return _screen_text_value()


# build.py is one long-lived process, so the dump-dedup state can simply
# remember everything ever printed across the whole pipeline run.
_screen_dump_state = {"serial_pos": {}, "ocr_seen": set()}


def _unseen_screen_text(screen):
    """Return only screen text that has not been dumped before in this
    process.

    Console-build mode ignores `screen` (a 50-line tail window) and instead
    tracks a byte offset into the serial log, which is append-only and only
    truncated when launch_qemu() restarts QEMU: every byte gets printed
    exactly once, bursts longer than the tail window are not lost, and a
    truncation (size < saved offset) resets the offset so a fresh boot is
    printed from its first line.

    OCR/VNC mode has no underlying stream, so it dedupes line-wise against
    every line printed so far: a redraw of an already-shown screen prints
    nothing, a changed menu prints just its changed lines."""
    if env("VM_USE_CONSOLE_BUILD"):
        osname = env("VM_OS_NAME") or "vm"
        path = serial_log(osname)
        posmap = _screen_dump_state["serial_pos"]
        pos = posmap.get(path, 0)
        try:
            if os.path.getsize(path) < pos:
                pos = 0  # log truncated: QEMU was relaunched
            with open(path, "rb") as f:
                f.seek(pos)
                data = f.read()
        except OSError:
            return ""
        posmap[path] = pos + len(data)
        return data.decode("utf-8", "replace")
    return _fresh_lines(screen, _screen_dump_state["ocr_seen"])


def _fresh_lines(screen, seen):
    """The lines of `screen` whose key is not in the set `seen` yet (they are
    added to it). The key collapses whitespace runs: OCR renders the same
    physical line with jittering whitespace from capture to capture, which
    would make old lines look new forever. Lines keep their original form."""
    fresh_lines = []
    for ln in screen.splitlines():
        key = " ".join(ln.split())
        if key and key not in seen:
            seen.add(key)
            fresh_lines.append(ln)
    return "\n".join(fresh_lines)


def _web_screen_since(t0):
    """The screen text startWeb's capture loop last wrote to screen.txt, or ""
    when it has written none since t0: the file a previous VM left behind is
    not this boot's screen."""
    try:
        if os.path.getmtime("screen.txt") < t0:
            return ""
        with open("screen.txt") as f:
            return f.read()
    except OSError:
        return ""


def _screen_has(text, screen):
    """True when `text` is on the captured `screen`. With VM_OCR=paddle a g
    that PaddleOCR read as q still matches: the medium PP-OCRv6 tier reads
    the OmniOS console font cleanly on most runners, not all. omnios-builder
    lost five jobs (2026-10-03 .. 11-03, all on AMD EPYC 9V45 runners) to a
    guest sitting at its login prompt while the screen read
    "omnios console loqin:", so the VM_LOGIN_TAG wait timed out twice."""
    if text in screen:
        return True
    if env("VM_OCR") == "paddle":
        return text.replace("q", "g") in screen.replace("q", "g")
    return False


def waitForText(text=None, sec="", hook=None):
    """Poll the screen (VNC OCR or serial-console capture) every 3 s until
    `text` is found in it, or `sec` *wall-clock seconds* elapse. If `hook` is
    given, call it on every poll BEFORE the screen capture -- useful for
    re-asserting an action that may have been swallowed across a guest state
    change (e.g. sending Ctrl+Alt+F2 every poll until the text console getty
    appears). `hook` may be a Python callable (preferred) or a shell command
    string (run via `bash -c ...`, kept for porting old hooks).

    Returns 0 when the text was found, 1 when `sec` elapsed without a match.

    That distinction matters: until 2026-07-27 BOTH paths returned 0 and
    processOpts fired the keystrokes regardless, on the theory that pressing
    keys into an unrecognised screen often advances the installer anyway. In
    practice it just hid the failure -- a guest that panicked mid-install
    marched through every remaining answer-file line and only failed much later,
    somewhere unrelated. An audit of green CI runs found ZERO opts-file anchors
    timing out, so the leniency was buying nothing. processOpts now aborts on a
    timeout (see there).

    NOTE the other callers -- start_and_wait and the per-OS host_installOpts /
    host_waitForLoginTag hooks -- invoke this as a bare statement and ignore the
    return, so their behaviour is unchanged. start_and_wait deliberately does
    its own screen re-check plus a boot reroll after a login-tag timeout, which
    is why VM_LOGIN_TAG timeouts DO legitimately appear in successful builds.
    """
    if not text:
        log("Usage: waitForText text [sec]"); return 1
    if not _check_osname("waitForText"): return 1
    sec = (str(sec) or "").strip()
    log("Waiting for text: %s" % text)
    deadline = time.time() + int(sec) if sec else None
    while (deadline is None) or (time.time() < deadline):
        if hook is not None:
            try:
                if callable(hook):
                    hook()
                else:
                    subprocess.run(["bash", "-c", str(hook)])
            except Exception as e:
                log("waitForText hook raised: %s" % e)
        time.sleep(3)
        screen = _screen_text_value(None)
        with open("_screenText.txt", "w") as f:
            f.write(screen)
        # Dump only what has never been printed before: re-printing the whole
        # 50-line window every 3 s buried the build log in repetition. The
        # match below still checks the FULL current screen, so anchors that
        # scrolled in earlier are unaffected.
        fresh = _unseen_screen_text(screen)
        if fresh.strip():
            log(""); log("==========screen Text============")
            log(fresh); log("==========screen Text end============")
        else:
            log("(no new screen text)")
        if _screen_has(text, screen):
            log("====> OK, found: %s" % text); return 0
        elif env("DEBUG"):
            log("Not found for text: %s" % text)
    log("Timeout for text: %s" % text)
    return 1


_startweb_thread = None
_startweb_stop = threading.Event()


def startWeb(needOCR=None):
    """Start the local HTTP server + a background screen-capture loop in a
    daemon thread (was a detached subprocess)."""
    osname = _check_osname("startWeb")
    if not osname: return 1
    try: os.remove("_stopvnc.txt")
    except OSError: pass
    # The HTTP server serves the repo ROOT (cwd), NOT WORKDIR: besides the web
    # console (index.html / screen.png), guests fetch their INPUT files from it
    # during install -- e.g. ghostbsd's host_installOpts.py does
    # `fetch http://192.168.122.1:8000/conf/pcinstall.cfg`. Those inputs live at
    # the repo root, so the console files stay at the root too (they are small
    # and transient; the big generated files still go under WORKDIR via wf()).
    subprocess.Popen([sys.executable, "-m", "http.server"],
                    stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL,
                    start_new_session=True)
    if not os.path.exists("index.html"):
        with open("index.html", "w") as f:
            f.write("<!DOCTYPE html>\n<html>\n<head>\n<title>%s</title>\n"
                    "<meta http-equiv='refresh' content='1'>\n</head>\n"
                    "<body style='background-color:grey;'>\n\n"
                    "<h1>Please just wait....<h1>\n\n</body>\n</html>\n" % osname)

    def loop():
        while not _startweb_stop.is_set():
            if not os.path.exists("_stopvnc.txt"):
                try:
                    _screen_text_value("screen.png")
                except Exception:
                    pass
            time.sleep(3)
    global _startweb_thread
    _startweb_thread = threading.Thread(target=loop, daemon=True, name="startweb-loop")
    _startweb_thread.start()
    return 0


def pauseVNC():
    open("_stopvnc.txt", "w").close()
    return 0


# ============================================================================
# (I) SSH / IP / export
# ============================================================================

def getVMIP():
    """Returns the guest's slirp IP from the QEMU monitor; for *logging only*
    under slirp -- the host has no route to the guest's 192.168.122.x. Host->
    guest SSH MUST go through the hostfwd port on 127.0.0.1."""
    return parse_usernet_ip(qmon("info usernet") or "") or ""


def addSSHHost(idfile=None, user=None):
    osname = _check_osname("addSSHHost")
    if not osname: return 1
    if not user:
        user = "user" if osname == "haiku" else "root"
    idrsa = os.path.join(HOME, ".ssh", "id_rsa")
    if not os.path.exists(idrsa):
        run(["ssh-keygen", "-f", idrsa, "-q", "-N", ""])
    sshport = read_state(osname, "sshport") or "22"
    sshdir = os.path.join(HOME, ".ssh")
    os.makedirs(sshdir, exist_ok=True)
    # Only append if the marker line isn't already present. Without this guard
    # every rebuild duplicates the block, and after enough runs OpenSSH stops
    # honoring SendEnv (more importantly: dozens of redundant `Include` lines
    # confuse downstream parsing). Each builder rewrites its own per-osname
    # block under config.d/ below anyway, so the global block only needs to
    # exist once.
    sshconfig = os.path.join(sshdir, "config")
    marker = "SendEnv   CI  GITHUB_*"
    existing = ""
    if os.path.exists(sshconfig):
        with open(sshconfig) as f:
            existing = f.read()
    if marker not in existing:
        with open(sshconfig, "a") as f:
            f.write("\nInclude config.d/*\nStrictHostKeyChecking=accept-new\n"
                    "SendEnv   CI  GITHUB_*\n\n")
    os.makedirs(os.path.join(sshdir, "config.d"), exist_ok=True)
    conf = ("\nHost %s\n  User %s\n  HostName 127.0.0.1\n  Port %s\n"
            "  StrictHostKeyChecking no\n  UserKnownHostsFile /dev/null\n"
            % (osname, user, sshport))
    if idfile:
        conf += "  IdentityFile=%s\n" % idfile
    with open(os.path.join(sshdir, "config.d", "%s.conf" % osname), "w") as f:
        f.write(conf)
    localbin = os.path.join(HOME, ".local", "bin")
    os.makedirs(localbin, exist_ok=True)
    launcher = os.path.join(localbin, osname)
    with open(launcher, "w") as f:
        f.write("#!/usr/bin/env sh\n\nssh %s sh<$1\n" % osname)
    os.chmod(launcher, 0o755)
    return 0


def addSSHAuthorizedKeys(pbk=None):
    if not pbk:
        log("Usage: addSSHAuthorizedKeys id_rsa.pub"); return 1
    ak = os.path.join(HOME, ".ssh", "authorized_keys")
    os.makedirs(os.path.dirname(ak), exist_ok=True)
    with open(pbk) as src, open(ak, "a") as dst:
        dst.write(src.read())
    os.chmod(ak, 0o600)
    return 0


def addNAT(proto=None, hostPort=None, vmPort=None):
    if not _check_osname("addNAT"): return 1
    if not vmPort:
        log("Usage: addNAT protocol hostPort vmPort"); return 1
    if qmon("hostfwd_add %s:127.0.0.1:%s-:%s" % (proto, hostPort, vmPort)) is None:
        log("addNAT: monitor not available"); return 1
    return 0


def _export_disk(src, out):
    """Convert + compress ONE work disk into a release asset.

    Stage 1: qemu-img convert the work disk into a fresh, compacted /
    sparsified qcow2 at the release path. qemu-img refuses to use the same
    file as both input and output, so we write to `out` and swap below.
    Peak disk during this step: src + out (~2x the qcow2 size, briefly).

    Stage 2: drop the original work disk and move the converted one into
    its place. After this we hold a single qcow2 file (~1x), and the
    downstream verification VM (started later in main()) still boots from
    the same work path it always did. Without this swap, zstd below runs
    with src + out + the growing .zst chunks all on disk simultaneously
    (~2.25x peak), which trips the runner's free-space margin for the
    bigger images.

    Stage 3: stream-compress the single remaining qcow2 to the release
    `<out>.zst[.N]`. split keeps any future >2GB build's chunks under
    GitHub's release-asset size cap; single-chunk case renames .zst.0 ->
    .zst so consumers just `zstd -d` the one file. bash + pipefail so a
    zstd failure mid-pipe aborts (a bare pipe would report only split's
    exit and silently ship a truncated .zst).
    -19 --long=27: packed once, downloaded on every run; it unpacks about as
    fast as the default level. 27 (128 MB) is the largest window a plain
    `zstd -d`, which is what anyvm.py runs, accepts. -T0 alone counts the
    physical cores, half of the CPUs of a hosted runner."""
    log(src)
    must_run(["qemu-img", "convert", "-O", "qcow2", "-S", "4k",
              "-o", "preallocation=off", src, out], "qemu-img convert (export)")
    try: os.remove(src)
    except OSError: pass
    os.rename(out, src)
    must_run(["bash", "-c", "set -o pipefail; "
              "zstd -19 --long=27 -T0 --auto-threads=logical -c %s | split -b 2000M -d -a 1 - %s"
              % (shlex.quote(src), shlex.quote(out + ".zst."))], "zstd compress")
    run(["ls", "-lah"])
    try: os.rename(out + ".zst.0", out + ".zst")
    except OSError: pass
    sh("chmod +r %s* 2>/dev/null || true" % shlex.quote(out + ".zst"))


def exportOVA(ova=None, qemu_args=None):
    osname = _check_osname("exportOVA")
    if not osname: return 1
    if not ova:
        log("Usage: exportOVA out.qcow2 [out.qemu]"); return 1
    src = wf("%s.qcow2" % osname)
    _export_disk(src, ova)
    if qemu_args:
        cl = state(osname, "cmdline")
        if os.path.exists(cl):
            shutil.copy(cl, qemu_args)
        else:
            with open(qemu_args, "w") as f:
                f.write("# no launch descriptor recorded for %s\n" % osname)
        # Normalized guest-shape profile published beside the qcow2 so anyvm.py
        # launches from a single source of truth (see build_guest_profile()).
        # Best-effort: the image is already exported, so a profile failure must
        # never fail the build -- anyvm.py just falls back to its built-in logic
        # when the asset is missing.
        prof_path = re.sub(r"\.qemu$", "", qemu_args) + ".profile.json"
        try:
            profile = build_guest_profile()
            with open(prof_path, "w") as f:
                json.dump(profile, f, indent=2, sort_keys=True)
                f.write("\n")
            log("Wrote guest profile %s" % prof_path)
            _profile_sanity_check(profile, cl)
        except Exception as e:
            log("WARNING: could not write guest profile %s: %s" % (prof_path, e))
    return 0


# ============================================================================
# (J) Key / text injection
# ============================================================================

def _key(console_seq, vnc_key):
    if env("VM_USE_CONSOLE_BUILD"):
        _send_console(console_seq)
    else:
        run(["vncdotool"] + vnc_server() + ["key", vnc_key])


def string(*args):
    """Inject a literal string into the guest console. VM_OS_NAME must be
    set; the build pipeline sets it from the conf, and exec()'d hooks
    inherit it via this module's globals. The parts are joined with a
    single space.

      string("dhclient vtnet0")  -> guest types `dhclient vtnet0`
      string("a", "b")           -> guest types `a b`

    Do NOT pass osname as a leading arg. The old API accepted it and that
    accidentally produced `# midnightbsd dhclient vtnet0` (root cause of the
    initial MidnightBSD runs hanging at /bin/sh: midnightbsd: not found)."""
    if not env("VM_OS_NAME"):
        log("string: VM_OS_NAME not set"); return 1
    text = " ".join(args)
    if env("VM_USE_CONSOLE_BUILD"):
        _send_console(text)
    else:
        # --delay spaces out the synthetic keypresses (ms between events).
        # Without it, vncdotool fires the whole string as fast as it can;
        # under raw QEMU's VNC (faster than the old libvirt path) a slow
        # framebuffer console -- e.g. OpenBSD bsd.rd's wscons -- drops the
        # tail of a long string. That silently truncated the autoinstall
        # response-file URL ("http://192.168.122.1:8000/conf/...resp" ->
        # "http://192.168.122.1"), so the installer never fetched the resp
        # and hung in interactive mode. The old vbox.sh already used
        # --delay=150 for typefile; short strings only have a few chars so
        # the added latency is negligible, long ones (URLs) now arrive intact.
        run(["vncdotool"] + vnc_server() + ["--force-caps", "--delay=40", "type", text])
    return 0


def _check_osname(funcname):
    o = env("VM_OS_NAME")
    if not o:
        log("%s: VM_OS_NAME not set" % funcname)
    return o


def space():
    if not _check_osname("space"): return 1
    if env("VM_USE_CONSOLE_BUILD"):
        _send_console(" ")
    else:
        run(["vncdotool"] + vnc_server() + ["type", " "])
    return 0


def enter():
    if not _check_osname("enter"): return 1
    _key("\r", "enter"); return 0


def tab():
    if not _check_osname("tab"): return 1
    _key("\t", "tab"); return 0


def f2():
    if not _check_osname("f2"): return 1
    _key("\x1b[12~", "f2"); return 0


def f7():
    if not _check_osname("f7"): return 1
    _key("\x1b[18~", "f7"); return 0


def f8():
    if not _check_osname("f8"): return 1
    _key("\x1b[19~", "f8"); return 0


def down():
    if not _check_osname("down"): return 1
    _key("\x1b[B", "down"); return 0


def up():
    if not _check_osname("up"): return 1
    _key("\x1b[A", "up"); return 0


def ctrlD():
    if not _check_osname("ctrlD"): return 1
    _key("\x04", "ctrl-d"); return 0


KEYFUNCS = {
    "enter": enter, "space": space, "tab": tab, "f2": f2, "f7": f7, "f8": f8,
    "down": down, "up": up, "ctrlD": ctrlD,
}


def _dispatch_keygroup(group):
    if not group: return
    cmd, rest = group[0], group[1:]
    if cmd == "string":
        # rest tokens come from shlex with posix quoting; rejoin for type/send.
        string(*rest)
    elif cmd == "sleep":
        try: time.sleep(float(rest[0]))
        except (ValueError, IndexError): pass
    elif cmd in KEYFUNCS:
        KEYFUNCS[cmd]()
    else:
        # Fall through to a PATH command. Mirrors the old bash `inputKeys` /
        # `input osname "..."` semantics, which did `eval "$*"` and would run
        # any shell command (e.g. `vncdotool key super-alt-t` directly inside
        # an opts.txt step). We run it as argv (no shell interpretation), so
        # quoting / metachars don't sneak in.
        try:
            subprocess.run([cmd] + list(rest))
        except FileNotFoundError:
            log("input: unknown key command and not on PATH: %s" % cmd)
        except Exception as e:
            log("input: %s: %s" % (cmd, e))


def _run_keyseq(keystr):
    """Tokenize keystr respecting quotes with ';' as a separate token, then
    split into groups -- replaces bash `eval "$*"` without shell."""
    try:
        lex = shlex.shlex(keystr, posix=True, punctuation_chars=";")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        for grp in keystr.split(";"):
            _dispatch_keygroup(grp.split())
        return
    group, groups = [], []
    for tk in tokens:
        if tk == ";":
            groups.append(group); group = []
        else:
            group.append(tk)
    groups.append(group)
    for grp in groups:
        _dispatch_keygroup(grp)


def input_cmd(*keyparts):
    """Original bash function 'input osname "string xxx; enter"'. osname is
    taken from VM_OS_NAME env (set by the build pipeline)."""
    if not _check_osname("input"): return 1
    _run_keyseq(" ".join(keyparts))
    return 0


# ============================================================================
# (K) File feeders (inputFile* / uploadFile)
# ============================================================================

def _serve_file_nc(fpath, port):
    """Spawn nc detached so it outlives this function call -- the guest will
    connect to it later."""
    f = open(fpath, "rb")
    subprocess.Popen(["nc", "-q", "0", "-l", str(port)], stdin=f,
                    stdout=DEVNULL, stderr=DEVNULL, start_new_session=True)
    f.close()


def inputFile(fpath=None):
    if not _check_osname("inputFile"): return 1
    if not fpath:
        log("Usage: inputFile file.txt"); return 1
    if env("VM_USE_CONSOLE_BUILD"):
        _serve_file_nc(fpath, 64342)
        string("nc  192.168.122.1 64342 | sh")
        enter()
    else:
        run(["vncdotool"] + vnc_server() + ["--force-caps", "--delay=150", "typefile", fpath])
    return 0


def inputFileNC(fpath=None):
    if not _check_osname("inputFileNC"): return 1
    if not fpath:
        log("Usage: inputFileNC file.txt"); return 1
    _serve_file_nc(fpath, 64342)
    string("nc  192.168.122.1 64342 | sh")
    enter()
    return 0


def inputFileTelnet(fpath=None):
    if not _check_osname("inputFileTelnet"): return 1
    if not fpath:
        log("Usage: inputFileTelnet file.txt"); return 1
    _serve_file_nc(fpath, 64342)
    string("( sleep 1; ) | telnet 192.168.122.1 64342 | bash")
    enter()
    return 0


def inputFileBash(fpath=None):
    if not _check_osname("inputFileBash"): return 1
    if not fpath:
        log("Usage: inputFileBash file.txt"); return 1
    _serve_file_nc(fpath, 64342)
    string("bash -c 'bash <(exec 3<>/dev/tcp/192.168.122.1/64342; cat <&3)'")
    enter()
    return 0


def inputFileStdIn(fpath=None):
    if not _check_osname("inputFileStdIn"): return 1
    if not fpath:
        log("Usage: inputFileStdIn file.txt"); return 1
    with open(fpath, errors="replace") as f:
        for line in f:
            string(line.rstrip("\n"))
            enter()
            time.sleep(1)
    return 0


def uploadFile(local=None, remote=None):
    if not _check_osname("uploadFile"): return 1
    if not remote:
        log("Usage: uploadFile local remote"); return 1
    if env("VM_USE_CONSOLE_BUILD"):
        _serve_file_nc(local, 64343)
        string("nc  192.168.122.1 64343 >%s" % remote)
        enter()
    else:
        string("cat - >%s" % remote)
        enter()
        inputFile(local)
        ctrlD()
    return 0


def processOpts(optsfile=None):
    if not _check_osname("processOpts"): return 1
    if not optsfile:
        log("Usage: processOpts optsfile"); return 1
    with open(optsfile, errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.replace("#", "").replace(" ", ""):
                continue
            if line.lstrip().startswith("#"):
                continue
            log("====> %s" % line)
            parts = line.split("|")
            text = parts[0].strip() if len(parts) > 0 else ""
            keys = parts[1] if len(parts) > 1 else ""
            timeout = parts[2].strip() if len(parts) > 2 else ""
            log("========> Text:    %s" % text)
            log("========> Keys:    %s" % keys)
            log("========> Timeout: %s" % timeout)
            if waitForText(text, timeout) != 0:
                # A timeout is FATAL, and stops the answer file right here.
                # Previously it was logged and ignored: the keys were sent into
                # whatever screen was up and the remaining lines ran anyway. On
                # a guest that had died (random kernel panic mid-install is a
                # normal event on these emulated platforms) that meant marching
                # through every remaining line -- with all lines bounded that is
                # sum(timeouts), tens of minutes of certain-to-fail work -- and
                # then failing later somewhere unrelated, which buried the real
                # cause. Audited 2026-07-27: across three full green CI runs no
                # opts-file anchor ever timed out, so nothing legitimate relies
                # on continuing past one.
                log("FATAL: opts timeout waiting for screen text: %s" % text)
                log("       (answer file %s, line: %s)" % (optsfile, line))
                log("       The guest never showed this screen -- it most "
                    "likely died (kernel panic / wedge) or an anchor no longer "
                    "matches. Aborting the install instead of typing blind.")
                return 1
            log("Input keys: %s" % keys)
            input_cmd(keys)
            time.sleep(1)
    return 0


# ============================================================================
# (L) Hook runner + conf loader
# ============================================================================

def run_hook(name):
    """Run the hooks for a hook point. Returns True if any hook ran.

    BOTH SIDES run when both are present -- guest first, then host:

      hooks/vm_<name>.sh    -- guest-side, piped into the guest's sh via SSH
                               with SendEnv=VM_RELEASE. Use for in-guest
                               configuration (service xxx enable, sysrc,
                               editing /etc/*, installing packages, ...).
                               Guest hooks are always .sh because the guest
                               is not guaranteed to have Python. Runs FIRST
                               so a host hook can build on the configured
                               guest (e.g. reboot it / rearrange disks).
                               Bounded by GUEST_HOOK_MAX_SECONDS (conf
                               override VM_GUEST_HOOK_MAX_SECONDS): running
                               past it fails the build. Its exit status is
                               logged, not checked.

      hooks/host_<name>.py  -- host-side, exec()'d into THIS module's globals.
                               The hook can call build.py functions directly
                               (waitForText, inputKeys, string, enter,
                               screenText, ...) and see pipeline globals
                               (osname, sshport, opts) as bare names.
                               Use whenever the hook needs the VM-abstraction
                               API.

      hooks/host_<name>.sh  -- host-side, plain `bash` subprocess. The conf's
                               VM_* env vars are inherited. Use for straight
                               bash tooling on the host that does NOT need
                               build.py functions (virt-customize, qemu-img,
                               shell glue, ...). Only runs when no host .py
                               exists -- the two host forms are alternative
                               implementations of the same host side.

    Callers pass the logical hook name (e.g. "installOpts", "postBuild");
    the prefix lookup is internal. (Until 2026-07 this was a first-match-
    wins lookup with host taking precedence, so a host hook silently
    shadowed a same-name guest hook and had to re-pipe it by hand; only
    netbsd's postBuild pair was affected by the semantic change.)"""
    ran = False
    vm_sh = "hooks/vm_%s.sh" % name
    if os.path.exists(vm_sh):
        log(vm_sh)
        with open(vm_sh) as f:
            log(f.read())
        limit = int(env("VM_GUEST_HOOK_MAX_SECONDS")
                    or GUEST_HOOK_MAX_SECONDS.get(name,
                                                  GUEST_HOOK_DEFAULT_MAX_SECONDS))
        with open(vm_sh, "rb") as f:
            r = _ssh_run(
                ["ssh", "-o", "SendEnv=VM_RELEASE",
                 globals().get("osname") or env("VM_OS_NAME"), "sh"],
                timeout=limit, stdin=f)
        if getattr(r, "timed_out", False):
            log("FATAL: guest hook %s did not finish within %d s "
                "(VM_GUEST_HOOK_MAX_SECONDS); the guest is wedged"
                % (vm_sh, limit))
            sys.exit(1)
        if r.returncode != 0:
            # Not fatal: a guest hook's exit status was never checked
            # before, so no green build shows which hooks exit nonzero.
            log("guest hook %s exited %d" % (vm_sh, r.returncode))
        ran = True
    py = "hooks/host_%s.py" % name
    host_sh = "hooks/host_%s.sh" % name
    if os.path.exists(py):
        log(py)
        with open(py) as f:
            code = f.read()
        log(code)
        g = globals()
        g.setdefault("__hookname__", name)
        exec(compile(code, py, "exec"), g)
        ran = True
    elif os.path.exists(host_sh):
        log(host_sh)
        with open(host_sh) as f:
            log(f.read())
        rc = subprocess.run(["bash", host_sh], env=os.environ.copy()).returncode
        if rc != 0:
            # A failed host hook is fatal: continuing past it ships a broken
            # image or wastes an hour before failing anyway (a prepareImage
            # hook whose virt-customize died leaves a cloud image with no
            # ssh access at all -- the build then waits on sshd forever).
            # Hooks that intend a step to be tolerated must '|| true' it.
            log("FATAL: hook %s exited %d" % (host_sh, rc))
            sys.exit(1)
        ran = True
    return ran


def inputKeys(keys):
    """Convenience alias for input_cmd(keys). osname is taken from VM_OS_NAME."""
    return input_cmd(keys)


def conf_load(path):
    """Source a bash-style conf via `bash -c '. file; env'` and import VM_*,
    SEC_* into our environment. Handles bash variable interpolation cleanly,
    so we don't have to write a bash KEY=VALUE parser."""
    if not os.path.exists(path):
        log("conf not found: %s" % path); return False
    # `set -a` auto-exports every variable assigned while the conf is sourced,
    # so plain `VM_FOO="bar"` lines show up in `env` (the conf doesn't have to
    # write `export VM_FOO=...` explicitly).
    out = subprocess.check_output(
        ["bash", "-c", "set -a; . %s 2>/dev/null; set +a; env" % shlex.quote(path)],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    for line in out.decode("utf-8", "replace").splitlines():
        if "=" not in line: continue
        k, v = line.split("=", 1)
        if k.startswith(("VM_", "SEC_")):
            os.environ[k] = v
    return True


# ============================================================================
# (M) Build pipeline (was build.sh)
# ============================================================================

# ============================================================================
# (H2) telnet transport -- VM_TRANSPORT=telnet
#
# For guests with no sshd at all (plan9/9front) the build drives the guest
# through its telnetd (baked to listen with no auth, reachable only via the
# slirp hostfwd on 127.0.0.1). Command lines are sent as-is; completion is
# judged by settle time and callers grep the returned transcript for their
# own markers. There is no exit-status channel -- a hook that needs one must
# have the guest echo a marker (rc: `echo done-$status`).
# ============================================================================

def _telnet_eat_iac(sock, data, out):
    """Consume telnet IAC negotiation in `data`, refusing every option, and
    append the plain bytes to `out`."""
    IAC, SE, SB = 255, 240, 250
    WILL, WONT, DO, DONT = 251, 252, 253, 254
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b != IAC:
            out.append(b)
            i += 1
            continue
        if i + 1 >= n:
            break
        cmd = data[i + 1]
        if cmd in (DO, DONT, WILL, WONT) and i + 2 < n:
            opt = data[i + 2]
            try:
                if cmd == DO:
                    sock.sendall(bytes([IAC, WONT, opt]))
                elif cmd == WILL:
                    sock.sendall(bytes([IAC, DONT, opt]))
            except OSError:
                pass
            i += 3
        elif cmd == SB:
            j = i + 2
            while j + 1 < n and not (data[j] == IAC and data[j + 1] == SE):
                j += 1
            i = j + 2
        elif cmd == IAC:
            out.append(IAC)
            i += 2
        else:
            i += 2


def telnet_exec(cmds, settle=2.0, port=None):
    """Run command lines in the guest over telnet. `cmds` is a list of
    command strings (sent one by one, each followed by CRLF, waiting
    `settle` seconds after each). Returns (connected, transcript_text):
    connected is False when the TCP connect failed or the peer closed
    mid-session; transcript_text is everything the guest printed."""
    osname = env("VM_OS_NAME") or ""
    if port is None:
        try:
            port = int(read_state(osname, "sshport") or "23")
        except ValueError:
            port = 23
    out = bytearray()
    try:
        sock = socket.create_connection(("127.0.0.1", int(port)), 10)
    except OSError:
        return False, ""
    alive = True

    def _read_for(seconds):
        end = time.time() + seconds
        sock.settimeout(0.5)
        while time.time() < end:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return False
            if not data:
                return False
            _telnet_eat_iac(sock, data, out)
        return True

    alive = _read_for(min(settle, 2.0))
    for c in cmds:
        if not alive:
            break
        try:
            sock.sendall(c.encode("utf-8", "replace") + b"\r\n")
        except OSError:
            alive = False
            break
        alive = _read_for(settle)
    try:
        sock.close()
    except OSError:
        pass
    return alive, out.decode("utf-8", "replace")


def _telnet_ready_check():
    """One telnet probe: connect, run a marker echo, look for the marker in
    the output. The quoted split in the sent line keeps the guest's echo of
    the command itself from matching.

    The default probe is Plan 9 rc syntax. The shell behind the guest's
    telnetd is NOT universal -- ReactOS answers with cmd.exe, where `''` is
    not a quote-splitter at all and the probe could never match. A conf can
    therefore override both halves; the pair must keep the same property,
    that the marker appears in the OUTPUT but not in the guest's echo of the
    command line itself (cmd.exe: `echo anyvm^-ready` prints `anyvm-ready`
    while echoing the caret)."""
    probe = env("VM_TELNET_PROBE_CMD") or "echo anyvm''-ready"
    marker = env("VM_TELNET_PROBE_MARKER") or "anyvm-ready"
    ok, text = telnet_exec([probe], settle=2.0)
    return ok and (marker in text)


def _wait_telnet(max_retries=100, restart_cb=None):
    """Poll the guest's telnetd through the hostfwd port until it answers the
    marker probe; optional restart_cb runs once on terminal failure. Includes
    the same hostfwd-IP guard as _wait_ssh (stale DHCP lease -> rewrite the
    forward via the monitor)."""
    osname = env("VM_OS_NAME") or ""
    sshport_str = read_state(osname, "sshport") or "23"
    try:
        sshport = int(sshport_str)
    except ValueError:
        sshport = 23
    retry = 0
    restarted = False
    guard_done = False
    while True:
        if _telnet_ready_check():
            break
        log("telnet is not ready, just wait.")
        if not guard_done:
            actual = detect_guest_ip(osname)
            if actual:
                if actual == SLIRP_EXPECTED_GUEST_IP:
                    log("guest IP %s matches hostfwd target, ok" % actual)
                    guard_done = True
                else:
                    log("guest IP %s != expected %s; rewriting hostfwd via monitor"
                        % (actual, SLIRP_EXPECTED_GUEST_IP))
                    if rewrite_hostfwd_target(sshport, actual, guest_port=23):
                        log("hostfwd rewritten to %s:23" % actual)
                        guard_done = True
                    else:
                        log("hostfwd rewrite failed; will retry next iteration")
        time.sleep(10)
        retry += 1
        if retry > max_retries:
            if restarted or not restart_cb:
                log("telnet is failed."); return False
            log("telnet failed; trying restart")
            restarted = True
            restart_cb()
            retry = 0
            guard_done = False
    log("telnet is ready.")
    return True


# Wall-clock ceiling for a one-shot `ssh <host> <short command>`. 600 s to
# match the other guest-operation backstops in this file (shutdown_and_wait
# and the pre-export verify boot both use 600), and deliberately NOT sized
# from "how long does a cat take" -- these are crash backstops, not
# performance budgets. See _ssh_run for what happens when it fires.
SSH_CMD_TIMEOUT = 600


def _ssh_run(argv, timeout=None, **kw):
    """subprocess.run for a one-shot ssh command, but BOUNDED.

    Every plain `subprocess.run(["ssh", ...])` in this file used to be
    unbounded. On 2026-08-17 one of them -- the authorized_keys assertion in
    main() -- hung a haiku build for 1 h 41 m against a guest that was
    provably healthy: an independent ssh answered `uname -a` in under 20 s,
    and the forwarded port was still listening, while the build's own client
    sat in poll() forever. Note that ~/.ssh/config's ServerAliveInterval=1
    does NOT cover this case: keepalives were being answered, so the
    connection never looked dead -- it was the command that never returned.
    Only a wall-clock ceiling catches that.

    Returns a CompletedProcess. On timeout the client is killed and a
    synthetic rc of 124 is reported (GNU timeout's convention) along with
    whatever output had already arrived. Callers can therefore separate
    three outcomes, which matters because ssh reserves 255 for its own
    failures and otherwise propagates the remote command's status:

        rc == 0            the command ran and succeeded
        rc in (124, 255)   transport: we never got an answer from the guest
        any other rc       the command ran on the guest and failed
    """
    if timeout is None:
        timeout = SSH_CMD_TIMEOUT
    try:
        return subprocess.run(argv, timeout=timeout, **kw)
    except subprocess.TimeoutExpired as exc:
        log("ssh command exceeded %d s and was killed: %s"
            % (timeout, " ".join(argv[1:]) or "(no command)"))
        cp = subprocess.CompletedProcess(argv, 124,
                                         exc.stdout or b"",
                                         exc.stderr or b"")
        # rc 124 alone cannot tell this apart from a guest command that
        # itself exits 124 (e.g. its own `timeout`).
        cp.timed_out = True
        return cp


# Wall-clock ceilings for the in-guest scripts build.py pipes over ssh.
# Crash backstops, >= 3x the slowest green run in the fleet's last three
# Build runs (591 jobs, 2026-11-28): vm_postBuild.sh 1699 s (openindiana
# 202604-build), vm_finalize.sh 894 s (openeuler 25.09-riscv64),
# VM_EXTRA_SCRIPT 724 s (openbsd 8.0-kde6). Unbounded, a wedged
# openbsd 7.9-sparc64 guest held vm_finalize.sh -- ~10 s when healthy --
# for 5 h 40 m until GitHub cancelled the job (run 46105157848), and a
# cancelled job is not retried by rerun.yml.
GUEST_HOOK_MAX_SECONDS = {"postBuild": 5400, "finalize": 2700}
GUEST_HOOK_DEFAULT_MAX_SECONDS = 5400
EXTRA_SCRIPT_MAX_SECONDS = 2700


def _ssh_ready_check(timeout=None):
    """Probe `ssh $VM_OS_NAME exit` with `-v` so the caller can inspect why
    the connection failed (auth refused, no route, perm denied, banner
    timeout). Returns (success, stderr_text). stderr_text is empty on success;
    after a timeout it ends where ssh got stuck.

    Default 10 s -- short enough that retry polling stays snappy, long enough
    to cover SSH banner + key exchange + auth on slow guests (illumos sshd
    in particular takes 4-5 s for the full handshake even on a healthy KVM
    boot; an over-tight 2 s window misreads a working sshd as down). Override
    with $VM_SSH_READY_TIMEOUT when the guest needs longer -- e.g. Ubuntu
    24.04 under TCG aarch64 emulation, where systemd-socket-activated
    ssh@.service can take 30-60 s to spin up on the first connection, so a
    10 s window misreads every probe as "connection timeout"."""
    osname = env("VM_OS_NAME")
    if not osname:
        return False, ""
    if timeout is None:
        try:
            timeout = int(env("VM_SSH_READY_TIMEOUT") or "10")
        except (TypeError, ValueError):
            timeout = 10
    # -v gives the line we actually want to see ("Permission denied
    # (publickey)", "Connection refused", "ssh: connect to host ... port
    # 22: No route to host"). LogLevel=ERROR would mute -v -- drop it.
    cmd = ["ssh", "-v",
           "-o", "StrictHostKeyChecking=no",
           "-o", "UserKnownHostsFile=/dev/null",
           "-o", "ConnectTimeout=%d" % max(1, int(timeout)),
           osname, "exit"]
    with subprocess.Popen(cmd, stdout=DEVNULL, stderr=subprocess.PIPE) as p:
        try:
            err = p.communicate(timeout=timeout)[1]
        except subprocess.TimeoutExpired:
            # Judge by ssh's own exit status, not by the clock: paddle holds
            # the GIL while startWeb's thread reads a screen (5 s and more on
            # a slow runner), so the deadline can pass here after ssh logged
            # in and exited. kill() leaves an exited process alone.
            p.kill()
            err = p.communicate()[1]
        ok = (p.returncode == 0)
    return ok, "" if ok else err.decode("utf-8", "replace")


def _ssh_verbose_summary(stderr_text, head=20, tail=10):
    """Trim ssh -v output to the lines most likely to identify the failure.

    Full -v dump per retry is too noisy (~50 lines * many retries = thousands
    of lines in CI logs). Show the connect / handshake header and the tail
    where the actual auth/refusal lines live."""
    if not stderr_text:
        return ""
    lines = [ln for ln in stderr_text.splitlines() if ln.strip()]
    if len(lines) <= head + tail:
        return "\n".join(lines)
    return "\n".join(lines[:head] + ["    ... (%d lines trimmed) ..." % (len(lines) - head - tail)] + lines[-tail:])


def _serial_lost_interrupt_count():
    """Count 'lost interrupt' lines in the current QEMU serial log.

    A steadily GROWING count while the guest is invisible on the network is
    the cmd646-wedge signature (NetBSD 10.x sparc64: QEMU sun4u's CMD646
    randomly enters a sustained lost-interrupt state, on 8.2.2 and 10.2.3
    alike -- verified 2026-07-23). Such a guest shows a login: prompt but its
    disk and NIC are dead: ssh will never come up and a graceful shutdown
    never completes, so waiting the full probe budget on it is pure waste.
    Generic on purpose -- any guest spamming 'lost interrupt' with zero
    network presence is not going to recover on its own."""
    osname = env("VM_OS_NAME")
    if not osname: return 0
    try:
        with open(serial_log(osname), "rb") as f:
            return f.read().count(b"lost interrupt")
    except OSError:
        return 0


def _wait_ssh(max_retries=100, restart_cb=None):
    """Poll ssh through the hostfwd port until reachable; optional restart_cb
    reboots the guest on failure, up to VM_SSH_MAX_RESTARTS times (default 1,
    the historical behavior -- a genuinely broken guest should fail fast).
    Confs whose boots die RANDOMLY (netbsd 10.x sparc64: cmd646 wedge, where
    a fresh boot usually clears it and the wedge cutoff below makes each
    retry cheap) raise it explicitly.

    Every retry we ALSO run the layered IP probe (anyvm.py:6100-6118
    "hostfwd guard"): under slirp the guest's DHCP lease should be
    192.168.122.10 (matching the hostfwd we wired at launch), but stale
    leases / DHCP pickup races can land it on .11 / .12 / ... in which case
    the host-side ssh through hostfwd hits a dead IP forever. When we
    detect a different actual IP we rewrite the hostfwd via the monitor on
    the fly so the very next ssh probe lands on the right guest.

    Detection cascade (mirrors anyvm.py:6109):
      1. `info usernet` -- slirp's outbound flow table
      2. serial.log    -- dhclient's "bound to <ip>" / rc.d's "inet <ip>"
    """
    osname = env("VM_OS_NAME") or ""
    sshport_str = read_state(osname, "sshport") or "22"
    try:
        sshport = int(sshport_str)
    except ValueError:
        sshport = 22
    retry = 0
    restarts = 0
    try:
        max_restarts = int(env("VM_SSH_MAX_RESTARTS") or 1)
    except ValueError:
        max_restarts = 1
    guard_done = False
    # Baseline, not zero: the install phase may legitimately have printed a
    # few 'lost interrupt' lines already -- only NEW lines during this wait
    # indicate the guest wedged underneath us.
    lost_base = _serial_lost_interrupt_count()
    # Dump ssh -v output every Nth failed retry so we can see WHY ssh
    # failed (auth denied, refused, etc.) without flooding the build log.
    VERBOSE_EVERY = 5
    while True:
        ok, err = _ssh_ready_check()
        if ok:
            break
        # First failure and every Nth retry: log the trimmed -v output so
        # the failure reason is visible in CI logs.
        if retry == 0 or (retry % VERBOSE_EVERY) == 0:
            summary = _ssh_verbose_summary(err)
            if summary:
                log("ssh probe %d (-v summary):\n%s" % (retry, summary))
            else:
                log("ssh probe %d: connection timeout (no verbose output)" % retry)
        else:
            log("ssh is not ready, just wait.")
        if not guard_done:
            actual = detect_guest_ip(osname)
            if actual:
                if actual == SLIRP_EXPECTED_GUEST_IP:
                    log("guest IP %s matches hostfwd target, ok" % actual)
                    guard_done = True
                else:
                    log("guest IP %s != expected %s; rewriting hostfwd via monitor"
                        % (actual, SLIRP_EXPECTED_GUEST_IP))
                    if rewrite_hostfwd_target(sshport, actual):
                        log("hostfwd rewritten to %s:22" % actual)
                        guard_done = True
                    else:
                        log("hostfwd rewrite failed; will retry next iteration")
        # Early wedge cutoff: no guest IP anywhere (usernet AND serial both
        # blank) plus a growing lost-interrupt storm means the guest's disk
        # and NIC are dead -- probing the remaining budget is pointless, and
        # a graceful shutdown of such a guest never completes (it burned the
        # full _wait_vm_down timeout in CI). Force-kill and reroll at once.
        if (not guard_done and retry >= 6
                and _serial_lost_interrupt_count() - lost_base >= 3):
            log("guest looks wedged: lost-interrupt storm on the serial "
                "console and no guest IP after %d ssh probes" % (retry + 1))
            if not restart_cb or restarts >= max_restarts:
                log("ssh is failed."); return False
            restarts += 1
            log("force-killing the wedged guest and rebooting "
                "(restart %d/%d)" % (restarts, max_restarts))
            destroyVM()
            restart_cb()
            retry = 0
            guard_done = False  # new boot, recheck IP
            lost_base = _serial_lost_interrupt_count()
            continue
        time.sleep(10)
        retry += 1
        if retry > max_retries:
            if restarts >= max_restarts or not restart_cb:
                log("ssh is failed."); return False
            restarts += 1
            log("ssh failed; trying restart (%d/%d)" % (restarts, max_restarts))
            restart_cb()
            retry = 0
            guard_done = False  # new boot, recheck IP
            lost_base = _serial_lost_interrupt_count()
    return True


def start_and_wait():
    osname = _check_osname("start_and_wait")
    if not osname: return 1
    # A boot can die underneath us instead of reaching the login prompt --
    # a random guest kernel panic (seen: NetBSD 10.0 wm(4) PHY-tick panic
    # under KVM) or a cmd646-wedged crawl on sparc64 -- and an unbounded
    # waitForText then polls forever until a human cancels the CI job.
    # Bound each login wait (VM_LOGIN_MAX_SECONDS, default 300 s) and
    # reroll the boot (force-kill + relaunch) once before giving up:
    # panics and wedges are random, so a fresh boot usually clears them.
    # waitForText returns 0 on both match and timeout by design, so success
    # is judged by re-checking the current screen for the tag.
    lmax = int(env("VM_LOGIN_MAX_SECONDS") or 300)
    attempts = 2
    for attempt in range(1, attempts + 1):
        if startVM() != 0:
            log("start_and_wait: startVM failed for %s, aborting" % osname)
            return 1
        time.sleep(2); openConsole()
        if run_hook("waitForLoginTag"):
            time.sleep(3)
            return 0
        waitForText(env("VM_LOGIN_TAG"), str(lmax))
        if _screen_has(env("VM_LOGIN_TAG"), _screen_text_value(None)):
            time.sleep(3)
            return 0
        log("start_and_wait: no login prompt within %d s (attempt %d/%d); "
            "force-killing for a fresh boot" % (lmax, attempt, attempts))
        closeConsole()
        destroyVM()
    log("start_and_wait: %s never reached the login prompt; aborting" % osname)
    return 1


def shutdown_and_wait():
    osname = _check_osname("shutdown_and_wait")
    if not osname: return
    if env("VM_TRANSPORT") == "telnet":
        # Deliver the shutdown command over telnet; the guest (plan9 fshalt)
        # halts the CPU without powering QEMU off, so the real wait below
        # relies on _wait_vm_down's halt-banner detection + force-kill.
        ok, _text = telnet_exec([env("VM_SHUTDOWN_CMD")], settle=10.0)
        log("telnet shutdown command sent (connected=%s)" % ok)
        time.sleep(10)
        if isRunning() == 0:
            if shutdownVM() != 0:
                log("shutdown error")
        smax = int(env("VM_SHUTDOWN_MAX_SECONDS") or 600)
        _wait_vm_down(what="VM shutdown", poll=5, max_seconds=smax)
        closeConsole()
        return
    cmd = ["ssh", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=2",
           osname, env("VM_SHUTDOWN_CMD")]
    # The remote shutdown command kills the very connection it runs over, so
    # this ssh must NOT be awaited unbounded: when the guest tears down sshd
    # without closing the TCP session (seen on NetBSD/sparc64 when the cmd646
    # lost-interrupt state makes rc.shutdown crawl), the half-open session
    # hangs in slirp's hostfwd with no FIN/RST and the ssh client never exits
    # -- a CI job sat here for 4.5 h without ever reaching the bounded
    # poweroff wait below. The command itself is delivered and starts running
    # within seconds, so cap the ssh session; _wait_vm_down() does the real
    # waiting (VM_SHUTDOWN_MAX_SECONDS + force-kill).
    try:
        rc = subprocess.run(cmd, timeout=120).returncode
    except subprocess.TimeoutExpired:
        log("shutdown ssh still connected after 120 s; the command was "
            "delivered, proceeding to the poweroff wait")
        rc = 0
    if rc != 0:
        log("shutdown rc=%d, ignoring (haiku?)" % rc)
    time.sleep(30)
    if isRunning() == 0:
        if shutdownVM() != 0:
            log("shutdown error")
    # VM_SHUTDOWN_MAX_SECONDS lets a conf extend the poweroff wait. NetBSD
    # sparc64 needs this: concurrent net+disk DMA during the build (pkg_add)
    # drives QEMU's sun4u CMD646 into a sustained "lost interrupt" state, so the
    # final `shutdown -p` sync crawls (each command times out ~10s). Give it
    # enough time to reach "has halted" cleanly -- a premature force-kill mid-
    # sync can corrupt the root FFS and drop the verify VM to single-user.
    smax = int(env("VM_SHUTDOWN_MAX_SECONDS") or 600)
    _wait_vm_down(what="VM shutdown", poll=5, max_seconds=smax)
    closeConsole()


def restart_and_wait():
    shutdown_and_wait(); return start_and_wait()


def _unzip_single_img(zpath, img):
    """Extract the one raw *.img member of a zip archive to `img`.

    Returns False (leaving no partial `img` behind) when the archive is
    unreadable/corrupt or does not hold exactly one .img member, so the
    caller can re-download once before giving up. Streams the member in 1 MB
    chunks -- these images are ~4 GB uncompressed and must never be read into
    memory whole."""
    try:
        with zipfile.ZipFile(zpath) as z:
            members = [m for m in z.namelist() if m.endswith(".img")]
            if len(members) != 1:
                log("zip %s holds %d .img members (expected exactly 1): %s"
                    % (zpath, len(members), members))
                return False
            log("extracting %s from %s" % (members[0], zpath))
            with z.open(members[0]) as src, open(img, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        return True
    except (zipfile.BadZipFile, OSError, EOFError) as e:
        log("zip extract of %s failed: %s" % (zpath, e))
        try: os.remove(img)
        except OSError: pass
        return False


def _prep_vhd_disk(link):
    """Materialize $osname.qcow2 from a published cloud image URL."""
    osname = env("VM_OS_NAME")
    qcow = wf("%s.qcow2" % osname)
    if os.path.exists(qcow): return
    # download() aborts the build itself on an unrecoverable download; every
    # decompress / image-convert below uses must_run/must_sh so a failure there
    # also aborts (FATAL + exit 1) rather than silently leaving a corrupt qcow2
    # that only blows up much later at boot.
    if link.endswith("img.gz"):
        img = wf("%s.img" % osname)
        if not os.path.exists(img):
            try: os.remove(img + ".gz")
            except OSError: pass
            download(link, img + ".gz")
            must_sh("gunzip -c %s.gz > %s" % (shlex.quote(img), shlex.quote(img)),
                    "gunzip %s.gz (corrupt download?)" % img)
        must_run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2",
                  "-o", "preallocation=off", img, qcow], "qemu-img convert")
    elif link.endswith("img.zst"):
        img = wf("%s.img" % osname)
        if not os.path.exists(img):
            try: os.remove(img + ".zst")
            except OSError: pass
            download(link, img + ".zst")
            must_run(["zstd", "-f", "-d", img + ".zst", "-o", img], "zstd decompress")
        must_run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2",
                  "-o", "preallocation=off", img, qcow], "qemu-img convert")
    elif link.endswith("img.bz2"):
        # bzip2-compressed raw image. OPNsense is the upstream that needs
        # this (OPNsense-<ver>-nano-amd64.img.bz2); bzip2 is already a build
        # dependency for the ISO path above, so nothing new is installed.
        img = wf("%s.img" % osname)
        if not os.path.exists(img):
            try: os.remove(img + ".bz2")
            except OSError: pass
            download(link, img + ".bz2")
            must_sh("bzip2 -dc %s.bz2 > %s" % (shlex.quote(img), shlex.quote(img)),
                    "bzip2 decompress %s.bz2 (corrupt download?)" % img)
        must_run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2",
                  "-o", "preallocation=off", img, qcow], "qemu-img convert")
    elif link.endswith("img.tar.gz") or link.endswith("img.tar.xz"):
        # Tarball holding a single raw *.img member whose name varies per
        # snapshot (e.g. Debian GNU/Hurd publishes
        # debian-hurd-amd64-20250807.img.tar.gz). Extract the member straight
        # to stdout (-O) so we never depend on the member's name and never
        # need a scratch directory; qemu-img convert re-sparsifies the zeros
        # the -O stream expands. The extracted .img is KEPT (same retry-cache
        # semantics as the img.gz branch): clearVM() deletes the qcow2 on
        # every run, so removing the .img would force a full re-download +
        # re-extract on each rebuild attempt.
        img = wf("%s.img" % osname)
        if not os.path.exists(img):
            tarball = wf("%s.imgtar" % osname)
            comp = "z" if link.endswith(".gz") else "J"
            tarcmd = ("tar -x%sf %s --wildcards -O '*.img' > %s"
                      % (comp, shlex.quote(tarball), shlex.quote(img)))
            # Reuse an existing tarball (a prior run's download survives a
            # clearVM). If it is absent or turns out corrupt, (re)download
            # once and extract again -- that second failure is fatal.
            if not os.path.exists(tarball) or sh(tarcmd) != 0:
                try: os.remove(tarball)
                except OSError: pass
                download(link, tarball)
                must_sh(tarcmd, "tar extract %s (corrupt download?)" % tarball)
        must_run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2",
                  "-o", "preallocation=off", img, qcow], "qemu-img convert")
    elif link.endswith(".zip"):
        # Zip archive holding a single raw *.img member whose name carries a
        # per-build timestamp (NextBSD publishes
        # NextBSD-amd64-20260724-211803.img.zip and refreshes it on every
        # push, so the member name can never be spelled out in a conf).
        # Matched on ".zip" rather than "img.zip" so an upstream that does not
        # advertise the member in its filename still lands here: RISC OS Open
        # publishes RISCOSPi.<ver>.zip holding riscos-pi.img. The member is
        # found by suffix either way, so nothing else changes.
        # Extract by suffix instead. Python's zipfile is used rather than
        # unzip(1) so no extra host package is needed on any platform.
        # The extracted .img is KEPT (same retry-cache semantics as the
        # img.gz / img.tar.gz branches): clearVM() deletes the qcow2 on every
        # run, so removing the .img would force a full re-download on each
        # rebuild attempt.
        img = wf("%s.img" % osname)
        if not os.path.exists(img):
            zpath = wf("%s.imgzip" % osname)
            # Reuse an existing archive (a prior run's download survives a
            # clearVM). If it is absent or turns out corrupt, (re)download
            # once and extract again -- that second failure is fatal.
            if not os.path.exists(zpath) or not _unzip_single_img(zpath, img):
                try: os.remove(zpath)
                except OSError: pass
                download(link, zpath)
                if not _unzip_single_img(zpath, img):
                    log("FATAL: cannot extract a raw .img from %s "
                        "(corrupt download?)" % zpath)
                    sys.exit(1)
        must_run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2",
                  "-o", "preallocation=off", img, qcow], "qemu-img convert")
    elif link.endswith(".img"):
        tmp = wf("%s.download.img" % osname)
        if not os.path.exists(tmp):
            download(link, tmp)
        must_run(["qemu-img", "convert", "-O", "qcow2", "-o", "preallocation=off",
                  tmp, qcow], "qemu-img convert")
        try: os.remove(tmp)
        except OSError: pass
    elif link.endswith(".qcow2.gz"):
        # gzip-compressed qcow2 (9front publishes its prebuilt images this
        # way). gunzip to a temp qcow2, then the usual convert re-sparsifies.
        tmp = wf("%s.download.qcow2" % osname)
        if not os.path.exists(tmp):
            gz = tmp + ".gz"
            try: os.remove(gz)
            except OSError: pass
            download(link, gz)
            must_sh("gunzip -c %s > %s" % (shlex.quote(gz), shlex.quote(tmp)),
                    "gunzip %s (corrupt download?)" % gz)
            try: os.remove(gz)
            except OSError: pass
        must_run(["qemu-img", "convert", "-O", "qcow2", "-o", "preallocation=off",
                  tmp, qcow], "qemu-img convert")
        try: os.remove(tmp)
        except OSError: pass
    elif link.endswith(".qcow2"):
        tmp = wf("%s.download.qcow2" % osname)
        if not os.path.exists(tmp):
            download(link, tmp)
        must_run(["qemu-img", "convert", "-O", "qcow2", "-o", "preallocation=off",
                  tmp, qcow], "qemu-img convert")
        try: os.remove(tmp)
        except OSError: pass
    else:
        xz = qcow + ".xz"
        if not os.path.exists(xz):
            download(link, xz)
        must_run(["xz", "-d", "-T", "0", "--verbose", xz], "xz decompress")


def _gen_enablessh_local():
    """Build enablessh.local: enablessh.txt + authorized_keys append (twice,
    once base64-roundtripped to dodge encoding bugs we've seen in console
    paste paths) + chmod.

    Final block enforces correct .ssh permissions in case the per-builder
    enablessh.txt clobbered them (e.g. a `chmod -R 600 ~/.ssh` line that
    leaves the *directory* at mode 600, which sshd-StrictModes refuses to
    traverse -- causing every pubkey login to bounce to PAM and burn auth
    attempts, ending in "maximum authentication attempts exceeded")."""
    idrsa = os.path.join(HOME, ".ssh", "id_rsa")
    if not os.path.exists(idrsa):
        run(["ssh-keygen", "-f", idrsa, "-q", "-N", ""])
    pub_path = idrsa + ".pub"
    pub = open(pub_path).read().rstrip("\n")

    # enablessh.local stays at the repo root (NOT under WORKDIR): several
    # per-builder enablessh hooks read it by bare name -- ghostbsd
    # `open("enablessh.local")`, blissos/hurd/ubuntu `ssh ... sh <enablessh.local`,
    # haiku `inputFile("enablessh.local")`. Keeping it at the root avoids
    # touching every one of those custom hooks. It is small and transient.
    try: os.remove("enablessh.local")
    except OSError: pass
    shutil.copy("enablessh.txt", "enablessh.local")
    with open("enablessh.local", "a") as f:
        f.write("echo '%s' >>~/.ssh/authorized_keys\n\n\n\n" % pub)
        b64 = base64.b64encode(pub.encode("utf-8")).decode("ascii")
        f.write("echo '%s' | openssl base64 -d >>~/.ssh/authorized_keys\n\n\n"
                % b64)
        # The base64-roundtrip append above pipes through `openssl base64 -d`,
        # which does NOT emit a trailing newline, so authorized_keys ends
        # mid-line. Append one explicit newline right after the key writes so
        # the file is well-formed (and any key appended later can't concatenate
        # onto this one's line).
        f.write("echo >>~/.ssh/authorized_keys\n\n")
        # sshd StrictModes (default) requires .ssh dir 700 + authorized_keys
        # 600. Set both explicitly -- belt-and-suspenders against a buggy
        # `chmod -R 600` in the per-builder enablessh.txt.
        f.write("\nchmod 700 ~/.ssh\n")
        f.write("chmod 600 ~/.ssh/authorized_keys\n\n")
        # Force StrictModes off so any remaining permission anomaly (parent
        # dir mode, immutable flag, weird umask in the live image) can no
        # longer block pubkey auth. Idempotent: only appends when the line
        # isn't already there. The `service sshd restart` line from the
        # per-builder enablessh.txt picks the new config up.
        f.write("chmod u+w /etc/ssh/sshd_config 2>/dev/null || true\n")
        f.write("grep -q '^StrictModes no' /etc/ssh/sshd_config || "
                "echo 'StrictModes no' >> /etc/ssh/sshd_config\n")
        f.write("chmod u-w /etc/ssh/sshd_config 2>/dev/null || true\n\n\n")
    log(open("enablessh.local").read())


def _enable_ssh_root_branch(sshport):
    """The VM_USE_SSHROOT_BUILD_SSH path: sshpass into root@guest, feed
    enablessh.local; under slirp we connect via the hostfwd port on 127.0.0.1
    (the guest's 192.168.122.x is not host-reachable)."""
    vmip = getVMIP()
    log("guest slirp ip: %s (connecting via hostfwd 127.0.0.1:%s)" % (vmip, sshport))
    with open("enablessh.local", "rb") as inp:
        subprocess.run(
            ["sshpass", "-p", env("VM_ROOT_PASSWORD"), "ssh", "-p", str(sshport),
             "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null", "-tt",
             "root@127.0.0.1", "TERM=xterm"],
            stdin=inp)
    time.sleep(10)
    inputKeys("enter"); time.sleep(2)
    inputKeys("enter"); time.sleep(2)
    log("check ssh access:")
    subprocess.call(
        ["ssh", "-p", str(sshport), "-o", "StrictHostKeyChecking=no",
         "-o", "UserKnownHostsFile=/dev/null", "-vv", "root@127.0.0.1", "pwd"])
    log("ssh OK")


def _enable_ssh_console_branch():
    """The console-paste path used when there's no sshd reachable yet."""
    log("login as root at console.")
    # Two early enters to flush whatever junk getty buffered during boot, then
    # a long pause for the kernel to drain those bytes and for getty to settle
    # at a clean "login:" prompt. Without this pause, login on slow consoles
    # (NetBSD evbarm plcom0) merges the trailing enters with the "root" that
    # follows and treats the whole thing as an empty username, so "root" never
    # echoes and never logs in.
    inputKeys("enter"); inputKeys("enter"); time.sleep(20)
    inputKeys("enter"); inputKeys("enter"); time.sleep(5)
    inputKeys("string root; enter")
    time.sleep(5)
    if env("VM_ROOT_PASSWORD"):
        inputKeys("string %s ; enter" % env("VM_ROOT_PASSWORD"))
        time.sleep(10)
    inputKeys("enter"); time.sleep(20); inputKeys("enter")
    screenText()
    if run_hook("enableNetwork"):
        screenText(); time.sleep(60)
    if env("VM_USE_NC_ENABLE_SSH"):
        inputFileNC("enablessh.local")
    elif env("VM_USE_BASH_ENABLE_SSH"):
        inputFileBash("enablessh.local")
    else:
        inputFile("enablessh.local")
    time.sleep(60); screenText(); time.sleep(10)
    inputKeys("enter"); time.sleep(2)
    inputKeys("enter"); time.sleep(2)


def _send_env_check():
    """sanity-check that ssh SendEnv passes GITHUB_ANYVM through."""
    osname = env("VM_OS_NAME")
    p = _ssh_run(
        ["ssh", osname, "sh", "-c", "env"], capture_output=True,
        env={**os.environ, "GITHUB_ANYVM": "1"})
    if getattr(p, "timed_out", False):
        log("SendEnv check: the guest did not answer; skipping the guest "
            "diagnostics")
        return False
    if b"GITHUB_" in p.stdout:
        log("SendEnv OK"); return True
    log("SendEnv is not working")
    log("===============env====")
    sh("env")
    log("=============ssh env==")
    _ssh_run(["ssh", osname, "sh", "-c", "env"])
    log("=========check data===")
    sh("pwd; ls -lah .; ls -lah ~; ls -lah ~/.ssh")
    if os.path.exists(os.path.expanduser("~/.ssh/config")):
        sh("cat ~/.ssh/config")
    if os.path.exists(os.path.expanduser("~/.ssh/config.d")):
        sh("cat ~/.ssh/config.d/*")
    log("====== check data in vm====")
    _ssh_run(["ssh", osname, "ls -lah"])
    _ssh_run(["ssh", osname, "ls -lah .ssh"])
    _ssh_run(["ssh", osname, "cat .ssh/*"])
    _ssh_run(["ssh", osname, "cat /etc/ssh/sshd_config"])
    return False


# OpenSSH 9.8 and later refuses every login from an address for a while once
# enough of its connections ended without one (PerSourcePenalties, on by
# default). The guest sees all of the host's traffic from one slirp address, so
# port probes and logins that were cut off lock out the user's own ssh.
# Goes to the top of the file: at the end it could land inside a Match block,
# where sshd does not take it. A line with values further down (crash:90) turns
# the penalties on again; the script then fails, and so does the build.
SSHD_PENALTIES_OFF = rb"""
PATH=$PATH:/usr/sbin:/usr/local/sbin:/usr/pkg/sbin:/usr/lib/ssh
for cfg in /etc/ssh/sshd_config /boot/system/settings/ssh/sshd_config; do
	[ -f "$cfg" ] && break
done
sshd=`command -v sshd` && [ -f "$cfg" ] || { echo "no OpenSSH server here"; exit 0; }
"$sshd" -t || {
	command -v dropbear >/dev/null && { echo "dropbear answers here, not OpenSSH"; exit 0; }
	echo "sshd -t rejects the config as it is"
	exit 1
}
if ! err=`"$sshd" -t -o PerSourcePenalties=no 2>&1`; then
	echo "$err"
	case $err in *"Bad configuration option"*) exit 0 ;; esac
	exit 1
fi
off() { "$sshd" -T 2>/dev/null | grep -i '^persourcepenalties no$'; }
off && exit 0
old=`cat "$cfg"` || exit 1
printf '%s\n' 'PerSourcePenalties no' "$old" >"$cfg" && off && exit 0
printf '%s\n' "$old" >"$cfg"
echo "sshd still has its penalties on"
exit 1
"""


# dhcpcd keeps its lease across boots. Within a day of the build (slirp's lease
# time) it would first ask for the build VM's address again, which the user's
# network refuses, and lose 5 s (alpine) to 10 s (netbsd) of the boot.
DHCPCD_LEASES_GONE = rb"""
for lease in /var/db/dhcpcd/*.lease /var/lib/dhcpcd/*.lease; do
	[ -f "$lease" ] || continue
	echo "$lease"
	rm "$lease" || exit 1
done
"""


def _disable_sshd_penalties(osname):
    """Turn PerSourcePenalties off in the guest's sshd_config, for the sshd of
    the next boot. False when the guest has the option and it did not work, or
    when the guest does not answer."""
    return _run_last_step("sshd penalties", SSHD_PENALTIES_OFF, osname)


def _drop_dhcpcd_leases(osname):
    """Remove dhcpcd's leases from the guest. False when one stays or when the
    guest does not answer."""
    return _run_last_step("dhcpcd leases", DHCPCD_LEASES_GONE, osname)


def _run_last_step(what, script, osname):
    """Pipe script into the guest's sh and log its output. True when it exits
    with 0; a guest that does not answer is asked three times."""
    for attempt in (1, 2, 3):
        if attempt > 1:
            time.sleep(20)  # longer than the penalties last, should they be why
        r = _ssh_run(["ssh", "-o", "LogLevel=ERROR", osname, "sh"], input=script,
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        log("%s: rc=%d %s" % (
            what, r.returncode, r.stdout.decode("utf-8", "replace").strip()))
        if r.returncode not in (124, 255):  # these two: no answer from the guest
            return r.returncode == 0
    return False


def _run_extra_script(path, osname):
    """Pipe VM_EXTRA_SCRIPT into the guest's sh and return its exit status:
    124 when it ran past EXTRA_SCRIPT_MAX_SECONDS (conf override
    VM_EXTRA_SCRIPT_MAX_SECONDS) and was killed. The relaxed keepalive keeps
    a long CPU burst in the guest from dropping the connection."""
    limit = int(env("VM_EXTRA_SCRIPT_MAX_SECONDS") or EXTRA_SCRIPT_MAX_SECONDS)
    with open(path, "rb") as f:
        return _ssh_run(["ssh", "-o", "SendEnv=VM_RELEASE",
                         "-o", "ServerAliveInterval=30",
                         "-o", "ServerAliveCountMax=20",
                         osname, "sh"], timeout=limit, stdin=f).returncode


def _show_guest_home(osname):
    """Create ~/work in the verification guest and show its home directory
    and sshd_config (haiku keeps both in its own places). Returns False as
    soon as one command runs past its ceiling (the guest is wedged); other
    exit codes are only shown."""
    if osname == "haiku":
        cmds = ["mkdir -p '$HOME/work'", "ls -lah '$HOME'"]
        sshd_config = "/boot/system/settings/ssh/sshd_config"
    else:
        cmds = ["mkdir -p $HOME/work", "ls -lah $HOME"]
        sshd_config = "/etc/ssh/sshd_config"
    for c in cmds:
        if getattr(_ssh_run(["ssh", osname, c]), "timed_out", False):
            return False
    log("======Show ssh config: ")
    r = _ssh_run(["ssh", osname, "cat " + sshd_config])
    return not getattr(r, "timed_out", False)


def main(argv):
    if len(argv) < 2:
        log("Please give the conf file")
        return 1
    conf_path = argv[1]
    if not conf_load(conf_path):
        return 1

    # Everything the build generates lives under WORKDIR (keeps the repo root
    # clean; see wf()). Create it before any hook / setup / QEMU launch writes
    # into it.
    os.makedirs(WORKDIR, exist_ok=True)

    # Expose pipeline globals to hooks (so hook code can use bare `osname`
    # etc., mirroring how build.sh's source-d hooks saw shell variables).
    g = globals()
    g["osname"] = env("VM_OS_NAME")
    g["sshport"] = env("VM_SSH_PORT")
    g["opts"] = env("VM_OPTS")
    osname = g["osname"]
    sshport = g["sshport"]
    opts = g["opts"]

    # Tell hooks where the generated files live. build.py routes the working
    # qcow2 (and everything else) under WORKDIR via wf(); host_* hooks that
    # operate on that image -- prepareImage / finalizeImage doing qemu-nbd /
    # virt-customize -- must target the SAME path, so export it. Hooks read
    # `$VM_WORK_QCOW` (fall back to `${VM_OS_NAME}.qcow2` for standalone runs).
    os.environ["VM_WORKDIR"] = WORKDIR
    os.environ["VM_WORK_QCOW"] = wf("%s.qcow2" % osname)

    # Clean slate FIRST: kill a VM left running by a previous run, close its
    # console, and remove that run's disk (<os>.qcow2 / <os>.img) and state
    # files (pid, ports, serial/qemu logs, cmdline, EFI vars) plus
    # known_hosts. On a CI runner the workspace is fresh so this is nearly a
    # no-op; locally it is what makes two consecutive build.py runs in the
    # same tree work, instead of silently reusing a half-built disk or
    # tripping over stale port files and a stale host key.
    #
    # This runs BEFORE beforeBuild, not after, so that a hook which
    # CONSTRUCTS a boot medium on the host still has it by the time
    # createVM() looks: clearVM deletes exactly <os>.qcow2 and <os>.img, and
    # running it afterwards would throw such a medium away with no hook point
    # left in between. Verified safe across the fleet when this moved: no
    # beforeBuild hook produces either of those two names (alpine writes
    # alpine-live.img, riscos writes riscos.imgzip, hardenedbsd writes
    # efiboot.img inside an ISO tree), and none of them starts or depends on
    # a running VM -- so for every existing builder the order is
    # indistinguishable, while a constructing hook now has somewhere to put
    # its output.
    if clearVM() != 0:
        log("vm does not exist (ok)")

    # Earliest hook point: runs before setup() (which, among other things,
    # extracts VM_QEMU_TAR), so a builder can generate build inputs on the
    # fly -- e.g. ubuntu-builder's hooks/host_beforeBuild.sh compiles its
    # pinned QEMU tarball here instead of committing 30MB binaries to git,
    # and alpine-builder's builds the riscv64 live disk that createVM() then
    # boots directly.
    run_hook("beforeBuild")

    startWeb("needOCR")
    setup("needOCR")

    log("============== host CPU ==============")
    sh("lscpu || cat /proc/cpuinfo || true")
    log("=====================================")

    if env("VM_ISO_LINK"):
        if createVM(env("VM_ISO_LINK"), sshport, env("VM_PRE_DISK_LINK")) != 0:
            log("createVM failed; aborting")
            return 1
        time.sleep(2)
        openConsole()
        if not run_hook("installOpts"):
            if processOpts(opts) != 0:
                # The answer file could not drive the installer to completion
                # (see the FATAL line it just logged). Continuing would boot a
                # half-installed disk and fail confusingly minutes later, so
                # tear the VM down and fail the build here, where the log still
                # shows the screen that never appeared.
                log("install answer file failed; aborting")
                destroyVM()
                closeConsole()
                return 1
            log("sleep 60 seconds. just wait")
            time.sleep(60)
            if isRunning() == 0:
                if shutdownVM() != 0:
                    log("shutdown error")
                if destroyVM() != 0:
                    log("destroyVM error")
        _wait_vm_down(what="install", poll=20)
        closeConsole()
        # The installed disk, before its first boot. NetBSD/macppc adds the
        # boot partition its firmware loads the kernel from here, since
        # OpenBIOS cannot read the FFS root the installer wrote.
        run_hook("afterInstall")
        # No CDROM detach needed: the next startVM relaunches QEMU without any
        # install media, so the installed system boots from the disk directly.
    elif env("VM_VHD_LINK"):
        _prep_vhd_disk(env("VM_VHD_LINK"))
        run_hook("prepareImage")
        createVMFromVHD(sshport)
        time.sleep(5)
    else:
        log("no VM_ISO_LINK or VM_VHD_LINK, can not build.")
        return 1

    log("VM image size immediately after install:")
    sh("ls -lh")

    if not env("VM_NO_VNC_BUILD"):
        os.environ["VM_USE_CONSOLE_BUILD"] = ""

    if start_and_wait() != 0:
        log("first boot never reached the login prompt; aborting")
        return 1
    telnet_transport = (env("VM_TRANSPORT") == "telnet")
    if telnet_transport:
        # No sshd in the guest; the enablessh hook sets up the guest's own
        # remote-exec channel (plan9: telnetd + exportfs listeners) instead.
        # Still make sure the host keypair exists -- the exported sidecar
        # contract (<output>-id_rsa.pub / <output>-host.id_rsa) is kept
        # identical so anyvm.py's asset handling stays uniform.
        idrsa = os.path.join(HOME, ".ssh", "id_rsa")
        if not os.path.exists(idrsa):
            run(["ssh-keygen", "-f", idrsa, "-q", "-N", ""])
    else:
        _gen_enablessh_local()

    if not run_hook("enablessh"):
        if telnet_transport:
            log("VM_TRANSPORT=telnet but no enablessh hook set up the guest "
                "listeners; aborting")
            return 1
        if env("VM_USE_SSHROOT_BUILD_SSH"):
            _enable_ssh_root_branch(sshport)
        else:
            _enable_ssh_console_branch()

    def _restart():
        if isRunning() == 0 and shutdownVM() != 0:
            log("shutdown error"); sys.exit(1)
        _wait_vm_down(what="VM restart", poll=5)
        closeConsole(); start_and_wait()

    if telnet_transport:
        if not _wait_telnet(restart_cb=_restart):
            return 1
    else:
        addSSHHost()
        log("Sleep for the sshd to restart"); time.sleep(10)

        if not _wait_ssh(restart_cb=_restart):
            return 1

        user = os.environ.get("USER", "user")
        ssh_init = (
            'echo "StrictHostKeyChecking=no" >.ssh/config\n'
            'echo "Host host" >>.ssh/config\n'
            'echo "     HostName  192.168.122.1" >>.ssh/config\n'
            'echo "     User %s" >>.ssh/config\n'
            'echo "     ServerAliveInterval 1" >>.ssh/config\n'
        ) % user
        _ssh_run(["ssh", osname, "sh"], input=ssh_init.encode())

    if run_hook("postBuild"):
        if restart_and_wait() != 0:
            log("post-build reboot never reached the login prompt; aborting")
            return 1
        # Same one-reboot retry as the pre-hook wait above. This is the first
        # boot with the hook's changes, and netbsd x86 sometimes comes up here
        # with no DHCP lease at all: rc finishes in ~5 s with no dhcpcd output,
        # ntpdate cannot resolve, and every ssh probe times out (netbsd-builder
        # runs 47806935073 and 47976165543, 10.1 and 10.2 on Intel and AMD).
        # Without a restart_cb that single bad boot failed the whole job, and
        # each of those jobs passed when rerun.yml rebuilt it from scratch;
        # rebooting the same disk once is the cheaper retry.
        if not _wait_ssh(restart_cb=_restart):
            log("ssh is failed."); return 1

    output = "%s-%s" % (osname, env("VM_RELEASE"))
    if env("VM_ARCH"):
        output = "%s-%s" % (output, env("VM_ARCH"))
    # Route every release-artifact file (<output>.qcow2.zst + -id_rsa.pub /
    # -host.id_rsa / .qemu / .profile.json sidecars) into WORKDIR by making the
    # shared basename a WORKDIR-relative path prefix. The CI upload step
    # (build.tpl.yml) reads them from build/ to match.
    output = wf(output)
    if telnet_transport:
        # No ssh in the guest to cat a key out of; publish the host's pubkey
        # so the sidecar asset set stays complete (unused at runtime).
        pub_src = os.path.join(HOME, ".ssh", "id_rsa.pub")
        with open("%s-id_rsa.pub" % output, "w") as f:
            if os.path.exists(pub_src):
                with open(pub_src) as src:
                    f.write(src.read())
    else:
        with open("%s-id_rsa.pub" % output, "w") as f:
            _ssh_run(["ssh", osname, "cat ~/.ssh/id_rsa.pub"], stdout=f)

    if env("VM_PRE_INSTALL_PKGS"):
        inst_script = env("VM_INSTALL_SCRIPT")
        if inst_script:
            # Run a conf-provided install script in the guest instead of the
            # plain "VM_INSTALL_CMD <pkgs>" one-liner. The local script file is
            # piped into the guest shell over ssh stdin (same transport as
            # VM_EXTRA_SCRIPT below) with two variables prepended:
            #   ANYVM_PKGS     - the VM_PRE_INSTALL_PKGS package list
            #   ANYVM_PKG_PATH - the conf's VM_PKG_PATH (e.g. a host-resolved
            #                    binary package repo URL), may be empty
            # First user: NetBSD/sparc64 two-phase pkg install (download the
            # whole dependency closure into a tmpfs first, then pkg_add from
            # RAM) to avoid the concurrent net+disk DMA that wedges QEMU
            # sun4u's CMD646 into its lost-interrupt state.
            log("install script: %s" % inst_script)
            with open(inst_script, "r") as f:
                inst_body = f.read()
            payload = 'set -e\nANYVM_PKGS="%s"\nANYVM_PKG_PATH="%s"\n%s\n' % (
                env("VM_PRE_INSTALL_PKGS"), env("VM_PKG_PATH") or "", inst_body)
        else:
            cmd = "%s %s" % (env("VM_INSTALL_CMD"), env("VM_PRE_INSTALL_PKGS"))
            log(cmd)
            payload = "set -e\n%s\n" % cmd
        # Relax the client keepalive for this session: ~/.ssh/config (the
        # enablessh block above) sets ServerAliveInterval=1, i.e. the client
        # drops the connection after ~3 s without a keepalive reply. A
        # CPU-heavy install step on a TCG guest (e.g. pkgfetch's gunzip+awk
        # over a 25k-entry pkg_summary on an emulated sparc64) starves sshd
        # long enough to trip that, the stdin-fed sh dies with the
        # connection, and the packages silently never install. Command-line
        # -o options override ssh_config, so tolerate ~10 minutes of
        # unresponsiveness here.
        #
        # One reroll on failure, like the login and verify waits: a guest can
        # die underneath the install for random reasons (a sparc64 cmd646
        # wedge cascading into disk EIO killed sshd mid-fetch on CI:
        # "Connection ... closed by remote host", rc=255). Reboot once and
        # retry; a deterministic failure (a package that genuinely cannot
        # install) still fails the build on the second attempt.
        #
        # No wall-clock ceiling: green installs take up to 6343 s (openeuler
        # 22.03-LTS-SP4-aarch64, run 45938579484). A 3x bound (about 5.3 h)
        # would leave the retry below no time before GitHub's 6 h job
        # limit, which already caps this step.
        inst_ok = False
        for inst_attempt in (1, 2):
            rc = subprocess.run(["ssh", "-o", "ServerAliveInterval=30",
                                 "-o", "ServerAliveCountMax=20",
                                 osname, "sh"], input=payload.encode()).returncode
            if rc == 0:
                inst_ok = True
                break
            log("install step FAILED rc=%d (attempt %d/2)" % (rc, inst_attempt))
            if inst_attempt == 1:
                log("rebooting the guest for a fresh install attempt")
                if restart_and_wait() != 0:
                    break
        if not inst_ok:
            # Fail the build: a green job that ships an artifact without its
            # packages is worse than a red one (Ubuntu cloud images dropped
            # their pre-baked universe indexes in the 2026-06-10 serials and
            # 12 jobs went green while every artifact was missing
            # rsync/sshfs/nfs-common -- caught only by the downstream anyvm
            # tests). A package that genuinely cannot install on some
            # release belongs OUT of that conf's VM_PRE_INSTALL_PKGS list,
            # not silently tolerated.
            return 1

    extra = env("VM_EXTRA_SCRIPT")
    if extra:
        log(extra)
        # Same relaxed keepalive as the install step above: a long CPU burst
        # in the guest must not get the stdin-fed script killed mid-run.
        #
        # CHECK THE EXIT CODE. The desktop hooks (xfce.sh/gnome.sh/kde6.sh,
        # openbsd vm_*.sh) run `set -e`, so a failed `pkg install` aborts them
        # non-zero. build.py used to ignore that rc and export the image
        # anyway: a transient "pkg: No packages available matching
        # 'plasma6-plasma'" left the FreeBSD 15.1-kde6 v2.1.8 artifact with NO
        # desktop, yet the build still went green and was published. Fail the
        # build on any non-zero rc so a desktop-less image is never shipped.
        # One failure is a failure -- no retry; rerun the job to recover from a
        # transient repo-catalogue hiccup. A script that runs past
        # EXTRA_SCRIPT_MAX_SECONDS is killed and fails the same way (rc 124).
        rc = _run_extra_script(extra, osname)
        if rc != 0:
            log("VM_EXTRA_SCRIPT %s FAILED rc=%d; aborting (refusing to ship "
                "an image whose extra script did not complete)" % (extra, rc))
            return 1

    # finalize is the LAST in-guest hook point: it runs AFTER VM_EXTRA_SCRIPT
    # (it used to run just before it) so image-slimming cleanup in a
    # finalize hook -- dropping package caches, TRIM/zero-fill of freed
    # blocks so the export sparsify can reclaim them -- also covers the
    # desktop variants' package churn. The desktop scripts never reboot the
    # guest (their "reboot to apply" is the exported image's first boot), so
    # ssh is still up here. Best-effort by design: run_hook ignores the
    # guest rc, so a failed cleanup never sinks an otherwise-good build.
    run_hook("finalize")

    if not telnet_transport and not _disable_sshd_penalties(osname):
        log("could not turn off the penalties of the guest's sshd; aborting")
        return 1

    if not telnet_transport and not _drop_dhcpcd_leases(osname):
        log("could not remove the guest's dhcpcd leases; aborting")
        return 1

    # Show authorized_keys and assert it ends with a trailing newline -- here,
    # on the live build VM, BEFORE shutdown/export, so it runs for EVERY image.
    # The post-export verification boot below is only for images with rsync or
    # sshfs (skipped for base-only images such as riscv64 / powerpc64),
    # so a check placed there never runs for them; this spot is ungated. The
    # build VM's disk IS the qcow2 about to be exported, so this is the shipped
    # content. Best-effort on ssh: if the VM answers, print authorized_keys and
    # fail the build when it does not end in a newline (_gen_enablessh_local's
    # base64 re-append emits none; the explicit `echo >>` is meant to terminate
    # it -- assert that held). If the VM is not ssh-reachable at this point
    # (some console-only images), warn and continue rather than fail.
    if telnet_transport:
        log("authorized_keys check: telnet transport, guest has no ssh; skipping")
    elif _ssh_ready_check()[0]:
        # Pull the whole authorized_keys back and judge it in Python rather
        # than with a remote shell test. `cat` runs under any login shell; a
        # POSIX `[ -z "$(...)" ]` does not -- FreeBSD roots default to tcsh,
        # which can't parse `$(...)` and bailed with "Illegal variable name.",
        # mis-failing a perfectly good file. The build VM's disk IS the qcow2
        # about to be exported, so this is the shipped content. cat returns
        # non-zero if the file is missing; empty stdout means an empty file;
        # otherwise the trailing-byte test is unambiguous here.
        #
        # Bounded, and a transport failure is NOT a content verdict. Both
        # halves come from one incident (2026-08-17, haiku r1beta5): the
        # unbounded call hung 1 h 41 m on a healthy guest, and when the
        # wedged client was finally killed the 798 bytes had in fact arrived
        # and DID end in a newline -- yet the old `r.returncode != 0 or ...`
        # reported "missing, empty, or has no trailing newline (rc=255)".
        # That is precisely the mis-failing of a perfectly good file that the
        # cat-and-judge-in-Python rewrite above exists to prevent.
        #
        # A MISSING file must still sink the build, so the rc cases are kept
        # apart rather than all lumped into "transport": ssh uses 255 for its
        # own failures and 124 is _ssh_run's timeout, while a plain `cat` of a
        # nonexistent file exits 1. So 124/255 => could not ask the guest;
        # any other non-zero => the guest answered and the file is not there.
        # One retry on a FRESH connection, because a new connection is what
        # demonstrably worked while the first client was stuck.
        ak = None
        for ak_attempt in (1, 2):
            r = _ssh_run(["ssh", osname, "cat ~/.ssh/authorized_keys"],
                         capture_output=True)
            if r.returncode == 0:
                ak = r.stdout
                break
            if r.returncode not in (124, 255):
                log("verification FAILED: ~/.ssh/authorized_keys could not be "
                    "read on the guest (rc=%d) -- the file is missing"
                    % r.returncode)
                return 1
            log("authorized_keys read did not reach the guest "
                "(attempt %d/2, rc=%d)" % (ak_attempt, r.returncode))
        if ak is None:
            log("authorized_keys check: two attempts could not reach the "
                "guest over ssh; skipping the assertion rather than failing "
                "a build on a transport fault (the image itself may be fine)")
        else:
            log("======Show authorized_keys: ")
            log(ak.decode("utf-8", "replace").rstrip("\n"))
            if not ak.endswith(b"\n"):
                log("verification FAILED: ~/.ssh/authorized_keys is empty or "
                    "has no trailing newline (%d bytes)" % len(ak))
                return 1
            log("verification OK: authorized_keys ends with a trailing newline")
    else:
        log("authorized_keys check: build VM not ssh-reachable here; skipping "
            "(not failing -- some console-only images have no ssh at this point)")

    shutdown_and_wait()

    # Host-side image-finalize hook (runs AFTER guest is down, BEFORE ISO is
    # removed below -- e.g. mounts the qcow2 to tweak files).
    run_hook("finalizeImage")

    if env("VM_ISO_LINK"):
        log("Clean up ISO for more space")
        try: os.remove(wf("%s.iso" % osname))
        except OSError: pass

    log("contents of home directory:"); sh("ls -lah")
    log("free space:"); sh("df -h")

    ova = "%s.qcow2" % output
    qemu_args = "%s.qemu" % output
    log("Exporting %s" % ova)
    exportOVA(ova, qemu_args)

    shutil.copy(os.path.join(HOME, ".ssh", "id_rsa"), "%s-host.id_rsa" % output)
    log("contents after export:"); sh("ls -lah")

    log("Checking the packages: %s %s" % (env("VM_RSYNC_PKG"), env("VM_SSHFS_PKG")))
    # Solaris has rsync in its base system, so its confs name no package.
    has_rsync = env("VM_RSYNC_PKG") or "rsync" in env("VM_SYNC_METHODS").split(",")
    if not (has_rsync or env("VM_SSHFS_PKG")):
        log("skip")
    else:
        addSSHAuthorizedKeys("%s-id_rsa.pub" % output)
        # Bound this wait: the verification boot can wedge (sparc64 cmd646
        # crawl) or panic like any other boot, and the old `while True`
        # spun "not ready yet" forever -- a CI job sat 70+ minutes until a
        # human cancelled it. Give each boot VM_VERIFY_SSH_MAX_SECONDS
        # (default 600 s), then reroll once with a fresh QEMU before
        # giving up.
        vmax = int(env("VM_VERIFY_SSH_MAX_SECONDS") or 600)
        verify_ready = False
        for vattempt in (1, 2):
            if startVM() != 0:
                log("verification startVM failed; aborting")
                return 1
            vstart = time.time()
            vdeadline = vstart + vmax
            vscreen = ""
            vseen = set()
            verr = ""
            while time.time() < vdeadline:
                ok, verr = _ssh_ready_check()
                if ok:
                    verify_ready = True
                    break
                # Echo what the guest console is doing, same format as
                # _wait_vm_down. Without this the CI log is just a wall of
                # "not ready yet" and a failed verify boot is undiagnosable
                # (seen on a flaky 15.0-kde6 run: 2x600s of silence, no way
                # to tell bootloader hang from fsck from rc stall).
                vsize, vtail = _serial_tail_line()
                vmm, vss = divmod(int(time.time() - vstart), 60)
                log("[%dm%02ds] verify boot %d/2, serial=%dB | %s"
                    % (vmm, vss, vattempt, vsize, vtail[:140]))
                # A guest whose console is the VGA screen leaves the serial
                # tail empty (omnios: serial=4B through 24 failed verify
                # boots on EPYC 7763 runners, 2026-10-03 .. 11-03, so where
                # they stuck is unknown), so also show what startWeb's
                # capture loop read off the screen: new lines only, so a
                # screen that sits still prints once.
                if not env("VM_USE_CONSOLE_BUILD"):
                    vscreen = _web_screen_since(vstart) or vscreen
                    fresh = _fresh_lines(vscreen, vseen)
                    if fresh:
                        log("verify boot %d/2 screen:\n%s" % (vattempt, fresh))
                time.sleep(5)
            if verify_ready:
                break
            log("verification VM not ssh-reachable within %d s "
                "(attempt %d/2); force-killing for a fresh boot"
                % (vmax, vattempt))
            if vscreen.strip():
                log("last screen of verify boot %d/2:\n%s"
                    % (vattempt, vscreen.strip()))
            log("last ssh probe: %s" % (_ssh_verbose_summary(verr)
                                        or "no answer within the probe "
                                           "timeout"))
            if isRunning() == 0:
                try:
                    run_hook("verifyTimeout")
                except Exception as e:
                    log("verifyTimeout hook failed: %s" % e)
            destroyVM()
        if not verify_ready:
            log("verification VM never became ssh-reachable; aborting")
            return 1
        if not _send_env_check():
            return 1
        if not _show_guest_home(osname):
            log("verification FAILED: the guest stopped answering ssh")
            return 1

        # Actually RUN rsync in the guest -- do not merely name the package.
        # This block used to log "Checking the packages: <names>" and then
        # check nothing beyond ssh reachability, so an image whose rsync could
        # not start still built, verified, and shipped green. netbsd-builder
        # v2.1.6's 10.1-sparc64 image did exactly that: its root FFS was
        # damaged at export (the poweroff-ack force-kill, gated off for
        # sparc64 later the same day), fsck quietly repaired the metadata on
        # every boot, and one casualty was a shared library rsync needs. The
        # guest's rsync then died at dynamic-link time with "Shared object has
        # no run-time symbol table", so every rsync sync against that image
        # failed for days (anyvm run 30266282739) while the builder stayed
        # green.
        #
        # Invoke it the way rsync(1) itself does: bare `rsync` over a
        # NON-interactive ssh command. That is the same name resolution and
        # the same PATH the real `rsync --server` gets on the far end, so this
        # tests what actually matters. A binary that cannot print its version
        # cannot serve a sync.
        #
        # VM_RSYNC_PKG is deliberately set-but-empty on images that have no
        # rsync at all (netbsd 11.0 sparc64, the freebsd powerpc64/12.4
        # line); those can still enter this block via VM_SSHFS_PKG, so
        # re-check it here rather than relying on the gate above.
        if has_rsync:
            rv = _ssh_run(["ssh", osname, "rsync --version"],
                          capture_output=True)
            rout = (rv.stdout or b"").decode("utf-8", "replace").strip()
            rerr = (rv.stderr or b"").decode("utf-8", "replace").strip()
            if rv.returncode != 0 or not rout:
                log("verification FAILED: the guest cannot run rsync "
                    "(VM_RSYNC_PKG=%s, rc=%d)"
                    % (env("VM_RSYNC_PKG"), rv.returncode))
                log("  stdout: %s" % (rout or "(empty)"))
                log("  stderr: %s" % (rerr or "(empty)"))
                log("  The conf names rsync but the binary does not execute."
                    " A corrupt shared library reads as 'Shared object has no"
                    " run-time symbol table'; a missing one names the file;"
                    " a PATH problem reads as 'command not found'. Do not"
                    " ship this image -- rsync sync would fail for everyone"
                    " who uses it.")
                # Autopsy while the corpse is still warm: this failure
                # reproduces on CI but not locally (10.1-sparc64,
                # 2026-08-02: same conf, same packages, same patched QEMU
                # -- local build green, CI deterministically red), so the
                # failing CI run is the ONLY place the corrupt file can be
                # named. pkg_admin check re-hashes every installed file
                # against the recorded checksums (NetBSD pkg_install; on
                # other guests it just prints command-not-found, which is
                # fine -- these lines are diagnostics, never a gate), and
                # ldd shows which object the loader trips on.
                for probe in ("ldd $(command -v rsync) 2>&1",
                              "pkg_admin check 2>&1 | grep -v OK | tail -40",
                              "df -h; mount"):
                    pv = _ssh_run(["ssh", osname, probe],
                                  capture_output=True)
                    log("  autopsy `%s`:\n%s" % (
                        probe,
                        (pv.stdout or b"").decode("utf-8",
                                                  "replace").strip()
                        or "(no output)"))
                return 1
            log("verification OK: guest rsync runs -- %s"
                % rout.splitlines()[0])

        # Tear down the verification VM so its QEMU process doesn't outlive
        # this build. Otherwise its hostfwd holds VM_SSH_PORT and the next
        # build in the same workspace (run locally, or any CI runner reused
        # by a follow-up matrix job) errors at QEMU launch with
        #   Could not set up host forwarding rule 'tcp:127.0.0.1:N-...'.
        # Use destroyVM() (SIGTERM -> SIGKILL the QEMU pid), NOT
        # shutdownVM()+_wait_vm_down: shutdownVM sends HMP system_powerdown
        # which is an ACPI shutdown request, and some guests ignore it (seen
        # on FreeBSD 13.5 aarch64 -- the verification VM stayed at the
        # login: prompt and _wait_vm_down looped for the entire 6h CI
        # budget). We're done with the qcow2 -- it was already exported --
        # so a hard kill is safe.
        if isRunning() == 0:
            destroyVM()
        closeConsole()

    log("Build finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
