"""
Discord 알림 봇 — send-only 방식.

두 가지 전송 방법:
1. Webhook (권장, 간단) — DISCORD_WEBHOOK_URL 설정
2. Bot (고급, 양방향) — DISCORD_TOKEN + DISCORD_CHANNEL_ID 설정

사용법:
    # Webhook 방식
    python -m nuri.alerts.discord_bot --webhook --message "테스트"

    # Bot 방식
    python -m nuri.alerts.discord_bot --bot
"""

import argparse
import logging
import os
import time

import httpx
import requests
from dotenv import load_dotenv

from nuri.alerts.discord_receipt import WebhookDeliveryUnknown, webhook_receipt

load_dotenv()
logger = logging.getLogger(__name__)

DISCORD_CONTENT_MAX_LEN = 2000
_WEBHOOK_MAX_RETRIES = 2
_WEBHOOK_MAX_RETRY_AFTER_SEC = 5.0


def _retry_delay_seconds(resp: requests.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        try:
            body = resp.json()
        except ValueError:
            return None
        raw = body.get("retry_after") if isinstance(body, dict) else None
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        return None
    try:
        delay = float(raw)
    except (ValueError, OverflowError):
        return None
    return delay if 0 <= delay <= _WEBHOOK_MAX_RETRY_AFTER_SEC else None


def _post_webhook(url: str, payload: dict) -> None:
    """메시지 ID로 수신을 확인한다. 재시도는 명시적인 429 거절에만 허용한다."""
    try:
        target = str(httpx.URL(url).copy_set_param("wait", "true"))
    except httpx.InvalidURL:
        raise requests.RequestException("Invalid webhook URL") from None
    attempts = 0
    while True:
        try:
            resp = requests.post(target, json=payload, timeout=10, allow_redirects=False)
        except (
            requests.ConnectTimeout,
            requests.exceptions.InvalidURL,
            requests.exceptions.InvalidSchema,
            requests.exceptions.MissingSchema,
        ) as exc:
            raise requests.RequestException(type(exc).__name__) from None
        except requests.RequestException as exc:
            raise WebhookDeliveryUnknown(f"delivery_unknown ({type(exc).__name__})") from None
        delivery = webhook_receipt(resp)
        if delivery.state == "sent":
            return
        if delivery.state == "delivery_unknown":
            raise WebhookDeliveryUnknown(f"delivery_unknown (HTTP {resp.status_code})")
        if resp.status_code == 429 and attempts < _WEBHOOK_MAX_RETRIES:
            delay = _retry_delay_seconds(resp)
            if delay is not None:
                attempts += 1
                logger.warning(
                    "Discord Webhook HTTP 429 — %.1f초 후 재시도 (%d/%d)", delay, attempts, _WEBHOOK_MAX_RETRIES
                )
                time.sleep(delay)
                continue
        raise requests.HTTPError(delivery.error)


def _truncate_discord_content(message: str) -> str:
    """Discord 메시지 2000자 제한 적용 (초과 시 끝을 '…'로 절단)."""
    if len(message) <= DISCORD_CONTENT_MAX_LEN:
        return message
    return message[: DISCORD_CONTENT_MAX_LEN - 1] + "…"


# 사용자 대상 리포트/알림 채널. 배포는 범용 DISCORD_WEBHOOK_URL 을 비워 두고 채널별
# webhook 을 쓰므로 (heartbeat_watchdog 과 동일 컨벤션), BRIEF 를 우선하고 범용 URL 은 fallback.
BRIEF_WEBHOOK_ENV_PRIORITY = ("DISCORD_WEBHOOK_BRIEF", "DISCORD_WEBHOOK_URL")


def resolve_brief_webhook_url() -> str | None:
    """설정된(non-empty) BRIEF 채널 webhook 을 우선순위대로 탐색."""
    for key in BRIEF_WEBHOOK_ENV_PRIORITY:
        val = os.getenv(key, "").strip()
        if val:
            return val
    return None


def send_webhook(embed: dict, webhook_url: str | None = None) -> bool:
    """Discord Webhook으로 Embed 전송."""
    url = webhook_url or os.getenv("DISCORD_WEBHOOK_URL", "")
    if not url:
        logger.error(
            "Discord webhook URL 없음 — 인자 미지정이고 DISCORD_WEBHOOK_URL 도 빈 값 (채널 webhook 은 호출자가 넘긴다)"
        )
        return False

    _post_webhook(url, {"embeds": [embed]})
    logger.info("Webhook 전송 완료")
    return True


def send_webhook_text(message: str, webhook_url: str | None = None) -> bool:
    """Discord Webhook으로 텍스트 메시지 전송."""
    url = webhook_url or os.getenv("DISCORD_WEBHOOK_URL", "")
    if not url:
        logger.error(
            "Discord webhook URL 없음 — 인자 미지정이고 DISCORD_WEBHOOK_URL 도 빈 값 (채널 webhook 은 호출자가 넘긴다)"
        )
        return False

    _post_webhook(url, {"content": _truncate_discord_content(message)})
    logger.info("텍스트 전송 완료")
    return True


async def send_bot(embed_dict: dict) -> bool:
    """Discord Bot으로 Embed 전송."""
    import discord

    token = os.getenv("DISCORD_TOKEN", "")
    channel_id = int(os.getenv("DISCORD_CHANNEL_ID", "0"))

    if not token or channel_id == 0:
        logger.error("DISCORD_TOKEN 또는 DISCORD_CHANNEL_ID 미설정")
        return False

    intents = discord.Intents.default()
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        channel = client.get_channel(channel_id)
        if channel:
            embed = discord.Embed(
                title=embed_dict.get("title", ""),
                color=embed_dict.get("color", 0x3498DB),
                description=embed_dict.get("description", ""),
            )
            for field in embed_dict.get("fields", []):
                embed.add_field(
                    name=field["name"],
                    value=field["value"],
                    inline=field.get("inline", False),
                )
            footer = embed_dict.get("footer", {})
            if footer:
                embed.set_footer(text=footer.get("text", ""))

            await channel.send(embed=embed)  # type: ignore[union-attr]
            logger.info(f"Bot 메시지 전송 완료: #{getattr(channel, 'name', channel_id)}")
        else:
            logger.error(f"채널 {channel_id}를 찾을 수 없음")

        await client.close()

    await client.start(token)
    return True


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    parser = argparse.ArgumentParser(description="Nuri-Quant Discord 알림")
    parser.add_argument("--webhook", action="store_true", help="Webhook 방식")
    parser.add_argument("--message", type=str, default="Nuri-Quant 테스트 메시지")
    args = parser.parse_args()

    if args.webhook:
        send_webhook_text(args.message)
    else:
        print("사용법: --webhook --message '메시지'")
        print("또는 .env에 DISCORD_WEBHOOK_URL 설정 후 다른 모듈에서 호출")
