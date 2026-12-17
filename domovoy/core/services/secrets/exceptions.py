from domovoy.core.errors import DomovoyError


class SecretsUnavailableError(DomovoyError):
    def __init__(self) -> None:
        super().__init__(
            "Secrets vault is not available. Check that 'secrets.file' is configured in config.yml"
            " and the file can be read/decrypted.",
        )


class SecretNotFoundError(DomovoyError):
    def __init__(self, key: str) -> None:
        super().__init__(f"Secret '{key}' not found in the secrets vault.")
        self.key = key


class SecretTypeError(DomovoyError):
    """Raised when a secret value exists but is not a string.

    PyYAML 1.1 silently converts unquoted values such as ``0123``
    (octal integer -> 83), ``yes``/``no`` (booleans -> True/False), and plain
    integers to Python types.  Returning ``str(value)`` would silently corrupt
    the secret; instead we raise this error so the user gets an actionable
    message telling them to quote the value in the secrets file.
    """

    def __init__(self, key: str, actual_type: type) -> None:
        super().__init__(
            f"Secret '{key}' has type {actual_type.__name__!r} instead of str. "
            "PyYAML may have parsed it as a non-string scalar (e.g. a boolean, integer, or list). "
            "Wrap the value in quotes in the secrets file to force it to be treated as a string.",
        )
        self.key = key
