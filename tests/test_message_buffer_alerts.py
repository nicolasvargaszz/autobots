"""Telegram operator alerts: formatting, delivery, and the dlq_dropped hook."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from fakeredis import FakeAsyncRedis

from autobots.services.message_buffer.alerts import (
    TelegramAlerter,
    format_dlq_dropped_alert,
)
from autobots.services.message_buffer.config import MessageBufferSettings
from autobots.services.message_buffer.models import CombinedMessagePayload
from autobots.services.message_buffer.n8n_client import N8NDeliveryError
from autobots.services.message_buffer.redelivery import RedeliveryWorker
from autobots.services.message_buffer.redis_store import RedisMessageStore


def _settings(**overrides) -> MessageBufferSettings:
    defaults = {
        "telegram_bot_token": "test-token",
        "telegram_chat_id": "12345",
        "dlq_max_attempts": 2,
        "dlq_base_delay_seconds": 30.0,
    }
    defaults.update(overrides)
    return MessageBufferSettings(**defaults)


def _payload(combined_text: str = "Hola, precio?") -> CombinedMessagePayload:
    now = datetime.now(UTC)
    return CombinedMessagePayload(
        buffer_id="buf-1",
        instance="demo",
        phone="595981123456",
        push_name="Juan",
        combined_text=combined_text,
        message_count=2,
        event_ids=["m1", "m2"],
        contains_audio=False,
        first_timestamp=now,
        last_timestamp=now,
    )


def _capture_client(requests: list[httpx.Request], status_code: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, json={"ok": status_code < 400})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class AlwaysFailingN8NClient:
    async def send(self, payload: CombinedMessagePayload) -> None:
        raise N8NDeliveryError("n8n returned HTTP 502")


def test_format_dlq_dropped_alert_includes_contact_and_error():
    text = format_dlq_dropped_alert(_payload(), attempts=12, error="HTTP 502")

    assert "595981123456 (Juan)" in text
    assert "demo" in text
    assert "Intentos: 12" in text
    assert "HTTP 502" in text
    assert "Hola, precio?" in text


def test_format_dlq_dropped_alert_truncates_long_fields():
    text = format_dlq_dropped_alert(_payload("x" * 1000), attempts=1, error="e" * 1000)

    assert "x" * 201 not in text
    assert "e" * 301 not in text


@pytest.mark.asyncio
async def test_alerter_disabled_without_credentials():
    alerter = TelegramAlerter(_settings(telegram_bot_token=""))

    assert alerter.enabled is False
    assert await alerter.send_text("hola") is False


@pytest.mark.asyncio
async def test_notify_dlq_dropped_posts_plain_text_message():
    requests: list[httpx.Request] = []
    alerter = TelegramAlerter(_settings(), client=_capture_client(requests))

    sent = await alerter.notify_dlq_dropped(_payload(), attempts=3, error="HTTP 502")

    assert sent is True
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/bottest-token/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == "12345"
    assert "MENSAJE NO ENTREGADO" in body["text"]
    assert "595981123456" in body["text"]
    # Plain text on purpose: arbitrary error strings must never break
    # Telegram's Markdown parser and silence the alert.
    assert "parse_mode" not in body


@pytest.mark.asyncio
async def test_send_text_returns_false_on_http_error():
    requests: list[httpx.Request] = []
    alerter = TelegramAlerter(_settings(), client=_capture_client(requests, status_code=500))

    assert await alerter.send_text("hola") is False


@pytest.mark.asyncio
async def test_send_text_returns_false_on_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    alerter = TelegramAlerter(_settings(), client=client)

    assert await alerter.send_text("hola") is False


@pytest.mark.asyncio
async def test_dlq_drop_sends_operator_alert():
    settings = _settings()
    store = RedisMessageStore(FakeAsyncRedis(decode_responses=True), settings)
    requests: list[httpx.Request] = []
    alerter = TelegramAlerter(settings, client=_capture_client(requests))
    worker = RedeliveryWorker(store, AlwaysFailingN8NClient(), settings, alerter=alerter)
    await store.push_to_dlq(_payload(), "boom")

    for _ in range(settings.dlq_max_attempts):
        await store.replay_dlq_now()
        await worker.process_due_entries()

    assert await store.list_dlq_entries() == []
    assert len(requests) == 1
    assert b"MENSAJE NO ENTREGADO" in requests[0].content


@pytest.mark.asyncio
async def test_failed_alert_does_not_break_redelivery():
    class ExplodingAlerter:
        async def notify_dlq_dropped(self, payload, attempts, error):
            raise RuntimeError("telegram exploded")

    settings = _settings()
    store = RedisMessageStore(FakeAsyncRedis(decode_responses=True), settings)
    worker = RedeliveryWorker(
        store, AlwaysFailingN8NClient(), settings, alerter=ExplodingAlerter()
    )
    await store.push_to_dlq(_payload(), "boom")

    for _ in range(settings.dlq_max_attempts):
        await store.replay_dlq_now()
        await worker.process_due_entries()

    # The entry was still dropped cleanly despite the broken alerter.
    assert await store.list_dlq_entries() == []
