"""Terminal dashboard for the running local StreamDL instance."""

from __future__ import annotations

import os
import select
import shutil
import sys
import textwrap
import time
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from http.client import HTTPConnection, HTTPException

from .progress import Activity, DownloadKind, format_bytes, format_duration_short
from .web import DEFAULT_PORT, StatusRow, StatusSnapshot


def _fetch_status() -> StatusSnapshot:
    # A direct connection ignores proxy settings and never follows redirects.
    with closing(HTTPConnection("127.0.0.1", DEFAULT_PORT, timeout=3)) as conn:
        conn.request("GET", "/status?activity=true")
        response = conn.getresponse()
        if response.status != 200:
            raise HTTPException()
        return StatusSnapshot.model_validate_json(response.read(1024 * 1024))


def _request_recheck() -> None:
    with closing(HTTPConnection("127.0.0.1", DEFAULT_PORT, timeout=3)) as conn:
        conn.request("POST", "/recheck", headers={"X-StreamDL-Action": "recheck"})
        if conn.getresponse().status != 202:
            raise HTTPException()


@contextmanager
def _keyboard(enabled: bool) -> Iterator[int | None]:
    """Read single keys without echo, retaining Ctrl+C and restoring the terminal."""
    if not enabled or os.name != "posix" or not sys.stdin or not sys.stdin.isatty():
        yield None
        return

    import termios
    import tty

    try:
        fd = sys.stdin.fileno()
        previous = tty.setcbreak(fd)
    except OSError, termios.error:
        yield None
        return
    try:
        yield fd
    finally:
        with suppress(termios.error):
            termios.tcsetattr(fd, termios.TCSADRAIN, previous)


def _wait_for_key(fd: int | None) -> bool:
    """Wait up to one refresh interval, ignoring unrelated keys and pasted text."""
    if fd is None:
        time.sleep(1)
        return False
    deadline = time.monotonic() + 1
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([fd], [], [], remaining)[0]:
            break
        keys = os.read(fd, 4096)
        if not keys:
            raise EOFError
        if keys.lower() == b"r":
            return True
    return False


def _progress(row: StatusRow) -> str:
    if row.status:
        return row.status
    if row.percent is None:
        return "-"
    percent = int(min(100, max(0, row.percent)))
    filled = percent // 10
    return f"[{'#' * filled}{'-' * (10 - filled)}] {percent}%"


def _cells(text: str) -> int:
    # Channel names and VOD IDs can include full-width letters.
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _label(text: str, width: int, *, pad: bool = False) -> str:
    # Keep the end of the VOD ID so simultaneous downloads stay distinct.
    if _cells(text) > width:
        suffix = "..." + text[-4:]
        while _cells(suffix) > width - 2:
            suffix = "..." + suffix[4:]
        prefix = text[: width - _cells(suffix)]
        while _cells(prefix + suffix) > width:
            prefix = prefix[:-1]
        text = prefix + suffix
    if pad:
        return text + " " * (width - _cells(text))
    return text


def _fields(item: StatusRow) -> tuple[str, ...]:
    label = item.channel
    if item.vod_id:
        label += f" #{item.vod_id}"
    return (
        item.kind.upper(),
        label,
        format_bytes(item.size_bytes),
        format_duration_short(item.duration),
        f"{item.speed:.2f}x" if item.speed > 0 else "-",
        _progress(item),
        format_duration_short(item.eta) if item.eta is not None else "-",
    )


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


def _activity_line(activity: Activity, columns: int | None) -> str:
    phase = {
        "checking": "Checking channels",
        "fetching": "Fetching VODs",
        "queued": "Queued",
    }[activity.phase]
    name = activity.channel
    if activity.vod_id:
        name += f" #{activity.vod_id}"
    if columns is None:
        return f"{phase}  {name}"
    available = columns - len(phase) - 2
    if available < 9:
        return phase + "\n" + _label(name, max(9, columns))
    return f"{phase}  {_label(name, available)}"


