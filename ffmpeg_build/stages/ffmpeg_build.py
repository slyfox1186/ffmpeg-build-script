"""Configure, compile, install, and validate FFmpeg.

The install is staged into a `DESTDIR` tree and fully validated there before
`sudo make install` touches `/usr/local`, and the three programs already
installed are copied aside first so a failed promotion is recoverable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from ..registry import PACKAGES, Gate
from ..runtime.context import BuildContext
from ..runtime.download import archive_output_directory
from ..runtime.errors import BuildError
from ..runtime.exec import (
    Runner,
    base_environment,
    command_status,
    defer_cancellation,
    probe_detail,
)
from ..runtime.host import march
from ..runtime.logging import Logger, format_duration
from ..runtime.paths import DirectoryLock, safe_remove_tree
from ..runtime.settings import integer_setting
from ..runtime.state import publish_atomically, read_marker_version
from ..runtime.versions import DEFAULT_VERSION_PATTERN, is_full_commit

FFMPEG_GIT = "https://github.com/FFmpeg/FFmpeg.git"
_VERSION_LINE = re.compile(
    r"^(?P<tool>\w+) version (?:n(?=[0-9]))?"
    r"(?P<version>[0-9]+(?:\.[0-9]+){1,3}|git-(?:[0-9a-f]{40}|[0-9a-f]{64}))(?=\s|$)"
)
# Both listings print the same flags in their legend, with "=" in the name column.
_CODEC_ROW = re.compile(r"^ [VASDT?][A-Z.]{5} [^\s=]+(?:\s|$)")
# FFmpeg 8.0 and later print two filter flags (timeline, slice threading);
# 7.1 added a third for command support. Legend lines start with two spaces.
_FILTER_ROW = re.compile(r"^ [.TSC]{2,3} ")
# Beside the FFmpeg marker: what this workspace's last promotion installed,
# and the exact configure arguments that build was made with.
INSTALL_RECEIPT_NAME = "ffmpeg.installed"
CONFIGURE_RECEIPT_NAME = "ffmpeg.configured"
STAGING_PREFIX = ".ffmpeg-install-"
INSTALL_PREFIX = Path("/usr/local")
INSTALLED_PROGRAMS = ("ffmpeg", "ffprobe", "ffplay")
# Under the install prefix: the programs a promotion replaced, kept until the
# new install passes its checks. Its presence tells every build root and user
# that an install was never committed or restored, and the next one waits.
BACKUP_DIRECTORY = "share/ffmpeg-build-script/previous-install"


@contextmanager
def install_prefix_lock(install_prefix: Path | None = None) -> Iterator[None]:
    """Hold the lock on the install prefix that every build root and user shares.

    Taken for every read of the installed programs as well as for the install,
    so no check sees another build's half-installed tree.
    """
    install_prefix = install_prefix or INSTALL_PREFIX
    lock = DirectoryLock(install_prefix)
    timeout = integer_setting("HOST_MUTATION_LOCK_TIMEOUT")
    if not lock.acquire(timeout=timeout):
        raise BuildError(
            f"Timed out waiting for another build to finish installing into '{install_prefix}'."
        )
    with lock:
        yield


def ffmpeg_source_archive(version: str) -> tuple[str, str]:
    """The release archive's URL and cache file name."""
    name = f"ffmpeg-{version}.tar.xz"
    return f"https://ffmpeg.org/releases/{name}", name


def ffmpeg_marker(version: str) -> str:
    return version if version.startswith("git-") else f"n{version}"


# Each `ffbuild/common.mak` line exactly as releases before upstream commit
# 95799831978b carry it, mapped to that commit's replacement.
_RESOURCE_DIRECTORY_RACE_FIX = {
    rb"RUN_GZIP  = $(M)gzip -nc9 $(patsubst $(SRC_PATH)/%,$(SRC_LINK)/%,$<) >$@": (
        rb"RUN_GZIP  = $(M)mkdir -p $(dir $@) && gzip -nc9 "
        rb"$(patsubst $(SRC_PATH)/%,$(SRC_LINK)/%,$<) >$@"
    ),
    rb"RUN_MINIFY = $(M)sed 's!/\\*.*\\*/!!g' $< | tr '\n' ' ' | tr -s ' ' "
    rb"| sed 's/^ //; s/ $$//' > $@": (
        rb"RUN_MINIFY = $(M)mkdir -p $(dir $@) && sed 's!/\\*.*\\*/!!g' $< "
        rb"| tr '\n' ' ' | tr -s ' ' | sed 's/^ //; s/ $$//' > $@"
    ),
}


def fix_ffmpeg_resource_directory_race(context: BuildContext, source: Path) -> None:
    """Create each generated file's directory before the recipe writes into it.

    https://github.com/FFmpeg/FFmpeg/commit/95799831978b3cda47ce51722f8d8a980423e546
    The gzip and CSS-minify recipes redirect into `$@`, but only the objects
    built from their output depend on the directory rule. A parallel
    out-of-tree build can therefore write `fftools/resources/graph.html.gz`
    before `fftools/resources` exists and fail with "Directory nonexistent".
    Only a line that is exactly the unfixed text is replaced, so a release
    containing that commit, or rewriting these rules, is left untouched. Bytes
    keep every other line, and every line ending, exactly as released. Delete
    this once every release the builder can select contains the commit.
    """
    target = source / "ffbuild/common.mak"
    if not target.is_file():
        return
    lines = target.read_bytes().splitlines(keepends=True)
    changed = False
    for index, line in enumerate(lines):
        content = line.rstrip(b"\r\n")
        replacement = _RESOURCE_DIRECTORY_RACE_FIX.get(content)
        if replacement is not None:
            lines[index] = replacement + line[len(content) :]
            changed = True
    if not changed:
        return
    target.write_bytes(b"".join(lines))
    context.logger.info(
        "Applied upstream FFmpeg commit 9579983 "
        "(create generated-file directories before writing them)."
    )


