"""회원정보 DB 테스트."""
import asyncio

from db import Database
from registration import KIND_FRIEND, build_member, build_simple, parse_member_nickname


def test_save_import_and_read_members(tmp_path):
    async def go():
        db = Database(str(tmp_path / "t.db"))
        await db.connect()
        try:
            await db.save_member(1, 100, build_member("Hide on bush#KR1", "D", "MID", "TOP"), source="panel")
            m = await db.get_member(1, 100)
            assert (m.kind, m.riot_id, m.tier, m.main_line, m.sub_line, m.source) == (
                "member", "Hide on bush#KR1", "D", "MID", "TOP", "panel")
            first_registered = m.registered_at

            # 다시 등록하면 정보만 바뀌고 처음 등록 시각은 그대로
            await db.save_member(1, 100, build_member("Hide on bush#KR1", "M 250", "JG"), source="panel")
            m = await db.get_member(1, 100)
            assert (m.tier, m.main_line, m.sub_line, m.registered_at) == ("M3", "JG", None, first_registered)

            # 옮기기는 이미 있는 사람(100)을 덮어쓰지 않는다
            added = await db.import_members(1, [
                (100, parse_member_nickname("Other#KR1 I TOP")),
                (200, parse_member_nickname("Faker#KR1 C MID")),
                (300, build_simple("Faker", KIND_FRIEND)),
            ])
            assert added == 2
            assert (await db.get_member(1, 100)).tier == "M3"
            assert (await db.get_member(1, 200)).source == "migration"
            assert (await db.get_member(1, 300)).linked_name == "Faker"
            assert await db.member_ids(1) == {100, 200, 300}
            assert await db.count_members(1) == {"member": 2, "friend": 1}
            assert await db.get_member(2, 100) is None   # 다른 서버와 섞이지 않음
        finally:
            await db.close()
    asyncio.run(go())
