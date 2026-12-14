"""The orchestrator: validate the request, prepare the build root, run stages."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path
from types import FrameType

from . import registry
from .cli import (
    SCRIPT_NAME,
    SCRIPT_VERSION,
    Arguments,
    color_enabled,
    parse_arguments,
    resolve_config_path,
    usage_text,
)
from .config import CLEANUP_COMMAND, BuildSettings, Selection, load_config
from .runtime.build_lock import take_over_build_lock, track_build_workers
from .runtime.context import BuildContext
from .runtime.errors import REPOSITORY_URL, BuildError, SignalStop, UsageError, failure_details
from .runtime.exec import Runner, base_environment, notify_failure
from .runtime.host import (
    cgroup_cpu_limit,
    format_gib,
    isa_level_rank,
    march,
    plan_jobs,
    read_cpu,
    read_memory,
    target_isa_level,
    usable_threads,
)
from .runtime.logging import Logger, format_duration, format_size
from .runtime.paths import (
    DirectoryLock,
    canonicalize,
    is_exclusive_regular_file,
    remove_tree_one_filesystem,
    safe_remove_tree,
    tree_size,
)
from .runtime.settings import (
    BYPASS_CACHE_DELETE,
    MAX_PROCESS_INTEGER,
    integer_setting,
    parse_integer,
    parse_switch,
    read_build_settings,
    setting_value,
)
from .runtime.state import (
    BUILD_CONTEXT_NAME,
    BUILD_ROOT_MARKER_NAME,
    RETIRED_PACKAGE_FIELDS,
    REUSABLE_FFMPEG_VERSIONS,
    ContextMismatch,
    assert_safe_build_root,
    build_root_is_adoptable,
    build_root_marker_matches,
    legacy_build_root_marker,
    migratable_added_packages,
    parse_build_context,
    publish_atomically,
    render_build_context,
    summarize_build_context_changes,
    write_build_root_marker,
)
from .stages.ffmpeg_build import (
    CONFIGURE_RECEIPT_NAME,
    INSTALL_RECEIPT_NAME,
    STAGING_PREFIX,
    FFmpegStage,
    report_success,
)
from .stages.hardware import HardwareDetection
from .stages.program_path import apply_program_path
from .stages.system_setup import SystemSetup
from .usage import build_requested, metadata_response

_POSITIVE_INTEGER_SETTINGS = (
    "DOWNLOAD_CONNECT_TIMEOUT",
    "DOWNLOAD_MAX_TIME",
    "DOWNLOAD_MAX_BYTES",
    "DOWNLOAD_MAX_EXTRACTED_BYTES",
    "DOWNLOAD_MAX_MEMBERS",
    "HOST_MUTATION_LOCK_TIMEOUT",
    "VERSION_CHECK_MAX_TIME",
    "GIT_OPERATION_TIMEOUT",
    "GIT_CLONE_TIMEOUT",
    "FREEDESKTOP_RELEASE_CONNECT_TIMEOUT",
    "FREEDESKTOP_RELEASE_INDEX_MAX_TIME",
)
_NON_NEGATIVE_INTEGER_SETTINGS = ("DOWNLOAD_RETRY", "DOWNLOAD_RETRY_DELAY")

# Directories that running this project creates in a checkout, beside the build
# root: FFmpeg's configure output, Python bytecode, packaging metadata and the
# development tools' caches. None of them are tracked by the repository.
LEFTOVER_ARTIFACT_NAMES = (
    "ffbuild",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
)
# Build roots used by releases before the current layout.
LEGACY_BUILD_ROOT_NAMES = ("packages", "workspace", "ffmpeg-build-script")


def _legacy_root_is_ours(path: Path) -> bool:
    """A legacy root is ours only with this project's marker or as an empty shell.

    The marker must pass the same checks as the selected build root's: a user
    directory that merely shares the name, or holds a copied or arbitrary
    `.ffmpeg-build-root` entry, is not ours to delete.
    """
    if not path.is_dir() or path.is_symlink():
        return False
    marker = path / BUILD_ROOT_MARKER_NAME
    if build_root_marker_matches(marker, path) or legacy_build_root_marker(marker):
        return True
    try:
        return not any(path.iterdir())
    except OSError:
        return False


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _combined_size(paths: list[Path]) -> int | None:
    total = 0
    for path in paths:
        size = tree_size(path)
        if size is None:
            return None
        total += size
    return total


def cleanup_summary(build_root: Path | None, old_roots: list[Path]) -> str:
    """List only the folders still awaiting consent, with their absolute paths."""
    folders = ([build_root] if build_root is not None else []) + old_roots
    if not folders:
        return "There are no build folders to delete."
    lines: list[str] = []
    total = 0
    measured = True
    for path in folders:
        size = tree_size(path)
        if size is None:
            measured = False
        else:
            total += size
        label = "Build folder" if path == build_root else "Old build folder"
        shown = format_size(size) if size is not None else "size unknown"
        lines.extend([f"{label} ({shown})", f"  {path}"])
    if not measured:
        lines.append("Some sizes could not be measured. Total space to free is unknown.")
    elif len(folders) > 1:
        lines.append(f"Estimated space to free across all folders: {format_size(total)}.")
    lines.extend(
        [
            "",
            "Yes   Delete all sources, libraries, records and logs in these folders.",
            "No    Keep these folders and reuse completed work on the next build."
            if build_root is not None
            else "No    Keep these old folders.",
            "",
            "Your installed FFmpeg programs will stay in place either way.",
        ]
    )
    return "\n".join(lines)


def validate_build_settings(
    selection: Selection, debug_value: str, ffmpeg_source: str = "git"
) -> None:
    """Check everything derivable from the request alone.

    These run before the first host mutation, so an unsatisfiable build fails
    without having installed packages or asked for a password first. A typo in
    `CUDA_ARCH_MODE` has to be caught here rather than inside the CUDA stage,
    which runs after dozens of APT packages are already installed.
    """
    issues: list[str] = []

    # Checked here rather than during argument parsing, which runs on every
    # invocation: a log-verbosity setting must not abort a run that logs
    # nothing, such as the documented "with no action, print help".
    if debug_value not in ("ON", "OFF"):
        issues.append(f"'FFMPEG_BUILD_DEBUG' must be 'ON' or 'OFF'; got '{debug_value}'")

    if ffmpeg_source not in ("git", "stable"):
        issues.append(f"FFMPEG_SOURCE must be 'git' or 'stable', got '{ffmpeg_source}'")

    cuda_install = setting_value("CUDA_INSTALL")
    if cuda_install not in ("ask", "always", "never"):
        issues.append(f"'CUDA_INSTALL' must be 'ask', 'always', or 'never'; got '{cuda_install}'")

    mode = setting_value("CUDA_ARCH_MODE")
    if mode == "custom":
        values = setting_value("CUDA_ARCHITECTURES").split()
        if not values:
            issues.append(
                "'CUDA_ARCH_MODE=custom' requires 'CUDA_ARCHITECTURES' (for example: '86 89')"
            )
        for value in values:
            if parse_integer(value, minimum=0, maximum=MAX_PROCESS_INTEGER) is None:
                issues.append(
                    f"Invalid CUDA_ARCHITECTURES entry '{value}'. Use space-separated numeric "
                    "targets such as '86 89', or use CUDA_ARCH_MODE=native for automatic detection."
                )
    elif mode not in ("native", "all"):
        issues.append(f"'CUDA_ARCH_MODE' must be 'native', 'all', or 'custom'; got '{mode}'")

    # Garbage in an unchecked timeout reaches curl, where it becomes a usage
    # error the fetchers report as "failed to detect version", naming the wrong
    # subsystem entirely.
    for name in _POSITIVE_INTEGER_SETTINGS:
        value = os.environ.get(name, "")
        maximum = sys.maxsize if name.endswith("_BYTES") else MAX_PROCESS_INTEGER
        if value and parse_integer(value, maximum=maximum) is None:
            issues.append(
                f"'{name}' must be a positive integer up to {maximum}. Received '{value}'."
            )
    for name in _NON_NEGATIVE_INTEGER_SETTINGS:
        value = os.environ.get(name, "")
        if value and parse_integer(value, minimum=0, maximum=MAX_PROCESS_INTEGER) is None:
            issues.append(
                f"'{name}' must be a non-negative integer up to {MAX_PROCESS_INTEGER}. Received '{value}'."
            )

    for rule in registry.SETTINGS_REQUIREMENTS:
        if selection.enabled(rule.package) and not selection.enabled(rule.needs):
            issues.append(rule.message())

    if issues:
        listed = "\n - ".join(issues)
        raise UsageError(f"Build settings have unresolved problems:\n - {listed}\n")


def validate_package_selection(context: BuildContext) -> None:
    """Cross-package rules that need to probe the host.

    These can only run once the host packages are installed, because a rule is
    satisfied either by the source build or by a system development package.
    """
    issues: list[str] = []
    gpl_openssl = context.nonfree_and_gpl and context.package_enabled("openssl")

    for rule in registry.SELECTION_REQUIREMENTS:
        if rule.condition == "gpl-openssl" and not gpl_openssl:
            continue
        if rule.condition == "not-gpl-openssl" and gpl_openssl:
            continue
        if rule.condition == "gpl" and not context.nonfree_and_gpl:
            continue
        if not context.package_enabled(rule.package):
            continue
        if context.package_enabled(rule.needs):
            continue
        if rule.pkgconf_module and context.library_exists(rule.pkgconf_module):
            continue
        issues.append(rule.message())

    if issues:
        listed = "\n - ".join(issues)
        raise BuildError(f"Package selection has unresolved dependencies:\n - {listed}\n")


class Orchestrator:
    def __init__(self, repo_root: Path, argv: list[str]) -> None:
        self.repo_root = repo_root
        self.argv = argv
        self.dotenv_values: dict[str, str] = {}
        self.invocation_dir = Path.cwd()
        self.debug_value = setting_value("FFMPEG_BUILD_DEBUG")
        self.logger = Logger(debug=self.debug_value == "ON")
        self.runner = Runner(self.logger, base_environment(), debug=self.debug_value == "ON")
        self.build_root = Path()
        self.context: BuildContext | None = None
        self._lock: DirectoryLock | None = None

    # -- setup -----------------------------------------------------------

    def resolve_build_root(self) -> None:
        requested = os.environ.get("BUILD_ROOT") or str(self.repo_root / "build")
        if requested == "~" or requested.startswith("~/"):
            raise UsageError(
                "BUILD_ROOT does not expand '~'. Use an absolute path to your build folder."
            )
        if not requested.startswith("/"):
            requested = str(self.invocation_dir / requested)
        self.build_root = canonicalize(requested)

    def validate_build_root(self, *, quiet: bool = False) -> None:
        root = self.build_root
        assert_safe_build_root(root, self.repo_root)
        if root.exists() and not root.is_dir():
            raise BuildError(
                f"'BUILD_ROOT' exists but is not a directory: '{root}'. Choose a separate empty directory for BUILD_ROOT."
            )
        if not root.is_dir():
            return
        if not os.access(root, os.R_OK | os.X_OK):
            raise BuildError(
                f"'BUILD_ROOT' cannot be inspected safely by the current user: '{root}'. Check read and traversal permissions."
            )
        try:
            occupied = any(root.iterdir())
        except OSError as error:
            raise BuildError(f"Unable to inspect existing 'BUILD_ROOT' '{root}'.") from error
        if not occupied:
            return
        if build_root_marker_matches(root / BUILD_ROOT_MARKER_NAME, root):
            return
        if legacy_build_root_marker(root / BUILD_ROOT_MARKER_NAME):
            if not quiet:
                self.logger.notice(
                    f"Upgrading the old build marker in '{root}' to record the folder's location. "
                    "This lets cleanup verify which folder belongs to this build."
                )
            return
        if build_root_is_adoptable(root):
            if not quiet:
                self.logger.notice(
                    f"An interrupted build left only empty build directories in '{root}'. "
                    "The builder will reuse them."
                )
            return
        raise BuildError(
            f"'BUILD_ROOT' '{root}' already contains data and lacks a valid path-bound "
            "FFmpeg build-root marker. Choose an empty directory for BUILD_ROOT to protect the existing files."
        )

    def initialize_build_root(self, context: BuildContext | None = None) -> None:
        root = self.build_root
        packages = root / "packages"
        workspace = root / "workspace"
        log_file = root / "build.log"
        self.validate_build_root()

        # The build root is created empty first and nothing is put inside it
        # until its marker exists: an interrupt here leaves an empty directory
        # the next run accepts, rather than a populated unmarked one that
        # neither --build nor --cleanup would touch again.
        if not root.is_dir():
            try:
                root.mkdir(parents=True)
            except OSError as error:
                raise BuildError(f"Unable to create the build root '{root}'.") from error

        # Deliberately no `sudo mkdir`/`sudo chown` fallback. Escalating here
        # would let a build root the invoking user does not own be taken over,
        # marked as ours, and so become a legitimate --cleanup target. The
        # marker means "this project created it", not "this project annexed it".
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise BuildError(
                f"Build root '{root}' is not writable by the current user. Choose a different "
                "'BUILD_ROOT' or grant ownership yourself; this script will not take it with "
                "'sudo'."
            )

        self._lock = DirectoryLock(root)
        contended = not self._lock.acquire()
        if contended:
            # Avoid stopping a build for a request that cannot use its workspace.
            # The authoritative check and any migration still run under the lock.
            if context is None or not (root / BUILD_CONTEXT_NAME).is_file():
                raise BuildError(
                    f"Another process is initializing '{root}'. Wait for it to finish."
                )
            self.ensure_build_context(context, check_only=True)
            if not take_over_build_lock(self._lock, self.logger):
                raise BuildError(
                    f"Another process is already using build root '{root}'. Wait for that process to finish before retrying."
                )

        self._lock.assert_current()
        if contended and context is not None:
            self.ensure_build_context(context, check_only=True)
        # Repeated under the lock against a concurrent change; the first call
        # already gave any warning.
        self.validate_build_root(quiet=True)
        for managed in (
            packages,
            workspace,
            log_file,
            root / BUILD_ROOT_MARKER_NAME,
            root / BUILD_CONTEXT_NAME,
        ):
            if managed.is_symlink():
                raise BuildError(
                    f"Refusing symlink at managed build path '{managed}'. Choose an empty BUILD_ROOT without linked files."
                )

        for directory in (packages, workspace):
            if directory.exists() and not directory.is_dir():
                raise BuildError(
                    f"The build needs a directory at '{directory}'. Move the conflicting file and retry."
                )
        if log_file.exists() and not log_file.is_file():
            raise BuildError(
                f"Build log path is not a regular file: '{log_file}'. Move the conflicting entry before retrying."
            )
        marker = root / BUILD_ROOT_MARKER_NAME
        if marker.exists() and not marker.is_file():
            raise BuildError(
                f"Build-root marker is not a regular file: '{marker}'. Choose an empty BUILD_ROOT."
            )
        for managed in (log_file, marker, root / BUILD_CONTEXT_NAME):
            if managed.exists() and not is_exclusive_regular_file(managed):
                raise BuildError(
                    f"Refusing multiply-linked managed file '{managed}'. Choose an empty BUILD_ROOT to avoid modifying shared files."
                )

        write_build_root_marker(root)
        packages.mkdir(parents=True, exist_ok=True)
        workspace.mkdir(parents=True, exist_ok=True)
        log_file.touch(exist_ok=True)

    def configure_toolchain(self, context: BuildContext) -> None:
        environment = context.env
        if context.compiler == "gcc":
            environment["CC"], environment["CXX"] = "gcc", "g++"
        else:
            environment["CC"], environment["CXX"] = "clang", "clang++"
        environment["MAKEFLAGS"] = f"-j{context.build_threads}"
        environment["ACLOCAL_PATH"] = ":".join(
            [
                f"{context.workspace}/share/aclocal",
                "/usr/local/share/aclocal",
                "/usr/share/aclocal",
            ]
        )

    def source_compiler_flags(self, context: BuildContext) -> None:
        cflags = f"-O2 -pipe -march={march(context.cpu_target)} -fPIC"
        workspace = context.workspace
        context.env.update(
            {
                "CFLAGS": cflags,
                "CXXFLAGS": cflags,
                "CPPFLAGS": f"-I{workspace}/include",
                "LDFLAGS": (
                    f"-L{workspace}/lib64 -L{workspace}/lib "
                    "-Wl,-O1,--as-needed,-z,relro,-z,now -pthread"
                ),
            }
        )

    # -- build context ---------------------------------------------------

    def current_build_context(self, context: BuildContext) -> str:
        environment = context.env
        cuda_mode = setting_value("CUDA_ARCH_MODE")
        return render_build_context(
            {
                "script_version": SCRIPT_VERSION,
                "compiler": context.compiler,
                "gpl_and_non_free": "true" if context.nonfree_and_gpl else "false",
                "rust_toolchain": "latest-stable",
                "cargo_c": "latest-stable",
                "cflags": environment.get("CFLAGS", ""),
                "cxxflags": environment.get("CXXFLAGS", ""),
                "cppflags": environment.get("CPPFLAGS", ""),
                "ldflags": environment.get("LDFLAGS", ""),
                "cuda_arch_mode": cuda_mode,
                "cuda_architectures": (
                    setting_value("CUDA_ARCHITECTURES") if cuda_mode == "custom" else ""
                ),
                "source_date_epoch": os.environ.get("SOURCE_DATE_EPOCH", ""),
                "cpu_target": context.cpu_target,
                # Native code runs only on CPUs like the one that built it, so the
                # record names that CPU; a portable target's code does not depend
                # on it, and such a workspace may move between machines.
                "native_cpu": context.host_cpu.identity if context.cpu_target == "native" else "",
            },
            context.selection.states(),
        )

    def ensure_build_context(self, context: BuildContext, *, check_only: bool = False) -> None:
        context_file = context.cwd / BUILD_CONTEXT_NAME
        if context_file.is_symlink():
            raise BuildError(
                f"Refusing symlink build-context file '{context_file}'. Use the original workspace or choose a new BUILD_ROOT."
            )
        if context_file.exists():
            if not context_file.is_file():
                raise BuildError(
                    f"Build-context path is not a regular file: '{context_file}'. Check the original settings record or choose a new BUILD_ROOT."
                )
            if not is_exclusive_regular_file(context_file):
                raise BuildError(
                    f"Refusing multiply-linked build-context file '{context_file}'. Choose an empty BUILD_ROOT to avoid modifying shared files."
                )

        current = self.current_build_context(context)
        if not context_file.is_file():
            if check_only:
                raise BuildError(
                    f"The running build has no settings record at '{context_file}'. Wait for initialization to finish before retrying."
                )
            try:
                has_build_state = any(context.workspace.iterdir()) or any(
                    entry.name.endswith((".done", ".pin"))
                    or entry.name in (INSTALL_RECEIPT_NAME, CONFIGURE_RECEIPT_NAME)
                    or entry.name.startswith(STAGING_PREFIX)
                    for entry in context.packages.iterdir()
                )
            except OSError as error:
                raise BuildError(
                    f"Unable to check the workspace for existing build state: {error}"
                ) from error
            if has_build_state:
                raise BuildError(
                    "This workspace contains build state but has no build-context record. "
                    f"Run '{CLEANUP_COMMAND}' before rebuilding."
                )
            self._publish_context(context_file, current)
            return

        previous = context_file.read_text(encoding="utf-8", errors="replace")
        if previous == current:
            return

        try:
            added_packages = migratable_added_packages(previous, current, SCRIPT_VERSION)
        except ContextMismatch:
            changes = summarize_build_context_changes(previous, current)
            # Every recorded line is compared, so an empty summary means the
            # records differ in a way this cannot attribute. Say that rather
            # than blaming settings the reader may not have touched.
            if not changes:
                raise BuildError(
                    "This workspace's build-context record differs from the current one in a "
                    "way that cannot be attributed to a specific setting. Run "
                    f"'{CLEANUP_COMMAND}' before rebuilding."
                ) from None
            listed = "\n".join(f" - {change}" for change in changes)
            raise BuildError(
                f"This workspace was built with different settings:\n{listed}\n"
                f"Run '{CLEANUP_COMMAND}' before rebuilding."
            ) from None

        if not check_only:
            self._adopt_context(context, context_file, current, previous, added_packages)

    def _publish_context(self, context_file: Path, payload: str) -> None:
        publish_atomically(context_file, payload)

    def _adopt_context(
        self,
        context: BuildContext,
        context_file: Path,
        current: str,
        previous: str,
        added_packages: list[str],
    ) -> None:
        """Upgrade the record and, when the registry grew, relink FFmpeg.

        A newly enabled package contributes a `--enable-*` option that FFmpeg
        only picks up by configuring again; without this the workspace would
        build the new dependency and link an FFmpeg that ignores it.
        """
        previous_fields = parse_build_context(previous)
        previous_version = previous_fields.get("script_version")
        # These releases share the same build inputs. FFmpeg checks the actual nvcc flags.
        version_changed = (
            previous_version != SCRIPT_VERSION and previous_version not in REUSABLE_FFMPEG_VERSIONS
        )
        reconfigure = version_changed or not RETIRED_PACKAGE_FIELDS.isdisjoint(previous_fields)
        if any(
            previous_fields.get(field) != "latest-stable" for field in ("rust_toolchain", "cargo_c")
        ):
            # Migrate only the Rust-built component when adopting dynamic tools.
            # Native C/C++ dependencies remain reusable with identical flags.
            context.invalidate("rav1e")
            reconfigure = True
        for package_name in added_packages:
            if context.package_enabled(package_name):
                reconfigure = True
        if "cpu_target" not in previous_fields:
            # rav1e's Rust code is now compiled for the CPU target too; every
            # C/C++ dependency already was, through `-march=native`.
            if context.marker_path("rav1e").is_file():
                context.invalidate("rav1e")
                self.logger.notice("rav1e will be rebuilt so its Rust code is tuned for this CPU.")
            reconfigure = True

        # Invalidate before publishing: an interruption between these writes
        # must never leave a new context paired with an old, reusable marker.
        if (
            reconfigure
            and context.package_enabled("ffmpeg")
            and context.marker_path("ffmpeg").is_file()
        ):
            try:
                context.invalidate("ffmpeg")
            except OSError as error:
                raise BuildError(
                    "Unable to clear the FFmpeg build marker for a reconfigure."
                ) from error

        self._publish_context(context_file, current)
        self.logger.notice("Adopted this workspace. Compatible dependencies can be reused.")
        self.logger.debug(f"Updated the saved build settings in '{context_file}'.")
        if added_packages:
            self.logger.info(
                "Packages added since the previous build: " + ", ".join(added_packages)
            )
        if reconfigure and context.package_enabled("ffmpeg"):
            self.logger.notice(
                "The build requirements have changed. The builder will reconfigure and relink FFmpeg."
            )

    # -- actions ---------------------------------------------------------

    def _cache_folders(self) -> list[Path]:
        """Find outermost checkout caches that can be swept without removing a build root."""
        repository = canonicalize(self.repo_root)
        selected = canonicalize(self.build_root)
        protected = {selected, *selected.parents}
        candidates: list[Path] = []

        unknown_subtree = False

        def keep_unreadable(error: OSError) -> None:
            nonlocal unknown_subtree
            # An unreadable subtree could contain a marked workspace.
            if error.filename is None:
                unknown_subtree = True
                return
            path = Path(error.filename)
            self.logger.warn(
                f"Skipped cache cleanup under '{path}' ({error}). Check read and traversal permissions."
            )
            protected.add(path)
            protected.update(path.parents)

        try:
            device = repository.stat().st_dev
        except OSError as error:
            self.logger.warn(
                f"Could not inspect '{repository}' ({error}). Kept all caches. Check access to the checkout."
            )
            return []
        for directory, subdirectories, files in os.walk(repository, onerror=keep_unreadable):
            path = Path(directory)
            try:
                same_device = path.stat().st_dev == device
            except OSError as error:
                self.logger.warn(
                    f"Could not check the filesystem for '{path}' ({error}). Leaving that directory untouched."
                )
                same_device = False
            if (
                not same_device
                or path == selected
                or path.name == ".git"
                or BUILD_ROOT_MARKER_NAME in files
                or BUILD_ROOT_MARKER_NAME in subdirectories
            ):
                protected.add(path)
                protected.update(path.parents)
                subdirectories.clear()
                continue
            if path.name == "__pycache__" or (
                path.parent == repository
                and (path.name in LEFTOVER_ARTIFACT_NAMES or path.name.endswith(".egg-info"))
            ):
                candidates.append(path)

        if unknown_subtree:
            self.logger.warn(
                "Could not identify an unreadable directory. Keeping all checkout caches."
            )
            return []
        # The walk visits parents first. Removing a cache also removes its nested caches.
        targets: set[Path] = set()
        for path in candidates:
            if path not in protected and targets.isdisjoint(path.parents):
                targets.add(path)
        return sorted(targets)

    def _old_roots(self) -> list[Path]:
        repository = canonicalize(self.repo_root)
        selected = canonicalize(self.build_root)
        candidates = (repository / name for name in LEGACY_BUILD_ROOT_NAMES)
        return [
            path
            for path in candidates
            if not selected.is_relative_to(path) and _legacy_root_is_ours(path)
        ]

    def _keeps_caches(self) -> bool:
        """Whether `BYPASS_CACHE_DELETE`, from the environment or `.env`, keeps them."""
        value = os.environ.get(BYPASS_CACHE_DELETE, "")
        keep = parse_switch(value)
        if keep is None:
            self.logger.warn(
                f"Ignoring {BYPASS_CACHE_DELETE}='{value}': expected true or false. "
                "Deleting the cache folders."
            )
            return False
        if keep:
            self.logger.debug(
                f"Keeping build tool caches because {BYPASS_CACHE_DELETE} is enabled."
            )
        return keep

    def _sweep_caches(self) -> None:
        """Delete the checkout's cache folders without asking.

        They are configure output, bytecode, tool caches and packaging metadata
        that are recreated on demand; the scan never enters a build root, so no
        downloaded or compiled project is touched. A folder that cannot be
        removed, such as a root-owned `__pycache__`, is reported and kept:
        tidying up must not fail a finished build.
        """
        repository = canonicalize(self.repo_root)
        caches = self._cache_folders()
        if not caches or self._keeps_caches():
            return
        size = _combined_size(caches)
        deleted = 0
        for cache in caches:
            try:
                safe_remove_tree(cache, repository)
            except BuildError as error:
                self.logger.warn(f"Leaving the cache folder '{cache}' in place: {error}")
                continue
            self.logger.debug(f"Deleted temporary cache directory '{cache}'.")
            deleted += 1
        if deleted:
            freed = f" ({format_size(size)})" if size is not None and deleted == len(caches) else ""
            self.logger.info(f"Deleted {_counted(deleted, 'cache folder')}{freed}.")

    def _remove_old_roots(self, targets: list[Path]) -> None:
        repository = canonicalize(self.repo_root)
        for target in targets:
            if not target.is_dir():
                continue
            # A legacy root may be another build's BUILD_ROOT. Remove it only
            # under its lock, and only if it is still ours.
            with DirectoryLock(target) as lock:
                if not lock.acquire():
                    self.logger.warn(f"Leaving '{target}' in place: another build is using it.")
                    continue
                lock.assert_current()
                if not _legacy_root_is_ours(target):
                    continue
                safe_remove_tree(target, repository, last_entry=BUILD_ROOT_MARKER_NAME)
            self.logger.info(f"Deleted the old build folder '{target}'.")

    def cleanup(self) -> None:
        root = self.build_root
        resolved = canonicalize(root)
        repository = canonicalize(self.repo_root)
        assert_safe_build_root(resolved, repository)
        self._sweep_caches()
        if not root.exists():
            self.logger.info(f"There is no build folder to delete at '{root}'.")
            self._clean_leftovers_only()
            return

        # A build already holds this directory lock through all stages. Opening
        # another descriptor here would contend with our own lock on success.
        lock = self._lock if self._lock is not None and self._lock.held else DirectoryLock(resolved)
        owns_lock = lock is not self._lock
        if not lock.acquire():
            raise BuildError(
                f"Another process is already using build root '{resolved}'. Wait for it to finish before running cleanup."
            )
        try:
            lock.assert_current()
            # Verify ownership while holding the directory lock.
            if build_root_marker_matches(resolved / BUILD_ROOT_MARKER_NAME, resolved):
                pass
            elif resolved == repository / "build" and legacy_build_root_marker(
                resolved / BUILD_ROOT_MARKER_NAME
            ):
                self.logger.notice(f"Found an older build marker in '{resolved}'.")
            elif build_root_is_adoptable(resolved):
                self.logger.notice(
                    f"An interrupted build left only empty build directories in '{resolved}'. "
                    "They can be removed during cleanup."
                )
            else:
                raise BuildError(
                    f"Refusing to clean a build root without a valid path-bound marker: '{resolved}'. Check that BUILD_ROOT points to the original build folder. Its contents were kept."
                )

            if not sys.stdin.isatty():
                self.logger.notice(
                    f"Cleanup needs confirmation in a terminal. Kept the build files in '{resolved}'."
                )
                return
            old_roots = self._old_roots()
            self.logger.banner("Review cleanup")
            self.logger.info(cleanup_summary(resolved, old_roots))
            if not self._confirm_deletion():
                return
            try:
                lock.assert_current()
                # The marker goes last: a root interrupted mid-removal keeps
                # it, so the next --build or --cleanup still recognizes it.
                remove_tree_one_filesystem(resolved, last_entry=BUILD_ROOT_MARKER_NAME)
            except OSError as error:
                raise BuildError(
                    f"Failed to remove build root '{resolved}'. Some files may already be gone. Correct the filesystem error before retrying cleanup."
                ) from error
            lock.release()
            self.logger.log_file = None
            self.runner.log_file = None
            self.logger.info(f"Deleted the build folder '{resolved}'.")
            self._remove_old_roots(old_roots)
        finally:
            if owns_lock:
                lock.release()

    def _clean_leftovers_only(self) -> None:
        """Offer to delete old build folders when there is no build root to remove."""
        leftovers = self._old_roots()
        if not leftovers:
            return
        if not sys.stdin.isatty():
            self.logger.notice(
                "Cleanup needs confirmation in a terminal. The old build folders were kept. "
                f"Run '{CLEANUP_COMMAND}' in a terminal to review them."
            )
            return
        self.logger.banner("Review cleanup")
        self.logger.info(cleanup_summary(None, leftovers))
        if self._confirm_deletion():
            self._remove_old_roots(leftovers)

    def _confirm_deletion(self) -> bool:
        """Ask until the answer is yes or no; no answer at all deletes nothing."""
        while True:
            try:
                choice = self.logger.prompt("Permanently delete all listed folders? (yes/no) ")
            except EOFError:
                print()
                self.logger.notice("No cleanup response received. Build folders were kept.")
                return False
            if choice.strip().lower() in ("y", "yes"):
                return True
            if choice.strip().lower() in ("n", "no"):
                self.logger.info("Build folders were kept.")
                return False
            self.logger.warn("Enter yes to delete the listed folders or no to keep them.")

    def report_dotenv(self, context: BuildContext) -> None:
        rows = []
        for name, value in self.dotenv_values.items():
            note = ""
            if name == "BUILD_ROOT":
                # The menu returns an absolute path even when the user left it alone.
                if canonicalize(self.invocation_dir / value) != context.cwd:
                    note = "overridden, see the build root below"
            elif name == "FFMPEG_SOURCE":
                if context.ffmpeg_source != value:
                    note = f"using {context.ffmpeg_source} for this build"
            elif name == "CUDA_ARCHITECTURES" and os.environ.get("CUDA_ARCH_MODE") != "custom":
                note = (
                    "ignored, all toolkit targets selected"
                    if os.environ.get("CUDA_ARCH_MODE") == "all"
                    else "ignored, native mode detects installed GPUs"
                )
            elif name == "FORCE_COLOR" and os.environ.get("NO_COLOR"):
                note = "disabled by NO_COLOR"
            elif os.environ.get(name) != value:
                if name in ("CUDA_INSTALL", "CUDA_ARCH_MODE", "CUDA_ARCHITECTURES"):
                    note = f"using {setting_value(name)} for this build"
                else:
                    note = "overridden by the shell"
            rows.append((name, value, note))
        if rows:
            self.logger.dotenv_settings(rows)

    @track_build_workers()
    def run_build(self, context: BuildContext) -> None:
        self.logger.start_build()
        machine = os.uname().machine
        if machine != "x86_64":
            raise BuildError(f"This build currently supports 'x86_64' only; detected '{machine}'.")
        os.umask(0o022)
        self.configure_toolchain(context)
        # Before the context check: the record has to hold the flags the build
        # actually uses. A different CPU is caught by the record's native_cpu
        # identity, because `-march=native` reads the same on every machine.
        self.source_compiler_flags(context)
        self.initialize_build_root(context)
        self.ensure_build_context(context)
        # Last of the pure checks, so this is the first point where a password
        # is worth asking for. Everything above either validates the request or
        # writes inside a build root the user already owns.
        self.logger.info("Checking sudo access to install system packages and write to /usr/local.")
        self.runner.require_sudo()
        # After the context check, so a failing run's log survives the abort.
        context.log_file.write_text("", encoding="utf-8")
        self.logger.attach_log(context.log_file, workspace=context.workspace)
        self.runner.log_file = context.log_file

        self.report_dotenv(context)
        self.logger.banner("Build Configuration")
        self.logger.info(f"Build root: {context.cwd}")
        self.report_host(context)
        self.logger.info(f"Compiler family: {context.compiler}")
        selected = sum(context.selection.states().values())
        self.logger.info(f"Selected packages: {selected} of {len(registry.PACKAGE_NAMES)}")
        self.logger.info("Packages marked [SKIP] reuse an existing build.")
        if context.latest:
            self.logger.info(
                "Checking selected dependencies for updates because --latest is enabled."
            )
        if context.nonfree_and_gpl:
            self.logger.notice("GPL and non-free components are enabled.")

        setup = SystemSetup(context)
        with self.host_mutation_lock():
            setup.run()
        validate_package_selection(context)

        hardware = HardwareDetection(context, setup)
        hardware.run()
        with self.host_mutation_lock():
            hardware.install_cuda()

        from .stages.audio_libraries import install_audio_libraries
        from .stages.core_libraries import install_core_libraries
        from .stages.global_tools import install_global_tools
        from .stages.image_libraries import install_image_libraries
        from .stages.support_libraries import install_support_libraries
        from .stages.video_libraries import install_video_libraries

        install_global_tools(context)
        install_core_libraries(context)
        install_support_libraries(context)
        install_audio_libraries(context)
        install_video_libraries(context)
        install_image_libraries(context)
        try:
            FFmpegStage(context).run()
        except BuildError as error:
            if context.ffmpeg_source == "stable":
                setting = "the --ffmpeg-source option"
                if os.environ.get("FFMPEG_SOURCE") == "stable":
                    setting = "FFMPEG_SOURCE=stable and any --ffmpeg-source option"
                error.add_note(
                    f"To try the latest FFmpeg development commit, remove {setting} "
                    "and rerun your build."
                )
            raise

        report_success(context)
        if context.package_enabled("ffmpeg"):
            # Writes only the user's own files, so it needs no sudo; serialized
            # with the other host changes so two builds never edit the rc at once.
            with self.host_mutation_lock():
                apply_program_path(context, self.invocation_dir)
        self.finish()

    def finish(self) -> None:
        """Offer cleanup, then close the run whichever way the user answered."""
        self.cleanup()
        self.logger.farewell(REPOSITORY_URL)
        if self.context is not None:
            for message, command in self.context.closing_actions:
                self.logger.action(message, command)

    def host_mutation_lock(self) -> DirectoryLock:
        """Serialize the host-mutating sections across every run by this user.

        The build-root lock is per build root, so two builds with different
        roots both pass it and then collide on dpkg's own lock, where the
        failure surfaces only as a generic command error. The lock lives in the
        per-user runtime directory rather than /tmp, which is world-writable
        and would let anyone pre-create the path.
        """
        lock_dir = (
            canonicalize(
                os.environ.get("XDG_RUNTIME_DIR") or os.path.join(os.path.expanduser("~"), ".cache")
            )
            / "ffmpeg-build-script"
        )
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise BuildError(f"Unable to create the host-mutation lock in '{lock_dir}'.") from error
        lock = DirectoryLock(lock_dir)
        timeout = integer_setting("HOST_MUTATION_LOCK_TIMEOUT")
        if not lock.acquire(timeout=timeout):
            raise BuildError(
                f"Timed out waiting for the host-mutation lock after {timeout} seconds at '{lock_dir}'. Wait for other installers to finish or increase HOST_MUTATION_LOCK_TIMEOUT."
            )
        return lock

    # -- entry point -----------------------------------------------------

    def build_context(
        self, arguments: Arguments, settings: BuildSettings, selection: Selection
    ) -> BuildContext:
        # Everything checkable from the request alone is checked here, before
        # the context parses the environment and long before the first host
        # mutation, so an unsatisfiable build fails without a traceback and
        # without having installed packages or prompted for sudo.
        validate_build_settings(selection, self.debug_value, arguments.ffmpeg_source)
        cpu_target = arguments.cpu_target or settings.cpu_target
        host_cpu = read_cpu()
        required = target_isa_level(cpu_target)
        if cpu_target != "native" and isa_level_rank(required) > isa_level_rank(host_cpu.isa_level):
            # Configure tests, build tools and the installed-program checks all
            # execute what this build compiles, so it has to run here too.
            raise BuildError(
                f"This CPU supports up to {host_cpu.isa_level}; a '{cpu_target}' build cannot "
                "run its own configure tests and validation here."
            )
        host_memory = read_memory()
        jobs = plan_jobs(arguments.jobs, usable_threads(), cgroup_cpu_limit(), host_memory)
        context = BuildContext(
            repo_root=self.repo_root,
            invocation_dir=self.invocation_dir,
            build_root=self.build_root,
            logger=self.logger,
            runner=self.runner,
            selection=selection,
            compiler=arguments.compiler or settings.compiler,
            build_threads=jobs.jobs,
            cpu_target=cpu_target,
            host_cpu=host_cpu,
            latest=arguments.latest or settings.latest,
            ffmpeg_source=arguments.ffmpeg_source,
            nonfree_and_gpl=arguments.nonfree_and_gpl or settings.enable_gpl_and_non_free,
            script_version=SCRIPT_VERSION,
            set_path=arguments.set_path,
        )
        context.host_memory = host_memory
        context.jobs_reason = jobs.reason
        if context.nonfree_and_gpl:
            context.configure_options.extend(["--enable-gpl", "--enable-nonfree"])
        self.context = context
        return context

    def report_host(self, context: BuildContext) -> None:
        cpu = context.host_cpu
        self.logger.info(
            f"CPU: {cpu.model_name} ({usable_threads()} usable threads, {cpu.isa_level})."
        )
        if context.cpu_target == "native":
            self.logger.info("CPU target: native (tuned for this CPU; may not run on other CPUs).")
        elif context.cpu_target == "generic":
            self.logger.info("CPU target: generic (runs on any x86-64 CPU).")
        else:
            self.logger.info(
                f"CPU target: {context.cpu_target} (runs on any CPU that implements "
                f"{context.cpu_target})."
            )
        memory = context.host_memory
        if memory is None:
            self.logger.warn(
                "Cannot determine available memory from '/proc/meminfo'. Use --jobs to limit parallel builds if memory is tight."
            )
        else:
            limit = (
                f", cgroup limit {format_gib(memory.cgroup_limit)}"
                if memory.cgroup_limit is not None
                else ""
            )
            self.logger.info(
                f"Memory: {format_gib(memory.available)} available of "
                f"{format_gib(memory.total)}{limit}."
            )
        self.logger.info(f"Parallel jobs: {context.build_threads} ({context.jobs_reason}).")

    def run(self) -> int:
        metadata = metadata_response(self.argv, color_enabled(sys.stdout))
        if metadata is not None:
            sys.stdout.write(metadata)
            return 0

        # Checked here, not inside run_build: --cleanup is dispatched without
        # ever reaching it, and it is the one destructive action in the project.
        if os.geteuid() == 0:
            self.logger.error(
                f"Run '{SCRIPT_NAME}' as a normal user; it invokes 'sudo' only for system changes."
            )
            return 1

        arguments = parse_arguments(self.argv)
        if arguments.build or arguments.menu:
            self.logger.start_build()
        settings = BuildSettings()
        selection = Selection()
        # Reopening the editor resumes its saved choices. Normal builds still
        # require --config, preserving their existing all-packages default.
        if arguments.menu and arguments.config_path is None:
            menu_config = self.invocation_dir / "custom.toml"
            if menu_config.exists() or menu_config.is_symlink():
                arguments.config_path = str(menu_config)
        if arguments.config_path is not None:
            config_file = resolve_config_path(arguments.config_path, self.invocation_dir)
            loaded = load_config(config_file, self.logger)
            settings, selection = loaded.settings, loaded.selection

        self.resolve_build_root()

        if arguments.cleanup:
            self.cleanup()
            return 0
        if arguments.menu:
            return self.run_menu(arguments, settings, selection)
        if not arguments.build:
            sys.stdout.write(usage_text(color_enabled(sys.stdout)))
            return 0

        context = self.build_context(arguments, settings, selection)
        self.run_build(context)
        return 0

    def run_menu(self, arguments: Arguments, settings: BuildSettings, selection: Selection) -> int:
        """Edit the selection, then build exactly what was saved.

        The build reads the saved file back through the normal configuration
        path rather than using the in-memory state, so the run that happens is
        the one the file on disk describes.
        """
        from .menu import run_menu
        from .menu.model import LaunchSettings

        # Validate immutable environment inputs before an editing session can
        # save files. Selection requirements remain editable inside the menu.
        validate_build_settings(Selection(), self.debug_value, arguments.ffmpeg_source)

        states = selection.states() if selection.has_config else None
        default_path = (
            selection.config_file
            if selection.config_file is not None
            else self.invocation_dir / "custom.toml"
        )
        try:
            settings.compiler = arguments.compiler or settings.compiler
            settings.cpu_target = arguments.cpu_target or settings.cpu_target
            settings.latest = settings.latest or arguments.latest
            settings.enable_gpl_and_non_free = (
                settings.enable_gpl_and_non_free or arguments.nonfree_and_gpl
            )
            launch = LaunchSettings(
                jobs=str(arguments.jobs) if arguments.jobs else "",
                build_root=str(self.build_root),
                cuda_install=setting_value("CUDA_INSTALL"),
                cuda_arch_mode=setting_value("CUDA_ARCH_MODE"),
                cuda_architectures=setting_value("CUDA_ARCHITECTURES"),
            )
            result = run_menu(states, settings, default_path, launch)
        except RuntimeError as error:
            raise UsageError(str(error)) from error
        if not result.start_build or result.saved_path is None:
            return 0

        self.logger.start_build()
        loaded = load_config(result.saved_path, self.logger)
        result.launch.validate()
        arguments.compiler = None
        arguments.cpu_target = None
        arguments.jobs = int(result.launch.jobs) if result.launch.jobs else None
        # The editor's final choices supersede the CLI values it was seeded with.
        arguments.latest = False
        arguments.nonfree_and_gpl = False
        os.environ.update(
            {
                "BUILD_ROOT": (
                    str(Path(result.launch.build_root).expanduser())
                    if result.launch.build_root
                    else ""
                ),
                "CUDA_INSTALL": result.launch.cuda_install,
                "CUDA_ARCH_MODE": result.launch.cuda_arch_mode,
                "CUDA_ARCHITECTURES": result.launch.cuda_architectures,
            }
        )
        self.resolve_build_root()
        context = self.build_context(arguments, loaded.settings, loaded.selection)
        self.run_build(context)
        return 0

    def teardown(self) -> None:
        self.runner.stop_sudo_keepalive()
        try:
            if self.context is not None:
                self.context.remove_registered_temporary_paths()
        finally:
            if self._lock is not None:
                self._lock.release()
                self._lock = None


def _install_signal_handlers() -> None:
    def handler(signal_number: int, _frame: FrameType | None) -> None:
        name = signal.Signals(signal_number).name.removeprefix("SIG")
        raise SignalStop(name, {"HUP": 129, "INT": 130, "TERM": 143}.get(name, 1))

    for signal_name in ("SIGHUP", "SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, signal_name), handler)


def main(argv: list[str], *, startup: tuple[dict[str, str], list[str]] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    # Before the orchestrator exists: it captures the environment its commands
    # inherit and reads FFMPEG_BUILD_DEBUG, and BUILD_ROOT and the timeouts are
    # read from os.environ.
    try:
        dotenv_values, warnings = startup if startup is not None else read_build_settings(repo_root)
    except UsageError as error:
        logger = Logger()
        if build_requested(argv):
            logger.start_build()
        logger.error(str(error))
        return 1
    for name, value in dotenv_values.items():
        os.environ.setdefault(name, value)
    try:
        orchestrator = Orchestrator(repo_root, argv)
    except OSError as error:
        Logger().error(
            f"Cannot open the current working directory ({error}). Switch to an accessible directory and retry."
        )
        return 1
    if build_requested(argv):
        orchestrator.logger.start_build(already_shown=startup is not None)
    orchestrator.dotenv_values = dotenv_values
    for warning in warnings:
        orchestrator.logger.warn(warning)
    _install_signal_handlers()
    try:
        return orchestrator.run()
    except SignalStop as stop:
        orchestrator.logger.warn(
            f"Received '{stop.name}'; stopping after preserving build files in "
            f"'{orchestrator.build_root}'."
        )
        for note in getattr(stop, "__notes__", ()):
            orchestrator.logger.warn(note)
        return stop.exit_code
    except UsageError as error:
        orchestrator.logger.error(str(error))
        return 1
    except (BuildError, OSError, ValueError, ImportError) as error:
        _report_failure(orchestrator, error)
        if isinstance(error, (ValueError, ImportError)) and orchestrator.logger.debug_enabled:
            raise
        return 1
    finally:
        orchestrator.teardown()


def _report_failure(orchestrator: Orchestrator, error: Exception) -> None:
    """Report a fatal failure as one record.

    The location and the bug-report pointer belong under the message rather
    than arriving as three separately tagged lines that read like three
    separate failures.
    """
    from .runtime.errors import ISSUE_TRACKER_URL

    context = orchestrator.context
    in_progress = context.package_in_progress if context is not None else ""
    detail = failure_details(error)
    if isinstance(error, (ValueError, ImportError)):
        detail[0] = f"Unexpected {type(error).__name__}: {detail[0]}"
        if not orchestrator.logger.debug_enabled:
            detail.append(
                "Retry with FFMPEG_BUILD_DEBUG=ON to include the Python traceback in the terminal."
            )
    traceback = error.__traceback__
    frames = []
    while traceback is not None:
        frames.append(traceback)
        traceback = traceback.tb_next
    if frames:
        raise_frame = frames[-1]
        origin = f"{Path(raise_frame.tb_frame.f_code.co_filename).name}:{raise_frame.tb_lineno}"
        if len(frames) > 1:
            caller = frames[-2]
            caller_name = Path(caller.tb_frame.f_code.co_filename).name
            detail.append(f"Raised from: {caller_name}:{caller.tb_lineno} (check at {origin})")
        else:
            detail.append(f"Raised from: {origin}")
    logger = orchestrator.logger
    if logger.log_file is not None and not logger.log_incomplete and logger.log_file.is_file():
        detail.append(f"Build log: {logger.log_file}")
    elif context is not None and logger.log_file is None:
        detail.append(
            "No log was started for this run. Any existing build log is from an earlier run."
        )
    detail.append(
        f"If the problem persists, include the error and relevant log lines. Report a bug: {ISSUE_TRACKER_URL}"
    )

    print(file=sys.stderr)
    if context is not None and in_progress:
        logger.package_failed(in_progress, context.package_version, detail[0], detail[1:])
    else:
        orchestrator.logger.error("\n".join(detail))
    if context is not None and (
        context.packages_built or context.packages_already_built or in_progress
    ):
        orchestrator.logger.summary(
            built=max(0, context.packages_built - int(bool(in_progress))),
            reused=context.packages_already_built,
            failed=int(bool(in_progress)),
            elapsed=format_duration(orchestrator.logger.elapsed_seconds),
        )
    print(file=sys.stderr)
    notify_failure(str(error))
