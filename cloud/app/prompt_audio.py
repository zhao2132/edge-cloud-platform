"""Shared, dependency-free validation for the bicycle's single PCM audio slot."""
import struct


MAX_BYTES = 512 * 1024
MAX_SECONDS = 10


def inspect_wav(data: bytes) -> int:
    """Return duration in milliseconds. Require one complete, uncompressed mono stream."""
    if (not 44 < len(data) <= MAX_BYTES or data[:4] != b"RIFF" or data[8:12] != b"WAVE"
            or int.from_bytes(data[4:8], "little") != len(data) - 8):
        raise ValueError("Invalid WAV container")
    offset = 12
    rate = frames = 0
    while offset < len(data):
        if offset + 8 > len(data):
            raise ValueError("Truncated chunk header")
        kind, size = struct.unpack_from("<4sI", data, offset)
        start = offset + 8
        offset = start + size + size % 2
        if offset > len(data):
            raise ValueError("Truncated chunk")
        if kind == b"fmt ":
            if rate or size not in (16, 18) or (size == 18 and data[start + 16:start + 18] != b"\0\0"):
                raise ValueError("Invalid format chunk")
            codec, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", data, start)
            if ((codec, channels, byte_rate, align, bits) != (1, 1, rate * 2, 2, 16)
                    or not 8000 <= rate <= 48000):
                raise ValueError("Expected mono 16-bit PCM at 8–48 kHz")
        elif kind == b"data":
            if not rate or frames or not size or size % 2 or size > MAX_SECONDS * rate * 2:
                raise ValueError("Invalid sample count")
            frames = size // 2
        elif kind not in (b"JUNK", b"LIST", b"bext", b"fact", b"iXML"):
            raise ValueError("Unsupported WAV chunk")
    if not frames:
        raise ValueError("No audio samples")
    return max(1, round(frames * 1000 / rate))
