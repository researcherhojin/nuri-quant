"""DiscordBot — inbound slash commands (#529 Phase 2).

Long-running process (Mac mini launchd). 3 guild-scoped commands:
    /buy-candidates          → make buy-candidates → 결과를 #brief 에 publish
    /thesis ticker:<TICKER>  → 로컬 B 팔 단계별 진행 스레드 + 허용 목록 최종 카드
    /health                  → scripts/health_check.sh → 결과 inline

설계 원칙:
    - 명령은 항상 deferred response (Discord 3s 시한, 우리 작업 1-30s)
    - 실행 결과 반환 + 동시에 채널에 publish (audit trail 보장)
    - 모든 invocation 은 agent_audit_ledger 기록 (actor_name='discord-bot')
    - guild-scoped sync 만 사용 (전역 1h 지연 회피)

Auto trading 영구 제외 (STRATEGY §7.1):
    /buy-candidates 는 *후보 emit only*. 실제 매수 명령 X.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import socket
import subprocess
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from nuri.agents.discord.embeds import build_status_embed
from nuri.agents.discord.thesis_stream import run as _run_thesis_stream
from nuri.agents.discord.thesis_view import progress_embed, result_embed
from nuri.core.log_hygiene import quiet_http_client_loggers
from nuri.llm.thesis_events import public_event

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[3]

# health check 스크립트 경로 — #557 scripts/ 7-subdir 리팩터로 이동 (#846 경로 drift fix).
# 상수 노출 → tests/test_script_path_lock.py sweep 이 실존 검증.
HEALTH_CHECK_SCRIPT = "scripts/ops/health_check.sh"

# .env auto-load — `python -m` / launchd 양쪽 다 동일하게 작동.
load_dotenv(REPO_ROOT / ".env")

# /thesis 동시 실행 제한 — 로컬 LLM VRAM 경합 방지 (1건씩 순차 처리).
_thesis_semaphore = asyncio.Semaphore(1)


def _run_make(
    target: str, args: Optional[dict[str, str]] = None, timeout: int = 120, tail: Optional[int] = 1500
) -> tuple[int, str]:
    """make 타겟 실행 — (returncode, output) 반환.

    args 는 make 변수 (e.g. {'ticker': 'MSFT'}) → make ticker=MSFT.
    tail=None 이면 출력 전체 (호출자가 직접 요약할 때).
    """
    cmd = ["make", target]
    if args:
        for k, v in args.items():
            cmd.append(f"{k}={shlex.quote(v)}")
    try:
        proc = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = proc.stdout + proc.stderr
        return proc.returncode, (out if tail is None else out[-tail:])
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"


def build_bot():
    """discord.py Bot 인스턴스 빌드.

    호출 시점에 import (discord 미설치 환경에서도 publisher 만 사용 가능하게).
    """
    import discord
    from discord import app_commands

    from nuri.agents.discord.inbound import attach as attach_inbound

    intents = discord.Intents.default()
    intents.message_content = True  # E1 inbound on_message — privileged intent (#582)
    bot = discord.Client(intents=intents)
    tree = app_commands.CommandTree(bot)

    guild_id_str = os.getenv("DISCORD_GUILD_ID", "").strip()
    if not guild_id_str:
        raise RuntimeError("DISCORD_GUILD_ID env required for slash command sync")
    guild = discord.Object(id=int(guild_id_str))

    # ─── /buy-candidates ───
    # NOTE: handler 본문은 discord.py Interaction object chain (defer / followup.send) 의존.
    # Integration test 영역 — interaction mock 자체가 테스트 가치 < 비용. 등록 + _run_make 단위 검증으로 충분.
    @tree.command(name="buy-candidates", description="현금 배포 후보 ticker emit (recommendations only)", guild=guild)
    async def buy_candidates(interaction: "discord.Interaction") -> None:
        await interaction.response.defer(thinking=True)
        rc, out = await asyncio.to_thread(_run_make, "buy-candidates")
        embed_dict = build_status_embed(
            title="Buy Candidates",
            success=(rc == 0),
            body=out[-3500:],
            fields={"exit": str(rc), "host": socket.gethostname()},
        )
        await interaction.followup.send(embed=discord.Embed.from_dict(embed_dict))

    # ─── /thesis ticker:<TICKER> ───
    @tree.command(name="thesis", description="ticker thesis Q&A (local model only)", guild=guild)
    @app_commands.describe(ticker="대상 ticker (e.g. MSFT, NVDA)")
    async def thesis(interaction: "discord.Interaction", ticker: str) -> None:
        ticker = ticker.upper().strip()
        if not re.fullmatch(r"[A-Z]{1,6}", ticker):
            await interaction.response.send_message("❌ invalid ticker (A-Z, 1-6)", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if _thesis_semaphore.locked():
            try:
                await interaction.followup.send(
                    "이미 다른 /thesis 분석이 실행 중입니다. 완료 후 다시 시도하세요.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                logger.warning("thesis busy notice failed", exc_info=True)
            return

        async with _thesis_semaphore:
            try:
                message = await interaction.followup.send(
                    f"Thesis · {ticker} — 단계별 분석을 시작합니다.",
                    wait=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                channel = interaction.channel
                if isinstance(channel, discord.Thread):
                    thread = channel
                elif isinstance(channel, discord.TextChannel):
                    thread = await channel.create_thread(
                        name=f"Thesis · {ticker}", message=message, auto_archive_duration=60
                    )
                else:
                    raise ValueError("unsupported thesis channel")
            except Exception:
                logger.exception("thesis thread creation failed")
                try:
                    await interaction.followup.send("분석 스레드를 만들 수 없습니다. 봇 권한을 확인하세요.")
                except Exception:
                    logger.warning("thesis thread failure notice failed", exc_info=True)
                return

            states: dict[str, str] = {}
            progress = await thread.send(
                embed=discord.Embed.from_dict(progress_embed(ticker, states)),
                allowed_mentions=discord.AllowedMentions.none(),
            )

            async def update_progress(*, finished: bool = False) -> None:
                try:
                    await progress.edit(
                        embed=discord.Embed.from_dict(progress_embed(ticker, states, finished=finished))
                    )
                except discord.HTTPException:
                    # 표시 갱신 실패가 실행을 중단하거나 최종 결과 전송을 막으면 안 된다.
                    logger.warning("thesis progress display unavailable")

            async def on_stage(value: dict[str, str]) -> None:
                event = public_event(value)
                if event is not None and event["event"] == "stage":
                    if states.get(event["stage"]) != event["status"]:
                        states[event["stage"]] = event["status"]
                        await update_progress()

            try:
                rc, value = await _run_thesis_stream("thesis-remote", ticker, on_stage)
                event = public_event(value)
            except Exception:
                logger.exception("thesis stream failed; details stay in the local log")
                rc, event = 1, None
            await update_progress(finished=True)
            # 상호작용 토큰(15분)이 만료돼도 봇 권한으로 최종 결과를 보낸다.
            try:
                await thread.send(
                    embed=discord.Embed.from_dict(result_embed(ticker, states, rc, event)),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                logger.warning("thesis result send failed", exc_info=True)

    # ─── /health ───
    @tree.command(name="health", description="agent infra health check (single-writer + schema + tables)", guild=guild)
    async def health(interaction: "discord.Interaction") -> None:
        await interaction.response.defer(thinking=True)

        def _run() -> tuple[int, str]:
            try:
                proc = subprocess.run(
                    ["bash", HEALTH_CHECK_SCRIPT],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                return proc.returncode, (proc.stdout + proc.stderr)[-1500:]
            except subprocess.TimeoutExpired:
                return 124, "timeout 30s"

        rc, out = await asyncio.to_thread(_run)
        embed_dict = build_status_embed(
            title="Health Check",
            success=(rc == 0),
            body=out[-3500:],
            fields={"exit": str(rc), "host": socket.gethostname()},
        )
        await interaction.followup.send(embed=discord.Embed.from_dict(embed_dict))

    # E1 #582 — inbound listener (#agent-control + #agent-dev-log).
    # env (DISCORD_CHANNEL_AGENT_*_ID) 미설정 시 no-op + warn.
    attach_inbound(bot)

    @bot.event
    async def on_ready() -> None:
        await tree.sync(guild=guild)
        logger.info("bot ready user=%s commands synced to guild=%s", bot.user, guild.id)

    return bot, tree, guild


def main(argv: list[str] | None = None) -> int:
    """CLI: python -m nuri.agents.discord.bot

    Reads DISCORD_BOT_TOKEN + DISCORD_GUILD_ID from env.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="discord-bot")
    parser.add_argument("--sync-only", action="store_true", help="등록만 하고 종료 (CI/배포용)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO)
    # publisher 의 httpx 웹훅 POST 가 전체 URL(토큰 경로 포함)을 INFO 로 남기지 않게 (#2190)
    quiet_http_client_loggers()
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print("❌ DISCORD_BOT_TOKEN env required", flush=True)
        return 2

    bot, tree, guild = build_bot()

    if args.sync_only:

        async def _sync_and_exit() -> None:
            import discord

            await bot.login(token)
            await tree.sync(guild=guild)
            print(f"✅ commands synced to guild={guild.id}")
            await bot.close()
            del discord  # silence unused

        asyncio.run(_sync_and_exit())
        return 0

    bot.run(token)
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
