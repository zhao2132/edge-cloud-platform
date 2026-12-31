"""MicroPython application for a virtual cooling station. No cloud access."""

import sys


class CoolingStation:
    """A simulated sensor, relay and tachometer. One SAMPLE advances one model step."""

    def __init__(self):
        self.temperature = 265  # Tenths of a degree Celsius
        self.relay = 0
        self.rpm = 0

    def advance(self):
        # Rotor speed changes gradually. Cooling depends on speed, not the requested state.
        target = 2400 * self.relay
        self.rpm += max(-600, min(600, target - self.rpm))
        equilibrium = 360 - self.rpm // 20
        delta = equilibrium - self.temperature
        step = (abs(delta) + 3) // 4
        self.temperature += step if delta > 0 else -step

    def handle(self, line):
        parts = line.split()
        if (len(parts) < 3 or parts[0] != "E1" or len(parts[1]) > 10 or not parts[1].isdigit()):
            return "E1 0 ERROR"
        prefix = "E1 " + parts[1] + " "
        if len(parts) == 4 and parts[2] == "FAN" and parts[3] in ("0", "1"):
            self.relay = int(parts[3])
            return prefix + "OK"
        if len(parts) != 3 or parts[2] not in ("READ", "SAMPLE"):
            return prefix + "ERROR"
        if parts[2] == "SAMPLE":
            self.advance()
        return prefix + "STATE %d %d %d" % (self.temperature, self.relay, self.rpm)


def main():
    station = CoolingStation()
    print("E1 READY")
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        print(station.handle(line) if len(line) <= 64 else "E1 0 ERROR")


if __name__ == "__main__":
    main()
