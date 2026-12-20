"""The build context every stage receives.

Stages share state through this one object rather than module globals, which
is what makes a stage testable in isolation and lets the fixture-workspace dry
run exercise stage ordering without touching the host.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TypeVar

from .. import registry
from ..config import Selection
from . import artifacts
from .download import Downloader, DownloadSettings
from .errors import BuildError
from .exec import Runner, path_prepend
from .fetchers import GIT_RELEASE_PREFIXES, PackageVersions
from .git import GitCloner
from .host import HostCpu, HostMemory
from .logging import Logger, format_duration
from .paths import canonicalize, path_is_within, safe_remove_tree
from .settings import integer_setting
from .state import read_marker_version, write_marker_version
from .versions import VersionResolver, is_full_commit

_Version = TypeVar("_Version")

_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


class BuildContext:
    """Shared state and services for one build."""

    def __init__(
        self,
        *,
        repo_root: Path,
        invocation_dir: Path,
        build_root: Path,
        logger: Logger,
        runner: Runner,
        selection: Selection,
        compiler: str,
        build_threads: int,
        cpu_target: str,
        host_cpu: HostCpu,
        latest: bool,
        ffmpeg_source: str,
        nonfree_and_gpl: bool,
        script_version: str,
        set_path: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.invocation_dir = invocation_dir
        self.cwd = build_root
        self.packages = build_root / "packages"
        self.workspace = build_root / "workspace"
        self.log_file = build_root / "build.log"
        self.logger = logger
        self.runner = runner
        self.selection = selection
        self.compiler = compiler
        self.build_threads = build_threads
        self.cpu_target = cpu_target
        self.host_cpu = host_cpu
        self.host_memory: HostMemory | None = None
        self.jobs_reason = ""
        self.latest = latest
        self.ffmpeg_source = ffmpeg_source
        self.nonfree_and_gpl = nonfree_and_gpl
        self.script_version = script_version
        self.set_path = set_path
        # Commands the user must run, shown last so the closing output cannot bury them.
        self.closing_actions: list[tuple[str, str]] = []

        self.configure_options: list[str] = []
        self.required_symbols: dict[str, str] = {}
        self.system_pkg_config_path = ""
        self.operating_system = ""
        self.release_version = ""
        self.release_codename = ""
        self.variable_os = ""
        self.os_id = ""
        self.os_pretty_name = ""
        self.kernel_release = ""
        self.cuda_root: Path | None = None
        self.nvidia_arch_flags = ""
        # `-ccbin gcc-N` when nvcc rejects the default host compiler and an
        # installed older pair was verified instead; empty otherwise.
        self.nvcc_host_flags = ""
        self.nvidia_gpu_present = False
        self.amd_gpu_present = False
        self.intel_gpu_present = False
        self.has_vulkan_gpu = False

        self.packages_built = 0
        self.packages_already_built = 0
        self.packages_disabled = 0
        self._package_started = 0
        self.package_in_progress = ""
        self.package_version = ""
        self._temporary_paths: list[Path] = []
        self._saved_flags: dict[str, str] = {}

        self.download_settings = DownloadSettings(dict(os.environ))
        self.resolver = VersionResolver(
            runner, logger, git_timeout=integer_setting("GIT_OPERATION_TIMEOUT")
        )
        self.versions = PackageVersions(self.resolver)
        self.downloader = Downloader(
            runner=runner,
            logger=logger,
            packages=self.packages,
            settings=self.download_settings,
            register_temporary=self.register_temporary_path,
            unregister_temporary=self.unregister_temporary_path,
        )
        self.cloner = GitCloner(
            clone_timeout=integer_setting("GIT_CLONE_TIMEOUT"),
            operation_timeout=self.resolver.git_timeout,
            runner=runner,
            logger=logger,
            packages=self.packages,
            register_temporary=self.register_temporary_path,
            unregister_temporary=self.unregister_temporary_path,
        )

    # -- environment -----------------------------------------------------

    @property
    def env(self) -> dict[str, str]:
        return self.runner.environment

    def path_prepend(self, directory: str | os.PathLike[str]) -> None:
        path_prepend(self.env, directory)

    def save_compiler_flags(self) -> None:
        self._saved_flags = {
            name: self.env.get(name, "") for name in ("CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS")
        }

    def restore_compiler_flags(self) -> None:
        for name, value in self._saved_flags.items():
            self.env[name] = value

    def append_flag(self, name: str, addition: str) -> None:
        current = self.env.get(name, "")
        self.env[name] = f"{current} {addition}".strip()

    # -- temporary paths -------------------------------------------------

    def register_temporary_path(self, path: Path) -> None:
        """Track a path so an abort cannot strand it.

        Partial clones are the expensive case: two of the Git packages reach
        gigabytes, and a stranded one is invisible until a disk fills up.
        """
        self._temporary_paths.append(Path(path))

    def unregister_temporary_path(self, path: Path) -> None:
        """Called once a path has been published or removed deliberately."""
        target = Path(path)
        self._temporary_paths = [entry for entry in self._temporary_paths if entry != target]

    def remove_registered_temporary_paths(self) -> None:
        """Runs on the way out, so it never raises.

        Aborting here would mask whatever failure triggered the exit.
        Containment is still enforced: only paths inside the package cache or
        the workspace are removed.
        """
        for entry in self._temporary_paths:
            try:
                if not entry.exists() and not entry.is_symlink():
                    continue
                if path_is_within(entry, self.packages) or path_is_within(entry, self.workspace):
                    safe_remove_tree(entry, entry.parent)
                else:
                    self.logger.warn(
                        f"Kept '{entry}' because it points outside the workspace and package cache. Check its destination before removing it."
                    )
            except (BuildError, OSError) as error:
                self.logger.warn(
                    f"Could not remove temporary path '{entry}': {error}. Check its ownership and permissions before retrying cleanup."
                )
        self._temporary_paths = []

    # -- selection -------------------------------------------------------

    def package_enabled(self, key: str) -> bool:
        return self.selection.enabled(key)

    def package_explicitly_enabled(self, key: str) -> bool:
        return self.selection.explicitly_enabled(key)

    # -- FFmpeg configure options ----------------------------------------

    def record_required_config_symbols(self, options: Sequence[str]) -> None:
        """Register the `CONFIG_*` symbol each `--enable-X` should produce.

        After configure runs, every recorded symbol is checked in
        `ffbuild/config.mak`, so a feature FFmpeg silently dropped fails the
        build instead of shipping a quietly reduced binary.
        """
        for option in options:
            if not option.startswith("--enable-"):
                continue
            name = option[len("--enable-") :].upper().replace("-", "_")
            self.required_symbols[f"CONFIG_{name}"] = option

    def append_configure_options_if_enabled(self, key: str, *options: str) -> None:
        if not self.package_enabled(key):
            return
        self.configure_options.extend(options)
        self.record_required_config_symbols(options)

    # -- workspace probes ------------------------------------------------

    def pkgconf_available(self) -> bool:
        return self.runner.which("pkg-config") is not None

    def library_exists(self, *modules: str) -> bool:
        """True when pkg-config can satisfy every module.

        A probe never raises: these feed long boolean chains that are written
        to continue when an optional feature is unavailable.
        """
        if not modules or not self.pkgconf_available():
            return False
        return self.runner.probe(["pkg-config", "--exists", *modules])

    def header_exists(self, header: str) -> bool:
        """True when the active C toolchain can find a header.

        No hardcoded include paths: the compiler's own search path decides,
        which mirrors how FFmpeg's configure detects these libraries.
        """
        if not all(character.isalnum() or character in "_+./-" for character in header):
            return False
        compiler = self.env.get("CC", "cc")
        if self.runner.which(compiler) is None:
            return False
        return (
            self.runner.capture(
                [compiler, f"-I{self.workspace}/include", "-E", "-x", "c", "-"],
                stdin_text=f"#include <{header}>\n",
                timeout=30,
            ).returncode
            == 0
        )

    def compile_probe(self, source: str, extra_arguments: Sequence[str] = ()) -> bool:
        """Compile a fragment to test for a symbol rather than guess a version."""
        compiler = self.env.get("CC", "cc")
        if self.runner.which(compiler) is None:
            return False
        return (
            self.runner.capture(
                [compiler, *extra_arguments, "-fsyntax-only", "-x", "c", "-"],
                stdin_text=source,
                timeout=30,
            ).returncode
            == 0
        )

    def pkgconf_variable(self, module: str, variable: str) -> str:
        completed = self.runner.capture(["pkg-config", f"--variable={variable}", module])
        return completed.stdout.strip() if completed.returncode == 0 else ""

    def pkgconf_modversion(self, module: str) -> str:
        """The `Version` a module's metadata declares, or "" when unavailable."""
        completed = self.runner.capture(["pkg-config", "--modversion", module])
        return completed.stdout.strip() if completed.returncode == 0 else ""

    def workspace_pkgconf_modules_ready(self, *modules: str) -> bool:
        """True when every module resolves to metadata inside the workspace.

        Some valid upstream metadata declares absolute paths but no `prefix`
        variable. In that case the resolved `.pc` file itself must live inside
        the workspace, so a system module cannot satisfy a workspace marker.
        """
        if not self.pkgconf_available():
            return False
        workspace_resolved = canonicalize(self.workspace)
        for module in modules:
            if not self.runner.probe(["pkg-config", "--exists", module]):
                return False
            prefix = self.pkgconf_variable(module, "prefix")
            if prefix:
                if canonicalize(prefix) != workspace_resolved:
                    return False
                continue
            pc_file_dir = self.pkgconf_variable(module, "pcfiledir")
            if not pc_file_dir or not path_is_within(pc_file_dir, workspace_resolved):
                return False
        return True

    def pkgconf_uses_system_default_path(self, pkgconf_binary: Path) -> bool:
        """True when the workspace pkg-config kept the host's compiled defaults.

        A resolver built with the workspace baked into its default search path
        would make every later probe find workspace metadata even with
        `PKG_CONFIG_PATH` unset, which hides missing host packages. pkgconf
        and freedesktop pkg-config both answer for the virtual `pkg-config`
        module.
        """
        if not pkgconf_binary.is_file() or not self.system_pkg_config_path:
            return False
        environment = self.runner.child_environment()
        for name in ("PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR", "PKG_CONFIG_SYSROOT_DIR"):
            environment.pop(name, None)
        completed = Runner(self.logger, environment).capture(
            [str(pkgconf_binary), "--variable=pc_path", "pkg-config"],
            timeout=30,
        )
        if completed.returncode != 0:
            return False
        return completed.stdout.strip() == self.system_pkg_config_path

    def package_artifacts_ready(self, key: str) -> bool:
        """True when the workspace still holds what this package installed."""
        if key == "pkgconf":
            return self.pkgconf_uses_system_default_path(self.workspace / "bin/pkg-config")
        if key == "liblame":
            return self.workspace_static_library_links(
                "mp3lame",
                "#include <lame/lame.h>\n"
                "int main(void) { return lame_set_VBR_quality(lame_init(), 2.0f); }\n",
            )
        if key == "svt-av1":
            return self.workspace_pkgconf_modules_ready(
                "SvtAv1Enc"
            ) and self.workspace_static_library_links(
                "SvtAv1Enc",
                "#include <svt-av1/EbSvtAv1Enc.h>\n"
                "int main(void) { void (*volatile entry)(void) = "
                "(void (*)(void))svt_av1_enc_init_handle; return entry == 0; }\n",
            )
        if key == "meson":
            # The venv links the host python3, so a host Python upgrade leaves
            # the launcher executable while its interpreter no longer sees the
            # site-packages meson was installed into. Only running it proves
            # the install still works.
            return self.runner.probe(
                [
                    str(self.workspace / "python_virtual_environment/build-tools/bin/meson"),
                    "--version",
                ]
            )
        if key == "openssl":
            return self.workspace_pkgconf_modules_ready(
                *artifacts.PKGCONF_MODULES[key]
            ) and artifacts.openssl_uses_system_directory(self.workspace)
        if key == "libass":
            if not self.workspace_pkgconf_modules_ready("libass"):
                return False
            archive = Path(self.pkgconf_variable("libass", "libdir")) / "libass.a"
            if not archive.is_absolute() or not path_is_within(archive, self.workspace):
                return False
            if not archive.is_file():
                return False
            # The dispatcher references the kernel even if its defining object is missing.
            symbols = self.runner.capture(["nm", "-g", "--defined-only", "-j", str(archive)])
            return symbols.returncode == 0 and "ass_add_bitmaps_avx2" in symbols.stdout.splitlines()
        if key == "x265":
            return self.x265_multilib_ready()
        if key == "srt":
            return self.workspace_pkgconf_modules_ready("srt") and self._static_pkgconf_links(
                "srt", "srt_socket", ["srt/srt.h"]
            )
        if key == "ffmpeg":
            return os.access("/usr/local/bin/ffmpeg", os.X_OK) and os.access(
                "/usr/local/bin/ffprobe", os.X_OK
            )
        if key == "freeglut":
            return any(
                self.workspace_pkgconf_modules_ready(*alternative)
                for alternative in artifacts.FREEGLUT_MODULE_ALTERNATIVES
            )
        checker = artifacts.FILE_ARTIFACTS.get(key)
        if checker is not None:
            return checker(self.workspace)
        modules = artifacts.PKGCONF_MODULES.get(key)
        if modules is not None:
            return self.workspace_pkgconf_modules_ready(*modules)
        # Ancillary tools and system packages have no stable workspace artifact
        # contract, so their atomic version marker is the whole story.
        return True

    def x265_multilib_ready(self) -> bool:
        archive = self.workspace / "lib/libx265.a"
        if not archive.is_file() or not self.workspace_pkgconf_modules_ready("x265"):
            return False
        # The standalone 8-bit archive has the public C API but neither high-depth namespace.
        symbols = self.runner.capture(
            ["nm", "--extern-only", "--defined-only", "--demangle", "--just-symbols", str(archive)]
        )
        api = re.search(r"^x265_api_get_([0-9]+)$", symbols.stdout, re.MULTILINE)
        if symbols.returncode != 0 or api is None:
            return False
        other_depths = {f"x265_{depth}bit::{api[0]}(int)" for depth in (10, 12)}
        if not other_depths.issubset(symbols.stdout.splitlines()):
            return False
        return self._static_pkgconf_links(
            "x265",
            "x265_api_get",
            ["x265_config.h", "x265.h"],
            f"#if X265_BUILD != {api[1]}\n#error x265 header and archive ABI differ\n#endif\n"
            "const x265_api *(*probe)(int) = x265_api_get;\n",
        )

    def _static_pkgconf_links(
        self, module: str, symbol: str, headers: Sequence[str], checks: str = ""
    ) -> bool:
        # CMake records implicit C++ runtime libraries in Libs.private. They can
        # disappear after a compiler change even when pkg-config --exists passes.
        archive = Path(self.pkgconf_variable(module, "libdir")) / f"lib{module}.a"
        if module == "x265" and archive != self.workspace / "lib/libx265.a":
            return False
        if not archive.is_absolute() or not path_is_within(archive, self.workspace):
            return False
        result = self.runner.capture(["pkg-config", "--static", "--libs", module])
        flags = result.stdout.split()
        if result.returncode or f"-l{module}" not in flags or not archive.is_file():
            return False
        # Keep the library order while preventing a system copy from passing the check.
        flags[flags.index(f"-l{module}")] = str(archive)
        includes = []
        for name in headers:
            header = self.workspace / "include" / name
            if not header.is_file() or not path_is_within(header, self.workspace):
                return False
            includes.extend(["-include", str(header)])
        probe = self.runner.capture(
            [
                self.env.get("CC", "cc"),
                *self.env.get("LDFLAGS", "").split(),
                f"-I{self.workspace}/include",
                *includes,
                "-x",
                "c",
                "-",
                "-x",
                "none",
                *flags,
                "-o",
                os.devnull,
            ],
            stdin_text=(
                f"{checks}#include <stdint.h>\nstatic volatile intptr_t ref;\n"
                f"int main(void) {{ ref = (intptr_t) {symbol}; return 0; }}\n"
            ),
        )
        if probe.returncode:
            self.logger.warn(f"{module} failed the static C link check. {probe.stderr.strip()}")
            return False
        return True

    def workspace_static_library_links(self, library: str, source: str) -> bool:
        """Validate static encoder archives with FFmpeg's C linker on reuse.

        Existing archives can contain incompatible LTO objects or unresolved
        decoder dependencies. An absolute archive path prevents a system
        library from accidentally satisfying the probe.
        """
        archive = next(
            (
                self.workspace / name
                for name in (f"lib64/lib{library}.a", f"lib/lib{library}.a")
                if (self.workspace / name).is_file()
            ),
            None,
        )
        compiler = self.env.get("CC", "cc")
        if archive is None or self.runner.which(compiler) is None:
            return False
        return (
            self.runner.capture(
                [
                    compiler,
                    f"-I{self.workspace}/include",
                    "-x",
                    "c",
                    "-",
                    "-x",
                    "none",
                    str(archive),
                    "-lm",
                    "-pthread",
                    "-o",
                    os.devnull,
                ],
                stdin_text=source,
                timeout=30,
            ).returncode
            == 0
        )

    # -- build bookkeeping -----------------------------------------------

    def marker_path(self, key: str) -> Path:
        return self.packages / f"{key}.done"

    def pin_path(self, key: str) -> Path:
        """The release a package is being rebuilt at, kept until it completes.

        Rebuilding is not upgrading: an invalidated or interrupted package is
        rebuilt at this release unless `--latest` asks for the newest.
        """
        return self.packages / f"{key}.pin"

    def invalidate(self, key: str) -> None:
        """Make `key` rebuild at the release its completion marker records."""
        marker = self.marker_path(key)
        if read_marker_version(marker) is not None:
            os.replace(marker, self.pin_path(key))
        else:
            marker.unlink(missing_ok=True)

    def fetch_version_if_enabled(
        self, key: str, fetcher: Callable[[], _Version | None]
    ) -> str | _Version | None:
        """Resolve a version only when the package is selected.

        A normal rerun intentionally reuses its recorded version instead of
        hitting dozens of upstream services; `--latest` opts into network
        discovery. VapourSynth records its release with the upstream R prefix.
        """
        if not self.package_enabled(key):
            return None

        if not self.latest:
            marker = self.marker_path(key)
            prior_version = read_marker_version(marker) or read_marker_version(self.pin_path(key))
            if prior_version is not None:
                if key == "m4" and prior_version == "latest":
                    self.logger.notice(
                        "The saved m4 build has no release number. Checking upstream for a "
                        "version to record."
                    )
                    marker.unlink(missing_ok=True)
                elif key == "vapoursynth":
                    return prior_version.removeprefix("R")
                else:
                    # build() checks artifacts and invalidates consumers. A
                    # missing artifact or a pinned rebuild is a repair, not an
                    # implicit upgrade.
                    return prior_version
        return fetcher()

    def build_git(self, repository_url: str, key: str, mode: str = "shallow") -> str | None:
        """Return the source commit only when the selected Git package needs a build."""
        if not self.package_enabled(key):
            self.build(key, None)
            return None
        prior = read_marker_version(self.marker_path(key)) or read_marker_version(
            self.pin_path(key)
        )
        reference = None
        if prior and not self.latest and re.fullmatch(r"[0-9a-fA-F]{12,64}", prior):
            revision = prior
        else:
            if key not in GIT_RELEASE_PREFIXES:
                raise BuildError(f"No stable release discovery rule is registered for '{key}'.")
            prefix = GIT_RELEASE_PREFIXES[key]
            tags = self.resolver.remote_tag_names(repository_url)
            version = self.resolver.select_prefixed_version(tags or [], prefix)
            if version is None:
                raise BuildError(
                    f"Unable to resolve a stable release tag for '{key}'. Check access to '{repository_url}' and its release tags (prefix {prefix!r})."
                )
            reference = prefix + version
            resolved = self.resolver.remote_head_commit(repository_url, f"refs/tags/{reference}")
            if resolved is None:
                raise BuildError(
                    f"Unable to resolve the stable release commit for '{key}'. Check that '{reference}' still exists at '{repository_url}'."
                )
            revision = resolved
            self.logger.info(f"{key}: selected stable release {reference} ({revision[:12]}).")
            if prior and not self.latest:
                self.invalidate(key)

        source = self.packages / key
        recorded = revision
        if prior and prior != revision and revision.startswith(prior) and len(prior) >= 12:
            if self.cloner.local_head(source) == revision:
                recorded = prior
        if not self.build(key, recorded):
            return None
        if recorded != revision:
            self.replace_package_version(key, revision)

        head = self.cloner.local_head(source)
        if head and head.startswith(revision):
            if mode == "recurse":
                if self.cloner.recursive_checkout_ready(source):
                    self.logger.info(f"Using cached {key} checkout at {head}.")
                    return revision
            elif self.cloner.restore_cached(repository_url, key, head):
                return revision

        if reference is None:
            if not is_full_commit(revision):
                raise BuildError(
                    f"Git marker for '{key}' records '{revision}', but its matching source "
                    f"checkout is unavailable. Restore that checkout or use '--latest'."
                )
            # A pinned rebuild must never silently advance to a newer branch tip.
            mode = "pinned-recurse" if mode == "recurse" else "pinned"
        commit = self.cloner.clone(
            repository_url, key, mode, reference=reference, expected_commit=revision
        )
        if commit is None:
            raise BuildError(
                f"Unable to obtain '{key}' at commit '{revision}'. Check access to '{repository_url}' and whether it still provides that commit."
            )
        return commit

    def build(self, key: str, version: str | None) -> bool:
        """Decide whether this package's recipe should run.

        Disabled packages are checked first so callers can skip version
        detection entirely for them without tripping the empty-version guard.
        """
        if key not in registry.PACKAGES:
            raise BuildError(f"build() received unsupported package '{key}'.")
        if not self.package_enabled(key):
            # A filtered config disables dozens of packages. Announcing each one
            # at INFO buried the packages that were actually building, so the
            # detail is debug-only and the run-end summary reports the count.
            self.packages_disabled += 1
            if self.selection.config_file is not None:
                self.logger.debug(
                    f"Skipping {key} because '{self.selection.config_file}' excludes it."
                )
            else:
                self.logger.debug(f"Skipping {key} because it is outside the package selection.")
            return False

        # An empty version leads to broken URLs like `foo-.tar.gz` and confusing
        # rebuild logic, so it is a hard error rather than a silent wrong build.
        if version is None:
            raise BuildError(
                f"Unable to resolve an upstream version for enabled package '{key}'. "
                "Check access to the upstream release list and verify that it contains a stable version."
            )
        if not is_valid_version(version):
            raise BuildError(f"build() called for \"{key}\" with an invalid version '{version}'.")

        marker = self.marker_path(key)
        prior_version = read_marker_version(marker)
        if prior_version is not None:
            if not self.package_artifacts_ready(key):
                self.logger.warn(
                    f"{key} has a build marker but its workspace artifacts are missing or "
                    "outdated; rebuilding."
                )
                self._start_package_build(key, version)
                return True
            if prior_version == version:
                self.packages_already_built += 1
                self.logger.package_reused(key, version)
                # Shown on its own line so it can be copied whole; deleting the
                # marker rebuilds the package on the next run.
                self.logger.hint(str(marker))
                return False
            if self.latest:
                self._start_package_build(key, version)
                return True
            self.packages_already_built += 1
            self.logger.package_reused(
                key,
                prior_version,
                note=f"is already built. Keeping it instead of switching to {version}.",
            )
            self.logger.hint(str(marker))
            self.logger.debug(
                f"Use --latest to check all selected packages for updates. Removing the "
                f"marker above forces {key} to rebuild on the next run."
            )
            return False

        self._start_package_build(key, version)
        return True

    def _start_package_build(self, key: str, version: str) -> None:
        """Announce the package and start its clock.

        Split out because three branches of `build` reach this point and the
        counter must advance exactly once per package that actually builds.
        """
        # Recipes install in place. Invalidate before any write, including on
        # --latest: a failed upgrade may leave new artifacts beside old ones.
        # Consumers must also rebuild when a dependency's static archive changes.
        # Each keeps its release as a pin, so an interrupted run resumes the
        # same releases instead of upgrading.
        links = [(rule.package, rule.needs) for rule in registry.REQUIREMENTS]
        links += list(registry.LINKED_WHEN_ENABLED)
        invalidated = {key, "ffmpeg"}
        while True:
            consumers = {consumer for consumer, producer in links if producer in invalidated}
            expanded = invalidated | consumers
            if expanded == invalidated:
                break
            invalidated = expanded
        # A rebuilt dependency has already moved this package's marker to its pin.
        prior_version = read_marker_version(self.marker_path(key)) or read_marker_version(
            self.pin_path(key)
        )
        replacing = prior_version if prior_version and prior_version != version else ""
        self.packages.mkdir(parents=True, exist_ok=True)
        write_marker_version(self.pin_path(key), version)
        self.marker_path(key).unlink(missing_ok=True)
        for package in sorted(invalidated - {key}):
            self.invalidate(package)
        self.packages_built += 1
        self._package_started = self.logger.elapsed_seconds
        self.package_in_progress = key
        self.package_version = version
        self.logger.package_start(key, version, replacing)

    def build_done(self, key: str, version: str | None) -> None:
        """Publish the marker, but only once the artifact is actually there."""
        if key not in registry.PACKAGES:
            raise BuildError(f"build_done() received unsupported package '{key}'.")
        if version is None or not is_valid_version(version):
            raise BuildError(f"build_done() received an invalid version for '{key}'.")
        if not self.package_artifacts_ready(key):
            modules = artifacts.PKGCONF_MODULES.get(key, ())
            check = {
                "pkgconf": "Verify that bin/pkg-config reports the host's default search path.",
                "meson": "Check that the workspace Meson launcher can run with the current Python.",
                "ffmpeg": "Check that /usr/local/bin/ffmpeg and ffprobe are executable.",
                "liblame": "Check that the compiler can link the static libmp3lame archive.",
                "x265": "Check all three bit depths, the matching headers and the static link flags.",
                "srt": "Check that the C compiler can link libsrt.a with the static pkg-config flags.",
                "libass": "Check that libass.a defines ass_add_bitmaps_avx2.",
                "openssl": f"Verify that libcrypto.a uses the system CA directory '{artifacts.OPENSSL_DIRECTORY}'.",
                "svt-av1": "Check that the static SvtAv1Enc library links with the installed headers.",
            }.get(key, "")
            if modules:
                check = f"Check that pkg-config resolves {', '.join(modules)} inside '{self.workspace}'. {check}".strip()
            if not check:
                check = f"Check the install output for files missing from '{self.workspace}' or lacking execute permission."
            raise BuildError(
                f"Refusing to mark '{key}' complete because its required artifacts are missing or failed validation. {check}"
            )
        self.packages.mkdir(parents=True, exist_ok=True)
        write_marker_version(self.marker_path(key), version)
        self.pin_path(key).unlink(missing_ok=True)

        # Only time packages this run actually started. A recipe that finishes
        # outside a `build` branch would otherwise report the elapsed time of
        # whichever package ran before it.
        if self.package_in_progress == key:
            duration = format_duration(self.logger.elapsed_seconds - self._package_started)
            self.logger.package_done(key, version, duration)
            self.package_in_progress = ""
        else:
            self.logger.package_done(key, version)

    def replace_package_version(self, key: str, version: str) -> None:
        """Record that the package in progress is being built at another version.

        A recipe that falls back to a different upstream after `build` started
        calls this, so completion and failure reports name what was built.
        Counters are untouched, since `build` already counted it; the pin
        follows, so a resumed run rebuilds the version that was being built.
        """
        if key != self.package_in_progress:
            raise BuildError(f"Cannot change the version of '{key}': it is not being built.")
        if not is_valid_version(version):
            raise BuildError(f"replace_package_version() received an invalid version for '{key}'.")
        self.package_version = version
        write_marker_version(self.pin_path(key), version)

    # -- convenience -----------------------------------------------------

    def execute(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
    ) -> None:
        self.runner.execute(arguments, cwd=cwd, env_overrides=env_overrides, stdin_text=stdin_text)

    def make(self, cwd: Path, *targets: str, jobs: bool = True, **variables: str) -> None:
        arguments = ["make"]
        if jobs:
            arguments.append(f"-j{self.build_threads}")
        arguments.extend(f"{name}={value}" for name, value in variables.items())
        arguments.extend(targets)
        self.execute(arguments, cwd=cwd)

    def download(self, url: str, filename: str | None = None) -> Path:
        return self.downloader.download(url, filename)


def is_valid_version(version: str) -> bool:
    """Match the marker grammar: a leading alphanumeric, then `A-Za-z0-9._+-`."""
    return bool(_VERSION_PATTERN.fullmatch(version))
