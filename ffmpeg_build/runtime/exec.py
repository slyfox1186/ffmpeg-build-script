"""Subprocess execution, child environments, and the sudo credential cache.

Child environments are composed from an allowlist rather than scrubbed of named
variables. A denylist is whack-a-mole: a Conda environment reaches a native
build through `LD_LIBRARY_PATH`, `CMAKE_PREFIX_PATH`, `PKG_CONFIG_PATH`,
`CONDA_BUILD_SYSROOT`, `SSL_CERT_FILE` and activation-set `CC`/`CFLAGS`/
`LDFLAGS`. Starting from a curated base makes that leakage structurally
impossible instead of enumerably unlikely, and `PATH` is reset to a fixed base
for the same reason.
"""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from . import shellquote
from .download_progress import DownloadProgress, progress_arguments, terminal_progress
from .errors import BuildError, SignalStop
from .logging import Logger, format_duration, safe_text

# Supported hosts provide the bootstrap toolchain in these administrator-
# controlled locations. Starting from a deterministic base prevents an
# unrelated user-local executable from silently replacing a build tool.
# `/usr/local` precedes `/usr`, as in a login shell: a compiler the
# administrator installed there, and the compiler a ccache shim re-resolves
# along this PATH, must win over the distribution's copy.
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Where a command that names no working directory runs. The directory the build
# was started from is the user's: `git` reads an enclosing repository's config
# (an `insteadOf` there redirects release discovery), `python -m`/`-c` import
# from it first, and cargo reads its `.cargo/config.toml`. `/` always exists and
# only root can write to it.
NEUTRAL_DIRECTORY = Path("/")

# Variables a build legitimately needs from the invoking session. Everything
# else is dropped, including every variable a Python environment manager sets.
_INHERITED_EXACT = (
    "HOME",
    "USER",
    "LOGNAME",
    "TERM",
    "SHELL",
    "TMPDIR",
    "NO_COLOR",
    "SOURCE_DATE_EPOCH",
    "GIT_TERMINAL_PROMPT",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)
_INHERITED_PREFIXES = ("LC_", "LANG", "XDG_", "SUDO_")


def base_environment() -> dict[str, str]:
    """The starting environment for every child process this build runs."""
    environment: dict[str, str] = {}
    for name, value in os.environ.items():
        if name in _INHERITED_EXACT or name.startswith(_INHERITED_PREFIXES):
            environment[name] = value
    environment["PATH"] = BASE_PATH
    # Deterministic collation and timestamps: a locale-dependent sort would
    # reorder generated lists between hosts, and a local time zone would change
    # bytes in build output that is otherwise reproducible.
    environment["LC_ALL"] = "C"
    environment["TZ"] = "UTC"
    return environment


def path_prepend(environment: dict[str, str], directory: str | os.PathLike[str]) -> None:
    """Put an existing directory first on PATH, removing any later duplicate."""
    candidate = os.fspath(directory)
    if not candidate or not os.path.isdir(candidate):
        return
    entries = [candidate]
    for entry in environment.get("PATH", "").split(":"):
        if entry and entry not in entries:
            entries.append(entry)
    environment["PATH"] = ":".join(entries)


def strip_workspace_entries(value: str, workspace: Path, separator: str = " ") -> str:
    """Drop workspace paths and their include/library search options together.

    Used to build a host tool against system libraries while a half-built
    dependency tree is already installed in the workspace.
    """
    workspace_text = str(workspace)

    def inside(path: str) -> bool:
        return path == workspace_text or path.startswith(workspace_text + "/")

    if separator != " ":
        return separator.join(part for part in value.split(separator) if part and not inside(part))
    parts = value.split()
    kept: list[str] = []
    index = 0
    path_options = ("-I", "-L", "-isystem", "-iquote", "--sysroot")
    prefixes = ("", "-I", "-L", "-isystem", "-iquote", "--sysroot=")
    while index < len(parts):
        part = parts[index]
        if part in path_options and index + 1 < len(parts):
            if not inside(parts[index + 1]):
                kept.extend(parts[index : index + 2])
            index += 2
            continue
        if not any(part.startswith(prefix) and inside(part[len(prefix) :]) for prefix in prefixes):
            kept.append(part)
        index += 1
    return separator.join(kept)


