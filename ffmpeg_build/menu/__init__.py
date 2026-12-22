"""Lazy entry point: command-line builds do not import Textual or its dependencies."""

from __future__ import annotations

import importlib.util
import shlex
import signal
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import FrameType

from ..config import BuildSettings, default_states
from ..runtime.errors import BuildError, SignalStop
from ..runtime.logging import Logger
from ..usage import MENU_PACKAGES, SCRIPT_NAME
from .model import LaunchSettings, MenuModel
from .session import MenuResult


def _clear_terminal() -> bool:
    """Run clear only after Textual has restored terminal modes and its screen."""
    try:
        completed = subprocess.run(
            ["clear"],
            cwd="/",
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Warning: unable to clear the terminal: {error}", file=sys.stderr)
        return False
    if completed.returncode:
        print(f"Warning: 'clear' exited with status {completed.returncode}.", file=sys.stderr)
        return False
    return True


def _install_commands() -> list[list[str]]:
    """The commands that make Textual available to this interpreter.

    Distributions mark their Python as externally managed (PEP 668), and pip
    refuses to install into it, so Textual then needs a virtual environment.
    """
    managed = Path(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED")
    if sys.prefix == sys.base_prefix and managed.is_file():
        repository = Path(__file__).resolve().parents[2]
        environment = repository / ".venv"
        python = str(environment / "bin/python")
        return [
            [sys.executable, "-m", "venv", str(environment)],
            [python, "-m", "pip", "install", *MENU_PACKAGES],
            [python, str(repository / SCRIPT_NAME), "--menu"],
        ]
    return [[sys.executable, "-m", "pip", "install", *MENU_PACKAGES]]


def run_menu(
    states: dict[str, bool] | None,
    settings: BuildSettings,
    default_path: Path,
    launch: LaunchSettings | None = None,
) -> MenuResult:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError(
            "The interactive menu needs a terminal. Edit a TOML file and pass it with '--config' instead."
        )
    if importlib.util.find_spec("textual") is None:
        raise RuntimeError(
            "The interactive menu requires Textual. Install it using:\n  "
            + "\n  ".join(shlex.join(command) for command in _install_commands())
        )
    from .app import MenuApp

    application = MenuApp(
        MenuModel(states if states is not None else default_states(), settings),
        default_path,
        launch,
    )
    interrupted: SignalStop | None = None
    previous_handlers = {
        number: signal.getsignal(number)
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }

    def stop_menu(number: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = SignalStop(signal.Signals(number).name.removeprefix("SIG"), 128 + number)
        if not application.is_running:
            raise interrupted
        # Raising through asyncio can strand Textual's input/writer threads.
        # Request its normal shutdown, then propagate the signal after teardown.
        application.exit(return_code=interrupted.exit_code)

    try:
        for number in previous_handlers:
            signal.signal(number, stop_menu)
        result = application.run()
        if interrupted is not None:
            raise interrupted
        if application.failure is not None:
            raise BuildError(
                f"Terminal menu failed: {type(application.failure).__name__}: {application.failure}. To build without the menu, pass the saved TOML file with --config."
            ) from application.failure
        if application.return_code:
            raise BuildError(
                f"Terminal menu exited with status {application.return_code}. Retry in an interactive terminal or use --config with your TOML file."
            )
        result = result or application.session.result
    except (KeyboardInterrupt, EOFError):
        result = application.session.result
    finally:
        for number, handler in previous_handlers.items():
            signal.signal(number, handler)
        cleared = _clear_terminal()
    if cleared and result.start_build:
        # The menu erased the launcher's title. Redraw it without duplicating the log entry.
        Logger().start_build()
    return result
