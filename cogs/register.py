"""회원등록 (ghost-bot 에서 이전).

- 등록 패널: 회원등록 / 지인등록 / 부계정 등록 / 오카방 입장 버튼. 문구·규칙·닉네임 형식은 ghost-bot 과 같다
- 등록하면 서버 닉네임과 역할을 바꾸고, 회원정보(Riot ID·티어·라인)를 DB에도 저장한다
- 기존 회원 옮기기: 지금 서버 닉네임을 읽어서 DB로 옮긴다. 먼저 명단을 보여 주고, 운영진이 [저장]을 눌러야 저장
- 버튼은 봇을 껐다 켜도 계속 동작한다
- 운영진 = STAFF_ROLE_IDS 역할 (staff.py)
"""
import io
import logging

import discord
from discord import app_commands
from discord.ext import commands

from config import settings
from log_colors import LogColor
from member_import import KIND_NAMES, Person, plan_import, plan_report
from registration import (KIND_ALT, KIND_FRIEND, KIND_LABELS, KIND_MEMBER, Registration, build_member,
                          build_simple, opgg_url, parse_name)
from staff import is_staff, staff_only

log = logging.getLogger("sanpok.register")
NO_PING = discord.AllowedMentions.none()

KAKAO_URL = "https://open.kakao.com/o/p287yCYi"  # 오카방 입장 버튼 링크
PANEL_TITLE = "📋 롤이방 회원등록"
PANEL_TEXT = """\
아래 버튼을 눌러 등록해주세요!
등록하면 서버 닉네임이 자동으로 바뀝니다. ✨

🙋 **회원등록** : 롤이방 회원
🤝 **지인등록** : 회원의 지인
👥 **부계정 등록** : 회원이 따로 쓰는 디코 부계정
> ⚠️ 롤 부계정이 아니라 **디스코드 계정**이에요! (예: PC·모바일 따로 접속)
💬 **오카방 입장** : 멤버들과 소통하고 빠르게 방소식을 얻고 싶다면 입장해주세요.

━━━━━━━━━━━━━━━

🏆 **티어 작성법**
영문 한 글자로 적어주세요. (단계 숫자는 안 적어도 돼요)
> I · B · S · G · P · E · D / GM / C

🧭 **라인 작성법**
모든 라인을 가시는 분은 주라인에 **ALL**이라고 적어주세요.

👑 **마스터 이상**
티어 칸에 **점수(LP)**까지 적어주세요.
> ✅ 예시 : M 250
> ⚠️ M3처럼 적으면 3구간이 아니라 **3점**으로 인식돼서 M1이 돼요!"""

RIOT_PLACEHOLDER = "예) Hide on bush#KR1"


def role_for(kind: str) -> int:
    return {KIND_MEMBER: settings.member_role_id, KIND_FRIEND: settings.friend_role_id,
            KIND_ALT: settings.alt_role_id}[kind]


def registration_role_ids() -> set[int]:
    return {r for r in (settings.member_role_id, settings.friend_role_id, settings.alt_role_id) if r}


# ------------------------------------------------------------------ 입력 창

