"""4. 포인트 랭킹: 랭킹 채널에 올린 임베드를 자동으로 갱신한다.

- 관리자가 /랭킹관리 게시 로 랭킹 채널에 랭킹 패널을 올린다 (누구나 볼 수 있음)
- 봇이 REFRESH_MINUTES 분마다 순위를 다시 계산해서, 바뀐 게 있으면 그 메시지를 고친다
- 보유 포인트(지금 잔액) TOP 20 을 보여준다
- 📊 내 순위 버튼: 누른 사람에게만 "전체 N명 중 M위"를 보여준다 (TOP 20 밖이어도 확인 가능)
- 서버를 나간 회원과 봇, 이름에 제외 단어(RANKING_EXCLUDE_NAMES, 기본: 지인·부계정)가 있는 회원은 빠진다
- 포인트가 같으면 지금 점수에 먼저 도달한 사람이 앞 (순위 번호는 1, 2, 3 ... 순서대로)
- 버튼은 봇을 껐다 켜도 계속 동작한다 (DynamicItem)
"""
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import settings
from log_colors import LogColor

log = logging.getLogger("sanpok.ranking")

ADMIN_PERMS = discord.Permissions(manage_guild=True)

TOP_N = 20            # 패널에 보여줄 인원
REFRESH_MINUTES = 5   # 몇 분마다 순위를 다시 계산할지
MEDALS = ("🥇", "🥈", "🥉")

Entry = tuple[int, discord.Member, int]  # (순위, 회원, 포인트)


def excluded(member: discord.Member) -> bool:
    """이름(서버 별명·사용자명)에 RANKING_EXCLUDE_NAMES 의 단어가 들어 있으면 랭킹에서 뺀다.

    TODO(예정): 서버에 '지인'·'부계정' 역할이 생기면 이름 대신 역할로 판단하도록 바꾼다.
    (역할 ID를 .env 로 받아 member.roles 에 있는지 확인)
    """
    names = f"{member.display_name} {member.name}"
    return any(word in names for word in settings.ranking_exclude_words)


def ranked(rows: list[tuple[int, int]], guild: discord.Guild) -> list[Entry]:
    """[(user_id, 포인트)] → [(순위, 회원, 포인트)]

    서버에 있는 회원만, 제외 단어가 이름에 없는 회원만 남긴다.
    순위는 1, 2, 3 ... 순서대로 (동점 순서는 balance_board 가 정함: 먼저 도달한 사람이 앞).
    """
    result: list[Entry] = []
    for user_id, score in rows:
        member = guild.get_member(user_id)
        if member is None or member.bot or excluded(member):
            continue
        result.append((len(result) + 1, member, score))
    return result


def board_text(entries: list[Entry]) -> str:
    if not entries:
        return "아직 기록이 없어요."
    lines = []
    for rank, member, score in entries[:TOP_N]:
        badge = MEDALS[rank - 1] if rank <= len(MEDALS) else f"`{rank}.`"
        name = discord.utils.escape_markdown(member.display_name)
        lines.append(f"{badge} {name} — **{score:,} P**")
    return "\n".join(lines)


def find(entries: list[Entry], user_id: int) -> Entry | None:
    return next((e for e in entries if e[1].id == user_id), None)


def get_ranking(interaction: discord.Interaction) -> "Ranking":
    return interaction.client.get_cog("Ranking")


class MyRankButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ranking:me"):
    """랭킹 패널의 내 순위 버튼. 누른 사람에게만 보인다."""

    def __init__(self):
        super().__init__(
            discord.ui.Button(
                label="내 순위", style=discord.ButtonStyle.secondary, emoji="📊", custom_id="ranking:me"
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        board = await get_ranking(interaction).board(interaction.guild)
        mine = find(board, interaction.user.id)
        if excluded(interaction.user):
            text = "📊 이름에 랭킹 제외 단어가 있어서 랭킹에 나오지 않아요. (포인트는 그대로 쌓여요)"
        elif mine:
            text = f"📊 내 순위: 전체 {len(board)}명 중 **{mine[0]}위** · {mine[2]:,} P"
        else:
            text = "📊 아직 포인트가 없어서 순위가 없어요. 음성채팅에 들어가면 포인트가 쌓여요!"
        await interaction.response.send_message(text, ephemeral=True)


class Ranking(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        # 서버별로 마지막에 패널에 올린 내용. 순위가 그대로면 메시지를 고치지 않는다
        self._last: dict[int, dict] = {}

    async def cog_load(self):
        self.bot.add_dynamic_items(MyRankButton)
        self.refresh_loop.start()

    async def cog_unload(self):
        self.bot.remove_dynamic_items(MyRankButton)
        self.refresh_loop.cancel()

    # ---------------------------------------------------------------- 패널

    async def board(self, guild: discord.Guild) -> list[Entry]:
        """보유 포인트 순위 (포인트가 있는 회원 전체)."""
        return ranked(await self.db.balance_board(guild.id), guild)

    async def build_panel(self, guild: discord.Guild) -> tuple[discord.Embed, discord.ui.View, dict]:
        """(임베드, 버튼, 비교용 내용). 비교용 내용에는 갱신 시각이 빠져 있다."""
        board = await self.board(guild)
        # 순위 목록은 본문(최대 4096자)에 넣는다. 필드는 1024자까지라 20명이면 넘칠 수 있음
        embed = discord.Embed(
            title=f"🏆 롤이방 포인트 랭킹 TOP {TOP_N}",
            description=board_text(board),
            color=discord.Color.gold(),
        )
        signature = embed.to_dict()
        embed.set_footer(
            text=f"순위가 바뀌면 자동으로 갱신돼요 · 📊 내 순위 버튼으로 {TOP_N}위 밖 순위도 확인 · 마지막 갱신"
        )
        embed.timestamp = discord.utils.utcnow()

        view = discord.ui.View(timeout=None)
        view.add_item(MyRankButton())
        return embed, view, signature

    async def refresh_panel(self, guild: discord.Guild, *, force: bool = False) -> None:
        """올려 둔 랭킹 패널을 최신 순위로 고친다. 패널이 지워졌으면 기록을 지운다."""
        panel = await self.db.get_ranking_panel(guild.id)
        if panel is None:
            return
        channel_id, message_id = panel
        channel = guild.get_channel(channel_id)
        if channel is None:
            await self.db.delete_ranking_panel(guild.id)
            return
        embed, view, signature = await self.build_panel(guild)
        if not force and self._last.get(guild.id) == signature:
            return  # 순위가 그대로면 메시지를 고치지 않음
        try:
            await channel.get_partial_message(message_id).edit(embed=embed, view=view)
            self._last[guild.id] = signature
        except discord.NotFound:
            log.info("[%s] 랭킹 패널이 지워져서 갱신을 멈춰요", guild.name)
            await self.db.delete_ranking_panel(guild.id)
        except discord.HTTPException:
            log.exception("[%s] 랭킹 패널 갱신 실패", guild.name)

    @tasks.loop(minutes=REFRESH_MINUTES)
    async def refresh_loop(self):
        for guild in self.bot.guilds:
            try:
                await self.refresh_panel(guild)
            except Exception:
                log.exception("[%s] 랭킹 갱신 중 오류", guild.name)

    @refresh_loop.before_loop
    async def before_refresh(self):
        await self.bot.wait_until_ready()

    # ---------------------------------------------------------------- 관리자

    admin = app_commands.Group(
        name="랭킹관리",
        description="관리자용 랭킹 패널 관리",
        guild_only=True,
        default_permissions=ADMIN_PERMS,
    )

    @admin.command(name="게시", description="랭킹 채널에 자동 갱신되는 랭킹 패널을 올립니다.")
    @app_commands.rename(channel="채널")
    @app_commands.describe(channel="패널을 올릴 채널 (비우면 지금 채널). 예전 패널은 지워져요.")
    async def post(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None):
        guild = interaction.guild
        channel = channel or interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message("텍스트 채널을 골라 주세요.", ephemeral=True)
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await interaction.response.send_message(
                f"봇이 {channel.mention}에 메시지를 보낼 수 없어요. (채널 보기·메시지 보내기·링크 임베드 권한 필요)",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        embed, view, signature = await self.build_panel(guild)
        message = await channel.send(embed=embed, view=view)

        # 예전 패널 지우기
        old = await self.db.get_ranking_panel(guild.id)
        if old:
            old_channel = guild.get_channel(old[0])
            if old_channel is not None:
                try:
                    await old_channel.get_partial_message(old[1]).delete()
                except discord.HTTPException:
                    pass
        await self.db.set_ranking_panel(guild.id, channel.id, message.id)
        self._last[guild.id] = signature
        await self.bot.send_log(
            guild, "📌 랭킹 패널 게시", f"{interaction.user.mention} → {channel.mention}", LogColor.SETTINGS
        )
        await interaction.followup.send(
            f"{channel.mention}에 랭킹 패널을 올렸어요. {REFRESH_MINUTES}분마다 순위를 확인해서 바뀌면 자동으로 고쳐요.",
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Ranking(bot))
