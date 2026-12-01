"""Operational Telegram alerts sent directly from the buffer service.

Deliberately does NOT route through the n8n error-alert workflow: a payload
only reaches ``dlq_dropped`` after n8n has been unreachable for the whole
redelivery budget, so an alert that depends on n8n would fail exactly when
it must fire. Instead the service talks to the Telegram Bot API itself,
reusing the same bot and chat n8n uses (``TELEGRAM_BOT_TOKEN`` /
``TELEGRAM_CHAT_ID``) so alerts land in the operator's existing channel.

Alerts are fire-and-forget like metrics: failures are logged and swallowed,
never raised into the message pipeline. Messages are sent as plain text (no
parse_mode) so an arbitrary error string can never break Telegram's Markdown
parser and silence the alert.
"""

from __future__ import annotations

import logging

import httpx

from autobots.services.message_buffer.config import MessageBufferSettings
from autobots.services.message_buffer.models import CombinedMessagePayload

logger = logging.getLogger(__name__)

# Telegram rejects messages longer than 4096 characters.
TELEGRAM_MESSAGE_LIMIT = 4096


def format_dlq_dropped_alert(
    payload: CombinedMessagePayload, attempts: int, error: str
) -> str:
    """Render the Spanish operator alert for a payload dropped from the DLQ."""
    contact = payload.phone
    if payload.push_name:
        contact = f"{payload.phone} ({payload.push_name})"
    preview = payload.combined_text[:200] if payload.combined_text else "(sin texto)"
    return (
        "🚨 MENSAJE NO ENTREGADO — reintentos agotados\n"
        "\n"
        f"Instancia: {payload.instance}\n"
        f"Contacto: {contact}\n"
        f"Intentos: {attempts}\n"
        f"Último error: {error[:300]}\n"
        f"Mensaje del cliente: {preview}\n"
        "\n"
        "El payload fue descartado después de agotar la cola de reintentos.\n"
        "Responder al cliente manualmente y revisar por qué n8n no recibe mensajes."
    )


class TelegramAlerter:
    """Minimal Telegram Bot API client for operator alerts.

    Disabled (every send is a no-op returning False) until both
    ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID`` are configured.
    """

    def __init__(
        self,
        settings: MessageBufferSettings,
        client: httpx.AsyncClient | None = None,
    ):
        self.settings = settings
        self._client = client
        self._owns_client = client is None

    @property
    def enabled(self) -> bool:
        return bool(
            self.settings.telegram_bot_token.strip()
            and self.settings.telegram_chat_id.strip()
        )

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.settings.telegram_request_timeout_seconds
            )
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send_text(self, text: str) -> bool:
        """Send a plain-text alert. Never raises; returns False on any failure."""
        if not self.enabled:
            logger.debug("telegram_alert_skipped_not_configured")
            return False
        url = (
            f"{self.settings.telegram_api_base_url}/bot"
            f"{self.settings.telegram_bot_token}/sendMessage"
        )
        try:
            response = await self._get_client().post(
                url,
                json={
                    "chat_id": self.settings.telegram_chat_id,
                    "text": text[:TELEGRAM_MESSAGE_LIMIT],
                    "disable_web_page_preview": True,
                },
            )
        except Exception as exc:
            logger.warning("telegram_alert_send_failed", extra={"error": str(exc)})
            return False
        if response.status_code >= 400:
            logger.warning(
                "telegram_alert_rejected",
                extra={"status_code": response.status_code},
            )
            return False
        return True

    async def notify_dlq_dropped(
        self, payload: CombinedMessagePayload, attempts: int, error: str
    ) -> bool:
        """Alert the operator that a payload exhausted its redelivery budget."""
        return await self.send_text(format_dlq_dropped_alert(payload, attempts, error))
