"""Fetch and check the optional Linux x86-64 ESP32-C3 simulation tools."""

import hashlib
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen


CACHE = Path.home() / ".cache" / "edge-cloud-lab" / "esp32c3"
EMULATOR = CACHE / "qemu/bin/qemu-system-riscv32"
FLASH = CACHE / "micropython-1.27.0.flash"
LIBS = CACHE / "local/usr/lib/x86_64-linux-gnu"
QEMU_URL = ("https://github.com/espressif/qemu/releases/download/esp-develop-9.2.2-20250817/"
            "qemu-riscv32-softmmu-esp_develop_9.2.2_20250817-x86_64-linux-gnu.tar.xz")
QEMU_SHA = "373b37a68bae3ef441ead24a7bfc950fcbfc274cbdd2b628fc6915f179eb1d8e"
MP_URL = "https://micropython.org/resources/firmware/ESP32_GENERIC_C3-20251209-v1.27.0.bin"
MP_SHA = "41388c500efaed40ca912e4917421f3fc44a99b708dcb4f68f0892df0425ecf4"


def fetch(url, expected, name):
    path = CACHE / name
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expected:
        return path
    with urlopen(url, timeout=120) as response:
        data = response.read(20 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError(f"Unexpected download checksum for {name}")
    path.write_bytes(data)
    return path


def main():
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise SystemExit("Use an x86-64 Linux or WSL Ubuntu environment.")
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = fetch(QEMU_URL, QEMU_SHA, "qemu.tar.xz")
    image = fetch(MP_URL, MP_SHA, "mp.bin")
    with tarfile.open(archive) as bundle:
        bundle.extractall(CACHE, members=[bundle.getmember(name) for name in (
            "qemu/bin/qemu-system-riscv32", "qemu/share/qemu/esp32c3-rom.bin")], filter="data")
    # C3 boots from offset zero on a four-MiB virtual flash chip.
    FLASH.write_bytes(image.read_bytes().ljust(4 * 1024 * 1024, b"\xff"))
    env = {"LD_LIBRARY_PATH": str(LIBS)}
    dependencies = subprocess.check_output(["ldd", EMULATOR], env=env, text=True)
    if "libslirp.so.0 => not found" in dependencies and shutil.which("apt-get"):
        # Ubuntu's minimal WSL images may omit this runtime dependency. No sudo or system install.
        with TemporaryDirectory() as directory:
            subprocess.run(["apt-get", "download", "libslirp0"], check=True, cwd=directory)
            package, = Path(directory).glob("libslirp0_*.deb")
            subprocess.run(["dpkg-deb", "-x", package, CACHE / "local"], check=True)
    subprocess.run([EMULATOR, "--version"], env=env, check=True)
    print("ESP32-C3 MicroPython image ready in", CACHE)


if __name__ == "__main__":
    main()
