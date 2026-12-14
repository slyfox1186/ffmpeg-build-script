"""Command-line parsing.

The help screen itself lives in `usage`, which the launcher can import on any
interpreter. `argparse` is not used at all: its formatter rewraps, re-sorts and
re-indents, and it cannot reproduce the layout `README.md` pins byte for byte.

Parsing runs in three passes for a reason the tests pin down: metadata options
are answered before anything else so `--help` and `--version` stay free of side
effects, the whole command line is validated next, and only then is a
configuration file opened. An invalid request must never cause a TOML file to
be read and applied on its way to the error.
"""

from __future__ import annotations

import os
from pathlib import Path

from .config import COMPILERS, CPU_TARGET_CHOICES, CPU_TARGETS
from .runtime.errors import UsageError
from .runtime.settings import MAX_PROCESS_INTEGER, parse_integer
from .usage import (
    SCRIPT_NAME,
    SCRIPT_VERSION,
    color_enabled,
    expand_short_options,
    usage_text,
)

__all__ = [
    "Arguments",
    "SCRIPT_NAME",
    "SCRIPT_VERSION",
    "color_enabled",
    "parse_arguments",
    "resolve_config_path",
    "usage_text",
]


class Arguments:
    """The parsed command line."""

    def __init__(self) -> None:
        self.build = False
        self.cleanup = False
        self.menu = False
        self.compiler: str | None = None
        self.cpu_target: str | None = None
        self.ffmpeg_source = os.environ.get("FFMPEG_SOURCE") or "git"
        self.jobs: int | None = None
        self.latest = False
        self.nonfree_and_gpl = False
        self.config_path: str | None = None
        self.set_path = False


def parse_arguments(argv: list[str]) -> Arguments:
    arguments = Arguments()
    argv = expand_short_options(argv)
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument in ("-b", "--build"):
            arguments.build = True
        elif argument in ("-c", "--cleanup"):
            arguments.cleanup = True
        elif argument in ("-m", "--menu"):
            arguments.menu = True
        elif argument in ("-l", "--latest"):
            arguments.latest = True
        elif argument in ("-n", "--enable-gpl-and-non-free"):
            arguments.nonfree_and_gpl = True
        elif argument in ("-s", "--set-path"):
            arguments.set_path = True
        elif argument in ("--gcc", "--clang"):
            arguments.compiler = argument.removeprefix("--")
        elif argument == "--compiler":
            if index + 1 >= len(argv):
                raise UsageError("Missing value for '--compiler'. Choose 'gcc' or 'clang'.")
            arguments.compiler = argv[index + 1]
            index += 1
        elif argument.startswith("--compiler="):
            arguments.compiler = argument.split("=", 1)[1]
        elif argument == "--ffmpeg-source" or argument.startswith("--ffmpeg-source="):
            if argument == "--ffmpeg-source":
                index += 1
                if index == len(argv):
                    raise UsageError(
                        "Missing value for '--ffmpeg-source'. Choose 'git' or 'stable'."
                    )
                arguments.ffmpeg_source = argv[index]
            else:
                arguments.ffmpeg_source = argument.split("=", 1)[1]
            if arguments.ffmpeg_source not in ("git", "stable"):
                raise UsageError("'--ffmpeg-source' requires 'git' or 'stable'.")
        elif argument == "--generic":
            arguments.cpu_target = "generic"
        elif argument == "--cpu-target":
            if index + 1 >= len(argv):
                raise UsageError(f"Missing value for '--cpu-target'. Choose {CPU_TARGET_CHOICES}.")
            arguments.cpu_target = argv[index + 1]
            index += 1
        elif argument.startswith("--cpu-target="):
            arguments.cpu_target = argument.split("=", 1)[1]
        elif argument in ("-j", "--jobs"):
            if index + 1 >= len(argv):
                raise UsageError(
                    f"Missing value for '{argument}'. Supply a positive number of parallel jobs."
                )
            arguments.jobs = _parse_jobs(argv[index + 1])
            index += 1
        elif argument.startswith("--jobs="):
            arguments.jobs = _parse_jobs(argument.split("=", 1)[1])
        elif argument == "--config":
            if index + 1 >= len(argv):
                raise UsageError("Missing value for '--config'. Supply the path to a TOML file.")
            if arguments.config_path is not None:
                raise UsageError("'--config' may only be specified once.")
            arguments.config_path = argv[index + 1]
            index += 1
        elif argument.startswith("--config="):
            if arguments.config_path is not None:
                raise UsageError("'--config' may only be specified once.")
            arguments.config_path = argument.split("=", 1)[1]
        elif argument in ("-C", "--clear"):
            # The launcher clears the terminal before it selects an interpreter.
            pass
        elif argument in ("-h", "--help", "-v", "--version"):
            # Already answered before the config is loaded, so these stay
            # side-effect free.
            pass
        elif argument == "--":
            remainder = argv[index + 1 :]
            if remainder:
                raise UsageError(
                    f"Unexpected positional arguments: '{' '.join(remainder)}'. Use '--config' to specify a TOML file."
                )
            break
        else:
            raise UsageError(
                f"Unknown option '{argument}'. Run './{SCRIPT_NAME} --help' to see the supported options."
            )
        index += 1

    if arguments.compiler is not None and arguments.compiler not in COMPILERS:
        raise UsageError(f"Invalid compiler '{arguments.compiler}'; expected 'gcc' or 'clang'.")
    if arguments.cpu_target is not None and arguments.cpu_target not in CPU_TARGETS:
        raise UsageError(
            f"Invalid CPU target '{arguments.cpu_target}'; expected {CPU_TARGET_CHOICES}."
        )
    chosen = [
        name
        for name, selected in (
            ("--build", arguments.build),
            ("--cleanup", arguments.cleanup),
            ("--menu", arguments.menu),
        )
        if selected
    ]
    if len(chosen) > 1:
        raise UsageError(f"'{chosen[0]}' and '{chosen[1]}' are mutually exclusive.")
    return arguments


def _parse_jobs(value: str) -> int:
    parsed = parse_integer(value, maximum=MAX_PROCESS_INTEGER)
    if parsed is None:
        raise UsageError(f"Invalid jobs value '{value}'; expected a positive integer.")
    return parsed


def resolve_config_path(raw_path: str, invocation_dir: Path) -> Path:
    """Resolve `--config` against the invocation directory only.

    Retrying a missing relative path under the script's own directory would let
    a stale `custom.toml` sitting next to the launcher supply a different
    package selection, with nothing in the output naming the file that won.
    """
    if not raw_path:
        raise UsageError(
            "Invalid value for '--config'. Supply a nonempty TOML path without control characters."
        )
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in raw_path):
        raise UsageError(
            "Invalid value for '--config'. Supply a nonempty TOML path without control characters."
        )
    candidate = Path(raw_path) if raw_path.startswith("/") else invocation_dir / raw_path
    return Path(os.path.realpath(candidate, strict=False))
