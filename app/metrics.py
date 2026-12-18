from __future__ import annotations

from threading import Lock


class MetricsRegistry:
    """Thread-safe aggregate counters (strictly PHI-free) rendered in Prometheus format."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = {}

    def inc(self, name: str, value: int = 1, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + value

    def render_prometheus(self, db_gauges: dict[str, int] | None = None) -> str:
        lines: list[str] = []
        with self._lock:
            items = sorted(self._counters.items())
        for (name, labels), val in items:
            if labels:
                lbl_str = ",".join(f'{k}="{v}"' for k, v in labels)
                lines.append(f"{name}{{{lbl_str}}} {val}")
            else:
                lines.append(f"{name} {val}")
        if db_gauges:
            for gname, gval in sorted(db_gauges.items()):
                lines.append(f"{gname} {gval}")
        return "\n".join(lines) + ("\n" if lines else "")


metrics = MetricsRegistry()
