"""Create local credentials for the TimescaleDB Compose overlay exactly once."""
import os
from pathlib import Path
import secrets


def main():
    path = Path(__file__).resolve().parents[1] / "cloud" / "data" / ".env.timescale"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        print("Existing .env.timescale kept. No passwords changed.")
        return
    with os.fdopen(fd, "w", encoding="ascii") as output:
        for role in ("ADMIN", "APP"):
            output.write(f"TIMESCALE_{role}_PASSWORD={secrets.token_urlsafe(36)}\n")
    print("Created cloud/data/.env.timescale. Keep this file private and back it up with the volumes.")


if __name__ == "__main__":
    main()
