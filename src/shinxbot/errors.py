"""Domain exceptions."""


class ShinxError(Exception):
    """Base class for expected shinxbot failures."""


class ConfigError(ShinxError):
    """Configuration is missing or invalid."""


class OneBotError(ShinxError):
    """The OneBot implementation returned an error or was unreachable."""

    def __init__(self, message: str, *, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class PluginError(ShinxError):
    """A plugin could not be discovered, loaded or operated."""


class MigrationError(ShinxError):
    """Legacy data could not be imported."""


__all__ = ["ConfigError", "MigrationError", "OneBotError", "PluginError", "ShinxError"]
