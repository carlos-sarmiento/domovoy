from serde.yaml import from_yaml

from domovoy.core.configuration import MainConfig


class TestSecretsConfig:
    def test_config_without_secrets_section(self):
        yaml_str = """
app_suffix: _apps
timezone: UTC
app_path: ./apps
install_pip_dependencies: false
"""
        config = from_yaml(MainConfig, yaml_str)
        assert config.secrets is None

    def test_config_with_secrets_file_only(self):
        yaml_str = """
app_suffix: _apps
timezone: UTC
app_path: ./apps
install_pip_dependencies: false
secrets:
  file: ./secrets.yml
"""
        config = from_yaml(MainConfig, yaml_str)
        assert config.secrets is not None
        assert config.secrets.file == "./secrets.yml"
        assert config.secrets.vault_password_file is None

    def test_config_with_secrets_file_and_password_file(self):
        yaml_str = """
app_suffix: _apps
timezone: UTC
app_path: ./apps
install_pip_dependencies: false
secrets:
  file: ./secrets.yml
  vault_password_file: ./.vault_pass
"""
        config = from_yaml(MainConfig, yaml_str)
        assert config.secrets is not None
        assert config.secrets.file == "./secrets.yml"
        assert config.secrets.vault_password_file == "./.vault_pass"
