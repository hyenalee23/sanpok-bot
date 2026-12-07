"""1. 포인트 계정 + 조회 + 관리자 지급·회수."""
import logging
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from log_colors import LogColor
from config import settings
from db import InsufficientBalance

log = logging.getLogger("sanpok.points")

REASON_LABELS = {
    "voice": "음성채팅",
    "shop": "상점 구매",
    "refund": "환불",
    "admin_grant": "관리자 지급",
    "admin_revoke": "관리자 회수",
}

ADMIN_PERMS = discord.Permissions(manage_guild=True)


def fmt_time(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%m/%d %H:%M")


class Points(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    # ---------------------------------------------------------------- 계정 자동 생성

    @commands.Cog.listener()
    async def on_ready(self):
        # 봇이 켜질 때 서버의 모든 회원에게 계정을 만들어 둔다 (이미 있으면 건너뜀)
        for guild in self.bot.guilds:
            ids = [m.id for m in guild.members if not m.bot]
            created = await self.db.ensure_accounts(guild.id, ids)
            log.info("[%s] 회원 %d명 중 새 계정 %d개 생성", guild.name, len(ids), created)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not member.bot:
            await self.db.ensure_account(member.guild.id, member.id)

    # ---------------------------------------------------------------- 조회

    @app_commands.command(name="포인트", description="포인트 잔액을 확인합니다.")
    @app_commands.rename(member="회원")
    @app_commands.describe(member="확인할 회원 (비우면 나)")
    @app_commands.guild_only()
    async def points(self, interaction: discord.Interaction, member: discord.Member | None = None):
        target = member or interaction.user
        if target.bot:
            return await interaction.response.send_message("봇은 포인트 계정이 없어요.", ephemeral=True)
        acc = await self.db.get_account(interaction.guild_id, target.id)

        embed = discord.Embed(title=f"{target.display_name}님의 포인트", color=discord.Color.blurple())
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.add_field(name="잔액", value=f"**{acc.balance:,} P**", inline=True)
        embed.add_field(
            name="다음 음챗 적립까지",
            value=f"{acc.voice_progress / 100:g}/{settings.voice_interval_min}분",
            inline=True,
        )
        mult, label = self.bot.bonus_for(target)
        embed.add_field(
            name="활동 보너스",
            value=f"×{mult:g} ({label})" if label else "없음",
            inline=True,
        )
        grants = await self.db.list_grants(interaction.guild_id, target.id)
        if grants:
            lines = []
            for g in grants:
                role = interaction.guild.get_role(g.role_id)
                lines.append(f"{role.mention if role else '(삭제된 역할)'} {fmt_time(g.expires_at)}까지")
            embed.add_field(name="기간제 역할", value="\n".join(lines), inline=False)
        embed.set_footer(text=f"계정 생성 {fmt_time(acc.created_at)}")
        await interaction.response.send_message(embed=embed, ephemeral=member is None)

    @app_commands.command(name="포인트내역", description="최근 포인트 내역을 확인합니다.")
    @app_commands.rename(member="회원")
    @app_commands.describe(member="확인할 회원 (비우면 나)")
    @app_commands.guild_only()
    async def history(self, interaction: discord.Interaction, member: discord.Member | None = None):
        target = member or interaction.user
        entries = await self.db.history(interaction.guild_id, target.id, limit=15)
        if not entries:
            return await interaction.response.send_message(
                f"{target.display_name}님의 포인트 내역이 아직 없어요.", ephemeral=True
            )
        lines = []
        for e in entries:
            label = REASON_LABELS.get(e.reason, e.reason)
            memo = f" · {e.memo}" if e.memo else ""
            lines.append(
                f"`{fmt_time(e.created_at)}` **{e.amount:+,}** {label}{memo} → {e.balance_after:,} P"
            )
        embed = discord.Embed(
            title=f"{target.display_name}님의 최근 포인트 내역",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ---------------------------------------------------------------- 관리자

    admin = app_commands.Group(
        name="포인트관리",
        description="관리자용 포인트 지급·회수",
        guild_only=True,
        default_permissions=ADMIN_PERMS,
    )

    @admin.command(name="지급", description="회원에게 포인트를 지급합니다.")
    @app_commands.rename(member="회원", amount="수량", memo="사유")
    @app_commands.describe(member="받을 회원", amount="지급할 포인트", memo="지급 사유 (내역에 남아요)")
    async def grant(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, 1, 1_000_000],
        memo: str | None = None,
    ):
        if member.bot:
            return await interaction.response.send_message("봇에게는 지급할 수 없어요.", ephemeral=True)
        balance = await self.db.change_balance(
            interaction.guild_id, member.id, amount, "admin_grant", memo=memo, actor_id=interaction.user.id
        )
        await self.bot.send_log(
            interaction.guild,
            "➕ 관리자 지급",
            f"{interaction.user.mention} → {member.mention} **{amount:+,} P** (잔액 {balance:,} P)\n사유: {memo or '-'}",
            LogColor.ADMIN_GRANT,
        )
        await interaction.response.send_message(
            f"{member.mention}님에게 **{amount:,} P** 지급했어요. (잔액 {balance:,} P)",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @admin.command(name="회수", description="회원의 포인트를 회수합니다.")
    @app_commands.rename(member="회원", amount="수량", memo="사유")
    @app_commands.describe(member="대상 회원", amount="회수할 포인트", memo="회수 사유 (내역에 남아요)")
    async def revoke(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, 1, 1_000_000],
        memo: str | None = None,
    ):
        try:
            balance = await self.db.change_balance(
                interaction.guild_id, member.id, -amount, "admin_revoke", memo=memo, actor_id=interaction.user.id
            )
        except InsufficientBalance as e:
            return await interaction.response.send_message(
                f"잔액이 모자라요. {member.display_name}님의 현재 잔액은 {e.balance:,} P예요.", ephemeral=True
            )
        await self.bot.send_log(
            interaction.guild,
            "➖ 관리자 회수",
            f"{interaction.user.mention} → {member.mention} **{-amount:+,} P** (잔액 {balance:,} P)\n사유: {memo or '-'}",
            LogColor.ADMIN_REVOKE,
        )
        await interaction.response.send_message(
            f"{member.mention}님에게서 **{amount:,} P** 회수했어요. (잔액 {balance:,} P)",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    await bot.add_cog(Points(bot))
