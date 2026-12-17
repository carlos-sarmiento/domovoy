from domovoy.core.services.secrets.exceptions import (
    SecretNotFoundError,
    SecretsUnavailableError,
)


def test_secrets_unavailable_error_is_domovoy_error():
    from domovoy.core.errors import DomovoyError

    err = SecretsUnavailableError()
    assert isinstance(err, DomovoyError)
    assert "not available" in str(err).lower() or "unavailable" in str(err).lower()


def test_secret_not_found_error_includes_key_name():
    err = SecretNotFoundError("my_api_key")
    assert "my_api_key" in str(err)


def test_secret_not_found_error_is_domovoy_error():
    from domovoy.core.errors import DomovoyError

    err = SecretNotFoundError("key")
    assert isinstance(err, DomovoyError)