def render_status(
    downloads: list[StatusRow],
    columns: int | None = None,
    *,
    activity: Activity | None = None,
) -> str:
    if activity:
        line = _activity_line(activity, columns)
        return line + "\n" + _download_table(downloads, columns) if downloads else line
    return _download_table(downloads, columns)


def _download_table(downloads: list[StatusRow], columns: int | None) -> str:
    if not downloads:
        return "No active downloads."

    rows = [("KIND", "CHANNEL", "SIZE", "RECORDED", "SPEED", "PROGRESS", "ETA")]
    rows.extend(_fields(item) for item in downloads)

    widths = [max(map(_cells, column)) for column in zip(*rows)]
    if columns is not None:
        other = sum(widths) - widths[1] + len(widths) - 1
        if columns - other < 9:
            # Stack each download when a table would wrap across terminal lines.
            return "\n\n".join(_compact_row(row, columns) for row in rows[1:])
        widths[1] = min(widths[1], columns - other)
    lines = []
    for kind, label, size, duration, speed, progress, eta in rows:
        label = _label(label, widths[1], pad=True)
        lines.append(
            f"{kind:<4} {label} {size:>{widths[2]}} "
            f"{duration:>{widths[3]}} {speed:>{widths[4]}} "
            f"{progress:<{widths[5]}} {eta:>{widths[6]}}"
        )
    return "\n".join(lines)


def _bar(percent: float, width: int) -> str:
    # Use eighths of a cell and only show a full bar at 100%.
    units = int(min(100, max(0, percent)) * width * 8 / 100)
    full, fraction = divmod(units, 8)
    filled = "█" * full + ("▏▎▍▌▋▊▉"[fraction - 1] if fraction else "")
    return filled.ljust(width, "░")


def render_dashboard(
    downloads: list[StatusRow],
    columns: int,
    *,
    color: bool = True,
    activity: Activity | None = None,
    next_check_seconds: int | None = None,
    interactive: bool = False,
    notice: str = "",
) -> str:
    """Render a live terminal frame. Keep the script-friendly snapshot separate."""

    def paint(text: str, style: str) -> str:
        return f"\033[{style}m{text}\033[0m" if color else text

    hint = "[R] Recheck   Ctrl+C to exit" if interactive else "Ctrl+C to exit"
    title = "StreamDL  /  Downloads"
    if columns < max(40, len(title) + len(hint) + 1):
        title = "StreamDL"
    if interactive and columns < len(title) + len(hint) + 1:
        hint = "R recheck  ^C exit" if columns >= 27 else "R recheck"
    heading = paint(title, "1;36")
    if columns >= len(title) + len(hint) + 1:
        heading += paint(hint.rjust(columns - len(title)), "2")
    live = sum(d.kind == DownloadKind.LIVE for d in downloads)
    total = format_bytes(sum(d.size_bytes for d in downloads))
    vods = len(downloads) - live
    counts = [
        f"{len(downloads)} active",
        f"{live} live",
        f"{vods} VOD{'s' if vods != 1 else ''}",
    ]
    summary = "  ·  ".join(counts + [f"{total} recorded"])
    if len(summary) > columns:
        summary = " · ".join(counts + [total])
    lines = [heading, paint(textwrap.fill(summary, width=max(1, columns)), "1"), ""]
    if activity:
        lines.append(paint(_activity_line(activity, columns), "33"))
    elif next_check_seconds is not None:
        wait = f"Next check in {format_duration_short(next_check_seconds)}"
        lines.append(paint(textwrap.fill(wait, width=max(1, columns)), "2"))
    if notice:
        lines.append(paint(textwrap.fill(notice, width=max(1, columns)), "33"))
    if not downloads:
        if not activity and next_check_seconds is None and not notice:
            lines.append("No active downloads.")
        return "\n".join(lines)
    if lines[-1]:
        lines.append("")

    rows = [_fields(d) for d in downloads]
    # Measure before applying ANSI styles so colour never shifts the columns.
    headers = ("KIND", "CHANNEL", "SIZE", "RECORDED", "SPEED", "STATUS", "ETA")
    _, _, size_w, time_w, speed_w, _, eta_w = (
        max(map(len, values)) for values in zip(headers, *rows)
    )
    bar_w = min(24, max(12, columns - 74))
    state_w = bar_w + 5
    name_w = columns - (4 + size_w + time_w + speed_w + state_w + eta_w + 12)
    compact = name_w < 10
    if not compact:
        header = (
            f"KIND  {'CHANNEL':<{name_w}}  {'SIZE':>{size_w}}  {'RECORDED':>{time_w}}  "
            f"{'SPEED':>{speed_w}}  {'STATUS':<{state_w}}  {'ETA':>{eta_w}}"
        )
        lines.extend([paint(header, "1"), paint("─" * columns, "2")])

    for item, (kind, name, size, duration, speed, _, eta) in zip(downloads, rows):
        tone = "32" if item.kind == DownloadKind.LIVE else "36"
        if item.status:
            tone = "35" if item.status == "joining" else "33"
            state = item.status.capitalize()
        elif item.percent is not None:
            percent = min(100, max(0, item.percent))
            state = f"{_bar(percent, bar_w)} {int(percent):>3}%"
        else:
            state = "Recording" if item.kind == DownloadKind.LIVE else "Downloading"
        tag = paint(f"{kind:<4}", "1;" + tone)
        if compact:
            label = _label(name, max(9, columns - 6))
            details = f"{size}  {duration}  {speed}"
            if eta != "-":
                state += f"  ETA {eta}"
            if lines[-1]:
                lines.append("")
            lines.append(f"{tag}  {paint(label, '1')}")
            lines.append(textwrap.fill(details, width=max(1, columns)))
            lines.append(paint(textwrap.fill(state, width=max(1, columns)), tone))
        else:
            label = paint(_label(name, name_w, pad=True), "1")
            lines.append(
                f"{tag}  {label}  {size:>{size_w}}  {duration:>{time_w}}  "
                f"{speed:>{speed_w}}  {paint(state.ljust(state_w), tone)}  {eta:>{eta_w}}"
            )
    return "\n".join(lines)


