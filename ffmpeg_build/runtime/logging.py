"""
Terminal and build-log output.

Every structured record goes through `_emit` and `_record`, so the terminal
and the build log cannot drift. The terminal reads like a shell session: each
package opens with an underlined heading, setup options appear in groups, and
other commands echo after `$`. The log file carries the timeline
instead, a wall-clock and elapsed stamp on every record.

    Building libfdk-aac - version 2.0.3
    ===================================
    [INFO] Downloading https://example.test/fdk-aac-2.0.3.tar.gz as 'fdk-aac-2.0.3.tar.gz'.
    $ make -j24
    [DONE] libfdk-aac 2.0.3 built in 8s

Colors are the standard ANSI set so they follow the terminal's own theme.
"""

from __future__ import annotations

import re
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from ..usage import SCRIPT_TITLE, color_enabled, read_answer
from . import shellquote

# Wrapped command arguments hang this far in, clear of the `$ ` prompt, so a
# continuation never reads as a new command.
COMMAND_INDENT = 4
MIN_WRAP_WIDTH = 20
DOWNLOAD_TAG = "[DOWNLOADING]"

# Terminal tag per record level. The log file keeps the level names.
_TAGS = {
    "STEP": "[STEP]",
    "OK": "[DONE]",
    "INFO": "[INFO]",
    "NOTICE": "[NOTICE]",
    "DOWNLOAD": DOWNLOAD_TAG,
    "CONFIGURE": "[CONFIGURE]",
    "SKIP": "[SKIP]",
    "TIME": "[TIME]",
    "DEBUG": "[DEBUG]",
    "WARN": "[WARNING]",
    "FAIL": "[FAILED]",
    "ERROR": "[ERROR]",
    "PROMPT": "[PROMPT]",
    "ACTION": "[ACTION]",
}
_TAG_COLOR = {
    "STEP": "blue",
    "OK": "green",
    "INFO": "green",
    "NOTICE": "cyan",
    "DOWNLOAD": "cyan",
    "CONFIGURE": "cyan",
    "SKIP": "cyan",
    "TIME": "dim",
    "DEBUG": "dim",
    "WARN": "yellow",
    "FAIL": "red",
    "ERROR": "red",
    "PROMPT": "magenta",
    "ACTION": "yellow",
}
_BOLD_TAGS = ("OK", "NOTICE", "WARN", "FAIL", "ERROR", "PROMPT", "ACTION")
_URL = re.compile(r"(https?://[^\s'\"]+)")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe_text(text: str) -> str:
    """Keep control sequences in tool diagnostics from reaching the terminal."""
    return _CONTROLS.sub(lambda match: f"\\x{ord(match[0]):02x}", text)


def _is_terminal(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


class Palette:
    """ANSI styles for one stream; every style is empty when color is off."""

    __slots__ = (
        "enabled",
        "green",
        "yellow",
        "red",
        "cyan",
        "blue",
        "magenta",
        "dim",
        "bold",
        "nc",
    )

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

        def sgr(code: str) -> str:
            return f"\033[{code}m" if enabled else ""

        self.green = sgr("32")
        self.yellow = sgr("33")
        self.red = sgr("31")
        self.cyan = sgr("36")
        self.blue = sgr("34")
        self.magenta = sgr("35")
        self.dim = sgr("2")
        self.bold = sgr("1")
        self.nc = sgr("0")

    def paint(self, style: str, text: str, *, bold: bool = False) -> str:
        if not self.enabled or not text or not (style or bold):
            return text
        return f"{self.bold if bold else ''}{style}{text}{self.nc}"


def format_elapsed(total: int) -> str:
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def format_duration(total: int) -> str:
    """Durations read better at the scale they occur."""
    if total >= 3600:
        return f"{total // 3600}h{total % 3600 // 60:02d}m"
    if total >= 60:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total}s"


