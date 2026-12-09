"""🎒 인벤토리: 상점에서 산 사용권(밴픽방어권 등)을 보관했다가 원할 때 꺼내 쓴다.

- 상점 패널의 [🎒 내 인벤토리] 버튼 → 본인에게만 보이는 보관함 + "사용할 아이템 고르기"
- 아이템을 고르면 입력 창(모달)이 뜨고, 제출하면 가장 오래된 1장이 '사용'으로 바뀐다
- 사용 내역은 운영진 로그 채널에만 남는다 (청록색)
- 기한 없음 · 보유 한도 없음 · 환불/양도 없음 · 서버를 나갔다 와도 그대로
- 관리자: /인벤토리관리 확인 · 지급 · 회수 · 사용취소
"""
import logging
import re
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from db import ShopItem, now_kst
from log_colors import LogColor

log = logging.getLogger("sanpok.inventory")

ADMIN_PERMS = discord.Permissions(manage_guild=True)

# "12/12", "12.12", "12-12", "12월 12일" 모두 받는다
DATE_RE = re.compile(r"^\s*(\d{1,2})\s*(?:[/.\-]|월)\s*(\d{1,2})\s*일?\s*$")

BANPICK_RULE = "내전에서만, 한 판에 1장만 쓸 수 있어요 (외전·이벤트·멸망전 불가)"


def is_banpick(item: ShopItem) -> bool:
    return "밴픽" in item.name


def parse_date(text: str) -> tuple[int, int] | None:
    """'12/12' → (12, 12). 없는 날짜면 None."""
    m = DATE_RE.match(text)
    if not m:
        return None
    month, day = int(m[1]), int(m[2])
    year = now_kst().year
    for y in (year, year + 1):  # 2월 29일은 다음 해가 윤년일 수도 있어서
        try:
            datetime(y, month, day)
            return month, day
        except ValueError:
            continue
    return None


