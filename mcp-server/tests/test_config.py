import pytest

from renewal_mcp.config import ConfigError, Settings

TOKEN = "t" * 32


def test_token_is_required_by_default():
    with pytest.raises(ConfigError, match="MCP_AUTH_TOKEN"):
        Settings.from_env({})


def test_short_token_is_refused():
    with pytest.raises(ConfigError, match="24 characters"):
        Settings.from_env({"MCP_AUTH_TOKEN": "short"})


def test_anonymous_mode_needs_an_explicit_switch():
    settings = Settings.from_env({"MCP_ALLOW_ANONYMOUS": "true"})
    assert settings.auth_token is None


def test_values_are_read_from_the_environment():
    settings = Settings.from_env(
        {
            "MCP_AUTH_TOKEN": TOKEN,
            "RENEWAL_API_URL": "http://renewal-desk:8000/",
            "MCP_ALLOWED_HOSTS": "mcp.example.com, svc.ns.svc.cluster.local ,",
            "API_TIMEOUT_S": "30",
            "PORT": "9000",
        }
    )
    assert settings.api_base_url == "http://renewal-desk:8000"
    assert settings.allowed_hosts == ("mcp.example.com", "svc.ns.svc.cluster.local")
    assert (settings.api_timeout_s, settings.port) == (30.0, 9000)
