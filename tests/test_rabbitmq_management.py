"""Проверки адреса RabbitMQ Management API."""

import pytest

from rabbitmq_management import management_endpoint


def test_management_uses_published_port(monkeypatch):
    """Явный порт делает проверку обязательной даже без отдельного флага."""
    monkeypatch.setenv("PYTEST_RABBITMQ_MANAGEMENT_PORT", "15673")
    monkeypatch.delenv("PYTEST_RABBITMQ_REQUIRE_MANAGEMENT", raising=False)
    monkeypatch.delenv("PYTEST_RABBITMQ_MANAGEMENT_SCHEME", raising=False)
    assert management_endpoint("localhost") == ("127.0.0.1", 15673, "http", True)


def test_required_management_refuses_plain_http_outside_loopback(monkeypatch):
    """Проверка адреса предшествует передаче учётных данных."""
    monkeypatch.setenv("PYTEST_RABBITMQ_REQUIRE_MANAGEMENT", "1")
    monkeypatch.setenv("PYTEST_RABBITMQ_MANAGEMENT_SCHEME", "http")
    with pytest.raises(pytest.fail.Exception, match="requires HTTPS"):
        management_endpoint("broker.invalid")