class MemberModal(discord.ui.Modal, title="회원등록"):
    riot_id = discord.ui.TextInput(label="닉네임#태그", placeholder=RIOT_PLACEHOLDER, max_length=40)
    tier = discord.ui.TextInput(label="티어", placeholder="예) D, P, G / 마스터는 점수까지: M 250", max_length=20)
    main = discord.ui.TextInput(label="주라인", placeholder="TOP / JG / MID / AD / SUP (모든 라인이면 ALL)",
                                max_length=10)
    sub = discord.ui.TextInput(label="부라인 (선택)", placeholder="주라인이 ALL이면 비워두세요",
                               required=False, max_length=10)

    def __init__(self, cog: "Register"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        reg = build_member(self.riot_id.value, self.tier.value, self.main.value, self.sub.value)
        await self.cog.finish(interaction, reg)


class FriendModal(discord.ui.Modal, title="지인등록"):
    referrer = discord.ui.TextInput(label="소개해준 회원 닉네임", placeholder="예) Hide on bush", max_length=30)

    def __init__(self, cog: "Register"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        reg = build_simple(self.referrer.value, KIND_FRIEND)
        await self.cog.finish(interaction, reg, extra=self.cog.who(interaction, reg, "소개 회원"))


class AltModal(discord.ui.Modal, title="부계정 등록"):
    """폰·PC에서 따로 접속하는 디스코드 부계정."""
    main_name = discord.ui.TextInput(label="본계정 이름", placeholder="예) Hide on bush", max_length=30)

    def __init__(self, cog: "Register"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        reg = build_simple(self.main_name.value, KIND_ALT)
        await self.cog.finish(interaction, reg, extra=self.cog.who(interaction, reg, "본계정"))


def find_member_by_name(guild: discord.Guild, name: str, exclude_id: int) -> discord.Member | None:
    """서버 닉네임이 '이름', '이름#태그 ...', '이름 ...'으로 시작하는 회원(지인·부계정 제외)을 찾는다."""
    key = name.lower()
    for m in guild.members:
        dn = m.display_name.lower()
        if m.id == exclude_id or m.bot or "부계정" in dn or "지인" in dn:
            continue
        if dn == key or dn.startswith(key + "#") or dn.startswith(key + " "):
            return m
    return None


# ------------------------------------------------------------------ 등록 패널

class RegisterPanel(discord.ui.View):
    """봇이 재시작해도 버튼이 계속 동작하도록 timeout=None + 고정 custom_id 사용."""

    def __init__(self, cog: "Register"):
        super().__init__(timeout=None)
        self.cog = cog
        # 링크 버튼: 누르면 봇을 거치지 않고 바로 오카방 링크가 열림
        self.add_item(discord.ui.Button(label="오카방 입장", emoji="💬", url=KAKAO_URL))

    @discord.ui.button(label="회원등록", emoji="🙋", style=discord.ButtonStyle.primary, custom_id="register:member")
    async def member_button(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(MemberModal(self.cog))

    @discord.ui.button(label="지인등록", emoji="🤝", style=discord.ButtonStyle.secondary, custom_id="register:friend")
    async def friend_button(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(FriendModal(self.cog))

    @discord.ui.button(label="부계정 등록", emoji="👥", style=discord.ButtonStyle.secondary, custom_id="register:alt")
    async def alt_button(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(AltModal(self.cog))


def panel_embed() -> discord.Embed:
    return discord.Embed(title=PANEL_TITLE, description=PANEL_TEXT, color=discord.Color.blurple())


# ------------------------------------------------------------------ 기존 회원 옮기기 확인 버튼

class ImportConfirmView(discord.ui.View):
    def __init__(self, cog: "Register", owner_id: int, items: list[tuple[int, Registration]]):
        super().__init__(timeout=600)
        self.cog = cog
        self.owner_id = owner_id
        self.items = items

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("명령어를 쓴 운영진만 누를 수 있어요.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="이대로 저장", style=discord.ButtonStyle.success, emoji="💾")
    async def confirm(self, interaction: discord.Interaction, _):
        self.stop()
        added = await self.cog.db.import_members(interaction.guild_id, self.items)
        await interaction.response.edit_message(
            content=f"✅ {added}명을 회원정보로 옮겼어요. (그사이 등록 패널로 먼저 등록한 사람은 건너뛰었어요)",
            view=None, attachments=[],
        )
        await self.cog.send_register_log(
            interaction.guild, "📥 기존 회원 옮기기", f"{interaction.user.mention}: {added}명 저장"
        )

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _):
        self.stop()
        await interaction.response.edit_message(content="취소했어요. 아무것도 저장하지 않았어요.",
                                                view=None, attachments=[])


# ------------------------------------------------------------------ Cog

class Register(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    async def cog_load(self):
        self.bot.add_view(RegisterPanel(self))  # 예전에 올린 패널의 버튼도 다시 연결

    # ---- 등록 처리

    async def finish(self, interaction: discord.Interaction, reg: Registration, extra: str | None = None):
        label = KIND_LABELS[reg.kind]
        if reg.errors:
            text = "❌ 입력을 확인해주세요.\n" + "\n".join(f"• {e}" for e in reg.errors)
            return await interaction.response.send_message(text, ephemeral=True)

        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message("서버 안에서만 등록할 수 있어요.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        problems = []

        try:
            await member.edit(nick=reg.nickname, reason=label)
        except discord.Forbidden:
            if member.id == member.guild.owner_id:
                problems.append("서버 주인의 닉네임은 봇이 바꿀 수 없어요. 직접 바꿔주세요.")
            else:
                problems.append("닉네임을 바꿀 권한이 없어요. 운영진에게 알려주세요. (봇 권한: 별명 관리, 봇 역할 위치)")
        except discord.HTTPException as e:
            problems.append(f"닉네임을 바꾸지 못했어요: {e.text or e}")

        guild = member.guild
        role_id = role_for(reg.kind)
        give = guild.get_role(role_id) if role_id else None
        # 등록 역할 세 개는 하나만 갖도록, 나머지와 '빼는 역할'은 회수
        remove_ids = (registration_role_ids() | set(settings.register_remove_role_ids)) - {role_id}
        remove = [r for r in member.roles if r.id in remove_ids]
        if role_id and give is None:
            problems.append("지급할 역할을 찾을 수 없어요. 운영진에게 알려주세요.")
        try:
            if give and give not in member.roles:
                await member.add_roles(give, reason=label)
            if remove:
                await member.remove_roles(*remove, reason=label)
        except discord.Forbidden:
            problems.append("역할을 바꿀 권한이 없어요. 운영진에게 알려주세요. (봇 역할을 등록 역할보다 위로)")
        except discord.HTTPException as e:
            problems.append(f"역할을 바꾸지 못했어요: {e.text or e}")

        # 닉네임·역할이 일부 실패해도 입력한 정보는 맞으니 저장한다 (내전 명단에 쓰임)
        try:
            await self.db.save_member(guild.id, member.id, reg, source="panel")
        except Exception:
            log.exception("회원정보 저장 실패: %s", member)
            problems.append("회원정보를 저장하지 못했어요. 운영진에게 알려주세요.")

        if problems:
            text = f"⚠️ {label}을 일부만 마쳤어요.\n" + "\n".join(f"• {p}" for p in problems)
        else:
            text = f"✅ {label} 완료! 서버 닉네임: `{reg.nickname}`"
        await interaction.followup.send(text, ephemeral=True)
        await self.send_register_log(
            guild, f"📝 {label}",
            f"{member.mention}: `{reg.nickname}`" + (f" · {extra}" if extra else "")
            + (f"\n⚠️ {' / '.join(problems)}" if problems else ""),
        )
        log.info("%s %s: %s %s", member, label, reg.nickname, problems or "")

    def who(self, interaction: discord.Interaction, reg: Registration, label: str) -> str | None:
        """로그에 남길 '본계정/소개 회원: @멤버'. 서버에서 못 찾으면 그렇다고 적는다."""
        if not reg.nickname or interaction.guild is None:
            return None
        m = find_member_by_name(interaction.guild, parse_name(reg.linked_name), interaction.user.id)
        return f"{label}: {m.mention}" if m else f"{label}: 서버에서 못 찾음 (이름 확인 필요)"

    async def send_register_log(self, guild: discord.Guild, title: str, text: str) -> None:
        """등록 기록. REGISTER_LOG_CHANNEL_ID 가 있으면 그 채널(ghost-bot 처럼 글로), 없으면 운영진 로그 채널."""
        if not settings.register_log_channel_id:
            await self.bot.send_log(guild, title, text, LogColor.MEMBER)
            return
        channel = guild.get_channel(settings.register_log_channel_id)
        if channel is None:
            return
        try:
            await channel.send(f"{title} {text}", allowed_mentions=NO_PING)
        except discord.HTTPException as e:
            log.warning("등록 기록을 남기지 못함: %s", e)

    # ---- 운영진 명령어

    admin = app_commands.Group(name="회원관리", description="운영진용 회원등록 관리", guild_only=True)

    @admin.command(name="패널", description="이 채널에 회원등록 버튼 패널을 올립니다.")
    @staff_only()
    async def post_panel(self, interaction: discord.Interaction):
        missing = [name for name, rid in (("MEMBER_ROLE_ID", settings.member_role_id),
                                          ("FRIEND_ROLE_ID", settings.friend_role_id),
                                          ("ALT_ROLE_ID", settings.alt_role_id)) if not rid]
        try:
            await interaction.channel.send(embed=panel_embed(), view=RegisterPanel(self))
        except discord.Forbidden:
            return await interaction.response.send_message(
                "이 채널에 메시지를 보낼 권한이 없어요. 봇에게 메시지 보내기·링크 임베드 권한을 주세요.", ephemeral=True)
        text = "✅ 등록 패널을 올렸어요. ghost-bot이 올린 예전 패널이 있으면 지워 주세요. (패널이 두 개가 되지 않게)"
        if missing:
            text += f"\n⚠️ `.env` 에 {', '.join(missing)} 가 비어 있어서 그 등록은 역할을 주지 못해요."
        await interaction.response.send_message(text, ephemeral=True)
        await self.send_register_log(interaction.guild, "📌 등록 패널 게시",
                                     f"{interaction.user.mention} → {interaction.channel.mention}")

    @admin.command(name="확인", description="회원 한 명의 등록 정보(Riot ID·티어·라인)를 봅니다.")
    @app_commands.rename(member="회원")
    @staff_only()
    async def check(self, interaction: discord.Interaction, member: discord.Member):
        info = await self.db.get_member(interaction.guild_id, member.id)
        if info is None:
            return await interaction.response.send_message(
                f"{member.mention}님은 아직 등록 정보가 없어요.", ephemeral=True, allowed_mentions=NO_PING)
        source = "등록 패널" if info.source == "panel" else "기존 닉네임에서 옮김"
        if info.kind == KIND_MEMBER:
            lines = info.main_line + (f" / {info.sub_line}" if info.sub_line else "")
            body = (f"**종류** 회원\n**Riot ID** {info.riot_id}\n**티어** {info.tier}\n**라인** {lines}\n"
                    f"**OP.GG** {opgg_url(info.riot_name, info.riot_tag)}")
        else:
            who = "소개해준 회원" if info.kind == KIND_FRIEND else "본계정"
            body = f"**종류** {KIND_NAMES[info.kind]}\n**{who}** {info.linked_name}"
        body += f"\n**등록 경로** {source}\n**마지막 변경** {info.updated_at[:16].replace('T', ' ')}"
        embed = discord.Embed(title=f"{member.display_name}", description=body, color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @admin.command(name="이전", description="지금 서버 닉네임을 읽어서 기존 회원을 옮깁니다. 먼저 명단을 보여 줘요.")
    @staff_only()
    async def import_existing(self, interaction: discord.Interaction):
        if not settings.member_role_id:
            return await interaction.response.send_message(
                "`.env` 에 MEMBER_ROLE_ID 가 없어서 누가 회원인지 알 수 없어요.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        people = [Person(m.id, m.display_name, frozenset(r.id for r in m.roles), m.bot) for m in guild.members]
        plan = plan_import(
            people,
            member_role_id=settings.member_role_id,
            friend_role_id=settings.friend_role_id,
            alt_role_id=settings.alt_role_id,
            existing_ids=await self.db.member_ids(guild.id),
        )
        summary = (
            "**기존 회원 옮기기 미리보기** (아직 저장 안 됨)\n"
            f"• 옮겨질 사람: **{len(plan.ready)}명** (회원 {plan.count(KIND_MEMBER)} · 지인 {plan.count(KIND_FRIEND)}"
            f" · 부계정 {plan.count(KIND_ALT)})\n"
            f"• 형식이 안 맞아 재등록이 필요한 사람: **{len(plan.bad)}명**\n"
            f"• 이미 등록돼 있어서 건너뛸 사람: {len(plan.already)}명\n"
            f"• 등록 역할이 없는 사람: {plan.unregistered}명\n\n"
            "전체 명단은 첨부 파일에 있어요. 확인하고 **이대로 저장**을 누르면 옮겨져요. "
            "닉네임과 역할은 바꾸지 않아요."
        )
        file = discord.File(io.BytesIO(plan_report(plan).encode("utf-8")), filename="회원옮기기_명단.txt")
        items = [(p.user_id, reg) for p, reg in plan.ready]
        view = ImportConfirmView(self, interaction.user.id, items) if items else discord.utils.MISSING
        await interaction.followup.send(summary, file=file, view=view, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Register(bot))
