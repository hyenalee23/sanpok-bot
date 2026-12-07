"""2. 포인트 획득: 음성채팅 10분당 적립.

1분마다 음성채널을 확인해서 들어와 있는 회원(봇 제외)의 누적 시간을 1분씩 올리고,
누적이 VOICE_INTERVAL_MIN(기본 10분)에 닿으면 VOICE_POINTS 만큼 지급한다.

- 헤드셋을 끈 사람, 혼자 있는 사람, 잠수방(AFK 채널)도 모두 적립
- VIP·부스터 등 보너스 배율이 있으면 1분에 그만큼 더 쌓임 (예: 2배면 5분마다 1P)
- 누적 시간은 DB에 저장되므로 나갔다 들어와도, 봇을 껐다 켜도 이어진다
- VOICE_EXCLUDE_CHANNEL_IDS 에 넣은 채널만 제외 (기본: 없음)
"""
import logging

import discord
from discord.ext import commands, tasks

from config import settings
from log_colors import LogColor

log = logging.getLogger("sanpok.voice")


class Voice(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    async def cog_load(self):
        self.tick.start()

    async def cog_unload(self):
        self.tick.cancel()

    def eligible_members(self, guild: discord.Guild) -> list[discord.Member]:
        """음성·스테이지 채널에 있는 모든 회원 (봇과 제외 채널만 뺌)."""
        result: list[discord.Member] = []
        for channel in [*guild.voice_channels, *guild.stage_channels]:
            if channel.id in settings.voice_exclude_channel_ids:
                continue
            result.extend(m for m in channel.members if not m.bot)
        return result

    @tasks.loop(minutes=1)
    async def tick(self):
        for guild in self.bot.guilds:
            try:
                members = self.eligible_members(guild)
                if not members:
                    continue
                entries = [(m.id, *self.bot.bonus_for(m)) for m in members]
                bonus = {uid: (mult, label) for uid, mult, label in entries}
                granted = await self.db.tick_voice(
                    guild.id,
                    entries,
                    interval=settings.voice_interval_min,
                    points=settings.voice_points,
                    daily_cap=settings.voice_daily_cap,
                )
                if granted:
                    log.info("[%s] 음챗 적립 %d명", guild.name, len(granted))
                    if settings.log_voice:
                        await self.send_voice_log(guild, granted, bonus)
            except Exception:
                # 한 번 실패해도 다음 분에 계속 돌도록
                log.exception("[%s] 음챗 적립 중 오류", guild.name)

    async def send_voice_log(self, guild, granted: dict[int, int], bonus) -> None:
        """이번 1분 동안 적립된 사람들을 메시지 하나로 묶어 로그 채널에 남긴다."""
        lines = []
        for uid, amount in granted.items():
            mult, label = bonus.get(uid, (1.0, None))
            extra = f" ({label} ×{mult:g})" if label else ""
            lines.append(f"<@{uid}> **+{amount:,} P**{extra}")
        # 임베드 설명은 4096자까지. 사람이 아주 많으면 뒤는 줄여서 보여준다
        text = ""
        for i, line in enumerate(lines):
            if len(text) + len(line) + 30 > 4000:
                text += f"…외 {len(lines) - i}명"
                break
            text += line + "\n"
        await self.bot.send_log(
            guild, f"🎙️ 음챗 적립 ({len(granted)}명)", text.rstrip(), LogColor.VOICE
        )

    @tick.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Voice(bot))
