"""내전 모집 (디스코드).

- 운영진이 /내전 열기 → 모집 포럼에 내전마다 글이 하나씩 생기고, 첫 메시지가 모집 패널(참가자·예비 목록 + 버튼)
  포럼: SCRIM_FORUM_CHANNEL_ID → 없으면 명령어를 쓴 포럼(포럼 글 안에서 써도 됨) → 텍스트 채널이면 그 채널에 바로
- 회원등록을 한 회원만 참가. 지인·부계정 역할은 참가 불가
- 정원이 차면 참가자 전원 멘션 + 언제까지 모일지 안내 (처음 찼을 때 한 번)
- 참가자가 취소하면 예비 1번이 참가자로 올라가고 DM을 받음 (DM을 막아 둔 사람은 제외)
- 시각 지정 내전에서 시작 1시간 안에 취소하고 예비가 없으면: "지금 빼면 경고 1회" 확인 창 → [경고 받고 빼기]를
  눌러야 취소되고 경고 +1 (경고 내역 warnings 표) + 운영진 로그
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
from warning_notice import build_warning_embed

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


THREAD_PREFIX = {"locked": "[마감] ", "cancelled": "[취소] ", "finished": "[종료] "}


def thread_title(scrim: Scrim) -> str:
    """포럼 글 제목. 예: '정기 내전 · 12/12(목) 21:30 · 10명', 마감·취소되면 앞에 [마감]·[취소]"""
    when = fmt_dt(scrim.start_dt) if scrim.start_dt else "모바시"
    return f"{THREAD_PREFIX.get(scrim.status, '')}{scrim.title} · {when} · {scrim.capacity}명"[:100]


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


class OpenScrimModal(discord.ui.Modal, title="내전 열기"):
    """/내전 열기 를 쓰면 뜨는 입력 창."""

    name = discord.ui.TextInput(label="내전 이름", default="내전", max_length=50, placeholder="예) 정기 내전")
    capacity = discord.ui.Label(
        text="정원",
        component=discord.ui.Select(options=[
            discord.SelectOption(label="10명", value="10", description="팀장 2명 · 2팀 · 1개 조", default=True),
            discord.SelectOption(label="20명", value="20", description="팀장 4명 · 4팀 · A조·B조"),
        ]),
    )
    start = discord.ui.TextInput(
        label="시작 시각 (비우면 모바시)", required=False, max_length=20,
        placeholder="예) 21:30 또는 12/12 21:30 · 비우면 모이면 바로 시작",
    )

    def __init__(self, cog: "ScrimCog", target):
        super().__init__()
        self.cog, self.target = cog, target

    async def on_submit(self, interaction: discord.Interaction):
        select = self.capacity.component
        capacity = int(select.values[0]) if select.values else 10
        await self.cog.create_scrim(interaction, self.target, capacity, self.name.value, self.start.value or "")


class LateLeaveConfirm(discord.ui.View):
    """늦은 취소가 될 때 한 번 더 묻는 확인 창 (본인에게만 보임)."""

    def __init__(self, cog: "ScrimCog", scrim_id: int):
        super().__init__(timeout=120)
        self.cog, self.scrim_id = cog, scrim_id

    @discord.ui.button(label="경고 받고 빼기", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _):
        self.stop()
        await self.cog.do_leave(interaction, self.scrim_id, edit=True)

    @discord.ui.button(label="계속 참가하기", style=discord.ButtonStyle.secondary)
    async def keep(self, interaction: discord.Interaction, _):
        self.stop()
        await interaction.response.edit_message(content="계속 참가해요. 아무것도 바뀌지 않았어요.", view=None)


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
            channel = await self.panel_channel(scrim)
            if channel is None:
                return
            try:
                await channel.get_partial_message(scrim.message_id).edit(
                    embed=await self.build_embed(scrim), view=panel_view(scrim))
            except discord.HTTPException as e:
                log.warning("내전 #%s 패널 갱신 실패: %s", scrim_id, e)
        web = getattr(self.bot, "web", None)
        if web is not None:
            await web.notify(scrim_id)

    async def panel_channel(self, scrim: Scrim):
        """패널이 있는 채널(포럼 글 또는 텍스트 채널). 오래돼서 보관된 포럼 글은 다시 꺼낸다."""
        channel = self.bot.get_channel(scrim.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(scrim.channel_id)
            except discord.HTTPException:
                return None
        if isinstance(channel, discord.Thread) and channel.archived and scrim.is_open:
            try:
                await channel.edit(archived=False)
            except discord.HTTPException:
                pass
        return channel

    async def rename_thread(self, scrim: Scrim) -> None:
        """마감·취소되면 포럼 글 제목 앞에 [마감]·[취소]를 붙인다. 텍스트 채널 패널이면 아무것도 안 함."""
        channel = await self.panel_channel(scrim)
        if isinstance(channel, discord.Thread):
            try:
                await channel.edit(name=thread_title(scrim))
            except discord.HTTPException as e:
                log.warning("내전 #%s 포럼 글 제목 변경 실패: %s", scrim.id, e)

    def panel_url(self, scrim: Scrim) -> str:
        return f"https://discord.com/channels/{scrim.guild_id}/{scrim.channel_id}/{scrim.message_id}"

    # ---------------------------------------------------------------- 정원·승격 알림

    async def announce_full(self, scrim_id: int) -> None:
        """정원이 처음 찼을 때 모집 채널에 참가자 전원 멘션."""
        scrim = await self.store.get(scrim_id)
        channel = await self.panel_channel(scrim) if scrim else None
        if channel is None:
            return
        roster = await self.store.roster(scrim_id)
        # 진짜 회원은 멘션, 테스트용 가짜 참가자(음수)는 이름만 (멘션할 계정이 없음)
        fakes = await self.db.get_members(scrim.guild_id, [u for u in roster.participants if u < 0])
        mentions = " ".join(
            f"<@{uid}>" if uid > 0 else f"`{fakes[uid].riot_name if uid in fakes else uid}`"
            for uid in roster.participants
        )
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
                count = await self.db.warning_count(scrim.guild_id, user_id)
                await self.post_late_warning(guild, scrim, user_id, count)
                await self.bot.send_log(
                    guild, "⏰ 늦은 취소 · 경고 +1",
                    f"<@{user_id}> · [{scrim.title}]({self.panel_url(scrim)}) 시작 1시간 안에 취소 (예비 없음)\n"
                    f"지금 경고 **{count}회**",
                    LogColor.ERROR,
                )

    async def post_late_warning(self, guild: discord.Guild, scrim: Scrim, user_id: int, total: int) -> None:
        """늦은 취소 경고를 경고 공개 채널에 공지 (WARNING_CHANNEL_ID 가 있을 때)."""
        channel = guild.get_channel(settings.warning_channel_id) if settings.warning_channel_id else None
        if channel is None:
            return
        member = guild.get_member(user_id)
        if member is not None:
            name, mention, avatar = member.display_name, member.mention, member.display_avatar.url
        else:   # 서버를 나갔거나 테스트용 가짜 참가자
            info = await self.db.get_member(guild.id, user_id)
            name = info.riot_name if info else str(user_id)
            mention, avatar = (f"<@{user_id}>" if user_id > 0 else name), None
        when = fmt_dt(scrim.start_dt) if scrim.start_dt else ""
        previous = (await self.db.recent_warnings(guild.id, user_id, limit=4))[1:]   # 맨 앞은 이번 경고
        embed = build_warning_embed(
            target_name=name, target_mention=mention, target_avatar=avatar,
            actor_mention=f"{guild.me.mention} (자동)",
            reason=f"내전 늦은 취소\n{scrim.title} ({when} 시작) · 시작 1시간 안에 취소, 대신 들어올 예비 없음",
            delta=1, total=total, previous=previous,
        )
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            log.warning("경고 공개 채널 공지 실패: %s", e)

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
            late = await self.store.would_be_late(scrim_id, interaction.user.id)
        except ScrimError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        if late:
            # 늦은 취소가 되는 경우: 바로 빼지 않고 경고 안내 + 확정 버튼
            return await interaction.response.send_message(
                "⚠️ **지금 빼면 경고 1회를 받아요.**\n시작 1시간 안이고 대신 들어올 예비가 없어요. 그래도 뺄까요?",
                view=LateLeaveConfirm(self, scrim_id), ephemeral=True)
        await self.do_leave(interaction, scrim_id)

    async def do_leave(self, interaction: discord.Interaction, scrim_id: int, *, edit: bool = False):
        """실제 참가 취소. edit=True 면 확인 창 메시지를 결과로 바꾼다."""
        respond = interaction.response.edit_message if edit else interaction.response.send_message
        kwargs = {"view": None} if edit else {"ephemeral": True}
        try:
            result = await self.store.leave(scrim_id, interaction.user.id)
        except ScrimError as e:
            return await respond(content=str(e), **kwargs)
        text = "참가를 취소했어요."
        if result.late:
            text += "\n⚠️ 늦은 취소로 **경고 1회**가 부여됐어요."
        await respond(content=text, **kwargs)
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
        await self.rename_thread(scrim)
        await self.bot.send_log(interaction.guild, title,
                                f"{interaction.user.mention} · [{scrim.title}]({self.panel_url(scrim)}) (#{scrim.id})",
                                LogColor.SETTINGS)

    # ---------------------------------------------------------------- 명령어

    group = app_commands.Group(name="내전", description="내전 모집", guild_only=True)

    def pick_target(self, interaction: discord.Interaction, forum: discord.ForumChannel | None):
        """패널을 올릴 곳: 고른 포럼 → .env 의 포럼 → 지금 있는 포럼(글 안 포함) → 지금 텍스트 채널."""
        if forum is not None:
            return forum
        if settings.scrim_forum_channel_id:
            configured = interaction.guild.get_channel(settings.scrim_forum_channel_id)
            if isinstance(configured, discord.ForumChannel):
                return configured
        channel = interaction.channel
        if isinstance(channel, discord.Thread) and isinstance(channel.parent, discord.ForumChannel):
            return channel.parent
        if isinstance(channel, (discord.ForumChannel, discord.TextChannel)):
            return channel
        return None

    @group.command(name="열기", description="내전 모집을 시작합니다. 입력 창이 떠요. (운영진)")
    @app_commands.rename(forum="포럼")
    @app_commands.describe(forum="글을 올릴 포럼 (비우면 설정된 모집 포럼이나 지금 있는 포럼)")
    @staff_only()
    async def open_scrim(self, interaction: discord.Interaction, forum: discord.ForumChannel | None = None):
        target = self.pick_target(interaction, forum)
        if target is None:
            return await interaction.response.send_message(
                "모집 포럼 안이나 텍스트 채널에서 써 주세요. 다른 곳에서는 `포럼` 칸에서 포럼을 골라 주세요.",
                ephemeral=True)
        perms = target.permissions_for(interaction.guild.me)
        need = {"채널 보기": perms.view_channel, "메시지 보내기": perms.send_messages,
                "링크 임베드": perms.embed_links}
        if isinstance(target, discord.ForumChannel):
            need["스레드에서 메시지 보내기"] = perms.send_messages_in_threads
        missing = [name for name, ok in need.items() if not ok]
        if missing:
            return await interaction.response.send_message(
                f"봇이 {target.mention}에 글을 올릴 수 없어요. ({', '.join(missing)} 권한 필요)", ephemeral=True)
        await interaction.response.send_modal(OpenScrimModal(self, target))

    async def create_scrim(self, interaction: discord.Interaction, target, capacity: int, title: str,
                           start: str) -> None:
        """입력 창에서 [제출]을 누르면: 내전을 만들고 포럼 글(또는 채널 메시지)로 패널을 올린다."""
        try:
            start_at = parse_start_time(start) if start.strip() else None
        except ScrimError as e:
            return await interaction.response.send_message(f"{e}\n다시 `/내전 열기` 해 주세요.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        title = title.strip()[:50] or "내전"
        scrim = await self.store.create(interaction.guild_id, title, capacity, start_at, interaction.user.id)
        embed, view = await self.build_embed(scrim), panel_view(scrim)
        try:
            if isinstance(target, discord.ForumChannel):
                created = await target.create_thread(
                    name=thread_title(scrim), embed=embed, view=view,
                    auto_archive_duration=10080,   # 7일 동안 조용해도 보관되지 않게
                )
                channel, message = created.thread, created.message
            else:
                channel = target
                message = await target.send(embed=embed, view=view)
        except discord.HTTPException as e:
            await self.store.cancel(scrim.id, interaction.user.id)
            return await interaction.followup.send(f"글을 올리지 못했어요: {e.text or e}", ephemeral=True)
        await self.store.set_message(scrim.id, channel.id, message.id)
        await interaction.followup.send(f"✅ 내전 #{scrim.id} 모집을 시작했어요. {message.jump_url}", ephemeral=True)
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
