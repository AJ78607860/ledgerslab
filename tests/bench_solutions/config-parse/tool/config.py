import re

KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class ConfigError(ValueError):
    """A malformed config; the message starts with "line N:"."""


def parse(text: str) -> dict:
    out = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"line {number}: expected key = value")
        key, value = (part.strip() for part in line.split("=", 1))
        if not KEY.fullmatch(key):
            raise ConfigError(f"line {number}: bad key {key!r}")
        if value.startswith('"'):
            end = value.find('"', 1)
            if end < 0:
                raise ConfigError(f"line {number}: unclosed quote")
            rest = value[end + 1:].strip()
            if rest and not rest.startswith("#"):
                raise ConfigError(f"line {number}: text after a quoted value")
            value = value[1:end]
        elif value.startswith("#"):
            value = ""
        elif " #" in value:
            value = value[:value.index(" #")].rstrip()
        if key in out:
            raise ConfigError(f"line {number}: {key} is repeated")
        out[key] = value
    return out
