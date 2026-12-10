"""테스트 서버 전용 도구. .env 에 TEST_TOOLS=1 일 때만 켜진다 (롤이방에서는 0).

테스트 서버에는 회원이 거의 없어서, 가짜 참가자로 10명·20명 내전을 채워 볼 수 있게 한다.
- 가짜 참가자는 user_id 가 음수(-1 ~ -30)라 실제 디스코드 회원과 겹치지 않는다
- 패널에는 멘션 대신 '테스트01' 같은 이름으로 보이고, 멘션·DM은 보내지 않는다
"""
import discord
from discord import app_commands
from discord.ext import commands

from registration import build_member
from scrims import ScrimError
from staff import staff_only

FAKE_COUNT = 30
TIERS = ["I", "B", "S", "G", "P", "E", "D", "M 150", "GM", "C"]
LINES = [("TOP", "JG"), ("JG", ""), ("MID", "AD"), ("AD", "SUP"), ("SUP", "MID"), ("ALL", "")]


def fake_registration(n: int):
    """n번 가짜 참가자의 회원정보 (항상 같은 값)."""
    main, sub = LINES[n % len(LINES)]
    return build_member(f"테스트{n:02d}#TEST", TIERS[n % len(TIERS)], main, sub)


class TestTools(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    def scrim_cog(self):
        return self.bot.get_cog("ScrimCog")

    async def scrim_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.scrim_cog().open_scrim_autocomplete(interaction, current)

    group = app_commands.Group(name="테스트", description="테스트 서버 전용 도구", guild_only=True)

    @group.command(name="가짜참가", description="가짜 참가자를 내전에 넣습니다. (테스트 서버 전용)")
    @app_commands.rename(scrim_id="내전", count="인원")
    @app_commands.describe(scrim_id="진행 중인 내전", count="넣을 인원 (참가자가 차면 예비로 들어가요)")
    @app_commands.autocomplete(scrim_id=scrim_autocomplete)
    @staff_only()
    async def fake_join(self, interaction: discord.Interaction, scrim_id: int,
                        count: app_commands.Range[int, 1, FAKE_COUNT]):
        cog = self.scrim_cog()
        roster = await cog.store.roster(scrim_id)
        inside = set(roster.participants) | set(roster.reserves)
        added, full_now, error = 0, False, None
        for n in range(1, FAKE_COUNT + 1):
            if added >= count:
                break
            uid = -n
            if uid in inside:
                continue
            await self.db.save_member(interaction.guild_id, uid, fake_registration(n), source="panel")
            try:
                result = await cog.store.join(scrim_id, uid)
            except ScrimError as e:
                error = str(e)
                break
            added += 1
            full_now = full_now or result.became_full
        await interaction.response.send_message(
            f"🧪 가짜 참가자 {added}명을 넣었어요." + (f" ({error})" if error else ""), ephemeral=True)
        await cog.refresh_panel(scrim_id)
        if full_now:
            await cog.announce_full(scrim_id)

    @group.command(name="가짜취소", description="가짜 참가자 한 명을 참가 취소시킵니다. (테스트 서버 전용)")
    @app_commands.rename(scrim_id="내전", number="번호")
    @app_commands.describe(scrim_id="진행 중인 내전", number="패널의 참가자 번호 (1부터)")
    @app_commands.autocomplete(scrim_id=scrim_autocomplete)
    @staff_only()
    async def fake_leave(self, interaction: discord.Interaction, scrim_id: int, number: int):
        cog = self.scrim_cog()
        roster = await cog.store.roster(scrim_id)
        if not 1 <= number <= len(roster.participants):
            return await interaction.response.send_message("그 번호의 참가자가 없어요.", ephemeral=True)
        uid = roster.participants[number - 1]
        if uid > 0:
            return await interaction.response.send_message(
                "진짜 회원이에요. 가짜 참가자만 취소할 수 있어요.", ephemeral=True)
        try:
            result = await cog.store.leave(scrim_id, uid)
        except ScrimError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        text = f"🧪 참가자 {number}번(테스트{-uid:02d})을 취소했어요."
        if result.promoted is not None:
            text += " 예비 1번이 참가자로 올라갔어요."
        if result.late:
            text += " 늦은 취소라 가짜 참가자에게 경고 1회가 부여됐어요."
        await interaction.response.send_message(text, ephemeral=True)
        await cog.after_leave(scrim_id, uid, result)


async def setup(bot):
    await bot.add_cog(TestTools(bot))