def format_size(total: int) -> str:
    """Bytes in decimal units, as desktop file managers report them."""
    if total < 1000:
        return f"{total} B"
    value = float(total)
    for unit in ("kB", "MB", "GB"):
        value /= 1000
        if value < 999.95:
            return f"{value:.1f} {unit}"
    return f"{value / 1000:.1f} TB"


# A fragment is (text, style name, bold); style names index the Palette.
# Fragments render back to back; `_spaced` puts a separator between words.
Fragment = tuple[str, str, bool]
# The separator `_spaced` inserts. Wrapping prefers these breaks, so a command
# folds between arguments rather than inside a quoted one.
_SEPARATOR: Fragment = (" ", "separator", False)


def _spaced(words: Sequence[Fragment]) -> list[Fragment]:
    parts: list[Fragment] = []
    for word in words:
        if parts:
            parts.append(_SEPARATOR)
        parts.append(word)
    return parts


class Logger:
    """Formats and duplicates every build message."""

    def __init__(self, *, debug: bool = False) -> None:
        self.debug_enabled = debug
        self.log_file: Path | None = None
        self._workspace: Path | None = None
        self.log_incomplete = False
        # Records from before `attach_log`: the context check runs before the
        # old log may be truncated, and what it reports belongs in the new one.
        self._pending: list[str] = []
        self._started = time.monotonic()
        self._build_started = False
        self._out = sys.stdout
        self._err = sys.stderr
        self.out_palette = Palette(color_enabled(sys.stdout))
        self.err_palette = Palette(color_enabled(sys.stderr))
        # Both streams share one screen, so one flag tracks whether the last
        # visible line was blank; separators never stack into double gaps.
        self._after_blank = True
        # Text column of the last tagged record, so a follow-up hint lines up.
        self._text_column = len(_TAGS["INFO"]) + 1

    @property
    def elapsed_seconds(self) -> int:
        return int(time.monotonic() - self._started)

    # -- rendering --------------------------------------------------------

    def _blank(self) -> None:
        if not self._after_blank:
            print(file=self._out, flush=True)
            self._after_blank = True

    def _width(self, stream: TextIO) -> int | None:
        """Wrap only on a terminal; redirected output keeps one record per line."""
        if not _is_terminal(stream):
            return None
        return shutil.get_terminal_size((80, 24)).columns

    @staticmethod
    def _wrap(parts: list[Fragment], available: int | None) -> list[list[Fragment]]:
        """Fold fragments into lines of at most `available` columns.

        Breaks at a word separator when one fits, then at any space, and only
        then mid-word. The space a line breaks at is dropped; every other
        space, including alignment padding, is kept.
        """
        text = "".join(fragment[0] for fragment in parts)
        if available is None or len(text) <= available:
            return [parts]
        separators: set[int] = set()
        position = 0
        for fragment in parts:
            if fragment is _SEPARATOR:
                separators.add(position)
            position += len(fragment[0])

        ranges: list[tuple[int, int]] = []
        start = 0
        while len(text) - start > available:
            limit = start + available
            cut = max((index for index in separators if start < index <= limit), default=-1)
            if cut < 0:
                cut = text.rfind(" ", start + 1, limit + 1)
            if cut < 0:
                ranges.append((start, limit))
                start = limit
                continue
            ranges.append((start, cut))
            start = cut + 1
        ranges.append((start, len(text)))

        lines: list[list[Fragment]] = []
        for low, high in ranges:
            line: list[Fragment] = []
            position = 0
            for fragment_text, style, bold in parts:
                end = position + len(fragment_text)
                if position < high and end > low:
                    piece = fragment_text[max(low, position) - position : min(high, end) - position]
                    line.append((piece, style, bold))
                position = end
            lines.append(line)
        return lines

    def _emit(
        self,
        lead: Fragment | None,
        parts: list[Fragment],
        *,
        stream: TextIO | None = None,
        indent: int | None = None,
    ) -> None:
        """Print one record: an optional lead such as a tag, then wrapped parts.

        Continuation lines hang at `indent`, by default under the first word
        after the lead. Without a lead every line starts at `indent`.
        """
        target = stream if stream is not None else self._out
        palette = self.err_palette if target is self._err else self.out_palette
        lead_width = len(lead[0]) + 1 if lead is not None else 0
        hang = lead_width if indent is None else indent
        width = self._width(target)
        available = None if width is None else max(width - max(hang, lead_width), MIN_WRAP_WIDTH)

        for index, line in enumerate(self._wrap(parts, available)):
            if index == 0 and lead is not None:
                text, style, bold = lead
                rendered = palette.paint(getattr(palette, style, ""), text, bold=bold) + " "
            else:
                rendered = " " * hang
            rendered += "".join(
                palette.paint(getattr(palette, style, ""), text, bold=bold)
                for text, style, bold in line
            )
            print(rendered, file=target, flush=True)
        self._after_blank = False
        if lead is not None:
            self._text_column = lead_width

    def _tag(self, level: str) -> Fragment:
        return (_TAGS.get(level, f"[{level}]"), _TAG_COLOR.get(level, ""), level in _BOLD_TAGS)

    def attach_log(self, path: Path, *, workspace: Path | None = None) -> None:
        """Write to `path` from now on, starting with the records logged before it."""
        self.log_file = path
        self._workspace = workspace
        self.log_incomplete = False
        pending, self._pending = self._pending, []
        self._append(pending)

    def _append(self, records: list[str]) -> None:
        if self.log_file is None:
            return
        try:
            if not self.log_file.is_file():
                raise OSError("the log is missing or is not a regular file")
            with self.log_file.open("a", encoding="utf-8", errors="backslashreplace") as handle:
                handle.writelines(records)
        except OSError as error:
            if not self.log_incomplete:
                self.log_incomplete = True
                # Calling warn() here would try to write to the same broken log.
                self._emit(
                    self._tag("WARN"),
                    self._text_parts(
                        safe_text(
                            f"Build log '{self.log_file}' is incomplete ({error}). "
                            "Save the terminal output and check disk space and write permissions."
                        )
                    ),
                    stream=self._err,
                )

    def _record(self, level: str, message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        elapsed = format_elapsed(self.elapsed_seconds)
        records = [
            f"{stamp} [{elapsed}] {level:<5} {text}\n" for text in message.splitlines() or [""]
        ]
        if self.log_file is None:
            self._pending.extend(records)
            return
        self._append(records)

    @staticmethod
    def _text_parts(message: str, style: str = "") -> list[Fragment]:
        """Split only around URLs, so a message's own spacing survives verbatim.

        Aligned records such as the hardware summary pad with runs of spaces,
        and a URL inside quotes stays against its quotes.
        """
        return [
            (fragment, "cyan" if index % 2 else style, False)
            for index, fragment in enumerate(_URL.split(message))
            if fragment
        ]

    def line(self, level: str, message: str, *, stream: TextIO | None = None) -> None:
        """Render one record and append it to the build log."""
        message = safe_text(message)
        for index, text in enumerate(message.splitlines() or [""]):
            if index == 0:
                self._emit(self._tag(level), self._text_parts(text), stream=stream)
                continue
            if not text:
                print(file=stream if stream is not None else self._out)
                continue
            # A wrapped follow-up line hangs under its own indented text, so
            # an indented row reads as one.
            body = text.lstrip(" ")
            self._emit(
                None,
                self._text_parts(body),
                stream=stream,
                indent=len(self._tag(level)[0]) + 1 + len(text) - len(body),
            )
        self._record(level, message)

    def _show_settings(self, title: str, rows: list[tuple[str, str]], width: int) -> None:
        self._emit(None, [(title, "cyan", True)], indent=COMMAND_INDENT)
        indent = COMMAND_INDENT + 2
        available = width - indent - len(" = ")
        longest = max(
            (len(key) for key, value in rows if len(key) + len(value) <= available), default=0
        )
        for key, value in rows:
            state = value.lower()
            if state in ("on", "yes", "true", "enabled"):
                style = "green"
            elif state in ("off", "no", "false", "disabled"):
                style = ""
            else:
                style = "yellow"
            shown = (value, style, True)
            if max(len(key), longest) + len(value) <= available:
                self._emit(
                    None,
                    [(key.ljust(longest), "", False), (" = ", "dim", False), shown],
                    indent=indent,
                )
            else:
                self._emit(None, [(key, "", False)], indent=indent)
                self._emit((" " * (indent + 2) + "=", "dim", False), [shown])

    def _show_flags(self, rows: list[tuple[str, str]], width: int) -> None:
        self._emit(None, [("Compiler and linker flags", "cyan", True)], indent=COMMAND_INDENT)
        indent = COMMAND_INDENT + 2
        workspace = f"{self._workspace}/" if self._workspace is not None else ""
        if workspace and any(
            flag.startswith(("-I" + workspace, "-L" + workspace))
            for _, value in rows
            for flag in value.split()
        ):
            self._emit(
                None,
                [("<workspace> = ", "dim", False), (workspace.rstrip("/"), "cyan", False)],
                indent=indent,
            )
        longest = max(len(key) for key, _ in rows)
        for key, value in rows:
            # Show a search directory once per option. Repeated libraries can
            # affect resolution order, so keep every other argument in place.
            paths: set[str] = set()
            flags: list[Fragment] = []
            for flag in value.split():
                path = flag.startswith(("-I/", "-L/"))
                if path:
                    if flag in paths:
                        continue
                    paths.add(flag)
                    if workspace and flag[2:].startswith(workspace):
                        flag = flag[:2] + "<workspace>/" + flag[2 + len(workspace) :]
                flags.append((flag, "cyan" if path else "yellow", not path))
            label = " " * indent + key.ljust(longest)
            if width - len(label) < 24:
                self._emit(None, [(key, "", True)], indent=indent)
                self._emit(None, _spaced(flags), indent=indent + 2)
            else:
                self._emit((label, "", True), _spaced(flags), indent=len(label) + 1)

    def _show_switches(self, switches: list[str], width: int) -> None:
        self._emit(None, [("Switches", "cyan", True)], indent=COMMAND_INDENT)
        indent = COMMAND_INDENT + 2
        cell = max(map(len, switches)) + 2
        columns = max(1, (width - indent + 2) // cell)
        for start in range(0, len(switches), columns):
            row = switches[start : start + columns]
            parts: list[Fragment] = []
            for index, switch in enumerate(row):
                enabled = switch.startswith(("--enable-", "--with-"))
                text = switch if index == len(row) - 1 else switch.ljust(cell)
                parts.append((text, "green" if enabled else "", False))
            self._emit(None, parts, indent=indent)

    def _echo(self, words: list[str], *, grouped: bool = False) -> None:
        parts = [
            (word, "cyan" if word.startswith(("http://", "https://")) else "", index == 0)
            for index, word in enumerate(words)
        ]
        lead = self._tag("CONFIGURE") if grouped else ("$", "dim", False)
        self._emit(lead, _spaced(parts), indent=COMMAND_INDENT)

    def _show_command(self, words: list[str], arguments: Sequence[str]) -> None:
        width = self._width(self._out)
        tool = Path(words[0]).name if words else ""
        if not width:
            self._echo(words)
            return
        if words[:2] == ["meson", "setup"]:
            start = 3  # The build directory belongs with the command.
        elif words[:2] in (["sh", "configure"], ["cargo", "cinstall"]):
            start = 2
        elif tool in ("cmake", "configure", "Configure", "bootstrap"):
            start = 1
        else:
            self._echo(words)
            return

        head = words[:start]
        options: list[tuple[str, str]] = []
        settings: list[tuple[str, str]] = []
        switches: list[str] = []
        flags: list[tuple[str, str]] = []
        for index, word in enumerate(words[start:], start):
            key, equals, value = word.partition("=")
            if equals and key in (
                "--extra-cflags",
                "--extra-cxxflags",
                "--extra-ldflags",
                "--extra-libs",
                "--nvccflags",
            ):
                raw = arguments[index].partition("=")[2]
                flags.append((key, raw if raw.strip() and raw.isprintable() else value or "''"))
            elif tool == "cmake" and not (equals and key.startswith("-D")):
                head.append(word)
            elif not equals:
                switches.append(word)
            elif (tool == "cmake" and key.startswith("-DCMAKE_")) or (
                tool == "meson" and key.startswith("--")
            ):
                settings.append((key, value or "''"))
            else:
                options.append((key, value or "''"))

        if not (options or settings or flags or switches):
            self._echo(words)
            return
        self._echo(head, grouped=True)
        if options:
            self._show_settings("Package options", options, width)
        if settings:
            title = "Meson settings" if tool == "meson" else "CMake settings"
            self._show_settings(title, settings, width)
        if flags:
            self._show_flags(flags, width)
        if switches:
            self._show_switches(switches, width)
        self._blank()

    # -- package lifecycle ------------------------------------------------

    def package_start(self, key: str, version: str, replacing: str = "") -> None:
        heading: list[Fragment] = [
            ("Building", "green", False),
            (key, "yellow", True),
            ("- version", "green", False),
            (version, "yellow", False),
        ]
        extra = f"(replacing {replacing})" if replacing else ""
        if extra:
            heading.append((extra, "dim", False))
        plain = " ".join(text for text, _, _ in heading)
        self._blank()
        self._emit(None, _spaced(heading))
        width = self._width(self._out)
        self._emit(None, [("=" * min(len(plain), width or len(plain)), "", False)])
        self._record("STEP", f"{key} {version}" + (f" {extra}" if extra else ""))

    def package_done(self, key: str, version: str, duration: str = "") -> None:
        parts: list[Fragment] = [(key, "yellow", True), (version, "yellow", False)]
        if duration:
            parts.append((f"built in {duration}", "", False))
        self._emit(self._tag("OK"), _spaced(parts))
        self._blank()
        self._record("OK", f"{key} {version}" + (f" in {duration}" if duration else ""))

    def package_reused(self, key: str, version: str, note: str = "is already built.") -> None:
        self._emit(
            self._tag("SKIP"),
            _spaced([(key, "yellow", True), (version, "yellow", False), (note, "", False)]),
        )
        self._record("SKIP", f"{key} {version} {note}")

    def package_failed(
        self, key: str, version: str, reason: str, details: Sequence[str] = ()
    ) -> None:
        name = safe_text(f"{key} {version}".strip())
        reason, *more = safe_text(reason).splitlines() or ["Unknown package error"]
        self._emit(
            self._tag("FAIL"),
            [(f"{name}:", "red", True), (" ", "", False), *self._text_parts(reason)],
            stream=self._err,
        )
        self._record("ERROR", f"{name} {reason}")
        for detail in (*more, *details):
            for line in safe_text(detail).splitlines():
                self._emit(
                    None, self._text_parts(line, "dim"), stream=self._err, indent=self._text_column
                )
                self._record("ERROR", line)

    def summary(self, built: int, reused: int, failed: int, elapsed: str) -> None:
        segments: list[Fragment] = [(f"{built} built", "green", True)]
        if reused:
            segments.append((f"{reused} already built", "", False))
        if failed:
            segments.append((f"{failed} failed", "red", True))
        counts: list[Fragment] = [("Packages:", "", False)]
        for position, (text, style, bold) in enumerate(segments):
            comma = "," if position < len(segments) - 1 else ""
            counts.append((text + comma, style, bold))
        self._emit(self._tag("INFO"), _spaced(counts))
        self._emit(self._tag("INFO"), _spaced([("Total time:", "", False), (elapsed, "", True)]))
        self._record("INFO", f"{built} built, {reused} reused, {failed} failed, {elapsed} elapsed")

    def farewell(self, url: str) -> None:
        """The closing lines of a successful run, after any cleanup prompt."""
        self._blank()
        self._emit(
            self._tag("INFO"),
            _spaced(
                [
                    ("Make sure to", "", False),
                    ("star", "yellow", True),
                    ("this repository to show your support!", "", False),
                ]
            ),
        )
        self._emit(self._tag("INFO"), self._text_parts(url))
        self._blank()
        self._record("INFO", f"Make sure to star this repository to show your support! {url}")

    # -- records ----------------------------------------------------------

    def info(self, message: str) -> None:
        self.line("INFO", message)

    def notice(self, message: str) -> None:
        """Highlight an expected outcome that needs no corrective action."""
        self.line("NOTICE", message)

    def dotenv_settings(self, rows: Sequence[tuple[str, str, str]]) -> None:
        self.banner("Custom .env settings")
        for name, value, note in rows:
            shown = value if value.isprintable() and " " not in value else repr(value)
            suffix = f" ({note})" if note else ""
            self._emit(
                None,
                [(f"{name}=", "cyan", True), (shown, "yellow", True), (suffix, "", False)],
                indent=2,
            )
            self._record("INFO", f"{name}={shown}{suffix}")
        self._blank()

    def compiler(self, label: str, banner: str, location: str) -> None:
        """A selected compiler's version banner, highlighted like a package name."""
        self._emit(
            self._tag("INFO"),
            [
                (f"{label}: '", "", False),
                (banner, "yellow", True),
                ("' ", "", False),
                *self._text_parts(f"({location})."),
            ],
        )
        self._record("INFO", f"{label}: '{banner}' ({location}).")

    def get(self, url: str, filename: str, *, progress: bool = False) -> None:
        message = f"Downloading {url} as '{filename}'."
        if progress and _is_terminal(self._out) and not self.debug_enabled:
            self._record("DOWNLOAD", message)
        else:
            self.line("DOWNLOAD", message)

    def extracted(self, name: str) -> None:
        self.line("INFO", f"File extracted: '{name}'.")

    def step(self, message: str) -> None:
        self.line("STEP", message)

    def ok(self, message: str) -> None:
        self.line("OK", message)

    def skip(self, message: str) -> None:
        self.line("SKIP", message)

    def run(self, arguments: Sequence[str], *, quiet: bool = False) -> None:
        """Group options for display only. The log retains the exact command in execution order."""
        words = [shellquote.quote(word) for word in arguments]
        if not quiet or self.debug_enabled:
            self._show_command(words, arguments)
        self._record("RUN", " ".join(words))

    def time(self, message: str, *, quiet: bool = False) -> None:
        if quiet and not self.debug_enabled:
            self._record("TIME", message)
            return
        self.line("TIME", message)

    def debug(self, message: str) -> None:
        """Detail worth having in a bug report that would bury a normal run."""
        if self.debug_enabled:
            self.line("DEBUG", message)

    def cleanup_preview(
        self, folders: Sequence[tuple[Path, int | None]], *, has_build: bool
    ) -> None:
        """Show every deletion target and keep wrapped choices aligned with their text."""
        self.banner("Review cleanup")
        rows = []
        for index, (path, size) in enumerate(folders):
            label = "Build folder" if has_build and index == 0 else "Old folder"
            value = str(path)
            if not value.isprintable():
                value = repr(value)
            if len(folders) > 1:
                shown = format_size(size) if size is not None else "size unknown"
                value += f"  ({shown})"
            rows.append((label, value))

        sizes = [size for _, size in folders if size is not None]
        estimate = (
            f"About {format_size(sum(sizes))}"
            if len(sizes) == len(folders)
            else "Unknown. Could not measure every folder."
        )
        rows.extend([("Space to free", estimate), ("Unchanged", "Installed FFmpeg tools")])
        width = self._width(self._out)
        column = max(len(label) for label, _ in rows) + 1
        for label, value in rows:
            lead = f"  {label:<{column}}"
            if width and len(lead) + 1 + len(value) > width:
                self._emit(None, [(label, "cyan", True)], indent=2)
                self._emit(None, [(value, "", False)], indent=4)
            else:
                self._emit((lead, "cyan", True), [(value, "", False)])
            self._record("INFO", f"{label}: {value}")

        self._blank()
        target = "this folder" if len(folders) == 1 else "these folders"
        keep = f"Keep {target}"
        if has_build:
            keep += " to reuse completed work and speed up the next build"
        choices = [
            ("Yes)", "red", f"Delete all sources, libraries, records and logs in {target}."),
            ("No)", "green", f"{keep}."),
        ]
        for choice, style, message in choices:
            self._emit((f"  {choice:<5}", style, True), [(message, "", False)])
            self._record("INFO", f"{choice} {message}")

    def prompt(self, question: str) -> str:
        """Ask on the terminal under a `[PROMPT]` tag and record the answer.

        EOFError propagates so each caller keeps its own no-answer policy.
        """
        palette = self.out_palette
        text, style, bold = self._tag("PROMPT")
        self._blank()
        answer = read_answer(
            f"{palette.paint(getattr(palette, style), text, bold=bold)} {question}"
        )
        self._after_blank = False
        self._record("PROMPT", f"{question}{answer}")
        return answer

    def action(self, message: str, command: str) -> None:
        """A command the user must run themselves, set apart in bold color.

        Printed after everything else in a run, because a dim line in the
        middle of the closing summary scrolls away unread.
        """
        self._blank()
        self._emit(self._tag("ACTION"), [(message, "yellow", True)])
        self._emit(("$", "dim", False), [(command, "green", True)], indent=COMMAND_INDENT)
        self._after_blank = False
        self._blank()
        self._record("ACTION", f"{message} $ {command}")

    def hint(self, message: str) -> None:
        """A dim follow-up under the previous record's text, such as a log location."""
        message = safe_text(message)
        self._emit(None, [(message, "dim", False)], indent=self._text_column)
        self._record("INFO", message)

    def warn(self, message: str) -> None:
        """Diagnostics go to stderr on purpose.

        Several helpers are consumed for their return value while a caller
        redirects stdout; a warning there would corrupt the captured result.
        """
        self.line("WARN", message, stream=self._err)

    def error(self, message: str) -> None:
        message = safe_text(message)
        lines = message.splitlines() or [""]
        tag = self._tag("ERROR")
        self._emit(tag, self._text_parts(lines[0], "red"), stream=self._err)
        for text in lines[1:]:
            self._emit(
                None, self._text_parts(text, "dim"), stream=self._err, indent=len(tag[0]) + 1
            )
        self._record("ERROR", message)

    def start_build(self, *, already_shown: bool = False) -> None:
        """Keep the title first in the log even if the launcher already printed it."""
        if self._build_started:
            return
        self._build_started = True
        if already_shown:
            self._record("INFO", SCRIPT_TITLE)
        else:
            self.banner(SCRIPT_TITLE)

    def banner(self, text: str) -> None:
        """A boxed section heading that stands out in a long scroll."""
        palette = self.out_palette
        rule = "─" * (len(text) + 4)
        self._blank()
        print(palette.paint(palette.dim, f"┌{rule}┐"), file=self._out)
        print(
            palette.paint(palette.dim, "│  ")
            + palette.paint(palette.cyan, text, bold=True)
            + palette.paint(palette.dim, "  │"),
            file=self._out,
        )
        print(palette.paint(palette.dim, f"└{rule}┘"), file=self._out, flush=True)
        self._after_blank = False
        self._blank()
        self._record("INFO", text)