def _signal_group(pgid: int, signal_number: int) -> bool:
    """Signal a group; False once it has no members left."""
    try:
        os.killpg(pgid, signal_number)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class _Deadline:
    """Stop a command's process group when its time is up.

    A timer thread signals the group directly, so the command is stopped even
    while this process is blocked forwarding its output to a stalled terminal,
    and even after the command itself exited while a helper it started still
    holds the output open. The group's pipes close as it dies and
    `managed_process` reaps the command. `stop` waits for an expiry in
    progress, so the group is gone before the caller goes on to clean up; it
    is called inside `managed_process`, so an interrupt during that wait takes
    the cancellation path, which stops the group itself.
    """

    def __init__(self, seconds: float | None) -> None:
        self.seconds = seconds
        self.expired = False
        self._timer: threading.Timer | None = None

    def start(self, process: subprocess.Popen[bytes]) -> None:
        if self.seconds is None:
            return
        self._timer = threading.Timer(self.seconds, self._expire, (process.pid,))
        self._timer.daemon = True
        self._timer.start()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()

    def _expire(self, pgid: int) -> None:
        self.expired = True
        if not _signal_group(pgid, signal.SIGTERM):
            return
        # The same second managed_process grants before killing what is left.
        for _ in range(20):
            time.sleep(0.05)
            if not _signal_group(pgid, 0):
                return
        _signal_group(pgid, signal.SIGKILL)


def command_status(code: int) -> str:
    if code >= 0:
        return f"exit code {code}"
    try:
        return f"signal {signal.Signals(-code).name}"
    except ValueError:
        return f"signal {-code}"


def probe_detail(result: subprocess.CompletedProcess[str]) -> str:
    """Summarize a required check without dumping a tool's help or version listing."""
    status = command_status(result.returncode)
    diagnostic = result.stderr.strip()
    if diagnostic:
        return f"{status}: {diagnostic.splitlines()[-1][:500]}"
    return f"{status}, no diagnostic on stderr"


def transfer_failure(code: int) -> str:
    if code == 124:
        return "The builder stopped the transfer at its time limit. Check connectivity or increase the timeout for this lookup."
    advice = {
        6: "Check DNS resolution for the download host.",
        7: "Check connectivity to the download host and your proxy settings.",
        22: "Check the HTTP status and whether this release is still available at the URL.",
        23: "Check free space and write access in the build folder.",
        28: "The transfer timed out. Check connectivity to the download host before retrying.",
        60: "Check the system clock and trusted CA certificates before retrying.",
        63: "Check the archive size against DOWNLOAD_MAX_BYTES.",
        127: "Check that curl is installed and executable.",
    }
    return f"curl reported {command_status(code)}. " + advice.get(
        code, "Check the download URL and curl's diagnostic."
    )


