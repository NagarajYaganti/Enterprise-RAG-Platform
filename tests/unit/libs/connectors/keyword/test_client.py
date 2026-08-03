import pytest
from connectors.keyword.client import OpenSearchSettings, get_opensearch_client


def test_opensearch_settings_defaults_to_localhost() -> None:
    settings = OpenSearchSettings()
    assert settings.opensearch_host == "localhost"
    assert settings.opensearch_port == 9200


def test_opensearch_env_vars_override_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENSEARCH_HOST", "os-host")
    monkeypatch.setenv("OPENSEARCH_PORT", "9999")
    settings = OpenSearchSettings()
    assert settings.opensearch_host == "os-host"
    assert settings.opensearch_port == 9999


def test_get_opensearch_client_uses_the_env_configured_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENSEARCH_HOST", "os-host")
    monkeypatch.setenv("OPENSEARCH_PORT", "9999")
    client = get_opensearch_client()
    assert client.transport.hosts == [{"host": "os-host", "port": 9999}]


def test_get_opensearch_client_explicit_args_override_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENSEARCH_HOST", "os-host")
    monkeypatch.setenv("OPENSEARCH_PORT", "9999")
    client = get_opensearch_client(host="explicit-host", port=1234)
    assert client.transport.hosts == [{"host": "explicit-host", "port": 1234}]


def test_get_opensearch_client_defaults_to_an_explicit_thirty_second_timeout_and_retries() -> None:
    client = get_opensearch_client()
    assert client.transport.connection_pool.connections[0].timeout == 30
    assert client.transport.retry_on_timeout is True


def test_get_opensearch_client_timeout_is_configurable() -> None:
    client = get_opensearch_client(settings=OpenSearchSettings(opensearch_timeout=5))
    assert client.transport.connection_pool.connections[0].timeout == 5
