"""Bounded serial exchanges with a MicroPython board process on Linux."""

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from .setup import EMULATOR, FLASH, LIBS


FIRMWARE = Path(__file__).with_name("firmware.py")


class BoardError(RuntimeError):
    """The gateway cannot verify the response from the board."""


@dataclass(frozen=True)
class SensorState:
    temperature: float
    fan: bool
    rpm: int


class SerialBoard:
    def __init__(self, process):
        self.process = process
        self.sequence = 0
        self.buffer = bytearray()

    def _take(self, count, deadline):
        stream = self.process.stdout
        while len(self.buffer) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
                raise BoardError("ESP32-C3 serial timeout")
            data = os.read(stream.fileno(), 1024)
            if not data:
                raise BoardError("ESP32-C3 stopped responding")
            self.buffer.extend(data)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def _until(self, suffix, deadline, limit=256):
        data = bytearray()
        while len(data) < limit:
            data.extend(self._take(1, deadline))
            if data.endswith(suffix):
                return bytes(data)
        raise BoardError("ESP32-C3 serial response is too long")

    def _write(self, payload):
        try:
            if self.process.stdin.write(payload) != len(payload):
                raise BoardError("Incomplete ESP32-C3 serial request")
        except OSError as error:
            raise BoardError("ESP32-C3 serial connection closed") from error

    def boot(self, qemu):
        deadline = time.monotonic() + 18
        if qemu:
            banner = self._until(b">>> ", deadline, 8192)
            if b"MicroPython v1.27.0" not in banner or b"ESP32C3" not in banner:
                raise BoardError("Unexpected ESP32-C3 firmware")
            self._write(b"\x01")
            self._until(b"CTRL-B to exit\r\n>", deadline)
            # MicroPython raw-paste mode uses a little-endian flow-control window.
            self._write(b"\x05A\x01")
            if self._take(2, deadline) != b"R\x01":
                raise BoardError("MicroPython raw-paste unavailable")
            window = int.from_bytes(self._take(2, deadline), "little")
            if not 1 <= window <= 4096:
                raise BoardError("Invalid MicroPython transfer window")
            source = FIRMWARE.read_bytes()
            for offset in range(0, len(source), window):
                if offset and self._take(1, deadline) != b"\x01":
                    raise BoardError("MicroPython transfer interrupted")
                self._write(source[offset:offset + window])
            self._write(b"\x04")
            self._until(b"\x04", deadline)
        if self._until(b"\n", deadline).strip() != b"E1 READY":
            raise BoardError("Cooling station startup failed")

    def exchange(self, operation):
        self.sequence += 1
        prefix = f"E1 {self.sequence} ".encode()
        self._write(prefix + operation + b"\n")
        reply = self._until(b"\n", time.monotonic() + 2, 64).rstrip(b"\r\n")
        if not reply.startswith(prefix):
            raise BoardError("Unexpected serial reply sequence")
        return reply[len(prefix):]

    def set_fan(self, value):
        if type(value) is not bool:
            raise ValueError("Fan commands require a Boolean")
        if self.exchange(b"FAN 1" if value else b"FAN 0") != b"OK":
            raise BoardError("Unconfirmed fan command")

    def read(self, *, advance=False):
        fields = self.exchange(b"SAMPLE" if advance else b"READ").split()
        if (len(fields) != 4 or fields[0] != b"STATE" or fields[2] not in (b"0", b"1")
                or not fields[1].isdigit() or not fields[3].isdigit()):
            raise BoardError("Invalid cooling station readback")
        temperature, rpm = int(fields[1]), int(fields[3])
        if not 240 <= temperature <= 360 or not 0 <= rpm <= 2400:
            raise BoardError("Cooling station reading outside model range")
        return SensorState(temperature / 10, fields[2] == b"1", rpm)


@contextmanager
def open_board(*, qemu=True):
    # No node token, cloud credentials, network interface or physical devices in the guest.
    if qemu:
        if not EMULATOR.is_file() or not FLASH.is_file():
            raise BoardError("Run python -m simulator.esp32.setup first")
        command = [EMULATOR, "-machine", "esp32c3", "-nographic", "-monitor", "none",
                   "-serial", "stdio", "-nic", "none", "-no-reboot", "-snapshot",
                   "-drive", f"file={FLASH},if=mtd,format=raw"]
    else:
        command = [sys.executable, "-I", "-u", FIRMWARE]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                          stderr=subprocess.DEVNULL, env={"LD_LIBRARY_PATH": str(LIBS)} if qemu else {}) as process:
        try:
            board = SerialBoard(process)
            board.boot(qemu)
            yield board
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
