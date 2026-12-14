#!/usr/bin/env python3
"""Launcher: answer metadata options, pick an interpreter, then run the build.

The launcher, help and startup banner must run on Python 3.10 before a
compatible build interpreter has been selected.

Ordering here is load-bearing. `--clear` clears an interactive terminal first,
once, before anything is printed. `--help` and `--version` are answered before any
interpreter resolution, because they are contractually free of side effects and
resolving an interpreter can mean creating an environment and asking a
question.

Conda is optional. An existing `install-ffmpeg` Conda environment is used
because it was created with the user's consent; otherwise the newest stable
compatible system interpreter runs the build. Creating the environment is
offered only when no compatible interpreter exists.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys

# Metadata requests must not create bytecode caches on a fresh checkout.
sys.dont_write_bytecode = True

REQUIRED_VERSION = (3, 12)
CONDA_ENVIRONMENT = "install-ffmpeg"
# The newest stable Python that passes the project's lint and test gates.
CONDA_PYTHON_VERSION = "3.14"
# conda-forge needs no Terms of Service acceptance, unlike Anaconda's default
# channels, so a non-interactive `conda create` cannot stop on that prompt.
CONDA_CHANNEL = "conda-forge"
CONDA_ROOTS = ("~/miniconda3", "~/miniforge3", "~/anaconda3")

# A PID survives exec. A stale guard from another process must never hide the banner.
RESOLVED_GUARD = "FFMPEG_BUILD_INTERPRETER_RESOLVED"
REEXEC_TOKEN = f"exec-{os.getpid()}"

# realpath so a symlinked launcher still finds the checkout's package.
REPOSITORY_ROOT = os.path.dirname(os.path.realpath(__file__))

SYSTEM_PYTHON_NAME = re.compile(r"^python3(\.[0-9]+)?$")


def is_compatible(version: tuple[int, int, bool]) -> bool:
    """New enough, and a final release rather than an alpha, beta or candidate."""
    return version[:2] >= REQUIRED_VERSION and version[2]


def interpreter_version(executable: str) -> tuple[int, int, bool] | None:
    """Report (major, minor, is_final_release) without importing anything from it."""
    try:
        completed = subprocess.run(
            [
                executable,
                "-c",
                "import sys; print('%d.%d %s' % (sys.version_info[:2] + (sys.version_info[3],)))",
            ],
            cwd="/",
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if completed.returncode != 0:
        return None
    fields = completed.stdout.strip().split(" ")
    if len(fields) != 2:
        return None
    parts = fields[0].split(".")
    if len(parts) != 2 or not all(part.isascii() and part.isdigit() for part in parts):
        return None
    try:
        return (int(parts[0]), int(parts[1]), fields[1] == "final")
    except ValueError:
        return None


def ask_consent(question: str) -> bool:
    """Ask once, and treat a non-interactive stdin as a refusal.

    Every other prompt in this project behaves the same way, so an automated
    run never blocks and never quietly opts into something it was not told to
    do.
    """
    if not sys.stdin.isatty():
        return False
    from ffmpeg_build.usage import read_answer

    try:
        answer = read_answer(question)
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def path_directories() -> list[str]:
    """PATH entries, skipping empty and relative ones that would resolve against the cwd."""
    return [
        directory
        for directory in os.environ.get("PATH", "").split(os.pathsep)
        if os.path.isabs(directory)
    ]


def conda_roots() -> list[str]:
    """Conda installations on this host: the active one first, then the usual install roots."""
    candidates: list[str] = []
    executables = [os.environ.get("CONDA_EXE", "")]
    executables.extend(os.path.join(directory, "conda") for directory in path_directories())
    for executable in executables:
        if executable and os.access(executable, os.X_OK):
            # bin/conda and condabin/conda both sit one level below the root.
            candidates.append(os.path.dirname(os.path.dirname(os.path.realpath(executable))))
    candidates.extend(os.path.realpath(os.path.expanduser(root)) for root in CONDA_ROOTS)
    roots: list[str] = []
    for root in candidates:
        if root not in roots and os.access(os.path.join(root, "bin", "conda"), os.X_OK):
            roots.append(root)
    return roots


def environment_python(root: str) -> str:
    return os.path.join(root, "envs", CONDA_ENVIRONMENT, "bin", "python")


def conda_create_command(root: str) -> list[str]:
    # An explicit prefix keeps the environment where `environment_python` looks,
    # whatever `envs_dirs` the user's .condarc configures.
    return [
        os.path.join(root, "bin", "conda"),
        "create",
        "-y",
        "-p",
        os.path.join(root, "envs", CONDA_ENVIRONMENT),
        "-c",
        CONDA_CHANNEL,
        "--override-channels",
        "python=" + CONDA_PYTHON_VERSION,
    ]


def create_conda_environment(root: str) -> bool:
    from ffmpeg_build.usage import MENU_PACKAGES

    print("Creating the '%s' conda environment..." % CONDA_ENVIRONMENT)
    command = conda_create_command(root)
    try:
        created = subprocess.run(command, check=False, cwd="/")
    except OSError as error:
        sys.stderr.write(
            f"Cannot start Conda at '{command[0]}': {error}. Check the executable and permissions.\n"
        )
        return False
    python = environment_python(root)
    if created.returncode != 0:
        sys.stderr.write(
            f"Could not create the '{CONDA_ENVIRONMENT}' conda environment (status {created.returncode}). "
            f"Check the Conda output, access to {CONDA_CHANNEL} and write access under '{root}/envs'.\n"
        )
        return False
    if not os.access(python, os.X_OK):
        sys.stderr.write(
            f"The '{CONDA_ENVIRONMENT}' conda environment was created without a usable interpreter. "
            f"Check that '{python}' exists and is executable.\n"
        )
        return False
    # `-m` imports from the working directory first.
    install = [python, "-m", "pip", "install", *MENU_PACKAGES]
    try:
        installed = subprocess.run(install, check=False, cwd="/")
    except OSError as error:
        reason = str(error)
    else:
        reason = f"pip status {installed.returncode}" if installed.returncode else ""
    if reason:
        sys.stderr.write(
            f"Menu packages could not be installed ({reason}). CLI builds remain available.\n"
            f"To retry the menu installation, run {shlex.join(install)}\n"
        )
    return True


def existing_conda_interpreter(roots: list[str]) -> str | None:
    """The usable interpreter of an existing environment, never prompting.

    An environment that is too old or cannot be inspected is reported with its
    remedy and skipped, so a compatible system interpreter can still run.
    """
    required = "%d.%d" % REQUIRED_VERSION
    for root in roots:
        python = environment_python(root)
        if not os.access(python, os.X_OK):
            continue
        version = interpreter_version(python)
        if version is None:
            sys.stderr.write(
                "Could not determine the Python version of %s; skipping it. Check that it runs and reports a version within five seconds.\n"
                % python
            )
            continue
        if not is_compatible(version):
            sys.stderr.write(
                "The '%s' conda environment has Python %d.%d%s; this project needs a final\n"
                "release of %s or newer. It is skipped. Remove it so this script can offer to\n"
                "recreate it:\n  %s\n"
                % (
                    CONDA_ENVIRONMENT,
                    version[0],
                    version[1],
                    "" if version[2] else " (a pre-release)",
                    required,
                    shlex.join(
                        [
                            os.path.join(root, "bin", "conda"),
                            "env",
                            "remove",
                            "-y",
                            "-p",
                            os.path.dirname(os.path.dirname(python)),
                        ]
                    ),
                )
            )
            continue
        return python
    return None


def offer_conda_environment(root: str) -> str | None:
    """Create the environment with consent; only used when no interpreter fits."""
    from ffmpeg_build.usage import MENU_PACKAGES

    question = (
        "The builder needs Python %d.%d or newer. No compatible interpreter was found.\n"
        "Conda can install Python %s from %s in '%s'.\n"
        "The launcher will also install %s there for the interactive menu.\n"
        "Create this environment and continue? Press Enter to stop. [y/N] "
        % (
            *REQUIRED_VERSION,
            CONDA_PYTHON_VERSION,
            CONDA_CHANNEL,
            os.path.join(root, "envs", CONDA_ENVIRONMENT),
            ", ".join(MENU_PACKAGES),
        )
    )
    if not ask_consent(question):
        sys.stderr.write(
            "No compatible Python was found. Install Python %d.%d or newer, or create\n"
            "the '%s' conda environment by answering yes interactively, or run:\n  %s\n"
            % (REQUIRED_VERSION + (CONDA_ENVIRONMENT, shlex.join(conda_create_command(root))))
        )
        return None
    if not create_conda_environment(root):
        return None
    return environment_python(root)


def resolve_system_interpreter() -> str | None:
    """Return the newest stable system interpreter new enough to run the build."""
    candidates: list[str] = []
    for directory in path_directories() + ["/usr/bin"]:
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        candidates.extend(
            os.path.join(directory, name) for name in names if SYSTEM_PYTHON_NAME.match(name)
        )
    candidates.append(sys.executable)
    best: tuple[tuple[int, int], str] | None = None
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if real in seen or not os.access(candidate, os.X_OK):
            continue
        seen.add(real)
        version = interpreter_version(candidate)
        if version is None or not is_compatible(version):
            continue
        if best is None or version[:2] > best[0]:
            best = (version[:2], candidate)
    return None if best is None else best[1]


def report_missing_interpreter() -> None:
    required = "%d.%d" % REQUIRED_VERSION
    sys.stderr.write(
        "This project needs Python %s or newer, and no conda installation or compatible\n"
        "system interpreter was found (this launcher is running on Python %d.%d).\n"
        "Install Miniconda at ~/miniconda3 so this script can create the '%s'\n"
        "conda environment, or install Python %s or newer.\n"
        "On Ubuntu 22.04 and Debian 12, 'python3' is older than %s.\n"
        % (
            required,
            sys.version_info[0],
            sys.version_info[1],
            CONDA_ENVIRONMENT,
            required,
            required,
        )
    )


def reexec(interpreter: str, argv: list[str]) -> None:
    os.environ[RESOLVED_GUARD] = REEXEC_TOKEN
    # Interpreter options such as -X or -W are not forwarded; the build needs none.
    os.execv(interpreter, [interpreter, os.path.realpath(__file__)] + argv)


def resolve_interpreter() -> str | None:
    """An existing Conda environment, else system Python, else an offer to create one."""
    roots = conda_roots()
    if roots:
        interpreter = existing_conda_interpreter(roots)
        if interpreter is not None:
            return interpreter
    interpreter = resolve_system_interpreter()
    if interpreter is not None:
        return interpreter
    if roots:
        return offer_conda_environment(roots[0])
    report_missing_interpreter()
    return None


def clear_terminal() -> str | None:
    """Clear an interactive terminal; redirected output never receives escape codes.

    A missing or `dumb` TERM is skipped because `clear` cannot work there.
    """
    if os.environ.get("TERM", "") in ("", "dumb"):
        return None
    try:
        if not sys.stdout.isatty():
            return None
    except (AttributeError, ValueError):
        return None
    sys.stdout.flush()
    try:
        completed = subprocess.run(
            ["clear"],
            cwd="/",
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return "Warning: unable to clear the terminal: %s\n" % error
    if completed.returncode != 0:
        return "Warning: 'clear' exited with status %d.\n" % completed.returncode
    return None


def main(argv: list[str]) -> int:
    if REPOSITORY_ROOT not in sys.path:
        sys.path.insert(0, REPOSITORY_ROOT)

    from ffmpeg_build.usage import (
        build_requested,
        clear_requested,
        color_enabled,
        metadata_response,
    )

    # Only the first launcher clears; after the re-exec it would erase what
    # interpreter resolution printed, such as a skipped-environment warning.
    resolved = os.environ.get(RESOLVED_GUARD)
    clear_error = clear_terminal() if not resolved and clear_requested(argv) else None

    answer = metadata_response(argv or ["--help"], color_enabled(sys.stdout))
    if answer is not None:
        sys.stdout.write(answer)
        if clear_error:
            sys.stderr.write(clear_error)
        return 0

    startup = None
    if build_requested(argv):
        from pathlib import Path

        from ffmpeg_build.runtime.errors import UsageError
        from ffmpeg_build.runtime.logging import Logger
        from ffmpeg_build.runtime.settings import read_build_settings

        # Only color applies before interpreter selection. Keep the other
        # settings out of Conda's environment and pass them on to the build.
        reexecuted = resolved == REEXEC_TOKEN
        try:
            startup = read_build_settings(Path(REPOSITORY_ROOT))
        except UsageError as error:
            logger = Logger()
            logger.start_build(already_shown=reexecuted)
            logger.error(str(error))
            return 1
        if not reexecuted:
            values, _ = startup
            for name in ("NO_COLOR", "FORCE_COLOR"):
                if name in values:
                    os.environ.setdefault(name, values[name])
            Logger().start_build()
    if clear_error:
        sys.stderr.write(clear_error)
    if not resolved:
        interpreter = resolve_interpreter()
        if interpreter is None:
            return 1
        if os.path.realpath(interpreter) != os.path.realpath(sys.executable):
            try:
                reexec(interpreter, argv)
            except OSError as error:
                sys.stderr.write(
                    f"Cannot launch Python at '{interpreter}': {error}. Check that the interpreter still exists and is executable.\n"
                )
                return 1
    # The guard only spans the re-exec; build subprocesses must not inherit it.
    os.environ.pop(RESOLVED_GUARD, None)

    if sys.version_info[:2] < REQUIRED_VERSION:
        sys.stderr.write(
            "This project needs Python %d.%d or newer; this interpreter is Python %d.%d.\n"
            % (REQUIRED_VERSION + sys.version_info[:2])
        )
        return 1

    try:
        from ffmpeg_build.main import main as run_build
    except ImportError as error:
        sys.stderr.write(
            f"Cannot load the builder: {error}. Check the project files and selected Python installation.\n"
        )
        return 1

    return run_build(argv, startup=startup)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted. Check any partially completed setup before retrying.\n")
        sys.exit(130)
