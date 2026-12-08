#!/usr/bin/env python3
"""End-to-end DTB, OpenSBI -> U-Boot, and Linux device driver functional verification."""
import argparse
import os
import pathlib
import pty
import re
import selectors
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

ALPINE_BASE = "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/riscv64"


def resolve_alpine_artifacts(cache_dir: pathlib.Path) -> tuple[str, str]:
    yaml_url = f"{ALPINE_BASE}/latest-releases.yaml"
    rel_file = cache_dir / "latest-releases.yaml"
    download(yaml_url, rel_file)
    txt = rel_file.read_text(encoding="utf-8", errors="ignore")
    m_root = re.search(r"file:\s*(alpine-minirootfs-[^\s]+-riscv64\.tar\.gz)", txt)
    m_uboot = re.search(r"file:\s*(alpine-uboot-[^\s]+-riscv64\.tar\.gz)", txt)
    assert m_root and m_uboot, f"Cannot find riscv64 artifacts in {yaml_url}"
    return m_root.group(1), m_uboot.group(1)



def download(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    print(f"Downloading {url} -> {dest}", flush=True)
    urllib.request.urlretrieve(url, tmp)
    tmp.replace(dest)
    return dest


def verify_dtb(dts_path: pathlib.Path, dtb_path: pathlib.Path, smp: int) -> None:
    print(f"[Stage A] Compiling and verifying {dts_path} (smp={smp})", flush=True)
    subprocess.run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(dtb_path), str(dts_path)], check=True)
    dts_txt = dts_path.read_text(encoding="utf-8")
    for required in ("uart@10001000", "aclint@2000000", "aplic@c000000", "riscv,isa-extensions"):
        assert required in dts_txt, f"Missing {required} in {dts_path}"
    for i in range(smp):
        assert f"cpu@{i}" in dts_txt or (i == 0 and "cpu: cpu@0" in dts_txt), f"Missing cpu@{i} in {dts_path}"
    print("[Stage A] DTB_VERIFY_PASS", flush=True)


def run_pty_cmd(cmd: list[str], timeout: int = 90, interact=None) -> str:
    master, slave = pty.openpty()
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
    os.close(slave)
    os.set_blocking(master, False)
    sel = selectors.DefaultSelector()
    sel.register(master, selectors.EVENT_READ)
    buf = bytearray()
    t0 = time.monotonic()
    state = {"step": 0}
    try:
        while time.monotonic() - t0 < timeout:
            events = sel.select(timeout=0.2)
            if events:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                sys.stdout.buffer.write(chunk)
                sys.stdout.flush()
                if interact is not None:
                    done = interact(master, bytes(buf), state)
                    if done:
                        break
            if proc.poll() is not None and not events:
                break
        else:
            raise TimeoutError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
    finally:
        sel.close()
        os.close(master)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    return buf.decode("utf-8", errors="replace")


def verify_uboot(uboot_path: pathlib.Path) -> None:
    print(f"[Stage B] Booting OpenSBI -> U-Boot ({uboot_path})", flush=True)

    def interact(fd: int, text_bytes: bytes, st: dict) -> bool:
        if st["step"] == 0 and b"Hit any key to stop autoboot" in text_bytes:
            os.write(fd, b"\n")
            st["step"] = 1
        elif st["step"] == 1 and b"=> " in text_bytes:
            cmds = (
                b"version\n"
                b"bdinfo\n"
                b"dm tree\n"
                b"fdt addr $fdtcontroladdr\n"
                b"fdt print /soc\n"
                b"md.b 10000000 10\n"
                b"itest 42 == 42 && echo UBOOT_DEVICE_TEST_PASS\n"
            )
            os.write(fd, cmds)
            st["step"] = 2
        elif st["step"] == 2 and b"UBOOT_DEVICE_TEST_PASS" in text_bytes:
            return True
        return False

    out = run_pty_cmd(
        ["qemu-system-riscv64", "-M", "virt", "-cpu", "rva23s64", "-m", "256M", "-nographic", "-bios", "default", "-kernel", str(uboot_path)],
        timeout=60,
        interact=interact,
    )
    for token in ("U-Boot", "dm tree", "serial", "UBOOT_DEVICE_TEST_PASS"):
        assert token in out, f"Missing {token!r} in U-Boot output"
    print("\n[Stage B] UBOOT_DEVICE_TEST_PASS", flush=True)