def fix_ffmpeg_vulkan_portability(source: Path, logger: Logger) -> None:
    """Backport FFmpeg commit 8538c652 to releases using the removed Vulkan macro."""
    target = source / "libavutil/hwcontext_vulkan.c"
    if not target.is_file():
        return
    original = target.read_bytes()
    old = (
        b"\n    { VK_KHR_PORTABILITY_SUBSET_EXTENSION_NAME,               "
        b"FF_VK_EXT_PORTABILITY_SUBSET     },\n"
    )
    if old not in original:
        return
    new = (
        b"\n    /* Disabled in the registry and dropped from the headers, but existing\n"
        b"     * portability implementations still expose it and require it enabled */\n"
        b'    { "VK_KHR_portability_subset",                            '
        b"FF_VK_EXT_PORTABILITY_SUBSET     },\n"
    )
    target.write_bytes(original.replace(old, new, 1))
    logger.info("Applied upstream FFmpeg commit 8538c652 for Vulkan portability support.")


def render_configure_receipt(options: Sequence[str]) -> str:
    """One JSON string per line: exact for any option text, readable with `cat`."""
    return json.dumps(list(options), indent=1) + "\n"


def read_configure_receipt(path: Path) -> list[str] | None:
    """The recorded configure arguments, or None when absent or not a receipt."""
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, list) or not all(isinstance(option, str) for option in recorded):
        return None
    return [str(option) for option in recorded]


def describe_option_changes(recorded: Sequence[str], planned: Sequence[str]) -> str:
    previous, current = set(recorded), set(planned)
    changes = []
    added = [option for option in planned if option not in previous]
    if added:
        changes.append("adds " + ", ".join(f"'{option}'" for option in added))
    dropped = [option for option in recorded if option not in current]
    if dropped:
        changes.append("drops " + ", ".join(f"'{option}'" for option in dropped))
    return "; ".join(changes) or "reorders them"


def installed_program_digests(install_prefix: Path = INSTALL_PREFIX) -> str:
    """Identify the installed programs by content, one `name sha256` line each.

    A matching version does not mean a matching build: another workspace or a
    manual install can replace these programs with a different configuration.
    """
    lines: list[str] = []
    for program in INSTALLED_PROGRAMS:
        path = install_prefix / "bin" / program
        try:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise BuildError(f"Unable to read installed program '{path}': {error}") from error
        lines.append(f"{program} {digest}\n")
    return "".join(lines)


class ConfigureOptions:
    """An ordered list of FFmpeg configure options without exact duplicates.

    Order is preserved because configure applies options in order (a later
    `--enable-x`/`--disable-x` pair resolves to the last one). Only exact
    duplicates are dropped, so the recorded receipt stays comparable between
    runs that assemble the same options.
    """

    def __init__(self) -> None:
        self.options: list[str] = []
        self._seen: set[str] = set()

    def add(self, *options: str) -> None:
        for option in options:
            if option and option not in self._seen:
                self._seen.add(option)
                self.options.append(option)


def configure_pkg_config_requirement(configure_script: str, library: str) -> str | None:
    """The versioned pkg-config module a release's configure hard-requires.

    Floors move between releases (libplacebo went from 5.229.0 in 8.x to
    7.351.0 in 9.0), and `require_pkg_config` aborts configure when the host
    library is older, so the probe has to use the floor of the release actually
    being built. `check_pkg_config` forms carry their own fallback and are not
    floors.
    """
    name = re.escape(library)
    match = re.search(
        rf'^enabled {name}[ \t]+&&[ \t]*require_pkg_config {name} "([^"]*[<>=][^"]*)"',
        configure_script,
        re.MULTILINE,
    )
    return match.group(1) if match else None


def ffmpeg_installed_version(binary: Path = INSTALL_PREFIX / "bin/ffmpeg") -> str | None:
    if not os.access(binary, os.X_OK):
        return None
    completed = Runner(Logger(), base_environment()).capture(
        [str(binary), "-hide_banner", "-version"],
        timeout=20,
    )
    if completed.returncode != 0:
        return None
    match = _VERSION_LINE.match(completed.stdout.split("\n", 1)[0])
    return match.group("version") if match and match.group("tool") == "ffmpeg" else None


