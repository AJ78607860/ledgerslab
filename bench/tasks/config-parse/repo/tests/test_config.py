from tool.config import ConfigError


def test_error_type():
    assert issubclass(ConfigError, ValueError)