def fmt_date(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")


def get_inventory(interaction: discord.Interaction) -> "Inventory":
    return interaction.client.get_cog("Inventory")


# ====================================================================== 회원용


class MyInventoryButton(discord.ui.DynamicItem[discord.ui.Button], template=r"inventory:me"):
    """상점 패널의 내 인벤토리 버튼. 봇을 껐다 켜도 동작한다."""

    def __init__(self):
        super().__init__(
            discord.ui.Button(
                label="내 인벤토리",
                style=discord.ButtonStyle.secondary,
                emoji="🎒",
                custom_id="inventory:me",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        await get_inventory(interaction).show(interaction)


class ItemSelect(discord.ui.Select):
    def __init__(self, held: list[tuple[ShopItem, int]]):
        super().__init__(
            placeholder="사용할 아이템 고르기",
            options=[
                discord.SelectOption(label=f"{item.name} ×{count}"[:100], value=str(item.id), emoji="🎟️")
                for item, count in held[:25]
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        await get_inventory(interaction).open_use_modal(interaction, int(self.values[0]))


class InventoryView(discord.ui.View):
    def __init__(self, held: list[tuple[ShopItem, int]]):
        super().__init__(timeout=300)
        self.add_item(ItemSelect(held))


class BanpickModal(discord.ui.Modal):
    """밴픽방어권 사용 창: 내전 날짜 + 보호할 챔피언."""

    def __init__(self, item: ShopItem):
        super().__init__(title=f"{item.name} 사용 (1장 차감)"[:45])
        self.item = item
        self.add_item(discord.ui.TextDisplay(BANPICK_RULE))
        self.date = discord.ui.TextInput(placeholder="12/12", max_length=10)
        self.champ = discord.ui.TextInput(placeholder="아리", max_length=20)
        self.add_item(discord.ui.Label(text="내전 날짜", component=self.date))
        self.add_item(discord.ui.Label(text="보호할 챔피언", component=self.champ))

    async def on_submit(self, interaction: discord.Interaction):
        parsed = parse_date(self.date.value)
        if parsed is None:
            return await interaction.response.send_message(
                f"내전 날짜를 12/12 처럼 적어 주세요. (입력한 값: {self.date.value}) 아직 차감하지 않았어요.",
                ephemeral=True,
            )
        champ = self.champ.value.strip()
        if not champ:
            return await interaction.response.send_message(
                "보호할 챔피언을 적어 주세요. 아직 차감하지 않았어요.", ephemeral=True
            )
        month, day = parsed
        day_key = f"{month}월 {day}일 내전"
        memo = f"{day_key}에서 내 챔피언({champ}) 밴에서 보호"
        await get_inventory(interaction).use(interaction, self.item, memo, day_key=day_key)


class GenericUseModal(discord.ui.Modal):
    """밴픽방어권이 아닌 사용권의 사용 창: 메모 한 줄."""

    def __init__(self, item: ShopItem):
        super().__init__(title=f"{item.name} 사용 (1장 차감)"[:45])
        self.item = item
        if item.description:
            self.add_item(discord.ui.TextDisplay(item.description))
        self.memo = discord.ui.TextInput(placeholder="어디에 쓰는지 적어 주세요", max_length=100)
        self.add_item(discord.ui.Label(text="사용 메모", component=self.memo))

    async def on_submit(self, interaction: discord.Interaction):
        memo = self.memo.value.strip()
        if not memo:
            return await interaction.response.send_message(
                "사용 메모를 적어 주세요. 아직 차감하지 않았어요.", ephemeral=True
            )
        await get_inventory(interaction).use(interaction, self.item, memo)


# ====================================================================== Cog


class Inventory(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    async def cog_load(self):
        self.bot.add_dynamic_items(MyInventoryButton)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(MyInventoryButton)

    # ---------------------------------------------------------------- 회원

    async def show(self, interaction: discord.Interaction) -> None:
        held = await self.db.held_items(interaction.guild_id, interaction.user.id)
        if not held:
            return await interaction.response.send_message(
                "아직 보관 중인 아이템이 없어요. 상점에서 🎟️ 사용권을 살 수 있어요.", ephemeral=True
            )
        lines = ["**🎒 내 인벤토리**"] + [f"🎟️ {item.name} ×{count}" for item, count in held]
        await interaction.response.send_message("\n".join(lines), view=InventoryView(held), ephemeral=True)

    async def open_use_modal(self, interaction: discord.Interaction, item_id: int) -> None:
        item = await self.db.get_item(interaction.guild_id, item_id, active_only=False)
        if item is None or not item.is_inventory:
            return await interaction.response.send_message("없는 아이템이에요.", ephemeral=True)
        if await self.db.held_count(interaction.guild_id, interaction.user.id, item.id) <= 0:
            return await interaction.response.send_message(
                f"보관 중인 **{item.name}**이 없어요.", ephemeral=True
            )
        modal = BanpickModal(item) if is_banpick(item) else GenericUseModal(item)
        await interaction.response.send_modal(modal)

    async def use(
        self, interaction: discord.Interaction, item: ShopItem, memo: str, *, day_key: str | None = None
    ) -> None:
        guild, member = interaction.guild, interaction.user
        same_day = 0
        if day_key:
            same_day = await self.db.used_on_day(guild.id, member.id, item.id, day_key)
        remaining = await self.db.use_item(guild.id, member.id, item.id, memo)
        if remaining is None:
            return await interaction.response.send_message(
                f"보관 중인 **{item.name}**이 없어요.", ephemeral=True
            )
        log.info("[%s] 사용권 사용: user=%s item=%s memo=%s", guild.name, member.id, item.name, memo)
        await interaction.response.send_message(
            f"**{item.name}**을 사용했어요. {memo} (남은 {remaining}장)\n운영진에게 전달했어요.",
            ephemeral=True,
        )
        desc = f"{member.mention} **{item.name}** · {memo} (남은 {remaining}장)"
        if same_day:
            desc += f"\n⚠️ 같은 날({day_key})에 이미 {same_day}번 썼어요. 한 판에 1장인지 확인해 주세요."
        await self.bot.send_log(guild, "🎟️ 사용권 사용", desc, LogColor.ITEM)

    # ---------------------------------------------------------------- 관리자

    async def ticket_autocomplete(self, interaction: discord.Interaction, current: str):
        items = await self.db.inventory_items(interaction.guild_id)
        current = current.lower()
        return [
            app_commands.Choice(
                name=f"{i.name} · {i.price:,} P" + ("" if i.active else " (판매 중지)"), value=i.id
            )
            for i in items
            if current in i.name.lower()
        ][:25]

    async def _ticket(self, interaction: discord.Interaction, item_id: int) -> ShopItem | None:
        item = await self.db.get_item(interaction.guild_id, item_id, active_only=False)
        if item is None or not item.is_inventory:
            await interaction.response.send_message(
                "사용권을 목록에서 골라 주세요. (`/상점관리 사용권등록`으로 먼저 등록)", ephemeral=True
            )
            return None
        return item

    admin = app_commands.Group(
        name="인벤토리관리",
        description="관리자용 인벤토리(사용권) 관리",
        guild_only=True,
        default_permissions=ADMIN_PERMS,
    )

    @admin.command(name="확인", description="회원이 보관 중인 사용권과 최근 사용 내역을 봅니다.")
    @app_commands.rename(member="회원")
    async def check(self, interaction: discord.Interaction, member: discord.Member):
        held = await self.db.held_items(interaction.guild_id, member.id)
        uses = await self.db.recent_uses(interaction.guild_id, member.id, limit=5)
        lines = [f"**{member.display_name}**님의 🎒 인벤토리"]
        lines += [f"🎟️ {item.name} ×{count}" for item, count in held] or ["보관 중인 사용권 없음"]
        if uses:
            lines.append("\n**최근 사용**")
            lines += [f"{fmt_date(u.used_at)} · {u.item_name} · {u.memo or ''}" for u in uses]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @admin.command(name="지급", description="회원에게 사용권을 지급합니다. (포인트 차감 없음)")
    @app_commands.rename(member="회원", item_id="사용권", count="수량", reason="사유")
    @app_commands.describe(item_id="지급할 사용권", count="몇 장 (기본 1)", reason="지급 사유 (로그에 남아요)")
    @app_commands.autocomplete(item_id=ticket_autocomplete)
    async def grant(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        item_id: int,
        count: app_commands.Range[int, 1, 100] = 1,
        reason: app_commands.Range[str, 1, 100] | None = None,
    ):
        item = await self._ticket(interaction, item_id)
        if item is None:
            return
        held = await self.db.grant_items(
            interaction.guild_id, member.id, item.id, count, interaction.user.id, reason
        )
        await self.bot.send_log(
            interaction.guild,
            "🎁 사용권 지급",
            f"{interaction.user.mention} → {member.mention} **{item.name}** ×{count} (보유 {held}장)"
            + (f"\n사유: {reason}" if reason else ""),
            LogColor.ITEM,
        )
        await interaction.response.send_message(
            f"{member.mention}님에게 **{item.name}** {count}장을 지급했어요. (보유 {held}장)",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @admin.command(name="회수", description="회원의 사용권을 회수합니다. 최근에 받은 것부터, 포인트 환불 없음.")
    @app_commands.rename(member="회원", item_id="사용권", count="수량", reason="사유")
    @app_commands.describe(item_id="회수할 사용권", count="몇 장 (기본 1)", reason="회수 사유 (로그에 남아요)")
    @app_commands.autocomplete(item_id=ticket_autocomplete)
    async def revoke(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        item_id: int,
        count: app_commands.Range[int, 1, 100] = 1,
        reason: app_commands.Range[str, 1, 100] | None = None,
    ):
        item = await self._ticket(interaction, item_id)
        if item is None:
            return
        revoked, held = await self.db.revoke_items(
            interaction.guild_id, member.id, item.id, count, interaction.user.id, reason
        )
        if revoked == 0:
            return await interaction.response.send_message(
                f"{member.display_name}님은 보관 중인 **{item.name}**이 없어요.", ephemeral=True
            )
        await self.bot.send_log(
            interaction.guild,
            "↩️ 사용권 회수",
            f"{interaction.user.mention} → {member.mention} **{item.name}** ×{revoked} (남은 {held}장)"
            + (f"\n사유: {reason}" if reason else ""),
            LogColor.ITEM,
        )
        msg = f"{member.mention}님의 **{item.name}** {revoked}장을 회수했어요. (남은 {held}장)"
        if revoked < count:
            msg += f"\n보관 중인 게 {revoked}장뿐이라 {revoked}장만 회수했어요."
        await interaction.response.send_message(
            msg, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @admin.command(name="사용취소", description="회원의 가장 최근 사용 1건을 취소해 사용권을 돌려줍니다.")
    @app_commands.rename(member="회원", item_id="사용권", reason="사유")
    @app_commands.describe(item_id="사용을 취소할 사용권", reason="취소 사유 (로그에 남아요)")
    @app_commands.autocomplete(item_id=ticket_autocomplete)
    async def cancel_use(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        item_id: int,
        reason: app_commands.Range[str, 1, 100] | None = None,
    ):
        item = await self._ticket(interaction, item_id)
        if item is None:
            return
        result = await self.db.cancel_last_use(
            interaction.guild_id, member.id, item.id, interaction.user.id, reason
        )
        if result is None:
            return await interaction.response.send_message(
                f"{member.display_name}님은 **{item.name}** 사용 기록이 없어요.", ephemeral=True
            )
        memo, held = result
        await self.bot.send_log(
            interaction.guild,
            "♻️ 사용 취소",
            f"{interaction.user.mention} → {member.mention} **{item.name}** 1장 돌려줌 (보유 {held}장)\n"
            f"취소한 사용: {memo or '(메모 없음)'}" + (f"\n사유: {reason}" if reason else ""),
            LogColor.ITEM,
        )
        await interaction.response.send_message(
            f"{member.mention}님의 **{item.name}** 사용을 취소하고 1장을 돌려줬어요. (보유 {held}장)\n"
            f"취소한 사용: {memo or '(메모 없음)'}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    await bot.add_cog(Inventory(bot))
