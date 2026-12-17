from __future__ import annotations

from unittest.mock import AsyncMock

from domovoy.plugins.meta import MetaPlugin
from domovoy.plugins.plugins import AppPlugin


class FakePlugin(AppPlugin):
    pass


class TestMetaPluginGetPlugin:
    def test_get_plugin_returns_registered_plugin(self, mock_app_wrapper):
        """get_plugin should return the plugin when found."""
        fake_plugin = FakePlugin("fake", mock_app_wrapper)
        mock_app_wrapper.register_plugin(fake_plugin, "fake")

        meta = MetaPlugin("meta", mock_app_wrapper, AsyncMock())
        result = meta.get_plugin(FakePlugin)

        assert result is fake_plugin

    def test_get_plugin_returns_none_for_missing_plugin(self, mock_app_wrapper):
        """get_plugin should return None when the plugin type is not registered."""
        meta = MetaPlugin("meta", mock_app_wrapper, AsyncMock())
        result = meta.get_plugin(FakePlugin)

        assert result is None

    def test_get_plugin_returns_named_plugin(self, mock_app_wrapper):
        """get_plugin should return the correct plugin when looked up by name."""
        plugin_a = FakePlugin("a", mock_app_wrapper)
        plugin_b = FakePlugin("b", mock_app_wrapper)
        mock_app_wrapper.register_plugin(plugin_a, "a")
        mock_app_wrapper.register_plugin(plugin_b, "b")

        meta = MetaPlugin("meta", mock_app_wrapper, AsyncMock())
        result = meta.get_plugin(FakePlugin, "b")

        assert result is plugin_b

    def test_get_plugin_returns_none_for_wrong_name(self, mock_app_wrapper):
        """get_plugin should return None if name doesn't match any registered plugin."""
        plugin_a = FakePlugin("a", mock_app_wrapper)
        mock_app_wrapper.register_plugin(plugin_a, "a")

        meta = MetaPlugin("meta", mock_app_wrapper, AsyncMock())
        result = meta.get_plugin(FakePlugin, "nonexistent")

        assert result is None
