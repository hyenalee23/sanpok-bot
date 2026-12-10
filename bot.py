"""샌폭봇 (롤이방 포인트 봇) 실행 파일.

    python bot.py
"""
import logging

import discord
from discord import app_commands
from discord.ext import commands

from config import config_warnings, settings
from db import Database
from staff import NotStaff

log = logging.getLogger("sanpok")

EXTENSIONS = ("cogs.points", "cogs.voice", "cogs.inventory", "cogs.shop", "cogs.ranking", "cogs.register", "cogs.scrim")


class SanpokBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True  # 회원 목록(계정 자동 생성)·가입 이벤트용. 개발자 포털에서 켜야 함
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.db = Database(settings.db_path)
        self.web = None  # 내전 보드 웹 서버 (WEB_BASE_URL 이 있을 때만 켜짐)

    async def setup_hook(self) -> None:
        for warning in config_warnings:
            log.warning(".env 설정 확인: %s", warning)
        await self.db.connect()
        self.tree.on_error = self.on_app_command_error
        for ext in EXTENSIONS:
            await self.load_extension(ext)
        if settings.test_tools:
            log.warning("TEST_TOOLS=1: 테스트 서버 전용 도구가 켜져 있어요. 롤이방에서는 꺼 주세요.")
            await self.load_extension("cogs.testtools")
        if settings.web_base_url:
            from web.server import WebServer
            self.web = WebServer(self)
            try:
                await self.web.start()
            except OSError as e:
                log.error("웹 서버를 켜지 못했어요 (%s:%s): %s", settings.web_host, settings.web_port, e)
                self.web = None

        if settings.guild_id:
            # 특정 서버에만 등록하면 슬래시 명령어가 바로 뜸
            guild = discord.Object(id=settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
        else:
            # 전역 등록은 반영까지 시간이 걸릴 수 있음
            synced = await self.tree.sync()
        log.info("슬래시 명령어 %d개 등록", len(synced))

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        """슬래시 명령어 오류. 운영진 전용 명령어를 다른 사람이 쓰면 안내만 하고, 나머지는 로그에 남긴다."""
        if isinstance(error, NotStaff):
            if interaction.response.is_done():
                await interaction.followup.send(str(error), ephemeral=True)
            else:
                await interaction.response.send_message(str(error), ephemeral=True)
            return
        command = interaction.command.qualified_name if interaction.command else "?"
        log.error("/%s 처리 중 오류", command, exc_info=error)

    def bonus_for(self, member: discord.Member) -> tuple[float, str | None]:
        """회원의 활동 포인트 보너스 (배율, 보너스 이름). 여러 개면 가장 높은 것 하나만.

        음챗과 앞으로 붙는 내전·외전·이벤트 적립에서 이 함수를 쓴다. 관리자 지급에는 쓰지 않는다.
        """
        best, label = 1.0, None
        for role in member.roles:
            mult = settings.bonus_roles.get(role.id)
            if mult and mult > best:
                best, label = mult, role.name
        if member.premium_since is not None and settings.booster_multiplier > best:
            best, label = settings.booster_multiplier, "부스터"
        return best, label

    async def send_log(
        self, guild: discord.Guild, title: str, description: str, color: discord.Color | None = None
    ) -> None:
        """운영진용 로그 채널에 기록. 채널이 없거나 실패해도 본 작업은 막지 않는다."""
        if not settings.log_channel_id:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if channel is None:
            return
        embed = discord.Embed(
            title=title,
            description=description,
            color=color or discord.Color.light_grey(),
            timestamp=discord.utils.utcnow(),
        )
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("[%s] 로그 채널 기록 실패", guild.name)

    async def on_ready(self) -> None:
        log.info("로그인: %s (%s)", self.user, self.user.id)

    async def close(self) -> None:
        if self.web is not None:
            await self.web.stop()
        await super().close()
        await self.db.close()


def main() -> None:
    if not settings.token:
        raise SystemExit("DISCORD_TOKEN 이 비어 있어요. .env 파일을 확인해 주세요.")
    discord.utils.setup_logging(level=logging.INFO)
    SanpokBot().run(settings.token, log_handler=None)


if __name__ == "__main__":
    main()
