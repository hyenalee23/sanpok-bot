"""내전 모집 (디스코드).

- 운영진이 /내전 열기 → 이 채널에 모집 패널(참가자·예비 목록 + 참가 / 참가 취소 버튼)이 올라감
- 회원등록을 한 회원만 참가. 지인·부계정 역할은 참가 불가
- 정원이 차면 참가자 전원 멘션 + 언제까지 모일지 안내 (처음 찼을 때 한 번)
- 참가자가 취소하면 예비 1번이 참가자로 올라가고 DM을 받음 (DM을 막아 둔 사람은 제외)
- 시각 지정 내전에서 시작 1시간 전부터 취소하면 늦은 취소로 기록 + 운영진 로그 (경고는 경고 기능에서 연결)
- 운영진 버튼: [모집 마감] = 팀 지명 시작(참가·취소 잠금), [내전 취소] = 경고 없이 취소
- 버튼은 봇을 껐다 켜도 계속 동작한다 (DynamicItem)

규칙과 저장은 scrims.py 에 있다.
"""
import asyncio
import logging
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from config import settings
from log_colors import LogColor
from scrims import (RESERVE_LIMIT, STATUS_LABELS, JoinResult, LeaveResult, Scrim, ScrimError, ScrimStore,
                    gather_deadline, parse_start_time)
from staff import is_staff, staff_only

log = logging.getLogger("sanpok.scrim")

WEEKDAYS = "월화수목금토일"
STATUS_COLORS = {
    "recruiting": discord.Color.blue(),
    "locked": discord.Color.gold(),
    "finished": discord.Color.dark_grey(),
    "cancelled": discord.Color.dark_grey(),
}


def fmt_dt(dt: datetime) -> str:
    return f"{dt.month}/{dt.day}({WEEKDAYS[dt.weekday()]}) {dt:%H:%M}"


def get_cog(interaction: discord.Interaction) -> "ScrimCog":
    return interaction.client.get_cog("ScrimCog")


# ====================================================================== 패널 버튼

class _ScrimButton:
    """버튼 4개가 함께 쓰는 부분. custom_id = scrim:<동작>:<내전 번호>"""

    action = ""
    label = ""
    style = discord.ButtonStyle.secondary
    emoji = None

    def __init__(self, scrim_id: int, disabled: bool = False):
        super().__init__(discord.ui.Button(
            label=self.label, style=self.style, emoji=self.emoji, disabled=disabled,
            custom_id=f"scrim:{self.action}:{scrim_id}",
        ))
        self.scrim_id = scrim_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["scrim_id"]))


class JoinButton(_ScrimButton, discord.ui.DynamicItem[discord.ui.Button], template=r"scrim:join:(?P<scrim_id>\d+)"):
    action, label, style, emoji = "join", "참가", discord.ButtonStyle.success, "🙋"

    async def callback(self, interaction: discord.Interaction):
        await get_cog(interaction).on_join(interaction, self.scrim_id)


class LeaveButton(_ScrimButton, discord.ui.DynamicItem[discord.ui.Button], template=r"scrim:leave:(?P<scrim_id>\d+)"):
    action, label, style, emoji = "leave", "참가 취소", discord.ButtonStyle.secondary, "🚪"

    async def callback(self, interaction: discord.Interaction):
        await get_cog(interaction).on_leave(interaction, self.scrim_id)


class LockButton(_ScrimButton, discord.ui.DynamicItem[discord.ui.Button], template=r"scrim:lock:(?P<scrim_id>\d+)"):
    action, label, style, emoji = "lock", "모집 마감 (운영진)", discord.ButtonStyle.primary, "🔒"

    async def callback(self, interaction: discord.Interaction):
        await get_cog(interaction).ask_staff_action(interaction, self.scrim_id, "lock")


class CancelButton(_ScrimButton, discord.ui.DynamicItem[discord.ui.Button], template=r"scrim:cancel:(?P<scrim_id>\d+)"):
    action, label, style, emoji = "cancel", "내전 취소 (운영진)", discord.ButtonStyle.danger, "✖️"

    async def callback(self, interaction: discord.Interaction):
        await get_cog(interaction).ask_staff_action(interaction, self.scrim_id, "cancel")


def panel_view(scrim: Scrim) -> discord.ui.View | None:
    if not scrim.is_open:
        return None
    view = discord.ui.View(timeout=None)
    locked = scrim.status == "locked"
    view.add_item(JoinButton(scrim.id, disabled=locked))
    view.add_item(LeaveButton(scrim.id, disabled=locked))
    if not locked:
        view.add_item(LockButton(scrim.id))
    view.add_item(CancelButton(scrim.id))
    return view


