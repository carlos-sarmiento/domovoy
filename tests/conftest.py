from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper


def _build_app_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    """Shared builder for AppWrapper test doubles.

    Kept here so that both conftest fixtures and the ``make_app_wrapper`` factory
    delegate to a single implementation — when ``AppWrapper``'s signature changes,
    only this function needs updating.
    """
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


@pytest.fixture
def mock_app_wrapper() -> AppWrapper:
    """Create a minimal AppWrapper (RUNNING) for testing plugins."""
    return _build_app_wrapper()


@pytest.fixture
def make_app_wrapper() -> Callable[..., AppWrapper]:
    """Return the shared AppWrapper builder, optionally called with ``status=``."""
    return _build_app_wrapper