class FFmpegStage:
    def __init__(self, context: BuildContext) -> None:
        self.context = context
        self.logger = context.logger

    # -- configure-time feature selection --------------------------------

    def append_shader_options(self, detected: list[str], configure_help: str) -> None:
        """Select the Vulkan shader integration this FFmpeg release exposes.

        FFmpeg 9 replaced runtime libshaderc linking with build-time GLSL
        compilation, so the source release is inspected rather than guessed at
        from its version number.
        """
        context = self.context
        if "--glslc=" in configure_help:
            for compiler in ("glslangValidator", "glslang", "glslc"):
                compiler_path = context.runner.which(compiler)
                if compiler_path is None:
                    continue
                self._require(detected, f"--glslc={compiler_path}")
                # spirv_compiler is internal and is not exported in config.mak.
                # scale_vulkan depends on it, so this checks the usable
                # capability instead.
                context.required_symbols["CONFIG_SCALE_VULKAN_FILTER"] = (
                    "Vulkan scale filter (build-time shader compilation)"
                )
                self.logger.info(
                    f"Using '{compiler_path}' to compile Vulkan shaders at build time."
                )
                return
            raise BuildError(
                "Vulkan requires a build-time SPIR-V compiler, but neither glslangValidator, "
                "glslang nor glslc is available. Install the host 'glslang-tools' package and retry."
            )
        if "--enable-libshaderc" in configure_help:
            if context.package_enabled("libshaderc") and context.library_exists(
                "shaderc >= 2019.1"
            ):
                self._require(detected, "--enable-libshaderc")
            return
        if context.package_enabled("libshaderc"):
            raise BuildError(
                "The selected FFmpeg source exposes neither '--glslc' nor "
                "'--enable-libshaderc'; its Vulkan shader integration needs review."
            )

    def _require(self, target: list[str], *options: str) -> None:
        target.extend(options)
        self.context.record_required_config_symbols(options)

    def _meets_release_floor(self, key: str, option: str, configure_script: str) -> bool:
        """False, with a warning, when the host library is older than configure accepts."""
        library = option.removeprefix("--enable-").replace("-", "_")
        requirement = configure_pkg_config_requirement(configure_script, library)
        if requirement is None or self.context.library_exists(requirement):
            return True
        self.logger.warn(
            f"'{key}' is older than this FFmpeg release requires ('{requirement}'); omitting it."
        )
        return False

    def validate_required_features(self, config_file: Path) -> None:
        """Fail when configure silently dropped a requested feature."""
        if not config_file.is_file():
            raise BuildError(
                f"FFmpeg configuration file is missing: '{config_file}'. Check '{config_file.with_suffix('.log')}' for failed tests before rebuilding."
            )
        text = config_file.read_text(encoding="utf-8", errors="replace")
        present = set(text.splitlines())
        missing = [
            f"'{option}' ('{symbol}')"
            for symbol, option in self.context.required_symbols.items()
            if f"{symbol}=yes" not in present
        ]
        if missing:
            raise BuildError(
                f"FFmpeg configure did not retain requested feature(s): {' '.join(missing)}. Check '{config_file.with_suffix('.log')}' for failed dependency checks."
            )

    # -- installation validation -----------------------------------------

    def validate_installation(
        self,
        expected_version: str,
        require_ffplay: bool,
        install_prefix: Path = INSTALL_PREFIX,
        display_results: bool = True,
    ) -> None:
        context = self.context
        probes = Runner(self.logger, base_environment())
        binaries = ["ffmpeg", "ffprobe"] + (["ffplay"] if require_ffplay else [])
        for binary in binaries:
            binary_path = install_prefix / "bin" / binary
            if not os.access(binary_path, os.X_OK):
                raise BuildError(
                    f"FFmpeg installation is incomplete: '{binary_path}' is missing or not executable. Check the install output and executable permissions."
                )

        version_lines: list[str] = []
        for binary in binaries:
            binary_path = install_prefix / "bin" / binary
            command_display = f"{binary_path} -hide_banner -version"
            completed = probes.capture(
                [str(binary_path), "-hide_banner", "-version"],
                timeout=20,
            )
            output = (completed.stdout + completed.stderr).rstrip("\n")
            if context.log_file.is_file():
                with context.log_file.open("a", encoding="utf-8") as handle:
                    handle.write(f"$ {command_display}\n")
                    if output:
                        handle.write(f"{output}\n")
            if completed.returncode != 0:
                raise BuildError(
                    f"'{binary}' version check failed ({probe_detail(completed)}). "
                    f"Check '{command_display}' for missing runtime libraries or an incompatible binary."
                )
            version_line = output.split("\n", 1)[0]
            if not version_line:
                raise BuildError(
                    f"'{binary}' version check returned no output: '{command_display}'. Check that the installed file is a working FFmpeg program."
                )
            match = _VERSION_LINE.match(version_line)
            reported = match.group("version") if match and match.group("tool") == binary else None
            if reported != expected_version:
                raise BuildError(
                    f"'{binary}' reported version '{reported or 'unknown'}', "
                    f"expected '{expected_version}'. Check '{binary_path}' for a stale or mismatched installation."
                )
            version_lines.append(version_line)

        for capability in ("encoders", "decoders"):
            completed = probes.capture(
                [str(install_prefix / "bin/ffmpeg"), "-hide_banner", f"-{capability}"],
                timeout=20,
            )
            command = f"{install_prefix}/bin/ffmpeg -hide_banner -{capability}"
            if completed.returncode:
                raise BuildError(
                    f"Could not list FFmpeg {capability} ({probe_detail(completed)}). Check '{command}' and its runtime libraries."
                )
            if not any(_CODEC_ROW.match(line) for line in completed.stdout.splitlines()):
                raise BuildError(
                    f"Installed FFmpeg did not report any {capability}. Check '{command}' for codec entries and review the configure options."
                )

        if display_results:
            self.logger.banner(f"FFmpeg installation verified ({install_prefix}/bin)")
            for version_line in version_lines:
                self.logger.info(version_line)

    def backup_installed_programs(self, backup_dir: Path, install_prefix: Path) -> frozenset[str]:
        """Copy the installed programs aside before the prefix is touched; returns which existed.

        `sudo make install` overwrites them in place, so a failure part-way
        through — ENOSPC being the classic one — destroys a working
        installation. Only the programs are saved: restoring a working ffmpeg
        is the property that matters, and a half-written library tree is
        repaired by re-running the build. The copy lives under the prefix, not
        in a build root, so every build root and user sees an unrestored one.
        """
        existing = frozenset(
            program
            for program in INSTALLED_PROGRAMS
            if (install_prefix / "bin" / program).is_file()
            or (install_prefix / "bin" / program).is_symlink()
        )
        if not existing:
            return existing
        try:
            self.context.execute(["sudo", "-n", "mkdir", "-p", "--", str(backup_dir)])
            for program in INSTALLED_PROGRAMS:
                if program in existing:
                    source = install_prefix / "bin" / program
                    self.context.execute(
                        ["sudo", "-n", "cp", "-a", "--", str(source), str(backup_dir / program)]
                    )
        except BaseException:
            # Nothing has been replaced yet, so a partial copy must not stay
            # behind to read as an unrestored install.
            self.discard_backup(backup_dir)
            raise
        return existing

    def discard_backup(self, backup_dir: Path) -> None:
        try:
            self.context.execute(["sudo", "-n", "rm", "-rf", "--", str(backup_dir)])
        except BuildError as error:
            self.logger.warn(
                f"Could not remove '{backup_dir}' ({error}); the next install waits until it is "
                "deleted."
            )

    def restore_installed_programs(
        self, backup_dir: Path, install_prefix: Path, existing: frozenset[str]
    ) -> bool:
        """Put back the programs that existed and remove the ones this install added.

        Every program is attempted even when one fails, and cancellation waits
        until all have been: stopping halfway would leave a mix of releases.
        """
        restored = True
        with defer_cancellation() as deferred:
            for program in INSTALLED_PROGRAMS:
                target = install_prefix / "bin" / program
                if program in existing:
                    command = [
                        "sudo",
                        "-n",
                        "cp",
                        "-a",
                        "--remove-destination",
                        "--",
                        str(backup_dir / program),
                        str(target),
                    ]
                else:
                    command = ["sudo", "-n", "rm", "-f", "--", str(target)]
                try:
                    status = self.context.runner.run_logged(command)
                except (BuildError, OSError) as error:
                    self.logger.warn(f"Restoring '{target}' failed: {error}")
                    restored = False
                    continue
                if status == 0:
                    self.logger.notice(f"Restored the previous state of '{target}'.")
                else:
                    restored = False
                    self.logger.warn(
                        f"Could not restore '{target}' ({command_status(status)}). Check sudo access and write permissions before recovering the installation."
                    )
        if deferred:
            self.logger.warn(
                "Cancellation was held off until the previous programs were restored."
                if restored
                else "Cancellation was deferred while restoring the previous programs. Restoration was incomplete."
            )
        return restored

    def promote_installation(
        self,
        build_directory: Path,
        ffmpeg_version: str,
        ffplay_enabled: bool,
        install_prefix: Path = INSTALL_PREFIX,
    ) -> None:
        """Keep a recoverable backup through promotion and installed validation."""
        # Lock the shared destination inode, not a per-user/per-workspace path.
        # Keep the backup, write, validation and any rollback in one transaction.
        with install_prefix_lock(install_prefix):
            backup_dir = install_prefix / BACKUP_DIRECTORY
            if os.path.lexists(backup_dir):
                # Left by an install whose restore failed or that was killed,
                # from any build root: it may hold the only working programs.
                raise BuildError(
                    f"An earlier install's backup of the FFmpeg programs is still at "
                    f"'{backup_dir}'. Restore it with "
                    f"'sudo cp -a -- {backup_dir}/. {install_prefix / 'bin'}/ && "
                    f"sudo rm -rf -- {backup_dir}', or delete it with "
                    f"'sudo rm -rf -- {backup_dir}', then run the build again."
                )
            # The compile and the lock wait can outlast the cached credential;
            # refresh it in the foreground before the noninteractive install.
            self.context.runner.require_sudo()
            existing = self.backup_installed_programs(backup_dir, install_prefix)
            try:
                status = self.context.runner.run_logged(
                    ["sudo", "-n", "make", "install"], cwd=build_directory
                )
                if status != 0:
                    raise BuildError(
                        f"Installing FFmpeg into '{install_prefix}' failed with {command_status(status)}. Check the install output, space and write access at the destination."
                    )
                self.validate_installation(ffmpeg_version, ffplay_enabled, install_prefix)
            except BaseException as error:
                restored = self.restore_installed_programs(backup_dir, install_prefix, existing)
                if restored:
                    outcome = "The previously installed programs were restored."
                    if existing:
                        self.discard_backup(backup_dir)
                else:
                    outcome = "Restoration was incomplete."
                    if existing:
                        outcome += f" Recovery files remain at '{backup_dir}'."
                if isinstance(error, BuildError):
                    raise BuildError(f"{error} {outcome}") from error
                if restored:
                    self.logger.notice(outcome)
                else:
                    self.logger.warn(outcome)
                raise
            if existing:
                self.discard_backup(backup_dir)
            # Recorded while the prefix is still locked, so a later run can tell
            # whether another build has since replaced these programs.
            publish_atomically(
                self.context.packages / INSTALL_RECEIPT_NAME,
                installed_program_digests(install_prefix),
                mode=0o644,
            )

    def installed_programs_match_receipt(self) -> bool:
        receipt = self.context.packages / INSTALL_RECEIPT_NAME
        try:
            recorded = receipt.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return recorded == installed_program_digests()

    # -- the stage -------------------------------------------------------

    def run(self) -> None:
        context = self.context
        self.logger.banner("Building FFmpeg")

        if not context.package_enabled("ffmpeg"):
            self.logger.notice(
                "The configuration selects dependencies only. FFmpeg will not be built."
            )
            return

        if context.ffmpeg_source == "stable":
            release = context.versions.ffmpeg()
            if release is None or not DEFAULT_VERSION_PATTERN.fullmatch(release):
                raise BuildError(
                    "Unable to determine the latest stable FFmpeg release. Check access to the FFmpeg release index and the available source archives."
                )
            ffmpeg_version = release
        else:
            commit = context.resolver.remote_head_commit(FFMPEG_GIT, "refs/heads/master")
            if commit is None or not is_full_commit(commit):
                raise BuildError(
                    f"Unable to determine the latest FFmpeg master commit. Check access to '{FFMPEG_GIT}' and its master branch."
                )
            ffmpeg_version = f"git-{commit}"

        marker_file = context.marker_path("ffmpeg")
        ffplay_enabled = context.package_enabled("sdl2") and context.library_exists("sdl2")
        recorded_version = read_marker_version(marker_file)
        release_marker = ffmpeg_marker(ffmpeg_version)
        source = self._reuse_source(ffmpeg_version) if recorded_version == release_marker else None
        planned = None
        plan_error = None
        required_symbols = context.required_symbols.copy()
        if source is not None:
            # A repair can plan again from the freshly extracted archive.
            # Discard any feature requirements added by a failed probe.
            try:
                planned = self.plan_configure(source, ffplay_enabled)
            except BuildError as error:
                context.required_symbols = required_symbols
                plan_error = error

        # A different workspace can promote the same release with different features.
        # Decide reuse and validate those exact programs in one prefix lock hold.
        with install_prefix_lock():
            installed_version = ffmpeg_installed_version()
            if installed_version:
                self.logger.info(f"Installed FFmpeg version: '{installed_version}'.")
            self.logger.info(f"Selected FFmpeg source: '{ffmpeg_version}'.")
            reason = None
            report_rebuild = self.logger.warn
            if recorded_version == release_marker:
                recorded_options = read_configure_receipt(context.packages / CONFIGURE_RECEIPT_NAME)
                if (
                    installed_version != ffmpeg_version
                    or not os.access(INSTALL_PREFIX / "bin/ffprobe", os.X_OK)
                    or (ffplay_enabled and not os.access(INSTALL_PREFIX / "bin/ffplay", os.X_OK))
                ):
                    reason = (
                        "FFmpeg's build marker exists, but its required installed programs are "
                        "incomplete; rebuilding."
                    )
                elif not self.installed_programs_match_receipt():
                    reason = (
                        "The FFmpeg programs in '/usr/local/bin' do not match this workspace's "
                        "install receipt; rebuilding."
                    )
                elif recorded_options is None:
                    reason = (
                        "This workspace has no record of FFmpeg's configure options; rebuilding "
                        "FFmpeg once to record them."
                    )
                elif plan_error is not None:
                    raise plan_error
                elif planned is not None and planned != recorded_options:
                    report_rebuild = self.logger.notice
                    changes = describe_option_changes(recorded_options, planned)
                    reason = (
                        "FFmpeg's configure options changed since it was built "
                        f"({changes}); rebuilding."
                    )
            elif recorded_version is not None and not context.latest:
                report_rebuild = self.logger.notice
                reason = (
                    f"FFmpeg's marker '{recorded_version}' differs from '{release_marker}'. "
                    "Rebuilding."
                )
            if reason:
                report_rebuild(reason)
                context.invalidate("ffmpeg")

            if not context.build("ffmpeg", release_marker):
                if planned is None:
                    self.logger.warn(
                        f"No matching local FFmpeg {ffmpeg_version} source to check its "
                        "configure options; keeping the existing build."
                    )
                self.validate_installation(ffmpeg_version, ffplay_enabled)
                return

        if planned is not None and context.ffmpeg_source == "git":
            # A fresh clone can be newer than the checkout used to decide reuse.
            context.required_symbols = required_symbols
            planned = None
        self._configure_build_install(ffmpeg_version, ffplay_enabled, planned)

    def _reuse_source(self, ffmpeg_version: str) -> Path | None:
        """Locate or extract the release before taking the shared installation lock."""
        context = self.context
        if ffmpeg_version.startswith("git-"):
            checkout = context.packages / "ffmpeg-git"
            if (
                not checkout.is_symlink()
                and (checkout / "configure").is_file()
                and context.cloner.local_head(checkout) == ffmpeg_version.removeprefix("git-")
            ):
                return checkout
            return None
        _, name = ffmpeg_source_archive(ffmpeg_version)
        source_directory = context.packages / archive_output_directory(name)
        if source_directory.is_symlink():
            return None
        if source_directory.exists():
            return source_directory if (source_directory / "configure").is_file() else None
        return context.downloader.try_cached(name)

    def plan_configure(self, source_directory: Path, ffplay_enabled: bool) -> list[str]:
        """The exact arguments this run passes to the release's configure.

        Probes record each requested feature's `CONFIG_*` symbol as they go.
        The result names no path inside the source tree, so a plan made from
        one extraction holds for a fresh one of the same release.
        """
        context = self.context
        workspace = context.workspace
        configure_help = context.runner.capture(
            [str(source_directory / "configure"), "--help"], cwd=source_directory
        )
        if configure_help.returncode != 0:
            raise BuildError(
                f"Unable to inspect the selected FFmpeg release's configure options ({probe_detail(configure_help)}). Check that '{source_directory}/configure --help' can run."
            )
        try:
            configure_script = (source_directory / "configure").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError as error:
            raise BuildError(
                "Unable to read the selected FFmpeg release's configure script."
            ) from error

        extra_cflags = f"-I{workspace}/include {context.env.get('CPPFLAGS', '')} {context.env.get('CFLAGS', '')}"
        extra_cxxflags = f"-I{workspace}/include {context.env.get('CPPFLAGS', '')} {context.env.get('CXXFLAGS', '')}"
        extra_ldflags = f"-L{workspace}/lib64 -L{workspace}/lib {context.env.get('LDFLAGS', '')}"
        extra_libs = "-ldl -lpthread -lm"

        base: list[str] = [
            "--prefix=/usr/local",
            "--arch=x86_64",
            f"--cpu={march(context.cpu_target)}",
            f"--cc={context.env.get('CC', 'gcc')}",
            f"--cxx={context.env.get('CXX', 'g++')}",
            "--pkg-config=pkg-config",
            "--pkg-config-flags=--static",
            "--disable-autodetect",
            "--disable-debug",
            "--disable-doc",
            "--disable-shared",
            "--enable-static",
            "--enable-pic",
            "--enable-pthreads",
            "--enable-ffmpeg",
            "--enable-ffprobe",
            "--enable-version3",
            "--enable-bzlib",
            "--enable-lzma",
        ]
        detected: list[str] = []

        if ffplay_enabled:
            self._require(base, "--enable-sdl2")
            base.append("--enable-ffplay")
        else:
            base += ["--disable-ffplay", "--disable-sdl2"]
            if context.package_enabled("sdl2"):
                self.logger.warn("SDL2 was selected but could not be found. Skipping ffplay.")
            else:
                self.logger.notice("Skipping ffplay because the configuration disables SDL2.")

        # Detection runs first because the CUDA path contributes include and
        # library directories that have to be inside the --extra-* flags below.
        cuda_cflags, cuda_ldflags = self._detect_options(
            detected, configure_help.stdout, configure_script
        )
        extra_cflags += cuda_cflags
        extra_ldflags += cuda_ldflags

        base += [
            f"--extra-cflags={extra_cflags.strip()}",
            f"--extra-cxxflags={extra_cxxflags.strip()}",
            f"--extra-ldflags={extra_ldflags.strip()}",
            f"--extra-libs={extra_libs}",
        ]

        final = ConfigureOptions()
        final.add(*base, *detected, *context.configure_options)
        return final.options

    def _configure_build_install(
        self, ffmpeg_version: str, ffplay_enabled: bool, planned: list[str] | None = None
    ) -> None:
        """Configure, compile, stage, validate and promote one release.

        `planned` comes from the reuse check, which already ran every probe.
        """
        context = self.context
        if ffmpeg_version.startswith("git-"):
            commit = context.cloner.restore_cached(
                FFMPEG_GIT, "ffmpeg-git", ffmpeg_version.removeprefix("git-")
            )
            if commit is None:
                commit = context.cloner.clone(FFMPEG_GIT, "ffmpeg-git", reference="master")
            if commit is None:
                raise BuildError(
                    f"Unable to obtain the FFmpeg master checkout. Check the Git output for '{FFMPEG_GIT}' and free space under '{context.packages}'."
                )
            source_directory = context.packages / "ffmpeg-git"
            if ffmpeg_version != f"git-{commit}":
                # Master advanced between discovery and clone. Reprobe the actual source.
                ffmpeg_version = f"git-{commit}"
                context.replace_package_version("ffmpeg", ffmpeg_version)
            # ffbuild/version.sh reads FF_VERSION for all three programs.
            publish_atomically(source_directory / "FF_VERSION", ffmpeg_version + "\n", mode=0o644)
        else:
            source_directory = context.download(*ffmpeg_source_archive(ffmpeg_version))
            fix_ffmpeg_resource_directory_race(context, source_directory)
            fix_ffmpeg_vulkan_portability(source_directory, self.logger)
        if planned is None:
            planned = self.plan_configure(source_directory, ffplay_enabled)
        build_directory = source_directory / "build"
        build_directory.mkdir(parents=True, exist_ok=True)
        context.execute([str(source_directory / "configure"), *planned], cwd=build_directory)

        config_mak = build_directory / "ffbuild/config.mak"
        advice = (
            f"Check '{config_mak.with_suffix('.log')}' for failed compiler or dependency tests."
        )
        if not config_mak.is_file():
            raise BuildError(f"FFmpeg configure did not produce 'ffbuild/config.mak'. {advice}")
        config_text = set(config_mak.read_text(encoding="utf-8", errors="replace").splitlines())
        if "CONFIG_FFMPEG=yes" not in config_text:
            raise BuildError(f"FFmpeg configure disabled the 'ffmpeg' program. {advice}")
        if "CONFIG_FFPROBE=yes" not in config_text:
            raise BuildError(f"FFmpeg configure disabled 'ffprobe'. {advice}")
        if ffplay_enabled and "CONFIG_FFPLAY=yes" not in config_text:
            raise BuildError(
                f"FFmpeg configure disabled 'ffplay' despite SDL2 being selected. {advice}"
            )
        self.validate_required_features(config_mak)

        context.make(build_directory)
        staging_root = Path(
            tempfile.mkdtemp(prefix=f"{STAGING_PREFIX}{ffmpeg_version}.", dir=context.packages)
        )
        context.register_temporary_path(staging_root)
        staged_prefix = staging_root / "usr/local"
        context.execute(["make", f"DESTDIR={staging_root}", "install"], cwd=build_directory)
        self.validate_installation(ffmpeg_version, ffplay_enabled, staged_prefix, False)

        # Only mutate /usr/local after the complete staged install has passed
        # its binary, version and capability checks, and keep the previous
        # programs recoverable until the installed result has passed them too.
        self.promote_installation(build_directory, ffmpeg_version, ffplay_enabled)
        safe_remove_tree(staging_root, context.packages)
        context.unregister_temporary_path(staging_root)
        # Before the marker: a marker without a receipt means a rebuild.
        publish_atomically(
            context.packages / CONFIGURE_RECEIPT_NAME,
            render_configure_receipt(planned),
            mode=0o644,
        )
        context.build_done("ffmpeg", ffmpeg_marker(ffmpeg_version))

    def _detect_options(
        self, detected: list[str], configure_help: str, configure_script: str
    ) -> tuple[str, str]:
        """Gate every optional integration on both selection and a real probe.

        FFmpeg's own configure performs the authoritative compile/link check
        afterwards; these probes only decide whether to ask for the feature at
        all, so that a missing or too-old system library is a skipped option
        rather than a configure abort.

        Returns the CUDA include and library additions for the `--extra-*`
        flags, which are empty unless CUDA compilation was enabled.
        """
        context = self.context
        enabled = context.package_enabled

        if enabled("libiconv") and context.header_exists("iconv.h"):
            self._require(detected, "--enable-iconv")
        if enabled("zlib") and context.library_exists("zlib"):
            self._require(detected, "--enable-zlib")

        # FFmpeg's configure accepts "aribb24 > 1.0.3" outright, otherwise
        # requires --enable-gpl, otherwise dies. Every supported release ships
        # exactly 1.0.3, so this needs the licence gate as well as the probe:
        # asking for it on user selection alone kills configure on all of them.
        if enabled("libaribb24"):
            if context.library_exists("aribb24 > 1.0.3") or (
                context.nonfree_and_gpl and context.library_exists("aribb24")
            ):
                self._require(detected, "--enable-libaribb24")
            elif context.library_exists("aribb24"):
                self.logger.notice(
                    "Skipping libaribb24 because this version requires --enable-gpl-and-non-free."
                )

        pkgconf_gated = (
            ("libbluray", ("libbluray",), "--enable-libbluray"),
            ("libdav1d", ("dav1d",), "--enable-libdav1d"),
            ("libvpl", ("vpl",), "--enable-libvpl"),
            ("libspeex", ("speex",), "--enable-libspeex"),
            ("libssh", ("libssh",), "--enable-libssh"),
            ("chromaprint", ("libchromaprint",), "--enable-chromaprint"),
            ("libjxl", ("libjxl", "libjxl_threads"), "--enable-libjxl"),
            ("libtesseract", ("tesseract",), "--enable-libtesseract"),
            ("libzvbi", ("zvbi-0.2",), "--enable-libzvbi"),
            ("libmodplug", ("libmodplug",), "--enable-libmodplug"),
            ("libgme", ("libgme",), "--enable-libgme"),
            ("libshine", ("shine",), "--enable-libshine"),
            ("libcaca", ("caca",), "--enable-libcaca"),
            ("libbs2b", ("libbs2b",), "--enable-libbs2b"),
            ("libjack", ("jack",), "--enable-libjack"),
            ("libv4l2", ("libv4l2",), "--enable-libv4l2"),
            ("xlib", (), ""),
            ("libvpx", ("vpx",), "--enable-libvpx"),
            ("libopenh264", ("openh264",), "--enable-libopenh264"),
            ("libopenmpt", ("libopenmpt",), "--enable-libopenmpt"),
            ("librtmp", ("librtmp",), "--enable-librtmp"),
            ("librsvg", ("librsvg-2.0",), "--enable-librsvg"),
            ("alsa", ("alsa",), "--enable-alsa"),
            ("libpulse", ("libpulse",), "--enable-libpulse"),
            ("sndio", ("sndio",), "--enable-sndio"),
            ("vaapi", ("libva",), "--enable-vaapi"),
            ("vdpau", ("vdpau",), "--enable-vdpau"),
            ("libdrm", ("libdrm",), "--enable-libdrm"),
        )
        for key, modules, option in pkgconf_gated:
            if not enabled(key):
                continue
            if key == "xlib":
                if context.library_exists("x11", "xext", "xv"):
                    self._require(detected, "--enable-xlib")
                if context.library_exists("xcb", "xcb-shm", "xcb-shape", "xcb-xfixes"):
                    self._require(
                        detected,
                        "--enable-libxcb",
                        "--enable-libxcb-shm",
                        "--enable-libxcb-shape",
                        "--enable-libxcb-xfixes",
                    )
            elif context.library_exists(*modules) and self._meets_release_floor(
                key, option, configure_script
            ):
                self._require(detected, option)

        header_gated = (
            ("libsnappy", ("snappy-c.h",), "--enable-libsnappy"),
            ("libtwolame", ("twolame.h",), "--enable-libtwolame"),
            ("libvo-amrwbenc", ("vo-amrwbenc/enc_if.h",), "--enable-libvo-amrwbenc"),
            ("libgsm", ("gsm.h", "gsm/gsm.h"), "--enable-libgsm"),
            ("ladspa", ("ladspa.h",), "--enable-ladspa"),
            ("libflite", ("flite/flite.h",), "--enable-libflite"),
        )
        for key, headers, option in header_gated:
            if not enabled(key):
                continue
            if any(context.header_exists(header) for header in headers):
                self._require(detected, option)

        if context.nonfree_and_gpl:
            if enabled("frei0r") and context.header_exists("frei0r.h"):
                self._require(detected, "--enable-frei0r")
            if enabled("libsmbclient") and context.library_exists("smbclient"):
                self._require(detected, "--enable-libsmbclient")
            if enabled("libcdio") and context.library_exists("libcdio_paranoia"):
                self._require(detected, "--enable-libcdio")
            # FFmpeg's dvdvideo demuxer needs both, and enabling either alone
            # fails configure. Both are in EXTERNAL_LIBRARY_GPL_LIST, so this
            # stays inside the licence gate.
            if (
                enabled("libdvdread")
                and enabled("libdvdnav")
                and context.library_exists("dvdread")
                and context.library_exists("dvdnav")
            ):
                self._require(detected, "--enable-libdvdread", "--enable-libdvdnav")

        if enabled("vulkan") and self._vulkan_headers_recent():
            self._require(detected, "--enable-vulkan")
            self.append_shader_options(detected, configure_help)
            if (
                enabled("libplacebo")
                and context.library_exists("libplacebo")
                and self._meets_release_floor("libplacebo", "--enable-libplacebo", configure_script)
                and self._libplacebo_has_alpha_none()
            ):
                self._require(detected, "--enable-libplacebo")

        return self._detect_nvidia_options(detected)

    def _vulkan_headers_recent(self) -> bool:
        """True when the workspace headers meet FFmpeg's floor for Vulkan.

        This is the exact condition FFmpeg's own configure uses; most distros
        ship older headers, which is why the workspace gets its own.
        """
        return self.context.compile_probe(
            "#include <vulkan/vulkan.h>\n"
            "#if !(defined(VK_VERSION_1_4) || "
            "(defined(VK_VERSION_1_3) && VK_HEADER_VERSION >= 277))\n"
            "#error vulkan headers too old\n"
            "#endif\n",
            [f"-I{self.context.workspace}/include"],
        )

    def _libplacebo_has_alpha_none(self) -> bool:
        """Feature-test PL_ALPHA_NONE rather than trusting a version number.

        FFmpeg 8.x's configure floor, libplacebo >= 5.229.0, is too low: distro
        libplacebo 6.x passes it and then fails to compile, because the enum
        arrived in 7.x. FFmpeg 9.0 raised the floor past that, so this matters
        only when an older pinned release is rebuilt.
        """
        completed = self.context.runner.capture(["pkg-config", "--cflags", "libplacebo"])
        if completed.returncode != 0:
            return False
        return self.context.compile_probe(
            "#include <libplacebo/colorspace.h>\nint chk(void){ return (int) PL_ALPHA_NONE; }\n",
            completed.stdout.split(),
        )

    def _detect_nvidia_options(self, detected: list[str]) -> tuple[str, str]:
        """NVENC/NVDEC need ffnvcodec headers, not nvcc.

        CUDA-compiled filters are a separate capability, enabled only when a
        validated toolkit and architecture flags are both available. libnpp is
        never requested: FFmpeg 9.0 removed it.
        """
        context = self.context
        if not (
            context.nvidia_gpu_present
            and context.nonfree_and_gpl
            and context.package_enabled("nv-codec-headers")
        ):
            return "", ""
        if not context.library_exists("ffnvcodec"):
            self.logger.warn(
                "'nv-codec-headers' are unavailable; omitting NVIDIA codec interfaces."
            )
            return "", ""

        self._require(
            detected,
            "--enable-cuda",
            "--enable-cuvid",
            "--enable-ffnvcodec",
            "--enable-nvdec",
            "--enable-nvenc",
        )
        cuda_root = context.cuda_root
        if (
            cuda_root is None
            or not os.access(cuda_root / "bin/nvcc", os.X_OK)
            or not context.nvidia_arch_flags
        ):
            self.logger.info(
                "CUDA toolkit compilation is unavailable; retaining NVENC/NVDEC support "
                "from 'nv-codec-headers'."
            )
            return "", ""

        self._require(detected, "--enable-cuda-nvcc")
        nvccflags = " ".join(
            part for part in ("-O2", context.nvcc_host_flags, context.nvidia_arch_flags) if part
        )
        detected += [f"--nvcc={cuda_root}/bin/nvcc", f"--nvccflags={nvccflags}"]
        return f" -I{cuda_root}/include", f" -L{cuda_root}/lib64"


