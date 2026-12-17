import os
import re
import site
import subprocess
import sys
import sysconfig
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from domovoy.core.configuration import get_main_config
from domovoy.core.logging import get_logger

_logcore = get_logger(__name__)

# How long (seconds) we allow a single pip-install subprocess to run
# before treating it as a hung index and aborting with an error.
_INSTALL_TIMEOUT_SECONDS = 300


# Fixed in-image location for runtime installs. Mount a volume here to make
# installs persist across container recreation; unmounted it is overlay fs
# (survives restarts, rebuilt with the container).
_RUNTIME_SITE_DEFAULT = Path("/var/lib/domovoy/runtime-site")


def _runtime_site_base_candidates() -> list[Path]:
    """Candidate base directories for the runtime site, in priority order.

    1. DOMOVOY_RUNTIME_SITE env var (explicit override).
    2. /var/lib/domovoy/runtime-site — dedicated path baked into the image;
       mount a volume there for persistence across container recreation.
    3. HOME — last resort for non-container setups.
    """
    override = os.environ.get("DOMOVOY_RUNTIME_SITE")
    if override:
        return [Path(override)]
    return [
        _RUNTIME_SITE_DEFAULT,
        Path.home() / ".domovoy-runtime-site",
    ]


def _get_runtime_site_dir() -> Path | None:
    """Return a writable directory for runtime installs, or None to use the venv.

    In the hardened container the venv is root-owned and read-only, so runtime
    dependency installs go to a separate writable directory added to sys.path.
    The directory is suffixed with the Python ABI version so packages compiled
    for one interpreter are never loaded by another after an image upgrade.
    """
    site_packages = sysconfig.get_paths()["purelib"]
    if os.access(site_packages, os.W_OK):
        return None

    python_tag = f"py{sys.version_info.major}.{sys.version_info.minor}"
    last_error: OSError | None = None
    for base in _runtime_site_base_candidates():
        runtime_site = base / python_tag
        try:
            runtime_site.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            last_error = e
            continue
        if not os.access(runtime_site, os.W_OK):
            continue
        if str(runtime_site) not in sys.path:
            # addsitedir (rather than a bare sys.path entry) processes .pth files too.
            site.addsitedir(str(runtime_site))
        _logcore.info(
            "Environment site-packages is read-only; installing runtime dependencies into {dir}",
            dir=runtime_site,
        )
        return runtime_site

    _logcore.error(
        "Environment site-packages is read-only and no writable runtime-site "
        "candidate was found (last error: {error}). Runtime dependency "
        "installation will fail.",
        error=last_error,
    )
    return None


def _build_install_command(args: list[str]) -> list[str]:
    command = ["uv", "pip", "install", *args]
    runtime_site = _get_runtime_site_dir()
    if runtime_site is not None:
        command.extend(["--python", sys.executable, "--target", str(runtime_site)])
    return command


def build_install_command(args: list[str], target: Path | None = None) -> list[str]:
    """Return the uv command the startup install uses (app-sync installs with it too).

    With target, install into that directory instead, with the same interpreter.
    """
    if target is None:
        return _build_install_command(args)
    return ["uv", "pip", "install", *args, "--python", sys.executable, "--target", str(target)]


def runtime_site_path() -> Path | None:
    """Return the runtime site the engine imports installs from, or None when it installs into its venv.

    No side effects: app-sync uses it to stage installs beside it.
    """
    if os.access(sysconfig.get_paths()["purelib"], os.W_OK):
        return None
    python_tag = f"py{sys.version_info.major}.{sys.version_info.minor}"
    for base in _runtime_site_base_candidates():
        if base.is_dir() and os.access(base, os.W_OK):
            return base / python_tag
    return None


def install_requirements() -> None:
    main_config = get_main_config()

    # Activate the runtime site unconditionally so packages installed on a
    # previous run are importable even when installation is skipped now.
    _get_runtime_site_dir()

    if not main_config.install_pip_dependencies:
        _logcore.critical("Installing Packages from Apps Folder is disabled on Config")
        return

    __install_from_pyproject()

    __install_from_requirements_files()


def _run_install_command(command: list[str], label: str) -> subprocess.CompletedProcess[str] | None:
    """Run a uv pip install command with a timeout, logging on uv-not-found or timeout.

    uses a timeout so a hung index does not stall startup forever.
    Returns the CompletedProcess on success/failure, or None if uv was missing
    or the command timed out.
    """
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=_INSTALL_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        _logcore.error(
            "uv binary not found in PATH -- skipping pip install for {label}. "
            "Install uv or set install_pip_dependencies: false in config.yml.",
            label=label,
        )
        return None
    except subprocess.TimeoutExpired:
        _logcore.error(
            "uv pip install timed out after {timeout}s for {label}. Check your package index and network connectivity.",
            timeout=_INSTALL_TIMEOUT_SECONDS,
            label=label,
        )
        return None


def __install_from_requirements_files() -> None:
    _logcore.info("Installing Packages from Apps Folder")
    app_folder = get_main_config().app_path
    # Path.glob() returns a generator which is always truthy; convert
    # to a list so the "no files" branch is actually reachable.
    files = list(Path(app_folder).glob("**/requirements*.txt"))

    if not files:
        _logcore.info(
            "No requirements.txt files discovered inside {app_folder}",
            app_folder=app_folder,
        )
        return

    for file in files:
        _logcore.info("Processing package dependencies from: {file}", file=file)

        command = _build_install_command(["-r", str(file)])

        result = _run_install_command(command, str(file))
        if result is None:
            continue

        if result.returncode == 0:
            _logcore.info(f"{file} -- stdout:\n" + result.stdout + "\n" + result.stderr)
        else:
            _logcore.error(f"{file} -- stdout:\n" + result.stdout + "\n" + result.stderr)


def __install_from_pyproject() -> None:
    # Check app_path first, then fall back to CWD so installed packages
    # match what the user's app tree declared rather than wherever the process
    # was launched from.
    app_folder = get_main_config().app_path
    pyproject_file = Path(app_folder) / "pyproject.toml"
    if not pyproject_file.exists():
        pyproject_file = Path("pyproject.toml")

    if not pyproject_file.exists():
        _logcore.info(
            "No pyproject.toml found in {path}, skipping",
            path=pyproject_file.parent.absolute(),
        )
        return

    with pyproject_file.open("rb") as f:
        pyproject = tomllib.load(f)

    deps = pyproject.get("project", {}).get("dependencies", [])
    if not deps:
        _logcore.info("No [project] dependencies found in pyproject.toml, skipping")
        return

    _logcore.info("Installing {count} dependencies from pyproject.toml (excluding dev groups)", count=len(deps))

    command = _build_install_command(deps)

    result = _run_install_command(command, "pyproject.toml")
    if result is None:
        return

    if result.returncode == 0:
        _logcore.info("uv pip install completed successfully:\n" + result.stdout + "\n" + result.stderr)
        _log_installed_versions(deps)
    else:
        _logcore.error("uv pip install failed:\n" + result.stdout + "\n" + result.stderr)


def _extract_package_name(dep: str) -> str:
    """Extract the package name from a PEP 508 dependency string."""
    return re.split(r"[><=!~\[;\s]", dep, maxsplit=1)[0].strip()


def _log_installed_versions(deps: list[str]) -> None:
    for dep in deps:
        name = _extract_package_name(dep)
        try:
            ver = version(name)
            _logcore.info("  {name}=={version}", name=name, version=ver)
        except PackageNotFoundError:
            _logcore.warning("  {name}: version not found", name=name)
