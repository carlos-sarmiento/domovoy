from domovoy.core.errors import DomovoyError


class ServentMissingRegistrationError(DomovoyError): ...


class ServentInvalidConfigurationError(DomovoyError): ...


class ServentCreationTimeoutError(DomovoyError): ...


class ServentRemovalError(DomovoyError):
    """Raised when ``remove_entity`` fails to remove a servent entity.

    Possible causes: entity is actively owned by a running app and must be
    released before removal (pass ``force=True`` to override), or the component
    returned an error during the removal service call.
    """


class ServentNotFoundError(DomovoyError):
    """Raised when ``remove_entity`` is called with a servent_id that does not exist.

    The servent_id was not found in either the Domovoy inventory or the HA entity registry.
    """
