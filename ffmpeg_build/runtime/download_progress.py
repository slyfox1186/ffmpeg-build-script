"""Render a single terminal row for a package transfer. Transport details go to the log."""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import BinaryIO, TextIO

from ..usage import color_enabled
from .logging import DOWNLOAD_TAG, Palette, format_size

_CURL_FRAME = re.compile(rb"[- #=O<>.0-9%]+")
_PERCENT = re.compile(rb"([0-9]+(?:\.[0-9]+)?)%$")
_GIT_FRAME = re.compile(
    rb"(?:remote: )?(Enumerating objects|Counting objects|Compressing objects|Receiving objects|"
    rb"Resolving deltas|Updating files|Checking out files):\s+(?:(\d+)%|\d+(?:[, ]|$))"
)


def terminal_progress() -> bool:
    return sys.stderr.isatty() and os.environ.get("TERM") != "dumb"


def progress_arguments(arguments: Sequence[str]) -> list[str]:
    command = list(arguments)
    quiet, progress = (
        ("--silent", "--progress-bar") if command[0] == "curl" else ("--quiet", "--progress")
    )
    command[command.index(quiet)] = progress
    return command


class DownloadProgress:
    def __init__(
        self, label: str, arguments: Sequence[str], terminal: TextIO, *, verbose: bool = False
    ) -> None:
        self.label = label
        self.terminal = terminal
        self.verbose = verbose
        self.palette = Palette(color_enabled(terminal))
        self.output = (
            Path(arguments[arguments.index("--output") + 1]) if arguments[0] == "curl" else None
        )
        self.started = time.monotonic()
        self.percent: float | None = None
        self.phase = ""
        self.last_width = 0
        self.last_draw = 0.0
        try:
            "━─".encode(terminal.encoding or "ascii")
            self.solid, self.track = "━", "─"
        except UnicodeEncodeError:
            self.solid, self.track = "#", "-"

    def draw(self, status: str = "") -> None:
        now = time.monotonic()
        if not status and now - self.last_draw < 0.08:
            return
        self.last_draw = now
        elapsed = max(0.01, now - self.started)
        try:
            columns = os.get_terminal_size(self.terminal.fileno()).columns or 80
        except (OSError, ValueError):
            columns = 80
        width = max(1, min(columns - 1, 108))
        details = f"   {self.phase}" if self.output is None and width >= 65 and not status else ""
        if self.output is not None:
            try:
                size = self.output.stat().st_size
            except OSError:
                size = 0
            if width >= 47:
                details = "  " + format_size(size).rjust(9 if width >= 64 else 6)
            if width >= 72:
                rate = f"{format_size(int(size / elapsed))}/s" if size and elapsed >= 0.1 else ""
                details += f"   {rate:>11}"
        state = status or (f"{self.percent:.0f}%" if self.percent is not None else "fetching")
        state = state.rjust(8) if width >= 64 else state
        available = width - len(DOWNLOAD_TAG) - 1
        label = self.label[: min(28, max(5, available // (3 if width >= 64 else 4)))]
        if len(label) < len(self.label):
            label = label[:-3] + "..."
        gap = "  " if width >= 64 else " "
        fixed = len(DOWNLOAD_TAG) + 1 + len(label) + len(state) + len(details) + 2 * len(gap)
        cells = min(32, width - fixed)
        tag = self.palette.paint(self.palette.cyan, DOWNLOAD_TAG)
        color = self.palette.red if status in ("failed", "stopped") else self.palette.cyan
        if status == "done":
            color = self.palette.green
        if cells >= 5:
            if self.percent is None and not status:
                span = min(5, cells // 3)
                distance = cells - span
                offset = distance - abs(int(elapsed * 8) % (2 * distance) - distance)
                left, filled = offset, span
            else:
                percent = 100.0 if status == "done" else self.percent or 0.0
                left, filled = 0, round(cells * percent / 100)
            right = cells - left - filled
            bar = (
                self.palette.paint(self.palette.dim, self.track * left)
                + self.palette.paint(color, self.solid * filled)
                + self.palette.paint(self.palette.dim, self.track * right)
            )
            row = (
                tag
                + " "
                + self.palette.paint(self.palette.bold, label)
                + gap
                + bar
                + gap
                + self.palette.paint(color, state)
                + self.palette.paint(self.palette.dim, details)
            )
            length = fixed + cells
        else:
            text = f"{label} {state.strip()}{details}"
            if len(text) > available:
                text = state.strip()
            row = f"{DOWNLOAD_TAG} {text}"[:width]
            length = len(row)
        self.terminal.write("\r" + row + " " * max(0, min(width, self.last_width) - length))
        self.last_width = length
        if status:
            self.terminal.write("\n")
        self.terminal.flush()

    def record(self, frame: bytes, log: BinaryIO) -> None:
        if not frame:
            return
        if self.output is not None and _CURL_FRAME.fullmatch(frame):
            match = _PERCENT.search(frame)
            self.percent = min(100.0, float(match[1])) if match else None
            return
        match = _GIT_FRAME.match(frame) if self.output is None else None
        if match:
            self.phase = match[1].decode("ascii")
            self.percent = min(100.0, float(match[2])) if match[2] else None
            return
        log.write(frame + b"\n")
        if self.verbose:
            self.terminal.write("\r" + " " * self.last_width + "\r")
            self.terminal.write(frame.decode(errors="replace") + "\n")
            self.terminal.flush()
            self.last_width = 0

    def stream(self, chunks: Iterable[bytes], log: BinaryIO) -> None:
        self.draw()
        pending = b""
        for chunk in chunks:
            frames = re.split(rb"[\r\n]", pending + chunk)
            pending = frames.pop()
            for frame in frames:
                self.record(frame, log)
            # curl starts each repaint with CR and often leaves its percentage
            # unterminated until the next repaint.
            if self.output is not None and _CURL_FRAME.fullmatch(pending):
                match = _PERCENT.search(pending)
                if match:
                    self.percent = min(100.0, float(match[1]))
            if len(pending) > 65536:
                log.write(pending)
                pending = b""
            self.draw()
        self.record(pending, log)
