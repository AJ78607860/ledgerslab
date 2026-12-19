class ConfigError(ValueError):
    """A malformed config; the message starts with "line N:"."""


def parse(text: str) -> dict:
    raise NotImplementedError
