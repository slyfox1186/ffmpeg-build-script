"""Recipe helpers shared by the library stages."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from ..runtime.buildsys import CMAKE_NO_PACKAGE_REGISTRY_OPTIONS
from ..runtime.context import BuildContext
from ..runtime.errors import BuildError
from ..runtime.exec import probe_detail, transfer_failure
from ..runtime.paths import safe_remove_tree
from ..runtime.state import publish_atomically

_PC_NAME = re.compile(r"^[A-Za-z0-9_.+-]+$")
_ARCHIVE = re.compile(r"(?P<directory>/.+)/lib(?P<name>[^/]+)\.a")
_LINKER_FLAG = re.compile(r"^-l[A-Za-z0-9_+.-]+$")


def pre_c23_cflags(context: BuildContext) -> dict[str, str]:
    """CFLAGS override for a recipe whose C source is invalid under C23.

    GCC 15 defaults to gnu23 while older GCC and Clang default to gnu17. Code
    that defines its own `bool`, `true` or `false`, or calls a function
    declared with an empty `()` list, breaks only under C23, so such a recipe
    pins gnu17 here to build the same way on every supported host.
    """
    return {"CFLAGS": f"{context.env.get('CFLAGS', '')} -std=gnu17".strip()}


def ensure_autotools(context: BuildContext, source: Path) -> None:
    """Produce a `configure` without running `autoupdate`.

    `autoupdate` rewrites upstream build files, so a shipped `configure` is
    preferred and one is generated only when none exists.
    """
    if (source / "configure").is_file():
        return
    if (source / "autogen.sh").is_file():
        context.execute(["sh", "autogen.sh"], cwd=source)
        return
    context.execute(["autoreconf", "-fi"], cwd=source)


def configure_make_install(
    context: BuildContext,
    source: Path,
    *options: str,
    install_target: str = "install",
    env_overrides: dict[str, str] | None = None,
) -> None:
    arguments = ["sh", "configure", f"--prefix={context.workspace}", *options]
    context.execute(arguments, cwd=source, env_overrides=env_overrides)
    context.make(source)
    context.make(source, install_target, jobs=False)


def cmake_ninja_install(context: BuildContext, source: Path, build_dir: str, *options: str) -> None:
    context.execute(
        [
            "cmake",
            *options,
            "-B",
            build_dir,
            f"-DCMAKE_INSTALL_PREFIX={context.workspace}",
            "-DCMAKE_BUILD_TYPE=Release",
            *CMAKE_NO_PACKAGE_REGISTRY_OPTIONS,
            "-G",
            "Ninja",
            "-Wno-dev",
        ],
        cwd=source,
    )
    context.execute(["ninja", f"-j{context.build_threads}", "-C", build_dir], cwd=source)
    context.execute(["ninja", f"-j{context.build_threads}", "-C", build_dir, "install"], cwd=source)


def meson_ninja_install(
    context: BuildContext,
    source: Path,
    build_dir: str,
    *options: str,
    env_overrides: dict[str, str] | None = None,
) -> None:
    context.execute(
        [
            "meson",
            "setup",
            build_dir,
            f"--prefix={context.workspace}",
            "--wrap-mode=nofallback",
            *options,
        ],
        cwd=source,
        env_overrides=env_overrides,
    )
    context.execute(["ninja", f"-j{context.build_threads}", "-C", build_dir], cwd=source)
    context.execute(["ninja", f"-j{context.build_threads}", "-C", build_dir, "install"], cwd=source)


def _workspace_pc_file(context: BuildContext, pc_name: str) -> Path | None:
    return first_existing(
        *(
            context.workspace / directory / "pkgconfig" / f"{pc_name}.pc"
            for directory in ("lib", "lib64", "lib/x86_64-linux-gnu", "share")
        )
    )


def pkgconfig_name_archives(context: BuildContext, pc_name: str) -> None:
    """Replace the archive paths Meson writes into `Libs` with `-l` options. Idempotent.

    FFmpeg's configure moves every argument that is not a `-l` option ahead of
    the libraries, so an archive given by path comes before the library that
    needs it and its symbols stay undefined. Archives outside the workspace are
    optional host finds that the workspace's own libraries do not use.
    """
    pc_file = _workspace_pc_file(context, pc_name)
    if pc_file is None:
        raise BuildError(f"The workspace has no '{pc_name}.pc' file.")
    original = pc_file.read_text(encoding="utf-8")
    lines = original.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("Libs:"):
            continue
        words = []
        for word in line.split():
            archive = _ARCHIVE.fullmatch(word)
            if archive is None:
                words.append(word)
            elif word.startswith(f"{context.workspace}/"):
                words += [f"-L{archive['directory']}", f"-l{archive['name']}"]
        lines[index] = " ".join(words)
    text = "\n".join(lines) + "\n"
    if text != original:
        publish_atomically(pc_file, text, mode=0o644)


def pkgconfig_add_private_lib(context: BuildContext, pc_name: str, extra_lib: str) -> None:
    """Declare a runtime the generated `.pc` omits. Idempotent.

    Several libraries bundle C++ sources but ship metadata that names no C++
    runtime, which breaks a static link through the C compiler driver with
    undefined `operator new`/`delete`. This states the dependency the way
    x265, zimg and rubberband already do, so `pkg-config --static` emits it.
    """
    if not _PC_NAME.match(pc_name):
        raise BuildError("pkgconfig_add_private_lib() received an invalid module name.")
    if not _LINKER_FLAG.match(extra_lib):
        raise BuildError("pkgconfig_add_private_lib() received an invalid linker flag.")

    pc_file = _workspace_pc_file(context, pc_name)
    if pc_file is None:
        context.logger.warn(
            f"Could not add '{extra_lib}' to the static link flags because the workspace "
            f"has no '{pc_name}.pc' file."
        )
        return

    lines = pc_file.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if line.startswith("Libs.private:"):
            if extra_lib in line.split():
                return
            lines[index] = f"{line} {extra_lib}"
            break
    else:
        lines.append(f"Libs.private: {extra_lib}")
    pc_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def first_existing(*candidates: Path) -> Path | None:
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def pkgconf_include_dir(context: BuildContext, module: str) -> str | None:
    """Resolve a module's include directory without shell globbing.

    The `.pc` file comes from a downloaded tarball, so splitting its `Cflags`
    the way a shell would means a `*` there is expanded against the current
    directory — and a file named `-Ibogus` looks exactly like an include flag.
    """
    completed = context.runner.capture(["pkg-config", "--cflags-only-I", module])
    if completed.returncode == 0:
        for token in completed.stdout.split():
            if token.startswith("-I"):
                return token[2:]
    include_dir = context.pkgconf_variable(module, "includedir")
    if include_dir:
        return include_dir
    context.logger.warn(f"pkg-config did not report a header directory for '{module}'.")
    return None


def pkgconf_library_dir(context: BuildContext, module: str) -> str | None:
    completed = context.runner.capture(["pkg-config", "--libs-only-L", module])
    if completed.returncode == 0:
        for token in completed.stdout.split():
            if token.startswith("-L"):
                return token[2:]
    library_dir = context.pkgconf_variable(module, "libdir")
    if library_dir:
        return library_dir
    context.logger.warn(f"pkg-config did not report a library directory for '{module}'.")
    return None


def pkgconf_library_file(context: BuildContext, module: str, basename: str) -> str | None:
    library_dir = pkgconf_library_dir(context, module)
    if library_dir is None:
        return None
    for suffix in (".a", ".so", ".so.0"):
        candidate = Path(library_dir) / f"lib{basename}{suffix}"
        if candidate.is_file():
            return str(candidate)
    context.logger.warn(
        f"Unable to locate 'lib{basename}' in '{library_dir}' for pkg-config module '{module}'."
    )
    return None


def workspace_or_pkgconf_include_dir(
    context: BuildContext, key: str, module: str, *workspace_artifacts: Path
) -> str | None:
    """Prefer the workspace copy when it is actually there, else the host's."""
    if context.package_enabled(key) and first_existing(*workspace_artifacts) is not None:
        return f"{context.workspace}/include"
    return pkgconf_include_dir(context, module)


