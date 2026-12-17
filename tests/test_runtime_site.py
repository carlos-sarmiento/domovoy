"""Runtime-site selection for pip installs in read-only environments.

The hardened container has a root-owned, read-only venv, so runtime installs
go to a writable directory added to sys.path: /var/lib/domovoy/runtime-site
(baked into the image, volume-mountable for persistence), falling back to
HOME for non-container setups. Never /config — that volume is user data.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

from domovoy.core.services import pip_dependencies as pd

_PY_TAG = f"py{sys.version_info.major}.{sys.version_info.minor}"


def test_writable_site_packages_uses_venv() -> None:
    with patch.object(pd.os, "access", return_value=True):
        assert pd._get_runtime_site_dir() is None  # noqa: SLF001


def test_env_override_wins(tmp_path: Path) -> None:
    override = tmp_path / "override"
    with (
        patch.dict(pd.os.environ, {"DOMOVOY_RUNTIME_SITE": str(override)}),
        patch.object(pd.os, "access", side_effect=lambda p, _m: str(p) != pd.sysconfig.get_paths()["purelib"]),
    ):
        result = pd._get_runtime_site_dir()  # noqa: SLF001
    assert result == override / _PY_TAG
    assert result is not None and result.is_dir()


def test_prefers_dedicated_dir_over_home(tmp_path: Path) -> None:
    dedicated = tmp_path / "var-lib-domovoy"
    with (
        patch.object(pd, "_RUNTIME_SITE_DEFAULT", dedicated),
        patch.object(pd.os, "access", side_effect=lambda p, _m: str(p) != pd.sysconfig.get_paths()["purelib"]),
    ):
        pd.os.environ.pop("DOMOVOY_RUNTIME_SITE", None)
        result = pd._get_runtime_site_dir()  # noqa: SLF001
    assert result == dedicated / _PY_TAG
    assert result is not None and result.is_dir()


def test_falls_back_to_home_when_dedicated_unwritable(tmp_path: Path) -> None:
    dedicated = tmp_path / "var-lib-domovoy"
    home = tmp_path / "home"
    home.mkdir()

    def fake_access(p: object, _m: int) -> bool:
        if str(p) == pd.sysconfig.get_paths()["purelib"]:
            return False
        return not str(p).startswith(str(dedicated))

    def fake_mkdir(self: Path, *, parents: bool = False, exist_ok: bool = False) -> None:
        if str(self).startswith(str(dedicated)):
            raise PermissionError(13, "Permission denied", str(self))
        Path.mkdir.__wrapped__(self, parents=parents, exist_ok=exist_ok)  # type: ignore[attr-defined]

    with (
        patch.object(pd, "_RUNTIME_SITE_DEFAULT", dedicated),
        patch.object(pd.os, "access", side_effect=fake_access),
        patch.object(pd.Path, "home", return_value=home),
    ):
        pd.os.environ.pop("DOMOVOY_RUNTIME_SITE", None)
        result = pd._get_runtime_site_dir()  # noqa: SLF001
    assert result == home / ".domovoy-runtime-site" / _PY_TAG


def test_never_uses_config_volume(tmp_path: Path) -> None:
    """The candidate list must not derive from app_path (/config is user data)."""
    candidates = pd._runtime_site_base_candidates()  # noqa: SLF001
    assert candidates == [pd._RUNTIME_SITE_DEFAULT, Path.home() / ".domovoy-runtime-site"]  # noqa: SLF001


def test_install_command_targets_runtime_site(tmp_path: Path) -> None:
    override = tmp_path / "site"
    with (
        patch.dict(pd.os.environ, {"DOMOVOY_RUNTIME_SITE": str(override)}),
        patch.object(pd.os, "access", side_effect=lambda p, _m: str(p) != pd.sysconfig.get_paths()["purelib"]),
    ):
        command = pd._build_install_command(["somepkg"])  # noqa: SLF001
    assert command[:4] == ["uv", "pip", "install", "somepkg"]
    assert "--target" in command
    assert command[command.index("--target") + 1] == str(override / _PY_TAG)
