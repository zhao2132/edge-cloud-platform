"""Keep per-run audit timestamps ordered when the host UTC clock steps back."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class RunClock:
    _start_utc: datetime
    _start_monotonic: float

    @classmethod
    def start(cls) -> "RunClock":
        return cls(_utc_now(), monotonic())

    @property
    def started_at(self) -> str:
        return self._start_utc.isoformat()

    def finished_at(self) -> str:
        now = _utc_now()
        if now < self._start_utc:
            # System time can be corrected during a run (e.g. WSL after sleep).
            # Estimate the completion timestamp using elapsed monotonic time;
            # never modify the observations used for the actual analysis.
            elapsed = max(0.0, monotonic() - self._start_monotonic)
            now = self._start_utc + timedelta(seconds=elapsed)
        return now.isoformat()