class CommandFailed(BuildError):
    """A logged command exited non-zero."""

    def __init__(self, message: str, exit_code: int, command: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.command = command


def _terminate_process(
    process: subprocess.Popen[bytes], signal_relay: bool, original: BaseException
) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as error:
        original.add_note(f"Unable to signal every process in group {process.pid}: {error}")
    if signal_relay:
        # sudo relays TERM and waits for its privileged command, but cannot
        # relay KILL. Killing sudo could orphan an installer and let it race
        # rollback. Retain locks until sudo confirms command termination.
        process.wait()
        return
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as error:
            original.add_note(f"Unable to kill every process in group {process.pid}: {error}")
        process.wait()


@contextmanager
def managed_process(
    process: subprocess.Popen[bytes], *, signal_relay: bool = False
) -> Iterator[subprocess.Popen[bytes]]:
    """Reap the command and stop its process group before unwinding a build.

    Callers create a new process group, retaining the controlling terminal for
    sudo. Killing only make leaves its compiler children writing after locks
    have been released or installation rollback has started.
    """
    try:
        yield process
    except BaseException as original:
        while True:
            try:
                _terminate_process(process, signal_relay, original)
                break
            except (KeyboardInterrupt, SignalStop):
                # A second cancellation must not release locks or start rollback
                # while the original command can still write. Retry shutdown;
                # the first exception is reported once termination is confirmed.
                continue
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        # Reap exited workers adopted from this command only. The sudo refresh
        # thread can have another child whose exit status it still needs.
        if process.returncode is not None:
            try:
                while os.waitpid(-process.pid, os.WNOHANG)[0]:
                    continue
            except ChildProcessError:
                pass


CANCELLATION_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


@contextmanager
def defer_cancellation() -> Iterator[list[str]]:
    """Hold off cancellation while a recovery must run to its end.

    Yields the names of the signals that arrived. The handler only records
    them: logging from a signal handler can re-enter a buffered stream. Every
    command runs in a process group of its own, so the terminal's Ctrl+C
    reaches only this process and each recovery command runs to its end.
    """
    if threading.current_thread() is not threading.main_thread():
        yield []
        return
    received: list[str] = []

    def record(signal_number: int, _frame: object) -> None:
        received.append(signal.Signals(signal_number).name)

    previous = {number: signal.signal(number, record) for number in CANCELLATION_SIGNALS}
    try:
        yield received
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


class Runner:
    """Runs commands with this project's logging and environment behavior."""

    def __init__(self, logger: Logger, environment: dict[str, str], *, debug: bool = False) -> None:
        self.logger = logger
        self.environment = environment
        self.debug = debug
        self.log_file: Path | None = None
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None

    # -- environment -----------------------------------------------------

    def child_environment(self, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        environment = dict(self.environment)
        if overrides:
            environment.update(overrides)
        return environment

    # -- logging helpers -------------------------------------------------

    def _log_size(self) -> int | None:
        if self.log_file is None:
            return None
        try:
            return self.log_file.stat().st_size
        except OSError as error:
            self.logger.warn(
                f"Cannot locate the start of command output in '{self.log_file}' ({error}). Check access to the log. Automatic replay is unavailable for this command."
            )
            return None

    def _replay_log(self, start: int | None) -> None:
        """Read the failed command's output without copying it back into the log."""
        if self.log_file is None or start is None:
            return
        try:
            with self.log_file.open("rb") as source:
                source.seek(start)
                with io.TextIOWrapper(
                    source, encoding="utf-8", errors="replace", newline=""
                ) as handle:
                    for payload in iter(lambda: handle.read(65536), ""):
                        sys.stderr.write(safe_text(payload))
                    sys.stderr.flush()
        except OSError as error:
            self.logger.warn(
                f"Could not replay the failed command's output from '{self.log_file}' ({error}). Check read access to the log."
            )

    # -- execution -------------------------------------------------------

    def run_logged(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        quiet: bool = False,
        timeout: float | None = None,
        download: str = "",
    ) -> int:
        try:
            return self._run_logged(
                arguments,
                cwd=cwd,
                env_overrides=env_overrides,
                stdin_text=stdin_text,
                quiet=quiet,
                timeout=timeout,
                progress_label=download if download and terminal_progress() else "",
            )
        except FileNotFoundError as error:
            self.logger.error(
                f"Cannot run '{arguments[0]}' in '{cwd or NEUTRAL_DIRECTORY}': {error}. "
                "Check the missing path, including the executable, its interpreter and the log directory."
            )
            return 127
        except OSError as error:
            raise BuildError(
                f"Unable to run or record command output for '{arguments[0]}' in '{cwd or NEUTRAL_DIRECTORY}': {error}"
            ) from error

    def _run_logged(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        quiet: bool = False,
        timeout: float | None = None,
        progress_label: str = "",
    ) -> int:
        """Run a command, log it, and return its status instead of raising.

        Callers that must recover from a failure rather than abort on it — the
        staged install, which has to restore its backup first — use this
        directly; `execute` is this plus fail-on-non-zero.

        `timeout` bounds the whole run. When it expires the command's entire
        process group is stopped, which `timeout --foreground` does not do for
        the command's descendants. A command the deadline killed reports 124,
        as from coreutils; one that exited by itself keeps its own status.
        """
        if not arguments:
            raise BuildError("run_logged() called without a command.")
        if progress_label:
            arguments = progress_arguments(arguments)
        if timeout is not None and Path(arguments[0]).name == "sudo":
            # Killing sudo would orphan the privileged command it relays to.
            raise BuildError("A deadline cannot be applied to a sudo command.")
        self.logger.run(arguments, quiet=quiet or bool(progress_label))
        started = self.logger.elapsed_seconds
        environment = self.child_environment(env_overrides)
        working_directory = str(cwd if cwd is not None else NEUTRAL_DIRECTORY)
        deadline = _Deadline(timeout)
        replay = not self.debug and self.log_file is not None
        start = self._log_size() if replay else None

        try:
            if progress_label or (self.debug and self.log_file is not None):
                exit_code = self._run_teed(
                    self.log_file or Path(os.devnull),
                    arguments,
                    working_directory,
                    environment,
                    stdin_text,
                    deadline,
                    progress_label,
                )
            elif self.log_file is not None:
                with self.log_file.open("ab") as sink:
                    with managed_process(
                        subprocess.Popen(
                            list(arguments),
                            cwd=working_directory,
                            env=environment,
                            stdout=sink,
                            stderr=subprocess.STDOUT,
                            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                            process_group=0,
                        ),
                        signal_relay=Path(arguments[0]).name == "sudo",
                    ) as process:
                        deadline.start(process)
                        process.communicate(stdin_text.encode() if stdin_text is not None else None)
                        exit_code = process.wait()
                        deadline.stop()
            else:
                with managed_process(
                    subprocess.Popen(
                        list(arguments),
                        cwd=working_directory,
                        env=environment,
                        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                        process_group=0,
                    ),
                    signal_relay=Path(arguments[0]).name == "sudo",
                ) as process:
                    deadline.start(process)
                    process.communicate(stdin_text.encode() if stdin_text is not None else None)
                    exit_code = process.wait()
                    deadline.stop()
        finally:
            # Only reached with the timer idle or already joined; this covers
            # the paths that left the managed block through an exception.
            deadline.stop()
        if replay and exit_code != 0:
            self._replay_log(start)
        if deadline.expired and exit_code < 0:
            self.logger.warn(
                f"Command timed out after {timeout} seconds and was stopped. Check '{arguments[0]}' in '{working_directory}' before increasing the timeout."
            )
            exit_code = 124

        # Only the slow commands get a timing line. A compile that ran for
        # twenty minutes is worth recording; a version probe that took no
        # measurable time would push the useful output off the screen.
        duration = self.logger.elapsed_seconds - started
        if exit_code == 0 and duration >= 30:
            self.logger.time(f"finished in {format_duration(duration)}", quiet=quiet)
        return exit_code

    def _run_teed(
        self,
        log_file: Path,
        arguments: Sequence[str],
        cwd: str,
        environment: Mapping[str, str],
        stdin_text: str | None,
        deadline: _Deadline,
        progress_label: str,
    ) -> int:
        """Stream a command's output while also recording it in `log_file`.

        A log write that fails here takes the command down with it: under the
        debug flag the log is the artifact the user asked for, and silently
        producing a partial one would make a bug report misleading.
        """
        # A file-backed input avoids a pipe deadlock when a child produces
        # output before reading all its input. Output remains bounded chunks.
        with log_file.open("ab") as sink, tempfile.TemporaryFile() as source:
            if stdin_text is not None:
                source.write(stdin_text.encode())
                source.seek(0)
            with managed_process(
                subprocess.Popen(
                    list(arguments),
                    cwd=cwd,
                    env=dict(environment),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=source if stdin_text is not None else subprocess.DEVNULL,
                    process_group=0,
                ),
                signal_relay=Path(arguments[0]).name == "sudo",
            ) as process:
                deadline.start(process)
                assert process.stdout is not None
                output = process.stdout.fileno()
                # The loop ends when the group's last writer dies; the deadline
                # thread kills the group even when the write below is stalled.
                chunks = iter(lambda: os.read(output, 65536), b"")
                if progress_label:
                    progress = DownloadProgress(
                        progress_label,
                        arguments,
                        sys.stderr,
                        verbose=self.debug or self.log_file is None,
                    )
                    try:
                        progress.stream(chunks, sink)
                        exit_code = process.wait()
                    except BaseException:
                        try:
                            progress.draw("stopped")
                        except (OSError, ValueError):
                            pass
                        raise
                    progress.draw("done" if exit_code == 0 else "failed")
                else:
                    for chunk in chunks:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.flush()
                        sink.write(chunk)
                    exit_code = process.wait()
                sink.flush()
                deadline.stop()
                return exit_code

    def execute(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
    ) -> None:
        """Run a command and abort the build if it fails."""
        command_display = " ".join(map(shellquote.display, arguments))
        exit_code = self.run_logged(
            arguments, cwd=cwd, env_overrides=env_overrides, stdin_text=stdin_text
        )
        if exit_code != 0:
            tool = Path(arguments[0]).name
            directory = cwd or NEUTRAL_DIRECTORY
            error = CommandFailed(
                f"'{tool}' failed with {command_status(exit_code)} in '{directory}'.",
                exit_code,
                command_display,
            )
            if self.log_file is None or self.logger.log_incomplete or len(command_display) <= 160:
                error.add_note(f"Command: {command_display}")
            else:
                error.add_note(
                    "The RUN entry before this failure in the build log contains the full command."
                )
            if exit_code == 127:
                error.add_note("Check the command and any tools it invokes on the build PATH.")
            elif exit_code == -signal.SIGKILL:
                error.add_note(
                    "Check the system log for an out-of-memory kill. If memory ran out, retry with fewer parallel jobs."
                )
            elif tool == "sudo" and "apt" in arguments:
                error.add_note(
                    "Check the first APT error for a repository, package or lock problem. "
                    "If another installer holds the lock, wait for it to finish before retrying."
                )
            elif tool == "sudo":
                error.add_note(
                    "Check the privileged command's output and confirm 'sudo -v' succeeds in your terminal."
                )
            elif tool in ("make", "ninja"):
                error.add_note(
                    "Look for the first failed build step above. If parallel output hides it, "
                    "retry the builder with --jobs 1 and FFMPEG_BUILD_DEBUG=ON."
                )
            elif tool in ("configure", "Configure") or (
                tool == "sh" and len(arguments) > 1 and Path(arguments[1]).name == "configure"
            ):
                logs = [directory / "ffbuild/config.log", directory / "config.log"]
                log = next((path for path in logs if path.is_file()), None)
                if log:
                    error.add_note(f"Check the failed compiler or dependency test in '{log}'.")
                else:
                    error.add_note(
                        "Check the configure output for an unsupported option or missing development library."
                    )
            else:
                error.add_note(
                    "Check the first error from this command. If there was no output, retry the build with FFMPEG_BUILD_DEBUG=ON to see each step."
                )
            raise error

    def capture(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        timeout: float | None = 30,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command for its output, never raising.

        Probes feed long boolean chains in the FFmpeg stage. Turning a missing
        optional feature into an exception would abort builds the recipe
        deliberately wrote to continue, so a missing executable and a non-zero
        exit are reported the same way: through the returned status.
        """
        try:
            with managed_process(
                subprocess.Popen(
                    list(arguments),
                    cwd=str(cwd if cwd is not None else NEUTRAL_DIRECTORY),
                    env=self.child_environment(env_overrides),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                    process_group=0,
                )
            ) as process:
                stdout, stderr = process.communicate(
                    stdin_text.encode() if stdin_text is not None else None, timeout=timeout
                )
                return subprocess.CompletedProcess(
                    list(arguments),
                    process.returncode,
                    stdout.decode(errors="replace"),
                    stderr.decode(errors="replace"),
                )
        except subprocess.TimeoutExpired as error:
            return subprocess.CompletedProcess(
                list(arguments),
                124,
                "",
                f"'{arguments[0]}' timed out after {error.timeout} seconds",
            )
        except (OSError, subprocess.SubprocessError) as error:
            return subprocess.CompletedProcess(list(arguments), 127, "", str(error))

    def probe(self, arguments: Sequence[str], *, timeout: float | None = 30) -> bool:
        return self.capture(arguments, timeout=timeout).returncode == 0

    def which(self, tool: str) -> str | None:
        return shutil.which(tool, path=self.environment.get("PATH", BASE_PATH))

    # -- sudo ------------------------------------------------------------

    def require_sudo(self) -> None:
        """Validate sudo credentials in the foreground, prompting if needed.

        Logged commands run in their own process group, where a sudo password
        prompt would be stopped by the terminal (SIGTTOU) and hang the build.
        They therefore pass `-n` and rely on this call, made before the first
        privileged command and again before FFmpeg's final installation.
        """
        if self.which("sudo") is None:
            raise BuildError("This script requires 'sudo' (run on a system with sudo configured).")
        # Prompt once up front; failing mid-build after an hour of compiling is
        # a worse experience than a password prompt before any work starts.
        completed = subprocess.run(
            ["sudo", "-v"], cwd=NEUTRAL_DIRECTORY, env=self.child_environment(), check=False
        )
        if completed.returncode != 0:
            raise BuildError(
                f"Unable to validate 'sudo' credentials ({command_status(completed.returncode)}). Run 'sudo -v' in a terminal and confirm your account has sudo access before retrying."
            )
        self.start_sudo_keepalive()

    def start_sudo_keepalive(self) -> None:
        """Keep the cached credential fresh for the whole build.

        Without this the single `sudo -v` above expires (sudo's
        `timestamp_timeout`, 15 minutes by default) and every later step
        prompts again in the middle of a compile.
        """
        # A refresh that failed (after a suspend, say) ended its thread; a later
        # successful validation starts a new one.
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        # A stop request from an earlier thread must not end the new one at once.
        self._keepalive_stop.clear()

        def refresh() -> None:
            while not self._keepalive_stop.wait(50):
                # -n never prompts. If the credential cannot be refreshed
                # without one, stop instead of spinning.
                result = self.capture(["sudo", "-n", "-v"], timeout=10)
                if result.returncode != 0:
                    self.logger.warn(
                        f"Could not refresh sudo credentials ({probe_detail(result)}). A later installation may need you to authenticate again."
                    )
                    return

        self._keepalive_thread = threading.Thread(
            target=refresh, name="sudo-keepalive", daemon=True
        )
        self._keepalive_thread.start()

    def stop_sudo_keepalive(self) -> None:
        if self._keepalive_thread is None:
            return
        self._keepalive_stop.set()
        # A refresh has a ten-second deadline plus process cleanup time.
        self._keepalive_thread.join(timeout=12)
        self._keepalive_thread = None


def notify_failure(message: str) -> None:
    """Desktop notification on failure, when one is available.

    `notify-send` is optional and absent on headless systems, so its absence
    must not itself become a reported error right before the real one.
    """
    if shutil.which("notify-send") is None:
        return
    try:
        subprocess.run(
            ["notify-send", "-t", "5000", "--", message],
            cwd=NEUTRAL_DIRECTORY,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        # Desktop notification is best-effort and must never mask build failure.
        pass
