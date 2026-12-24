"""Optional, process-wide memory measurements for a single polling cycle."""

import logging
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import Iterator

LOGGER = logging.getLogger(__name__)


def _memory_fields() -> str:
    try:
        lines = Path("/proc/self/status").read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return ""
    fields = []
    for line in lines:
        name, _, value = line.partition(":")
        if name in {"VmRSS", "VmHWM", "VmSwap"} and value.strip():
            fields.append(f"{name}_KiB={value.split()[0]}")
    return " ".join(fields)


@contextmanager
def measure(enabled: bool, stage: str, hn_id: int | None = None) -> Iterator[None]:
    if not enabled or not LOGGER.isEnabledFor(logging.INFO):
        yield
        return
    # Keep the start record even if the kernel kills the process during this stage.
    LOGGER.info("Memory start stage=%s hn_id=%s %s", stage, hn_id, _memory_fields())
    start = monotonic()
    try:
        yield
    finally:
        LOGGER.info(
            "Memory end stage=%s hn_id=%s elapsed_ms=%.1f %s",
            stage,
            hn_id,
            (monotonic() - start) * 1000,
            _memory_fields(),
        )
