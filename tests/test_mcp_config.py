import pytest
from serde.yaml import from_yaml

from domovoy.core.configuration import GraphQLConfig, McpConfig, WebApiConfig, WebhooksConfig
from domovoy.core.services.secrets.secret_ref import SecretRef


def test_mcp_config_defaults_disabled():
    cfg = McpConfig()
    assert cfg.enabled is False
    assert cfg.auth_required is True
    assert cfg.auth_token is None


def test_webapi_config_defaults_no_mcp():
    cfg = WebApiConfig()
    assert cfg.mcp.enabled is False
    assert cfg.address == "127.0.0.1"


def test_webapi_config_loads_mcp_from_yaml():
    yaml = """
port: 8081
address: 0.0.0.0
mcp:
  enabled: true
  auth_token: secret-token
"""
    cfg = from_yaml(WebApiConfig, yaml)
    assert cfg.mcp.enabled is True
    assert cfg.mcp.auth_token == "secret-token"  # noqa: S105


def test_mcp_enabled_with_required_auth_without_token_is_invalid():
    cfg = McpConfig(enabled=True, auth_token=None)
    with pytest.raises(ValueError, match="auth_token is required"):
        cfg.validate()


def test_mcp_enabled_without_auth_does_not_require_token():
    cfg = McpConfig(enabled=True, auth_required=False, auth_token=None)
    cfg.validate()


def test_mcp_auth_token_accepts_secret_ref():
    cfg = McpConfig(enabled=True, auth_token=SecretRef("mcp.token"))
    cfg.validate()


def test_graphql_requires_auth_token_by_default_regardless_of_bind_address():
    cfg = WebApiConfig(graphql=GraphQLConfig(enabled=True), webhooks=WebhooksConfig(enabled=False))
    with pytest.raises(ValueError, match=r"webapi\.auth_token"):
        cfg.validate()


def test_graphql_auth_can_be_explicitly_disabled():
    cfg = WebApiConfig(
        graphql=GraphQLConfig(enabled=True, auth_required=False),
        webhooks=WebhooksConfig(enabled=False),
    )
    cfg.validate()


def test_webhook_requires_auth_token_by_default_regardless_of_bind_address():
    cfg = WebApiConfig(
        graphql=GraphQLConfig(enabled=False),
        webhooks=WebhooksConfig(enabled=True),
    )
    with pytest.raises(ValueError, match="webhook"):
        cfg.validate()


def test_webhook_auth_can_be_explicitly_disabled():
    cfg = WebApiConfig(
        graphql=GraphQLConfig(enabled=False),
        webhooks=WebhooksConfig(enabled=True, auth_required=False),
    )
    cfg.validate()


def test_bind_address_does_not_require_extra_acknowledgement_when_authenticated():
    cfg = WebApiConfig(
        address="0.0.0.0",  # noqa: S104
        auth_token="web-token",
    )
    cfg.validate()


def test_bind_address_does_not_require_extra_acknowledgement_when_auth_is_disabled():
    cfg = WebApiConfig(
        address="0.0.0.0",  # noqa: S104
        graphql=GraphQLConfig(auth_required=False),
        webhooks=WebhooksConfig(auth_required=False),
    )
    cfg.validate()


def test_mcp_log_level_default_is_debug():
    assert McpConfig().log_level == "DEBUG"


def test_mcp_log_buffer_size_default_is_5000():
    assert McpConfig().log_buffer_size == 5000


def test_mcp_config_loads_log_settings_from_yaml():
    yaml = """
mcp:
  enabled: true
  auth_token: secret-token
  log_level: trace
  log_buffer_size: 50000
"""
    cfg = from_yaml(WebApiConfig, yaml)
    assert cfg.mcp.log_level == "trace"
    assert cfg.mcp.log_buffer_size == 50000


def test_mcp_log_level_invalid_value_raises():
    cfg = McpConfig(enabled=True, auth_token="t", log_level="loud")
    with pytest.raises(ValueError, match=r"webapi\.mcp\.log_level must be one of"):
        cfg.validate()


def test_mcp_log_level_accepts_trace():
    # Project-specific TRACE level — would fail under stdlib logging.getLevelNamesMapping alone.
    McpConfig(enabled=True, auth_token="t", log_level="trace").validate()


def test_mcp_log_buffer_size_zero_raises():
    cfg = McpConfig(enabled=True, auth_token="t", log_buffer_size=0)
    with pytest.raises(ValueError, match="log_buffer_size must be >= 1"):
        cfg.validate()


def test_mcp_instance_name_default():
    assert McpConfig().instance_name == "domovoy"


def test_mcp_instance_name_loads_from_yaml():
    yaml = """
mcp:
  enabled: true
  auth_token: t
  instance_name: my-home
"""
    cfg = from_yaml(WebApiConfig, yaml)
    assert cfg.mcp.instance_name == "my-home"


def test_mcp_instance_name_empty_raises():
    cfg = McpConfig(enabled=True, auth_token="t", instance_name="")
    with pytest.raises(ValueError, match=r"webapi\.mcp\.instance_name must be a non-empty string"):
        cfg.validate()


def test_mcp_require_activation_default_true():
    assert McpConfig().require_activation is True


def test_mcp_require_activation_loads_from_yaml():
    yaml = """
mcp:
  enabled: true
  auth_token: t
  require_activation: false
"""
    cfg = from_yaml(WebApiConfig, yaml)
    assert cfg.mcp.require_activation is False
