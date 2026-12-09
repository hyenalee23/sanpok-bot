"""3. 포인트 소모: 상점 채널의 상점 패널에서 상품 구매.

상품은 두 종류다.
- 역할 상품(role): 사면 역할을 바로 지급 (VIP 등)
- 사용권(inventory): 사면 🎒 인벤토리에 보관했다가 원할 때 꺼내 씀 (밴픽방어권 등, cogs/inventory.py)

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

from cogs.inventory import MyInventoryButton
from log_colors import LogColor
from db import InsufficientBalance, ShopItem, now_kst

log = logging.getLogger("sanpok.shop")

ADMIN_PERMS = discord.Permissions(manage_guild=True)

# 패널(컴포넌트 V2)은 한 메시지에 부품 40개까지. 상품 1개가 부품 3개(칸·글·버튼)를 써서 10개까지 표시
MAX_PANEL_ITEMS = 10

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
    if item.is_inventory:
        return "🎒 사용권"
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
                emoji="🎟️",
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
        self._panel_warned = False  # 패널 갱신 실패 알림을 한 번만 보내기 위한 표시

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

    def item_text(self, guild: discord.Guild, item: ShopItem) -> str:
        if item.is_inventory:
            lines = [f"**{item.name}** — {item.price:,} P", "🎒 인벤토리에 보관돼요. 원할 때 꺼내 쓰세요"]
        else:
            role = guild.get_role(item.role_id)
            role_text = role.mention if role else "(삭제된 역할)"
            lines = [f"**{item.name}** — {item.price:,} P · {period_text(item)}", role_text]
            if item.duration_days:
                lines[1] += " · 기간 중 또 사면 연장"
        if item.description:
            lines.append(item.description)
        return "\n".join(lines)

    async def build_panel(self, guild: discord.Guild) -> discord.ui.LayoutView:
        """상점 패널 (컴포넌트 V2): 상품마다 설명 옆에 구매 버튼이 붙는다."""
        items = await self.db.list_items(guild.id)
        box = discord.ui.Container(accent_colour=discord.Color.gold())
        box.add_item(discord.ui.TextDisplay("## 🛒 롤이방 상점\n버튼을 누르면 포인트로 구매할 수 있어요."))
        box.add_item(discord.ui.Separator())

        shown = items[:MAX_PANEL_ITEMS]
        if not shown:
            box.add_item(discord.ui.TextDisplay("아직 등록된 상품이 없어요."))
        for item in shown:
            box.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(self.item_text(guild, item)),
                    accessory=BuyButton(item.id),
                )
            )
        if len(items) > MAX_PANEL_ITEMS:
            box.add_item(
                discord.ui.TextDisplay(
                    f"⚠️ 표시 한도 초과: 상품은 {MAX_PANEL_ITEMS}개까지만 보여요. "
                    f"판매 중인 상품 {len(items)}개 중 일부를 정리해 주세요."
                )
            )

        box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.ActionRow(MyPointsButton(), MyInventoryButton()))
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(box)
        return view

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
        view = await self.build_panel(guild)
        try:
            # 예전(임베드) 패널이면 내용·임베드를 비우고 새 형식으로 바꾼다
            await channel.get_partial_message(message_id).edit(content=None, embed=None, view=view)
        except discord.NotFound:
            await self.db.delete_panel(guild.id)
        except discord.HTTPException:
            # 예전 형식 패널을 새 형식으로 못 바꾼 경우 등. 새로 올리면 해결된다
            log.exception("[%s] 상점 패널 갱신 실패", guild.name)
            if not self._panel_warned:
                self._panel_warned = True
                await self.bot.send_log(
                    guild,
                    "⚠️ 상점 패널 갱신 실패",
                    "상점 패널을 고치지 못했어요. `/상점관리 게시`로 패널을 다시 올려 주세요.",
                    LogColor.ERROR,
                )
        else:
            self._panel_warned = False

    # ---------------------------------------------------------------- 구매

    async def check_item(self, guild: discord.Guild, member: discord.Member, item_id: int):
        """살 수 있는지 확인. (상품, 역할, 연장 구매인지, 못 사는 이유)"""
        item = await self.db.get_item(guild.id, item_id)
        if item is None:
            return None, None, False, "판매가 끝난 상품이에요."
        if item.is_inventory:
            return item, None, False, None  # 사용권은 몇 장이든 살 수 있다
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

        if item.is_inventory:
            held = await self.db.held_count(guild.id, member.id, item.id)
            lines = [
                f"**{item.name}** · 🎒 인벤토리 보관",
                f"가격 **{item.price:,} P** · 내 잔액 {acc.balance:,} P",
                f"지금 {held}장 갖고 있어요.",
            ]
            if after < 0:
                lines.append(f"포인트가 {-after:,} P 모자라요.")
                return await interaction.response.send_message("\n".join(lines), ephemeral=True)
            lines.append(f"구매하면 잔액은 {after:,} P가 돼요. 구매할까요?")
            return await interaction.response.send_message(
                "\n".join(lines), view=ConfirmView(item_id), ephemeral=True
            )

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
        if item.is_inventory:
            return await self._purchase_inventory(guild, member, item)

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

    async def _purchase_inventory(self, guild: discord.Guild, member: discord.Member, item: ShopItem) -> str:
        # 포인트 차감과 인벤토리 추가는 한 번에 (하나만 되는 일이 없도록)
        try:
            balance, held = await self.db.purchase_inventory(guild.id, member.id, item)
        except InsufficientBalance as e:
            return f"포인트가 모자라요. **{item.name}**은 {item.price:,} P, 내 잔액은 {e.balance:,} P예요."
        log.info("[%s] 사용권 구매: user=%s item=%s held=%s", guild.name, member.id, item.name, held)
        await self.bot.send_log(
            guild,
            "🛒 구매",
            f"{member.mention} **{item.name}** **{-item.price:+,} P** (보유 {held}장 · 잔액 {balance:,} P)",
            LogColor.SHOP,
        )
        return f"**{item.name}** 구매 완료! 🎒 인벤토리에 보관했어요 (보유 {held}장 · 잔액 {balance:,} P)"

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
        if not (perms.view_channel and perms.send_messages):
            return await interaction.response.send_message(
                f"봇이 {channel.mention}에 메시지를 보낼 수 없어요. (채널 보기·메시지 보내기 권한 필요)",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        view = await self.build_panel(guild)
        # 패널에 역할 멘션이 있어도 알림이 가지 않게
        message = await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())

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

    @admin.command(
        name="사용권등록",
        description="인벤토리에 보관하는 사용권(예: 밴픽방어권)을 상품으로 등록합니다. 같은 이름이면 내용을 바꿉니다.",
    )
    @app_commands.rename(name="이름", price="가격", description="설명")
    @app_commands.describe(
        name="사용권 이름 (예: 밴픽방어권)",
        price="가격 (포인트)",
        description="상점에 보일 짧은 설명",
    )
    async def register_ticket(
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 50],
        price: app_commands.Range[int, 1, 10_000_000],
        description: app_commands.Range[str, 1, 100] | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        item, created = await self.db.upsert_inventory_item(
            interaction.guild_id, name.strip(), price, description
        )
        await self.refresh_panel(interaction.guild)
        await self.bot.send_log(
            interaction.guild,
            "🏷️ 상품 등록" if created else "🏷️ 상품 수정",
            f"{interaction.user.mention}: **{item.name}** (🎒 사용권) {item.price:,} P",
            LogColor.SETTINGS,
        )
        verb = "등록했어요" if created else "수정했어요"
        msg = f"사용권 **{item.name}** ({item.price:,} P)을 {verb}. 사면 🎒 인벤토리에 보관돼요."
        if await self.db.get_panel(interaction.guild_id) is None:
            msg += "\n아직 상점 패널이 없어요. `/상점관리 게시`로 상점 채널에 올려 주세요."
        elif len(await self.db.list_items(interaction.guild_id)) > MAX_PANEL_ITEMS:
            msg += f"\n⚠️ 패널에는 상품이 {MAX_PANEL_ITEMS}개까지만 보여요."
        await interaction.followup.send(msg, ephemeral=True)

    @admin.command(
        name="삭제",
        description="상품 판매를 중단합니다. (이미 산 역할·기간, 보관 중인 사용권은 그대로)",
    )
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
