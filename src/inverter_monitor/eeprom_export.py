from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime

from inverter_monitor.memory_map import MemorySymbol, raw_counts


FIRMWARE_WORDS = ("Code_Version_YYYY", "Code_Version_MMDD", "SW_Version")


def format_rms_eeprom(
    symbols: Iterable[MemorySymbol],
    words: Mapping[str, int],
    captured_at: datetime,
    port: str,
) -> bytes:
    """Build the RMS GUI's decimal EEPROM file from one completed read."""
    year, month_day, version = (words[name] for name in FIRMWARE_WORDS)
    lines = [
        f"# {captured_at:%d/%m/%Y %H:%M:%S}",
        f"# Firmware Date-code: {year:04x}{month_day:04x}",
        f"# Firmware Version  : {version:04x}",
        # Memory View provides the firmware words but no hardware identity.
        "# Hardware Version  :",
        "# Hardware ID       :",
        f"# Com Port          : {port}",
        "",
        "#decimal:",
        "",
        "",
        "",
        "",
    ]
    lines.extend(
        f"{symbol.name:<38},{raw_counts(symbol, words[symbol.name]):7d}  "
        for symbol in symbols
        if symbol.kind == "eeprom"
    )
    return ("\r\n".join(lines) + "\r\n").encode("ascii", errors="backslashreplace")