def workspace_or_pkgconf_library_dir(
    context: BuildContext, key: str, module: str, *workspace_artifacts: Path
) -> str | None:
    if context.package_enabled(key):
        found = first_existing(*workspace_artifacts)
        if found is not None:
            return str(found.parent)
    return pkgconf_library_dir(context, module)


def workspace_or_pkgconf_library_file(
    context: BuildContext, key: str, module: str, basename: str, *workspace_artifacts: Path
) -> str | None:
    if context.package_enabled(key):
        found = first_existing(*workspace_artifacts)
        if found is not None:
            return str(found)
    return pkgconf_library_file(context, module, basename)


def setup_python_venv(context: BuildContext, venv_path: Path, requirements: list[str]) -> None:
    """Create a fresh isolated virtual environment and install into it.

    An existing venv is replaced, not reused: its `python` links the host
    python3, so after a host Python upgrade it runs a newer interpreter that
    sees neither its pip nor the packages installed under the old version.

    The pip invocation drops every index-redirecting variable and pins PyPI, so
    a user's global pip configuration cannot substitute a different package into
    a build that is otherwise fully specified.
    """
    if not requirements:
        raise BuildError("At least one Python package is required.")
    safe_remove_tree(venv_path, context.workspace)
    context.logger.info(f"Creating a Python virtual environment at '{venv_path}'...")
    # `python -m` puts its working directory first on sys.path, so both calls
    # run in the workspace: a `venv.py` or `pip/` package wherever the user
    # started the build would otherwise replace the module being run.
    context.execute(["python3", "-m", "venv", str(venv_path)], cwd=context.workspace)
    cache_dir = context.workspace / "python-package-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    context.logger.info(f"Installing Python packages: '{' '.join(requirements)}'.")
    context.execute(
        [
            str(venv_path / "bin/python"),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            *requirements,
        ],
        env_overrides={
            "PIP_CACHE_DIR": str(cache_dir),
            "PIP_CONFIG_FILE": "/dev/null",
            "PIP_INDEX_URL": "https://pypi.org/simple",
            "PYTHONNOUSERSITE": "1",
        },
        cwd=context.workspace,
    )


