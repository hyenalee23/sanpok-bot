"""내전 모집 규칙 테스트."""
import asyncio
from datetime import datetime, timedelta

import pytest

from db import KST, Database
from scrims import ScrimError, ScrimStore, gather_deadline, parse_start_time

NOW = datetime(2026, 12, 10, 20, 0, tzinfo=KST)


def run(coro):
    return asyncio.run(coro)


async def store_at(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    return db, ScrimStore(db)


# ---- 시작 시각 입력

@pytest.mark.parametrize("text, expected", [
    ("21:30", datetime(2026, 12, 10, 21, 30, tzinfo=KST)),
    ("2130", datetime(2026, 12, 10, 21, 30, tzinfo=KST)),
    ("19:00", datetime(2026, 12, 11, 19, 0, tzinfo=KST)),     # 이미 지났으면 내일
    ("10:30", datetime(2026, 12, 10, 22, 30, tzinfo=KST)),    # 오전은 지났고 오후 10:30 은 아직 → 오늘 밤
    ("8:00", datetime(2026, 12, 11, 8, 0, tzinfo=KST)),       # 오후 8시도 지났으면 내일 아침
    ("00:30", datetime(2026, 12, 11, 0, 30, tzinfo=KST)),
    ("12/12 21:30", datetime(2026, 12, 12, 21, 30, tzinfo=KST)),
    ("1/3 20:00", datetime(2027, 1, 3, 20, 0, tzinfo=KST)),    # 12월에 1월이면 내년
])
def test_parse_start_time(text, expected):
    assert parse_start_time(text, NOW) == expected


@pytest.mark.parametrize("text", ["저녁", "25:00", "21:61", "2/30 21:00", "12/10 19:00"])
def test_parse_start_time_rejects(text):
    with pytest.raises(ScrimError):
        parse_start_time(text, NOW)


# ---- 참가 · 예비 · 취소

def test_join_fills_participants_then_reserves(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            s = await store.create(1, "정기 내전", 10, None, created_by=99)
            results = [await store.join(s.id, uid) for uid in range(1, 21)]
            assert [r.status for r in results[:10]] == ["participant"] * 10
            assert [r.position for r in results[10:]] == list(range(1, 11))
            assert [r.became_full for r in results].count(True) == 1 and results[9].became_full
            with pytest.raises(ScrimError, match="모두 꽉"):
                await store.join(s.id, 21)
            with pytest.raises(ScrimError, match="이미 참가자"):
                await store.join(s.id, 3)
            with pytest.raises(ScrimError, match="예비 2번"):
                await store.join(s.id, 12)
            roster = await store.roster(s.id)
            assert roster.participants == list(range(1, 11)) and roster.reserves == list(range(11, 21))
            assert (await store.get(s.id)).full_at is not None
        finally:
            await db.close()
    run(go())


def test_cancel_promotes_first_reserve(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            s = await store.create(1, "내전", 10, None, created_by=99)
            for uid in range(1, 13):
                await store.join(s.id, uid)
            result = await store.leave(s.id, 4)
            assert result.promoted == 11 and not result.late          # 모바시는 늦은 취소 없음
            roster = await store.roster(s.id)
            assert 4 not in roster.participants and roster.participants[-1] == 11
            assert roster.reserves == [12]
            assert (await store.leave(s.id, 12)).promoted is None      # 예비가 취소하면 승격 없음
            with pytest.raises(ScrimError, match="참가하지 않았어요"):
                await store.leave(s.id, 4)
            # 취소한 사람은 다시 참가할 수 있고, 맨 뒤로 들어간다
            assert (await store.join(s.id, 4)).status == "reserve"
        finally:
            await db.close()
    run(go())


def test_full_mention_only_once(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            s = await store.create(1, "내전", 10, None, created_by=99)
            for uid in range(1, 11):
                await store.join(s.id, uid)
            await store.leave(s.id, 1)                                 # 9명으로 줄었다가
            assert (await store.join(s.id, 1)).became_full is False    # 다시 차도 멘션은 처음 한 번만
        finally:
            await db.close()
    run(go())


def test_late_cancel_rules(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            start = NOW + timedelta(minutes=50)                        # 시작 50분 전
            s = await store.create(1, "내전", 10, start, created_by=99)
            for uid in range(1, 12):
                await store.join(s.id, uid)                            # 예비 1명
            r = await store.leave(s.id, 1, now=NOW)
            assert not r.late and r.promoted == 11                     # 예비가 있으면 경고 없음
            r = await store.leave(s.id, 2, now=NOW)
            assert r.late                                              # 예비가 없으면 늦은 취소
            r = await store.leave(s.id, 3, now=start - timedelta(hours=1, minutes=1))
            assert not r.late                                          # 1시간 1분 전은 괜찮음
            cur = await db.conn.execute("SELECT user_id FROM scrim_entries WHERE late_cancel = 1")
            assert [row[0] for row in await cur.fetchall()] == [2]
            # 늦은 취소는 경고 1회, 경고 없는 취소는 0회
            assert await db.warning_count(1, 2) == 1
            assert await db.warning_count(1, 1) == 0 and await db.warning_count(1, 3) == 0
        finally:
            await db.close()
    run(go())


def test_would_be_late_preview_saves_nothing(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            start = NOW + timedelta(minutes=30)
            s = await store.create(1, "내전", 10, start, created_by=99)
            for uid in range(1, 11):
                await store.join(s.id, uid)
            assert await store.would_be_late(s.id, 5, now=NOW) is True
            assert await store.would_be_late(s.id, 5, now=start - timedelta(hours=2)) is False
            assert await store.would_be_late(s.id, 99, now=NOW) is False      # 참가 안 한 사람
            await store.join(s.id, 11)                                        # 예비가 생기면
            assert await store.would_be_late(s.id, 5, now=NOW) is False
            assert await store.would_be_late(s.id, 11, now=NOW) is False      # 예비 본인은 경고 없음
            assert len((await store.roster(s.id)).participants) == 10         # 미리보기는 아무것도 안 바꿈
            assert await db.warning_count(1, 5) == 0
        finally:
            await db.close()
    run(go())


def test_lock_and_cancel(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            s = await store.create(1, "내전", 10, None, created_by=99)
            for uid in range(1, 10):
                await store.join(s.id, uid)
            with pytest.raises(ScrimError, match="9/10"):
                await store.lock(s.id, 99)
            await store.join(s.id, 10)
            assert (await store.lock(s.id, 99)).status == "locked"
            with pytest.raises(ScrimError, match="팀 지명이 시작"):
                await store.join(s.id, 11)
            with pytest.raises(ScrimError, match="팀 지명이 시작"):
                await store.leave(s.id, 1)
            assert [x.id for x in await store.open_scrims(1)] == [s.id]
            assert (await store.cancel(s.id, 99)).status == "cancelled"
            assert await store.open_scrims(1) == []
            with pytest.raises(ScrimError, match="취소된"):
                await store.join(s.id, 11)
        finally:
            await db.close()
    run(go())


def test_concurrent_joins_never_exceed_capacity(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            s = await store.create(1, "내전", 10, None, created_by=99)
            results = await asyncio.gather(*(store.join(s.id, uid) for uid in range(1, 31)),
                                           return_exceptions=True)
            roster = await store.roster(s.id)
            assert len(roster.participants) == 10 and len(roster.reserves) == 10
            assert sum(isinstance(r, ScrimError) for r in results) == 10
        finally:
            await db.close()
    run(go())


def test_same_person_in_two_scrims(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            a = await store.create(1, "17시 모바시", 10, None, created_by=99)
            b = await store.create(1, "21:30 정기", 20, NOW + timedelta(hours=2), created_by=99)
            await store.join(a.id, 7)
            await store.join(b.id, 7)
            assert (await store.roster(a.id)).participants == [7] == (await store.roster(b.id)).participants
        finally:
            await db.close()
    run(go())


def test_gather_deadline(tmp_path):
    async def go():
        db, store = await store_at(tmp_path)
        try:
            start = datetime(2026, 12, 12, 21, 30, tzinfo=KST)
            s = await store.create(1, "내전", 10, start, created_by=99)
            assert gather_deadline(s) == datetime(2026, 12, 12, 21, 20, tzinfo=KST)
            m = await store.create(1, "모바시", 10, None, created_by=99)
            assert gather_deadline(m) is None
            for uid in range(1, 11):
                await store.join(m.id, uid)
            m = await store.get(m.id)
            assert gather_deadline(m) == datetime.fromisoformat(m.full_at) + timedelta(minutes=10)
        finally:
            await db.close()
    run(go())


def test_forum_thread_title(tmp_path):
    from cogs.scrim import thread_title

    async def go():
        db, store = await store_at(tmp_path)
        try:
            s = await store.create(1, "정기 내전", 20, datetime(2026, 12, 12, 21, 30, tzinfo=KST), created_by=99)
            assert thread_title(s) == "정기 내전 · 12/12(토) 21:30 · 20명"
            m = await store.create(1, "번개", 10, None, created_by=99)
            assert thread_title(await store.cancel(m.id, 99)) == "[취소] 번개 · 모바시 · 10명"
        finally:
            await db.close()
    run(go())
