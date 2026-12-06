"""Injectable clock: tests freeze or skew time; production uses UTC wall time."""

from datetime import datetime, timezone


class Clock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def iso(self) -> str:
        return self.now().isoformat(timespec="microseconds")


class FixedClock(Clock):
    def __init__(self, at: datetime):
        self.at = at

    def now(self):
        return self.at