def report_success(context: BuildContext) -> None:
    """Print the closing summary from the installed binary's own capabilities."""
    if not context.package_enabled("ffmpeg"):
        context.logger.banner("Dependency build completed successfully")
        _report_package_summary(context)
        return
    with install_prefix_lock():
        _report_installed(context)
    _report_package_summary(context)


def _report_installed(context: BuildContext) -> None:
    ffmpeg_path = INSTALL_PREFIX / "bin/ffmpeg"
    if not os.access(ffmpeg_path, os.X_OK):
        raise BuildError(
            f"The build completed, but '{ffmpeg_path}' is missing or not executable. Check install permissions and whether another install replaced it."
        )

    def ask(*arguments: str) -> str:
        result = Runner(context.logger, base_environment()).capture(
            [str(ffmpeg_path), *arguments], timeout=20
        )
        if result.returncode != 0:
            raise BuildError(
                f"Unable to read installed FFmpeg capabilities with '{ffmpeg_path} {' '.join(arguments)}' ({probe_detail(result)}). Check the installed binary and its runtime libraries."
            )
        return result.stdout

    version_line = ask("-version").split("\n", 1)[0] or "unknown"
    counts = {}
    for capability in ("encoders", "decoders"):
        counts[capability] = sum(
            1
            for line in ask("-hide_banner", f"-{capability}").splitlines()
            if _CODEC_ROW.match(line)
        )
    counts["filters"] = sum(
        1 for line in ask("-hide_banner", "-filters").splitlines() if _FILTER_ROW.match(line)
    )
    accelerators = [
        line.strip() for line in ask("-hide_banner", "-hwaccels").splitlines()[1:] if line.strip()
    ]
    installed_tools = [
        tool for tool in INSTALLED_PROGRAMS if os.access(INSTALL_PREFIX / "bin" / tool, os.X_OK)
    ]
    configuration = ask("-hide_banner", "-buildconf").split()

    context.logger.banner("FFmpeg build completed successfully")
    context.logger.info(f"Version: {version_line}")
    context.logger.info("Installation: /usr/local/bin")
    context.logger.info(f"Installed tools: {' '.join(installed_tools) or 'none'}")
    context.logger.info(
        "Encoders / decoders / filters: "
        f"{counts['encoders']} / {counts['decoders']} / {counts['filters']}"
    )
    context.logger.info(
        f"Reported hardware accelerators: {', '.join(accelerators) or 'none reported'}"
    )
    # This build supplies only the headers for these; FFmpeg loads the library
    # with dlopen when such an input is opened.
    for option, name, library in (
        ("--enable-vapoursynth", "VapourSynth (.vpy)", "libvapoursynth-script.so"),
        ("--enable-avisynth", "AviSynth (.avs)", "libavisynth.so"),
    ):
        if option in configuration:
            context.logger.notice(
                f"{name} input loads '{library}' at run time; install it on the system "
                "library search path to use it."
            )


def _report_package_summary(context: BuildContext) -> None:
    if not context.nonfree_and_gpl:
        inactive = [
            package.key
            for package in PACKAGES.values()
            if package.gate in (Gate.REQUIRES_GPL, Gate.FLAG_REQUIRES_GPL)
            and context.package_enabled(package.key)
        ]
        if inactive:
            context.logger.notice(
                "Selected integrations inactive because --enable-gpl-and-non-free is off: "
                + ", ".join(inactive)
            )

    logger = context.logger
    if context.packages_disabled:
        logger.info(f"Disabled packages: {context.packages_disabled}")
    logger.info(f"Build log: {context.log_file}")
    logger.summary(
        built=context.packages_built,
        reused=context.packages_already_built,
        failed=0,
        elapsed=format_duration(logger.elapsed_seconds),
    )
