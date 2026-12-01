"""Discord wait=true 웹훅의 수신 확인."""

import re
from dataclasses import dataclass
from typing import Literal

import httpx
import requests


class WebhookDeliveryUnknown(requests.RequestException):
    """메시지가 저장됐을 수 있어 자동 재전송할 수 없다."""


@dataclass(frozen=True)
class WebhookDelivery:
    state: Literal["sent", "failed", "delivery_unknown"]
    http_status: int | None = None
    error: str | None = None
    message_id: str | None = None


def webhook_receipt(response: httpx.Response | requests.Response) -> WebhookDelivery:
    status = response.status_code
    if status in (400, 401, 403, 404, 405, 413, 415, 429):
        return WebhookDelivery("failed", status, f"HTTP {status}")
    if status == 200:
        try:
            body = response.json()
        except ValueError:
            body = None
        message_id = body.get("id") if isinstance(body, dict) else None
        if isinstance(message_id, str) and re.fullmatch(r"[1-9][0-9]{0,19}", message_id) and int(message_id) < 2**64:
            return WebhookDelivery("sent", status, message_id=message_id)
    return WebhookDelivery("delivery_unknown", status, f"unconfirmed delivery (HTTP {status})")
