class DomovoyError(Exception): ...


class DomovoyAsyncError(DomovoyError): ...


class DomovoySchedulerError(DomovoyError): ...


class DomovoyTimerError(DomovoyError): ...


class DomovoyStateMachineError(DomovoyError): ...


class DomovoyUnknownPluginError(DomovoyError): ...


class DomovoyLogOnlyOnDebugWhenUncaughtError(Exception): ...


class DomovoyConfigurationError(DomovoyError): ...


class DomovoyHassNotEnabledError(DomovoyError):
    def __init__(self) -> None:
        super().__init__(
            "Home Assistant is not configured. Set 'hass_url' and 'hass_access_token' in config.yml"
            " to enable Home Assistant functionality.",
        )


class DomovoyWebhooksDisabledError(DomovoyError):
    def __init__(self) -> None:
        super().__init__(
            "Webhooks are disabled in the webapi configuration. Set 'webapi.webhooks.enabled: true'"
            " in config.yml to enable webhook functionality.",
        )


class DomovoyMqttNotEnabledError(DomovoyError):
    """Raised when an app uses ``self.mqtt`` without an ``mqtt:`` config block."""

    def __init__(self) -> None:
        super().__init__(
            "MQTT is not configured. Set the 'mqtt' section (at minimum 'mqtt.host') in config.yml"
            " to enable MQTT functionality.",
        )
