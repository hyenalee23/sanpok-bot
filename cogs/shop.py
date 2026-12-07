"""3. 포인트 소모: 상점 채널의 상점 패널에서 역할 구매 (VIP 구매권 등).

- 관리자가 /상점관리 게시 로 상점 채널에 패널(상품 목록 + 구매 버튼)을 올린다
- 상품을 등록·수정·삭제하면 패널이 자동으로 갱신된다
- 회원이 구매 버튼을 누르면 본인에게만 보이는 확인 창 → [구매 확정] → 포인트 차감 + 역할 지급
- 기간제 상품(예: VIP 30일)은 기간이 끝나면 봇이 역할을 회수한다
  - 기간 중에 또 사면 남은 기간 끝에서부터 연장
  - 끝나기 3일 전에 DM으로 알림
  - 서버를 나갔다 기간 안에 다시 들어오면 역할을 돌려줌
  - 후원으로 받은 VIP(봇 기록이 없는 VIP)는 봇이 건드리지 않음
- 버튼은 봇을 껐다 켜도 계속 동작한다 (DynamicItem)
"""
import logging
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands, tasks

from log_colors import LogColor
from db import InsufficientBalance, ShopItem, now_kst

log = logging.getLogger("sanpok.shop")

ADMIN_PERMS = discord.Permissions(manage_guild=True)

# 버튼은 메시지당 최대 25개. "내 포인트" 버튼 1개를 빼고 상품은 24개까지 패널에 표시
MAX_PANEL_ITEMS = 24

# 기간제 역할 만료 며칠 전에 DM 알림을 보낼지
NOTIFY_BEFORE_DAYS = 3

# 이런 권한이 있는 역할은 상점에 올릴 수 없게 막는다 (실수로 관리자 역할을 파는 사고 방지)
UNSAFE_PERMS = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_messages",
    "manage_webhooks",
    "manage_nicknames",
    "kick_members",
    "ban_members",
    "moderate_members",
    "mention_everyone",
)


def fmt_date(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")


def period_text(item: ShopItem) -> str:
    return f"{item.duration_days}일" if item.duration_days else "영구"


def role_problem(guild: discord.Guild, role: discord.Role) -> str | None:
    """봇이 이 역할을 팔 수 없는 이유. 문제없으면 None."""
    me = guild.me
    if role.is_default():
        return "@everyone 역할은 팔 수 없어요."
    if role.managed:
        return "봇·연동 전용 역할은 팔 수 없어요."
    if not me.guild_permissions.manage_roles:
        return "봇에 '역할 관리' 권한이 없어요."
    if role >= me.top_role:
        return (
            f"{role.mention} 역할이 봇 역할보다 위에 있어서 지급할 수 없어요. "
            "서버 설정 → 역할에서 봇 역할을 이 역할보다 위로 올려 주세요."
        )
    risky = [p for p in UNSAFE_PERMS if getattr(role.permissions, p)]
    if risky:
        return f"관리 권한이 있는 역할은 팔 수 없어요. ({', '.join(risky)})"
    return None


def get_shop(interaction: discord.Interaction) -> "Shop":
    return interaction.client.get_cog("Shop")


# ====================================================================== 패널 버튼


class BuyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:buy:(?P<item_id>\d+)"):
    """패널의 상품별 구매 버튼."""

    def __init__(self, item_id: int, label: str = "구매"):
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                style=discord.ButtonStyle.primary,
                emoji="🛒",
                custom_id=f"shop:buy:{item_id}",
            )
        )
        self.item_id = item_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["item_id"]))

    async def callback(self, interaction: discord.Interaction):
        await get_shop(interaction).ask_confirm(interaction, self.item_id)


class MyPointsButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:mypoints"):
    """패널의 내 포인트 확인 버튼 (잔액 + 기간제 역할 만료일)."""

    def __init__(self):
        super().__init__(
            discord.ui.Button(
                label="내 포인트",
                style=discord.ButtonStyle.secondary,
                emoji="💰",
                custom_id="shop:mypoints",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        db = interaction.client.db
        acc = await db.get_account(interaction.guild_id, interaction.user.id)
        lines = [f"내 잔액은 **{acc.balance:,} P**예요."]
        for g in await db.list_grants(interaction.guild_id, interaction.user.id):
            role = interaction.guild.get_role(g.role_id)
            name = role.mention if role else "(삭제된 역할)"
            lines.append(f"{name} {fmt_date(g.expires_at)}까지")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


class ConfirmView(discord.ui.View):
    """구매 버튼을 누른 사람에게만 보이는 확인 창."""

    def __init__(self, item_id: int):
        super().__init__(timeout=60)
        self.item_id = item_id
        self.used = False  # 한 번 누르면 끝 (빠른 두 번 클릭으로 두 번 결제되는 것 방지)

    @discord.ui.button(label="구매 확정", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.used:
            return await interaction.response.send_message("이미 처리한 구매예요.", ephemeral=True)
        self.used = True
        self.stop()
        # 버튼부터 바로 없애고(두 번 누르기 방지 + 3초 응답 제한 대응), 결과는 처리 뒤에 채운다
        await interaction.response.edit_message(content="구매를 처리하고 있어요…", embed=None, view=None)
        result = await get_shop(interaction).purchase(interaction.guild, interaction.user, self.item_id)
        await interaction.edit_original_response(content=result)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.used:
            return await interaction.response.send_message("이미 처리한 구매예요.", ephemeral=True)
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="구매를 취소했어요.", embed=None, view=None)


# ====================================================================== Cog


class Shop(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        # 구매 처리 중인 (서버, 회원). 확인 창을 여러 개 띄워 동시에 눌러도 한 번에 하나만 처리
        self._buying: set[tuple[int, int]] = set()

    async def cog_load(self):
        # 봇이 재시작돼도 예전 패널의 버튼이 동작하도록 등록
        self.bot.add_dynamic_items(BuyButton, MyPointsButton)
        self.expiry_check.start()

    async def cog_unload(self):
        self.bot.remove_dynamic_items(BuyButton, MyPointsButton)
        self.expiry_check.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        # 역할 이름 변경 등이 반영되도록 켜질 때 패널 갱신
        for guild in self.bot.guilds:
            await self.refresh_panel(guild)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        # 기간 안에 나갔다 다시 들어온 사람에게 기간제 역할을 돌려준다
        for g in await self.db.list_grants(member.guild.id, member.id):
            if datetime.fromisoformat(g.expires_at) <= now_kst():
                continue  # 이미 끝난 기간 (곧 만료 처리됨)
            role = member.guild.get_role(g.role_id)
            if role is None or role_problem(member.guild, role):
                continue
            try:
                await member.add_roles(role, reason="재입장: 상점 기간제 역할 복구")
                await self.bot.send_log(
                    member.guild,
                    "↩️ 기간제 역할 복구",
                    f"{member.mention} {role.mention} ({fmt_date(g.expires_at)}까지)",
                    LogColor.ROLE,
                )
            except discord.HTTPException:
                log.exception("재입장 역할 복구 실패 (user=%s)", member.id)

    # ---------------------------------------------------------------- 패널

    async def build_panel(self, guild: discord.Guild) -> tuple[discord.Embed, discord.ui.View]:
        items = await self.db.list_items(guild.id)
        embed = discord.Embed(
            title="🛒 롤이방 상점",
            description="버튼을 누르면 포인트로 구매할 수 있어요. 산 역할은 바로 지급돼요.",
            color=discord.Color.gold(),
        )
        view = discord.ui.View(timeout=None)

        shown = items[:MAX_PANEL_ITEMS]
        if not shown:
            embed.add_field(name="준비 중", value="아직 등록된 상품이 없어요.", inline=False)
        for item in shown:
            role = guild.get_role(item.role_id)
            role_text = role.mention if role else "(삭제된 역할)"
            extra = "\n기간 중에 또 사면 기간이 연장돼요." if item.duration_days else ""
            desc = f"\n{item.description}" if item.description else ""
            embed.add_field(
                name=f"{item.name} — {item.price:,} P · {period_text(item)}",
                value=f"{role_text}{desc}{extra}",
                inline=False,
            )
            view.add_item(BuyButton(item.id, f"{item.name} · {item.price:,}P"))
        if len(items) > MAX_PANEL_ITEMS:
            embed.add_field(
                name="⚠️ 표시 한도 초과",
                value=f"상품은 {MAX_PANEL_ITEMS}개까지만 보여요. 판매 중인 상품 {len(items)}개 중 일부를 정리해 주세요.",
                inline=False,
            )

        view.add_item(MyPointsButton())
        embed.set_footer(text="💰 내 포인트 버튼으로 잔액과 남은 기간을 확인할 수 있어요")
        return embed, view

    async def refresh_panel(self, guild: discord.Guild) -> None:
        """올려 둔 상점 패널을 최신 상품 목록으로 고친다. 패널이 지워졌으면 기록을 지운다."""
        panel = await self.db.get_panel(guild.id)
        if panel is None:
            return
        channel_id, message_id = panel
        channel = guild.get_channel(channel_id)
        if channel is None:
            await self.db.delete_panel(guild.id)
            return
        embed, view = await self.build_panel(guild)
        try:
            await channel.get_partial_message(message_id).edit(embed=embed, view=view)
        except discord.NotFound:
            await self.db.delete_panel(guild.id)
        except discord.HTTPException:
            log.exception("[%s] 상점 패널 갱신 실패", guild.name)

    # ---------------------------------------------------------------- 구매

    async def check_item(self, guild: discord.Guild, member: discord.Member, item_id: int):
        """살 수 있는지 확인. (상품, 역할, 연장 구매인지, 못 사는 이유)"""
        item = await self.db.get_item(guild.id, item_id)
        if item is None:
            return None, None, False, "판매가 끝난 상품이에요."
        role = guild.get_role(item.role_id)
        if role is None:
            return item, None, False, "이 상품의 역할이 삭제됐어요. 운영진에게 알려 주세요."
        problem = role_problem(guild, role)
        if problem:
            return item, role, False, f"지금은 살 수 없어요. {problem}"

        has_role = role in member.roles
        grant = await self.db.get_grant(guild.id, member.id, role.id) if item.duration_days else None
        if grant and (has_role or datetime.fromisoformat(grant.expires_at) > now_kst()):
            # 포인트로 산 기간제 역할 → 연장 (남은 기간 끝에서부터).
            # 기간이 남았는데 역할만 빠진 경우(재입장 복구 실패, 실수로 뺌 등)도 연장으로 보고
            # 구매 때 역할을 다시 준다. 새 구매로 보면 남은 기간이 날아가기 때문.
            return item, role, True, None
        if has_role:
            if item.duration_days:
                # 후원 등으로 받은 역할(봇 기록 없음)은 기간을 섞지 않는다
                return item, role, False, f"이미 {role.mention} 역할을 갖고 있어요. (기간 없이 받은 역할이라 연장할 필요가 없어요)"
            else:
                return item, role, False, f"이미 {role.mention} 역할을 갖고 있어요."
        return item, role, False, None

    async def ask_confirm(self, interaction: discord.Interaction, item_id: int) -> None:
        guild, member = interaction.guild, interaction.user
        item, role, extending, problem = await self.check_item(guild, member, item_id)
        if problem:
            return await interaction.response.send_message(problem, ephemeral=True)
        acc = await self.db.get_account(guild.id, member.id)
        after = acc.balance - item.price

        lines = [
            f"**{item.name}** ({role.mention}) · {period_text(item)}",
            f"가격 **{item.price:,} P** · 내 잔액 {acc.balance:,} P",
        ]
        if extending:
            grant = await self.db.get_grant(guild.id, member.id, role.id)
            if grant:
                lines.append(f"지금 {fmt_date(grant.expires_at)}까지 → {item.duration_days}일 연장돼요.")
            if role not in member.roles:
                lines.append(f"지금 {role.mention} 역할이 빠져 있어서 구매하면 다시 넣어 드려요.")
        if after < 0:
            lines.append(f"포인트가 {-after:,} P 모자라요.")
            return await interaction.response.send_message("\n".join(lines), ephemeral=True)
        lines.append(f"구매하면 잔액은 {after:,} P가 돼요. {'연장' if extending else '구매'}할까요?")
        await interaction.response.send_message("\n".join(lines), view=ConfirmView(item_id), ephemeral=True)

    async def purchase(self, guild: discord.Guild, member: discord.Member, item_id: int) -> str:
        """구매 처리. 결과 문구를 돌려준다. 같은 회원의 구매는 한 번에 하나만."""
        key = (guild.id, member.id)
        if key in self._buying:
            return "앞의 구매를 처리하고 있어요. 잠시 뒤에 다시 눌러 주세요."
        self._buying.add(key)
        try:
            return await self._purchase(guild, member, item_id)
        finally:
            self._buying.discard(key)

    async def _purchase(self, guild: discord.Guild, member: discord.Member, item_id: int) -> str:
        # 확인 창을 띄운 뒤 가격·상태가 바뀌었을 수 있으니 다시 확인
        item, role, extending, problem = await self.check_item(guild, member, item_id)
        if problem:
            return problem

        # 먼저 포인트를 빼고(잔액 확인 포함), 역할 지급에 실패하면 환불
        try:
            balance = await self.db.change_balance(
                guild.id, member.id, -item.price, "shop", memo=f"{item.name} (상품 #{item.id})"
            )
        except InsufficientBalance as e:
            return f"포인트가 모자라요. **{item.name}**은 {item.price:,} P, 내 잔액은 {e.balance:,} P예요."

        if role not in member.roles:  # 새 구매, 또는 기간은 남았는데 역할만 빠진 연장
            try:
                await member.add_roles(role, reason=f"상점 {'연장' if extending else '구매'}: {item.name}")
            except discord.HTTPException:
                log.exception("역할 지급 실패 → 환불 (user=%s, item=%s)", member.id, item.id)
                await self.db.change_balance(
                    guild.id, member.id, item.price, "refund", memo=f"역할 지급 실패: {item.name}"
                )
                await self.bot.send_log(
                    guild,
                    "⚠️ 구매 실패 → 환불",
                    f"{member.mention} **{item.name}** ({role.mention}) 역할 지급 실패, {item.price:,} P 환불\n"
                    "봇 역할 순서·권한을 확인해 주세요.",
                    LogColor.ERROR,
                )
                return "역할을 지급하지 못해서 포인트를 돌려드렸어요. 운영진에게 알려 주세요."

        period = ""
        if item.duration_days:
            # 남은 기간이 있으면 그 끝에서부터, 없거나 이미 끝났으면 지금부터 (extend_grant 가 판단)
            expires = await self.db.extend_grant(guild.id, member.id, role.id, item.duration_days)
            period = f" · {fmt_date(expires)}까지"

        action = "연장" if extending else "구매"
        log.info("[%s] %s: user=%s item=%s", guild.name, action, member.id, item.name)
        await self.bot.send_log(
            guild,
            f"🛒 {action}",
            f"{member.mention} **{item.name}** ({role.mention}) **{-item.price:+,} P** (잔액 {balance:,} P){period}",
            LogColor.SHOP,
        )
        return f"**{item.name}** {action} 완료! {role.mention}{period} (잔액 {balance:,} P)"

    # ---------------------------------------------------------------- 기간 만료

    @tasks.loop(minutes=10)
    async def expiry_check(self):
        try:
            await self._expire()
            await self._notify()
        except Exception:
            log.exception("기간제 역할 확인 중 오류")

    @expiry_check.before_loop
    async def before_expiry(self):
        await self.bot.wait_until_ready()

    async def _expire(self):
        for g in await self.db.expired_grants():
            guild = self.bot.get_guild(g.guild_id)
            if guild is None:
                continue
            role = guild.get_role(g.role_id)
            member = guild.get_member(g.user_id)
            removed = False
            if role and member and role in member.roles:
                try:
                    await member.remove_roles(role, reason="상점 기간제 역할 만료")
                    removed = True
                except discord.HTTPException:
                    log.exception("만료 역할 회수 실패 (user=%s, role=%s)", g.user_id, g.role_id)
                    continue  # 다음 확인 때 다시 시도
            await self.db.delete_grant(g.guild_id, g.user_id, g.role_id)
            await self.bot.send_log(
                guild,
                "⌛ 기간 만료",
                f"<@{g.user_id}> {role.mention if role else '(삭제된 역할)'} "
                f"{'회수' if removed else '기록 정리 (서버에 없거나 이미 역할 없음)'}",
                LogColor.ROLE,
            )
            if removed:
                try:
                    await member.send(
                        f"롤이방 **{role.name}** 기간이 끝났어요. 상점에서 포인트로 다시 구매할 수 있어요."
                    )
                except discord.HTTPException:
                    pass

    async def _notify(self):
        for g in await self.db.grants_to_notify(NOTIFY_BEFORE_DAYS):
            guild = self.bot.get_guild(g.guild_id)
            member = guild.get_member(g.user_id) if guild else None
            role = guild.get_role(g.role_id) if guild else None
            if member and role:
                try:
                    await member.send(
                        f"롤이방 **{role.name}** 기간이 {fmt_date(g.expires_at)}에 끝나요. "
                        "상점에서 다시 구매하면 기간이 연장돼요."
                    )
                except discord.HTTPException:
                    pass  # DM을 막아 둔 경우
            await self.db.mark_notified(g.guild_id, g.user_id, g.role_id)

    # ---------------------------------------------------------------- 관리자

    async def item_autocomplete(self, interaction: discord.Interaction, current: str):
        items = await self.db.list_items(interaction.guild_id)
        current = current.lower()
        return [
            app_commands.Choice(name=f"{i.name} · {i.price:,} P · {period_text(i)}", value=i.id)
            for i in items
            if current in i.name.lower()
        ][:25]

    admin = app_commands.Group(
        name="상점관리",
        description="관리자용 상점 관리",
        guild_only=True,
        default_permissions=ADMIN_PERMS,
    )

    @admin.command(name="게시", description="상점 채널에 상점 패널(상품 목록 + 구매 버튼)을 올립니다.")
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
                f"봇이 {channel.mention}에 메시지를 보낼 수 없어요. (채널 보기·메시지 보내기·링크 첨부 권한 필요)",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        embed, view = await self.build_panel(guild)
        message = await channel.send(embed=embed, view=view)

        # 예전 패널 지우기
        old = await self.db.get_panel(guild.id)
        if old:
            old_channel = guild.get_channel(old[0])
            if old_channel is not None:
                try:
                    await old_channel.get_partial_message(old[1]).delete()
                except discord.HTTPException:
                    pass
        await self.db.set_panel(guild.id, channel.id, message.id)
        await self.bot.send_log(
            guild, "📌 상점 패널 게시", f"{interaction.user.mention} → {channel.mention}", LogColor.SETTINGS
        )
        await interaction.followup.send(f"{channel.mention}에 상점 패널을 올렸어요.", ephemeral=True)

    @admin.command(name="등록", description="역할을 상품으로 등록합니다. 이미 있는 역할이면 내용을 바꿉니다.")
    @app_commands.rename(role="역할", price="가격", days="기간", name="이름", description="설명")
    @app_commands.describe(
        role="판매할 역할 (예: VIP)",
        price="가격 (포인트)",
        days="유지 기간(일). 예: 30. 비우면 영구",
        name="상품 이름 (비우면 역할 이름)",
        description="상점에 보일 짧은 설명",
    )
    async def register(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        price: app_commands.Range[int, 1, 10_000_000],
        days: app_commands.Range[int, 1, 3650] | None = None,
        name: app_commands.Range[str, 1, 50] | None = None,
        description: app_commands.Range[str, 1, 100] | None = None,
    ):
        problem = role_problem(interaction.guild, role)
        if problem:
            return await interaction.response.send_message(problem, ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        item, created = await self.db.upsert_item(
            interaction.guild_id, role.id, name or role.name, price, description, days
        )
        await self.refresh_panel(interaction.guild)

        verb = "등록했어요" if created else "수정했어요"
        await self.bot.send_log(
            interaction.guild,
            "🏷️ 상품 등록" if created else "🏷️ 상품 수정",
            f"{interaction.user.mention}: **{item.name}** ({role.mention}) {item.price:,} P · {period_text(item)}",
            LogColor.SETTINGS,
        )
        msg = f"상품 **{item.name}** ({role.mention}, {item.price:,} P, {period_text(item)})을 {verb}."
        if await self.db.get_panel(interaction.guild_id) is None:
            msg += "\n아직 상점 패널이 없어요. `/상점관리 게시`로 상점 채널에 올려 주세요."
        elif len(await self.db.list_items(interaction.guild_id)) > MAX_PANEL_ITEMS:
            msg += f"\n⚠️ 패널에는 상품이 {MAX_PANEL_ITEMS}개까지만 보여요."
        await interaction.followup.send(msg, ephemeral=True)

    @admin.command(name="삭제", description="상품 판매를 중단합니다. (이미 산 사람의 역할·기간은 그대로)")
    @app_commands.rename(item_id="상품")
    @app_commands.describe(item_id="판매 중단할 상품")
    @app_commands.autocomplete(item_id=item_autocomplete)
    async def remove(self, interaction: discord.Interaction, item_id: int):
        item = await self.db.deactivate_item(interaction.guild_id, item_id)
        if item is None:
            return await interaction.response.send_message("판매 중인 상품이 아니에요.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        await self.refresh_panel(interaction.guild)
        await self.bot.send_log(
            interaction.guild, "🗑️ 상품 판매 중단", f"{interaction.user.mention}: **{item.name}**", LogColor.SETTINGS
        )
        await interaction.followup.send(f"**{item.name}** 판매를 중단했어요.", ephemeral=True)

    @admin.command(name="기간확인", description="회원이 포인트로 산 기간제 역할과 만료일을 봅니다.")
    @app_commands.rename(member="회원")
    async def grant_info(self, interaction: discord.Interaction, member: discord.Member):
        grants = await self.db.list_grants(interaction.guild_id, member.id)
        if not grants:
            return await interaction.response.send_message(
                f"{member.display_name}님은 포인트로 산 기간제 역할이 없어요.", ephemeral=True
            )
        lines = []
        for g in grants:
            role = interaction.guild.get_role(g.role_id)
            lines.append(f"{role.mention if role else '(삭제된 역할)'} {fmt_date(g.expires_at)}까지")
        await interaction.response.send_message(
            f"**{member.display_name}**님의 기간제 역할\n" + "\n".join(lines), ephemeral=True
        )

    @admin.command(
        name="기간해제",
        description="기간 기록을 지워 역할을 영구로 둡니다. (예: 포인트 VIP 중에 후원 VIP가 된 경우)",
    )
    @app_commands.rename(member="회원", role="역할")
    async def grant_clear(self, interaction: discord.Interaction, member: discord.Member, role: discord.Role):
        if not await self.db.delete_grant(interaction.guild_id, member.id, role.id):
            return await interaction.response.send_message("해당 기간 기록이 없어요.", ephemeral=True)
        await self.bot.send_log(
            interaction.guild,
            "♾️ 기간 해제",
            f"{interaction.user.mention}: {member.mention} {role.mention} → 봇이 자동 회수하지 않음",
            LogColor.ROLE,
        )
        await interaction.response.send_message(
            f"{member.mention}님의 {role.mention} 기간 기록을 지웠어요. 이제 봇이 자동으로 회수하지 않아요.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    await bot.add_cog(Shop(bot))
