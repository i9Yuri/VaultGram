"""Métricas simples: análise de progresso e memória do processo (Linux)."""

from __future__ import annotations

import itertools
from pathlib import Path


def analyze_progress(samples: list[tuple[float, int, int]]) -> dict:
    """samples = (t_segundos, bytes_feitos, tamanho_total) em ordem de chegada."""
    if not samples:
        return {"events": 0, "monotonic": True, "max_done": 0, "size": 0, "span_s": 0.0}
    done = [s[1] for s in samples]
    return {
        "events": len(samples),
        "monotonic": all(b >= a for a, b in itertools.pairwise(done)),
        "max_done": max(done),
        "size": samples[-1][2],
        "span_s": round(samples[-1][0] - samples[0][0], 3),
    }


def parse_status_kib(text: str, field: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1])
    return None


def memory_mib() -> dict:
    """RSS atual e pico (VmHWM) do processo, em MiB. TDLib roda no mesmo processo."""
    try:
        text = Path("/proc/self/status").read_text()
    except OSError:
        return {"rss_mib": None, "peak_rss_mib": None}
    out = {}
    for key, field in (("rss_mib", "VmRSS"), ("peak_rss_mib", "VmHWM")):
        kib = parse_status_kib(text, field)
        out[key] = round(kib / 1024, 1) if kib is not None else None
    return out