def require_release(version: str | None, package: str) -> str:
    if version is None:
        raise BuildError(
            f"Unable to resolve the latest stable release of {package}. Check upstream connectivity and the release metadata before retrying."
        )
    return version


def install_rustup(context: BuildContext) -> None:
    """Resolve and install the current stable Rust toolchain inside the workspace.

    Keeping it here rather than in the user's `~/.cargo` means a build never
    mutates a toolchain the user maintains for something else.
    """
    cargo_home = context.workspace / "rust-toolchain/cargo"
    rustup_home = context.workspace / "rust-toolchain/rustup"
    context.env["CARGO_HOME"] = str(cargo_home)
    context.env["RUSTUP_HOME"] = str(rustup_home)
    rust_version = require_release(context.versions.rust(), "Rust")
    context.env["RUSTUP_TOOLCHAIN"] = rust_version
    cargo_home.mkdir(parents=True, exist_ok=True)
    rustup_home.mkdir(parents=True, exist_ok=True)

    if not os.access(cargo_home / "bin/rustup", os.X_OK):
        # Staged in the workspace rather than $TMPDIR so the cleanup trap can
        # reach it; this is the one installer that used to escape the build root.
        handle, installer_name = tempfile.mkstemp(prefix=".rustup-init.", dir=context.workspace)
        os.close(handle)
        installer = Path(installer_name)
        context.register_temporary_path(installer)
        context.logger.info(
            "Downloading the official rustup installer into the isolated workspace..."
        )
        exit_code = context.runner.run_logged(
            [
                "curl",
                "--disable",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--tlsv1.2",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--retry",
                "3",
                "--retry-all-errors",
                "--max-time",
                "120",
                "--connect-timeout",
                str(context.download_settings.connect_timeout),
                "--output",
                str(installer),
                "https://sh.rustup.rs",
            ],
            download="rustup",
        )
        if exit_code != 0:
            installer.unlink(missing_ok=True)
            context.unregister_temporary_path(installer)
            raise BuildError(
                f"Failed to download rustup from https://sh.rustup.rs. {transfer_failure(exit_code)}"
            )
        context.execute(
            [
                "sh",
                str(installer),
                "-y",
                "--no-modify-path",
                "--default-toolchain",
                "none",
                "--profile",
                "minimal",
            ]
        )
        installer.unlink(missing_ok=True)
        context.unregister_temporary_path(installer)

    context.execute(
        [
            str(cargo_home / "bin/rustup"),
            "toolchain",
            "install",
            rust_version,
            "--profile",
            "minimal",
        ]
    )
    context.path_prepend(cargo_home / "bin")
    probe = context.runner.capture(["rustc", "--version"])
    if probe.returncode:
        raise BuildError(
            f"Expected isolated Rust '{rust_version}', but rustc --version failed ({probe_detail(probe)}). Check the Rust installation under '{cargo_home}'."
        )
    report = probe.stdout.strip()
    if not report.startswith(f"rustc {rust_version} "):
        raise BuildError(
            f"Expected isolated Rust '{rust_version}', got '{report or 'unavailable'}'. Check the compiler under '{cargo_home}/bin'."
        )
    context.logger.info(f"Using isolated '{report}'.")


def check_and_install_cargo_c(context: BuildContext) -> None:
    cargo_c_version = require_release(context.versions.cargo_c(), "cargo-c")
    cargo_c_root = context.workspace / "cargo-tools"
    context.path_prepend(cargo_c_root / "bin")

    def installed_version(*, required: bool = False) -> str:
        probe = context.runner.capture(["cargo", "cinstall", "--version"])
        if probe.returncode:
            if required:
                raise BuildError(
                    f"cargo-c installation did not produce a working cargo cinstall command ({probe_detail(probe)}). Check '{cargo_c_root}/bin'."
                )
            return ""
        parts = probe.stdout.split("\n", 1)[0].split()
        return parts[1] if len(parts) > 1 else ""

    if installed_version() == cargo_c_version:
        context.logger.info(f"Using cargo-c '{cargo_c_version}'.")
        return
    context.logger.info(f"Installing cargo-c '{cargo_c_version}' into the isolated workspace...")
    context.execute(
        [
            "cargo",
            "install",
            "--jobs",
            str(context.build_threads),
            "--force",
            "--locked",
            "--root",
            str(cargo_c_root),
            "--version",
            cargo_c_version,
            "cargo-c",
        ]
    )
    context.path_prepend(cargo_c_root / "bin")
    actual = installed_version(required=True)
    if actual != cargo_c_version:
        raise BuildError(
            f"cargo-c installation did not produce the requested version '{cargo_c_version}'. Found '{actual or 'no version'}'. Check '{cargo_c_root}/bin'."
        )