class StaffConfirm(discord.ui.View):
    """운영진 버튼을 눌렀을 때 한 번 더 묻는 확인 창 (본인에게만 보임)."""

    def __init__(self, cog: "ScrimCog", scrim_id: int, action: str):
        super().__init__(timeout=120)
        self.cog, self.scrim_id, self.action = cog, scrim_id, action
        label = "마감하기" if action == "lock" else "내전 취소하기"
        style = discord.ButtonStyle.primary if action == "lock" else discord.ButtonStyle.danger
        button = discord.ui.Button(label=label, style=style)
        button.callback = self.confirm
        self.add_item(button)

    async def confirm(self, interaction: discord.Interaction):
        self.stop()
        await self.cog.do_staff_action(interaction, self.scrim_id, self.action)


# ====================================================================== Cog

class ScrimCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.store = ScrimStore(bot.db)
        self._panel_locks: dict[int, asyncio.Lock] = {}

    async def cog_load(self):
        self.bot.add_dynamic_items(JoinButton, LeaveButton, LockButton, CancelButton)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(JoinButton, LeaveButton, LockButton, CancelButton)

    # ---------------------------------------------------------------- 패널 그리기

    async def player_line(self, guild_id: int, user_id: int, info) -> str:
        if info is None:
            return f"<@{user_id}>"
        lines = info.main_line or ""
        if info.sub_line:
            lines += f"/{info.sub_line}"
        name = info.riot_name if user_id < 0 else f"<@{user_id}>"   # 음수 = 테스트용 가짜 참가자
        return f"{name} · {info.tier} · {lines}"

    async def build_embed(self, scrim: Scrim) -> discord.Embed:
        roster = await self.store.roster(scrim.id)
        infos = await self.db.get_members(scrim.guild_id, roster.participants + roster.reserves)
        when = f"🕘 {fmt_dt(scrim.start_dt)} 시작" if scrim.start_dt else "⚡ 모바시 (모이면 바로 시작)"
        desc = [f"👥 정원 {scrim.capacity}명 · {when}",
                f"📌 {STATUS_LABELS[scrim.status]} · 참가자 {len(roster.participants)}/{scrim.capacity}"]
        deadline = gather_deadline(scrim)
        if scrim.is_open and scrim.full_at and deadline:
            desc.append(f"⏰ **{deadline:%H:%M}까지 모여 주세요**")
        if scrim.status == "locked":
            desc.append("🔒 팀 지명이 시작돼서 참가·취소가 잠겼어요. 빠져야 하면 운영진에게 말해 주세요.")
        embed = discord.Embed(title=f"⚔️ {scrim.title}", description="\n".join(desc),
                              color=STATUS_COLORS[scrim.status])

        async def block(ids):
            rows = [f"`{i:>2}` {await self.player_line(scrim.guild_id, uid, infos.get(uid))}"
                    for i, uid in enumerate(ids, 1)]
            return "\n".join(rows) or "아직 없어요"

        embed.add_field(name=f"참가자 ({len(roster.participants)}/{scrim.capacity})",
                        value=await block(roster.participants), inline=False)
        embed.add_field(name=f"예비 ({len(roster.reserves)}/{RESERVE_LIMIT})",
                        value=await block(roster.reserves), inline=False)
        embed.set_footer(text=f"내전 #{scrim.id}")
        return embed

    async def refresh_panel(self, scrim_id: int) -> None:
        """모집 패널 메시지를 지금 상태로 다시 그린다. 동시에 여러 번 불려도 순서대로."""
        lock = self._panel_locks.setdefault(scrim_id, asyncio.Lock())
        async with lock:
            scrim = await self.store.get(scrim_id)
            if scrim is None or not scrim.message_id:
                return
            channel = self.bot.get_channel(scrim.channel_id)
            if channel is None:
                return
            try:
                await channel.get_partial_message(scrim.message_id).edit(
                    embed=await self.build_embed(scrim), view=panel_view(scrim))
            except discord.HTTPException as e:
                log.warning("내전 #%s 패널 갱신 실패: %s", scrim_id, e)

    def panel_url(self, scrim: Scrim) -> str:
        return f"https://discord.com/channels/{scrim.guild_id}/{scrim.channel_id}/{scrim.message_id}"

    # ---------------------------------------------------------------- 정원·승격 알림

    async def announce_full(self, scrim_id: int) -> None:
        """정원이 처음 찼을 때 모집 채널에 참가자 전원 멘션."""
        scrim = await self.store.get(scrim_id)
        channel = self.bot.get_channel(scrim.channel_id) if scrim else None
        if channel is None:
            return
        roster = await self.store.roster(scrim_id)
        mentions = " ".join(f"<@{uid}>" for uid in roster.participants if uid > 0)
        deadline = gather_deadline(scrim)
        if scrim.is_mobashi:
            text = f"모든 참가자가 모였습니다. **{deadline:%H:%M}**까지 모여 주세요."
        else:
            text = f"정해진 시각 10분 전(**{deadline:%H:%M}**)까지 모여 주세요."
        try:
            await channel.send(f"{mentions}\n⚔️ **{scrim.title}** 참가자 {scrim.capacity}명이 다 찼어요! {text}",
                               allowed_mentions=discord.AllowedMentions(users=True))
        except discord.HTTPException as e:
            log.warning("내전 #%s 정원 알림 실패: %s", scrim_id, e)

    async def notify_promoted(self, scrim: Scrim, user_id: int) -> None:
        """예비에서 참가자로 올라간 사람에게 DM. 막혀 있으면 조용히 넘어감."""
        if user_id < 0:
            return
        guild = self.bot.get_guild(scrim.guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is None:
            return
        try:
            await member.send(f"⚔️ **{scrim.title}** 내전에서 예비 → **참가자**로 바뀌었어요!\n{self.panel_url(scrim)}")
        except discord.HTTPException:
            pass

    async def after_join(self, scrim_id: int, result: JoinResult) -> None:
        await self.refresh_panel(scrim_id)
        if result.became_full:
            await self.announce_full(scrim_id)

    async def after_leave(self, scrim_id: int, user_id: int, result: LeaveResult) -> None:
        await self.refresh_panel(scrim_id)
        scrim = await self.store.get(scrim_id)
        if result.promoted is not None:
            await self.notify_promoted(scrim, result.promoted)
        if result.late:
            guild = self.bot.get_guild(scrim.guild_id)
            if guild:
                await self.bot.send_log(
                    guild, "⏰ 늦은 취소",
                    f"<@{user_id}> · [{scrim.title}]({self.panel_url(scrim)}) 시작 1시간 안에 취소 (예비 없음, 경고 대상)",
                    LogColor.ERROR,
                )

    # ---------------------------------------------------------------- 참가 / 취소

    async def check_eligible(self, member: discord.Member) -> str | None:
        """참가할 수 없는 이유. 참가 가능하면 None."""
        blocked = {r for r in (settings.friend_role_id, settings.alt_role_id) if r}
        if any(r.id in blocked for r in member.roles):
            return "지인·부계정은 내전에 참가할 수 없어요."
        info = await self.db.get_member(member.guild.id, member.id)
        if info is None or info.kind != "member":
            return "회원등록을 한 사람만 참가할 수 있어요. 등록 채널에서 **회원등록**을 먼저 해 주세요."
        return None

    async def on_join(self, interaction: discord.Interaction, scrim_id: int):
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message("서버 안에서만 참가할 수 있어요.", ephemeral=True)
        reason = await self.check_eligible(member)
        if reason:
            return await interaction.response.send_message(reason, ephemeral=True)
        try:
            result = await self.store.join(scrim_id, member.id)
        except ScrimError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        if result.status == "participant":
            text = f"✅ 참가했어요! (참가자 {result.position}번)"
        else:
            text = f"참가자 목록이 꽉 차서 **예비 {result.position}번**으로 들어갔어요. 자리가 나면 DM으로 알려 드려요."
        await interaction.response.send_message(text, ephemeral=True)
        await self.after_join(scrim_id, result)

    async def on_leave(self, interaction: discord.Interaction, scrim_id: int):
        try:
            result = await self.store.leave(scrim_id, interaction.user.id)
        except ScrimError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        text = "참가를 취소했어요."
        if result.late:
            text += "\n⚠️ 시작 1시간 안이고 예비가 없어서 **늦은 취소**로 기록됐어요."
        await interaction.response.send_message(text, ephemeral=True)
        await self.after_leave(scrim_id, interaction.user.id, result)

    # ---------------------------------------------------------------- 운영진 버튼

    async def ask_staff_action(self, interaction: discord.Interaction, scrim_id: int, action: str):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("⛔ 운영진만 누를 수 있어요.", ephemeral=True)
        if action == "lock":
            text = "모집을 마감하고 팀 지명을 시작할까요? 참가·취소 버튼이 잠겨요."
        else:
            text = "이 내전을 취소할까요? 참가자에게 경고는 없어요. 되돌릴 수 없어요."
        await interaction.response.send_message(text, view=StaffConfirm(self, scrim_id, action), ephemeral=True)

    async def do_staff_action(self, interaction: discord.Interaction, scrim_id: int, action: str):
        try:
            if action == "lock":
                scrim = await self.store.lock(scrim_id, interaction.user.id)
                done, title = "🔒 모집을 마감했어요. 이제 팀 지명을 시작하면 돼요.", "🔒 내전 모집 마감"
            else:
                scrim = await self.store.cancel(scrim_id, interaction.user.id)
                done, title = "내전을 취소했어요.", "✖️ 내전 취소"
        except ScrimError as e:
            return await interaction.response.edit_message(content=str(e), view=None)
        await interaction.response.edit_message(content=done, view=None)
        await self.refresh_panel(scrim_id)
        await self.bot.send_log(interaction.guild, title,
                                f"{interaction.user.mention} · [{scrim.title}]({self.panel_url(scrim)}) (#{scrim.id})",
                                LogColor.SETTINGS)

    # ---------------------------------------------------------------- 명령어

    group = app_commands.Group(name="내전", description="내전 모집", guild_only=True)

    @group.command(name="열기", description="이 채널에 내전 모집 패널을 올립니다. (운영진)")
    @app_commands.rename(capacity="정원", title="이름", start="시작시각")
    @app_commands.describe(capacity="10명 또는 20명", title="예: 정기 내전",
                           start="예: 21:30 또는 12/12 21:30. 비우면 모바시(모이면 바로 시작)")
    @app_commands.choices(capacity=[app_commands.Choice(name="10명", value=10),
                                    app_commands.Choice(name="20명", value=20)])
    @staff_only()
    async def open_scrim(self, interaction: discord.Interaction, capacity: int, title: str = "내전",
                         start: str | None = None):
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message("텍스트 채널에서 써 주세요.", ephemeral=True)
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await interaction.response.send_message(
                "봇이 이 채널에 메시지를 보낼 수 없어요. (채널 보기·메시지 보내기·링크 임베드 권한 필요)", ephemeral=True)
        try:
            start_at = parse_start_time(start) if start else None
        except ScrimError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        title = title.strip()[:50] or "내전"
        scrim = await self.store.create(interaction.guild_id, title, capacity, start_at, interaction.user.id)
        message = await channel.send(embed=await self.build_embed(scrim), view=panel_view(scrim))
        await self.store.set_message(scrim.id, channel.id, message.id)
        await interaction.response.send_message(f"✅ 내전 #{scrim.id} 모집을 시작했어요.", ephemeral=True)
        await self.bot.send_log(interaction.guild, "⚔️ 내전 열기",
                                f"{interaction.user.mention} · {title} ({capacity}명, "
                                f"{fmt_dt(start_at) if start_at else '모바시'}) · {message.jump_url}",
                                LogColor.SETTINGS)

    @group.command(name="목록", description="진행 중인 내전을 봅니다.")
    async def list_scrims(self, interaction: discord.Interaction):
        scrims = await self.store.open_scrims(interaction.guild_id)
        if not scrims:
            return await interaction.response.send_message("지금 열린 내전이 없어요.", ephemeral=True)
        lines = []
        for s in scrims:
            roster = await self.store.roster(s.id)
            when = fmt_dt(s.start_dt) if s.start_dt else "모바시"
            lines.append(f"**#{s.id} {s.title}** · {when} · {STATUS_LABELS[s.status]} · "
                         f"{len(roster.participants)}/{s.capacity}명 · [패널]({self.panel_url(s)})")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    async def open_scrim_autocomplete(self, interaction: discord.Interaction, current: str):
        """진행 중인 내전 고르기 (테스트 도구 등에서 사용)."""
        choices = []
        for s in await self.store.open_scrims(interaction.guild_id):
            name = f"#{s.id} {s.title}"
            if current.lower() in name.lower():
                choices.append(app_commands.Choice(name=name[:100], value=s.id))
        return choices[:25]


async def setup(bot):
    await bot.add_cog(ScrimCog(bot))