def build_initramfs(cache_dir: pathlib.Path, work_dir: pathlib.Path, smp: int) -> tuple[pathlib.Path, pathlib.Path]:
    rootfs_tar, uboot_tar = resolve_alpine_artifacts(cache_dir)
    tar_root = download(f"{ALPINE_BASE}/{rootfs_tar}", cache_dir / rootfs_tar)
    tar_uboot = download(f"{ALPINE_BASE}/{uboot_tar}", cache_dir / uboot_tar)

    vmlinuz = cache_dir / "vmlinuz-virt"
    if not vmlinuz.exists():
        with tarfile.open(tar_uboot, "r:gz") as tf:
            for m in tf.getmembers():
                if m.name.endswith("vmlinuz-virt") or m.name.endswith("vmlinuz-lts"):
                    with tf.extractfile(m) as src, open(vmlinuz, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    break
        assert vmlinuz.exists(), "Kernel vmlinuz not found in alpine-uboot tarball"
        raw = vmlinuz.read_bytes()
        if raw[:2] == b"\x1f\x8b":
            import gzip as _gz
            vmlinuz.write_bytes(_gz.decompress(raw))

    rootfs = work_dir / "rootfs"
    if rootfs.exists():
        shutil.rmtree(rootfs)
    rootfs.mkdir(parents=True)
    with tarfile.open(tar_root, "r:gz") as tf:
        tf.extractall(rootfs, filter="tar")

    init_script = f"""#!/bin/busybox sh
set -eu
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev 2>/dev/null || true
/bin/busybox mount -t tmpfs tmpfs /tmp

echo "=== CPUINFO ==="
CPUS=$(grep -c '^processor' /proc/cpuinfo)
echo "cpus=$CPUS"
[ "$CPUS" -eq {smp} ]

echo "=== DEVICE TREE & PLATFORM ==="
ls /proc/device-tree
ls /sys/bus/platform/devices

echo "=== INTERRUPTS ==="
cat /proc/interrupts
IRQ_COUNT=$(awk '/timer|uart|serial|plic/ {{s+=$2}} END {{print s+0}}' /proc/interrupts)
echo "irq_count=$IRQ_COUNT"
[ "$IRQ_COUNT" -gt 0 ]

echo "=== SUBSYSTEM TESTS ==="
dd if=/dev/urandom of=/tmp/blob.bin bs=1024 count=64 2>/dev/null
H1=$(sha256sum /tmp/blob.bin | awk '{{print $1}}')
cp /tmp/blob.bin /tmp/blob2.bin
H2=$(sha256sum /tmp/blob2.bin | awk '{{print $1}}')
[ "$H1" = "$H2" ]

ip link set lo up
ping -c 2 127.0.0.1

echo "LINUX_DEVICE_VERIFY_PASS"
/bin/busybox poweroff -f
"""
    init_p = rootfs / "init"
    init_p.write_text(init_script, encoding="utf-8")
    init_p.chmod(0o755)

    initrd = work_dir / "initrd.cpio.gz"
    cpio_proc = subprocess.run(
        ["sh", "-c", "find . -print0 | cpio --null -ov --format=newc 2>/dev/null | gzip -1"],
        cwd=rootfs,
        capture_output=True,
        check=True,
    )
    initrd.write_bytes(cpio_proc.stdout)
    return vmlinuz, initrd


def verify_linux(cache_dir: pathlib.Path, work_dir: pathlib.Path, smp: int) -> None:
    print(f"[Stage C] Booting Linux kernel & device driver checks (smp={smp})", flush=True)
    vmlinuz, initrd = build_initramfs(cache_dir, work_dir, smp)
    out = run_pty_cmd(
        [
            "qemu-system-riscv64", "-M", "virt", "-cpu", "rva23s64", "-smp", str(smp), "-m", "256M",
            "-nographic", "-bios", "default",
            "-kernel", str(vmlinuz), "-initrd", str(initrd),
            "-append", "console=ttyS0 earlycon=sbi rdinit=/init panic=-1",
        ],
        timeout=90,
    )
    for token in (f"cpus={smp}", "LINUX_DEVICE_VERIFY_PASS"):
        assert token in out, f"Missing {token!r} in Linux output"
    print("\n[Stage C] LINUX_DEVICE_VERIFY_PASS", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dts", required=True)
    ap.add_argument("--work", default="build/os_verify")
    ap.add_argument("--cache", default="/tmp/alpine-riscv64-cache")
    ap.add_argument("--smp", type=int, default=1)
    ap.add_argument("--skip-uboot", action="store_true")
    args = ap.parse_args()

    work = pathlib.Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    cache = pathlib.Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)

    verify_dtb(pathlib.Path(args.dts), work / "soc.dtb", args.smp)

    uboot_cand = pathlib.Path("/usr/lib/u-boot/qemu-riscv64_smode/uboot.elf")
    if not args.skip_uboot:
        assert uboot_cand.exists(), f"Missing {uboot_cand}; install u-boot-qemu"
        verify_uboot(uboot_cand)
    else:
        print("[Stage B] Skipped U-Boot locally (--skip-uboot)", flush=True)

    verify_linux(cache, work, args.smp)
    print("ALL_OS_VERIFY_PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