def show_status(*, once: bool) -> int:
    terminal = sys.stdout.isatty()
    refresh = terminal and not once
    try:
        with _keyboard(refresh) as fd:
            return _display(terminal, refresh, fd)
    except KeyboardInterrupt, EOFError:
        return 0
    except BrokenPipeError:
        # Don't let interpreter shutdown retry a failed flush (e.g. status | head).
        with suppress(BrokenPipeError):
            sys.stdout.close()
        return 0


def _display(terminal: bool, refresh: bool, fd: int | None) -> int:
    color = not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    notice = ""
    while True:
        try:
            snapshot = _fetch_status()
        except OSError, HTTPException, ValueError:
            print(
                "Cannot read StreamDL status. Is StreamDL running locally?",
                file=sys.stderr,
            )
            return 1
        if not refresh:
            columns = shutil.get_terminal_size().columns if terminal else None
            print(
                render_status(snapshot.downloads, columns, activity=snapshot.activity),
                flush=True,
            )
            return 0
        columns = shutil.get_terminal_size().columns
        if snapshot.recheck_pending:
            notice = "Recheck queued"
        frame = render_dashboard(
            snapshot.downloads,
            columns,
            color=color,
            activity=snapshot.activity,
            next_check_seconds=(
                None if snapshot.recheck_pending else snapshot.next_check_seconds
            ),
            interactive=fd is not None,
            notice=notice,
        )
        if not frame.isascii():
            try:
                frame.encode(sys.stdout.encoding or "utf-8")
            except UnicodeEncodeError:
                frame = (
                    render_status(
                        snapshot.downloads, columns, activity=snapshot.activity
                    )
                    .encode("ascii", "replace")
                    .decode()
                )
                if fd is not None:
                    frame += "\n[R] Recheck   Ctrl+C to exit"
                if notice:
                    frame += "\n" + notice
        print("\x1b[H\x1b[2J" + frame, flush=True)
        notice = ""
        if _wait_for_key(fd) and not snapshot.recheck_pending:
            try:
                _request_recheck()
                notice = "Recheck requested"
            except OSError, HTTPException:
                notice = "Recheck failed. Press R to retry."
