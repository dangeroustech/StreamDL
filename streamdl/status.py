"""Read-only terminal display for the running local StreamDL instance."""

from __future__ import annotations

import shutil
import sys
import textwrap
import time
from contextlib import closing, suppress
from http.client import HTTPConnection, HTTPException

from pydantic import TypeAdapter

from .progress import format_bytes, format_duration_short
from .web import DEFAULT_PORT, StatusRow

_SNAPSHOT = TypeAdapter(list[StatusRow])


def _fetch_status() -> list[StatusRow]:
    # A direct connection ignores proxy settings and never follows redirects.
    with closing(HTTPConnection("127.0.0.1", DEFAULT_PORT, timeout=3)) as conn:
        conn.request("GET", "/status")
        response = conn.getresponse()
        if response.status != 200:
            raise HTTPException()
        return _SNAPSHOT.validate_json(response.read(1024 * 1024))


def _progress(row: StatusRow) -> str:
    if row.status:
        return row.status
    if row.percent is None:
        return "-"
    percent = int(min(100, max(0, row.percent)))
    filled = percent // 10
    return f"[{'#' * filled}{'-' * (10 - filled)}] {percent}%"


def _label(text: str, width: int) -> str:
    # Keep the end of the VOD ID so simultaneous downloads stay distinct.
    if len(text) > width:
        return text[: width - 7] + "..." + text[-4:]
    return text


def _compact_row(row: tuple[str, ...], columns: int) -> str:
    kind, label, size, duration, speed, progress, eta = row
    name = _label(label, max(9, columns - len(kind) - 1))
    lines = [f"{kind} {name}", f"{size}  {duration}  {speed}"]
    if progress != "-":
        lines.append(progress if eta == "-" else f"{progress}  ETA {eta}")
    return "\n".join(
        textwrap.fill(line, width=max(1, columns), break_on_hyphens=False)
        for line in lines
    )


def render_status(downloads: list[StatusRow], columns: int | None = None) -> str:
    if not downloads:
        return "No active downloads."

    rows = [("KIND", "CHANNEL", "SIZE", "RECORDED", "SPEED", "PROGRESS", "ETA")]
    for item in downloads:
        label = item.channel
        if item.vod_id:
            label += f" #{item.vod_id}"
        rows.append(
            (
                item.kind.upper(),
                label,
                format_bytes(item.size_bytes),
                format_duration_short(item.duration),
                f"{item.speed:.2f}x" if item.speed > 0 else "-",
                _progress(item),
                format_duration_short(item.eta) if item.eta is not None else "-",
            )
        )

    widths = [max(map(len, column)) for column in zip(*rows)]
    if columns is not None:
        other = sum(widths) - widths[1] + len(widths) - 1
        if columns - other < 9:
            # Stack each download when a table would wrap across terminal lines.
            return "\n\n".join(_compact_row(row, columns) for row in rows[1:])
        widths[1] = min(widths[1], columns - other)
    lines = []
    for kind, label, size, duration, speed, progress, eta in rows:
        label = _label(label, widths[1])
        lines.append(
            f"{kind:<4} {label:<{widths[1]}} {size:>{widths[2]}} "
            f"{duration:>{widths[3]}} {speed:>{widths[4]}} "
            f"{progress:<{widths[5]}} {eta:>{widths[6]}}"
        )
    return "\n".join(lines)


def show_status(*, once: bool) -> int:
    terminal = sys.stdout.isatty()
    refresh = terminal and not once
    try:
        while True:
            try:
                downloads = _fetch_status()
            except OSError, HTTPException, ValueError:
                print(
                    "Cannot read StreamDL status. Is StreamDL running locally?",
                    file=sys.stderr,
                )
                return 1
            columns = shutil.get_terminal_size().columns if terminal else None
            table = render_status(downloads, columns)
            if refresh:
                table = "\x1b[H\x1b[2JStreamDL   Ctrl+C to exit\n\n" + table
            print(table, flush=True)
            if not refresh:
                return 0
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        # Don't let interpreter shutdown retry a failed flush (e.g. status | head).
        with suppress(BrokenPipeError):
            sys.stdout.close()
        return 0
