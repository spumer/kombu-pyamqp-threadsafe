"""Подключение интеграционных тестов к RabbitMQ Management API."""

import base64
import http.client
import ipaddress
import json
import os
from http import HTTPStatus

import pytest


def _loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _management_endpoint(host, optional=False):
    port = os.getenv("PYTEST_RABBITMQ_MANAGEMENT_PORT")
    scheme = os.getenv("PYTEST_RABBITMQ_MANAGEMENT_SCHEME")
    required = (
        port is not None
        or scheme is not None
        or (os.getenv("PYTEST_RABBITMQ_REQUIRE_MANAGEMENT") == "1")
    )
    scheme = scheme if scheme is not None else "http"
    if scheme not in {"http", "https"}:
        pytest.fail("Management scheme must be http or https")
    host = host.removeprefix("[").removesuffix("]")
    if scheme == "http":
        if host == "localhost":
            host = "127.0.0.1"
        if not _loopback(host):
            message = "RabbitMQ Management API requires HTTPS for a non-loopback broker"
            if required:
                pytest.fail(message)
            if optional:
                return None
            pytest.skip(message)
    port = int(port) if port is not None else 15672
    if not 0 < port < 2**16:
        pytest.fail("Invalid RabbitMQ Management API port")
    return host, port, scheme, required


def management(host, username, password, *, optional=False):
    """Returns a ``request(method, path)`` function for the RabbitMQ Management API.

    Without the plugin a scenario is skipped, unless ``optional`` is set: then None
    comes back and the caller goes without its broker-side observation.
    """
    endpoint = _management_endpoint(host, optional=optional)
    if endpoint is None:
        return None
    host, port, scheme, required = endpoint
    address = f"[{host}]" if ":" in host else host
    base_url = f"{scheme}://{address}:{port}/api"
    auth = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
    connect = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection

    def unavailable(reason):
        if not optional:
            pytest.skip(f"RabbitMQ Management API unavailable at {base_url}: {reason}")

    def request(method, path, *, probe=False):
        # http.client connects directly and never follows redirects.
        client = connect(host, port, timeout=2)
        url = base_url + path
        try:
            client.request(method, "/api" + path, headers={"Authorization": auth})
            with client.getresponse() as response:
                if probe and not required and response.status == HTTPStatus.NOT_FOUND:
                    unavailable(f"HTTP {HTTPStatus.NOT_FOUND}")
                    return None
                if response.status not in {HTTPStatus.OK, HTTPStatus.NO_CONTENT}:
                    pytest.fail(f"RabbitMQ Management API {method} {url}: HTTP {response.status}")
                return json.load(response) if method == "GET" else None
        except OSError as exc:
            if probe and not required and isinstance(exc, ConnectionRefusedError):
                unavailable(str(exc))
                return None
            pytest.fail(f"RabbitMQ Management API {method} {url}: {exc}")
        finally:
            client.close()

    if request("GET", "/overview", probe=True) is None:
        return None
    return request


def test_management_uses_published_port(monkeypatch):
    """Явный порт делает проверку обязательной даже без отдельного флага."""
    monkeypatch.setenv("PYTEST_RABBITMQ_MANAGEMENT_PORT", "15673")
    monkeypatch.delenv("PYTEST_RABBITMQ_REQUIRE_MANAGEMENT", raising=False)
    monkeypatch.delenv("PYTEST_RABBITMQ_MANAGEMENT_SCHEME", raising=False)
    assert _management_endpoint("localhost") == ("127.0.0.1", 15673, "http", True)


def test_required_management_refuses_plain_http_outside_loopback(monkeypatch):
    """Проверка адреса предшествует передаче учётных данных."""
    monkeypatch.setenv("PYTEST_RABBITMQ_REQUIRE_MANAGEMENT", "1")
    monkeypatch.setenv("PYTEST_RABBITMQ_MANAGEMENT_SCHEME", "http")
    with pytest.raises(pytest.fail.Exception, match="requires HTTPS"):
        _management_endpoint("broker.invalid")
