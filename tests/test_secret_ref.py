import pytest

from domovoy.core.services.secrets.exceptions import (
    SecretNotFoundError,
    SecretsUnavailableError,
)
from domovoy.core.services.secrets.secret_ref import SecretRef


class TestSecretRefUnbound:
    def test_value_raises_when_no_vault_bound(self):
        ref = SecretRef("my_key")
        with pytest.raises(SecretsUnavailableError):
            _ = ref.value

    def test_str_does_not_raise_or_leak_when_no_vault_bound(self):
        # str() must never resolve the value; an unbound SecretRef must
        # return its repr form, not raise SecretsUnavailableError.
        ref = SecretRef("my_key")
        result = str(ref)
        assert "my_key" in result
        assert "SecretRef" in result

    def test_repr_never_exposes_value(self):
        ref = SecretRef("my_key")
        assert repr(ref) == 'SecretRef("my_key")'

    def test_key_is_stored(self):
        ref = SecretRef("some.nested.key")
        assert ref.key == "some.nested.key"


class TestSecretRefBound:
    def _make_vault_getter(self, data: dict):
        """Create a simple vault getter function for testing."""

        def getter(key: str) -> str:
            parts = key.split(".")
            current = data
            for part in parts:
                if not isinstance(current, dict) or part not in current:
                    raise SecretNotFoundError(key)
                current = current[part]
            if not isinstance(current, str):
                raise SecretNotFoundError(key)
            return current

        return getter

    def test_value_resolves_from_vault(self):
        ref = SecretRef("api_key")
        ref._bind(self._make_vault_getter({"api_key": "secret123"}))
        assert ref.value == "secret123"

    def test_str_does_not_resolve_value_even_when_bound(self):
        # str() must NEVER resolve the plaintext — even when bound.
        # Callers that need the value must use .value explicitly.
        ref = SecretRef("api_key")
        ref._bind(self._make_vault_getter({"api_key": "secret123"}))
        result = str(ref)
        assert "secret123" not in result
        assert "api_key" in result

    def test_nested_key_resolves(self):
        ref = SecretRef("service.api_key")
        ref._bind(self._make_vault_getter({"service": {"api_key": "nested_secret"}}))
        assert ref.value == "nested_secret"

    def test_missing_key_raises_not_found(self):
        ref = SecretRef("missing_key")
        ref._bind(self._make_vault_getter({"other": "value"}))
        with pytest.raises(SecretNotFoundError):
            _ = ref.value

    def test_fstring_interpolation_does_not_expose_value(self):
        # F-string interpolation calls __format__ which delegates to __str__,
        # so an f-string must NOT disclose the secret.
        ref = SecretRef("token")
        ref._bind(self._make_vault_getter({"token": "abc123"}))
        result = f"Bearer {ref}"
        assert "abc123" not in result
        assert "SecretRef" in result
