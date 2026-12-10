"""내전 모집 규칙과 저장 (디스코드 화면과 상관없는 부분).

- 정원 10명 / 20명, 예비는 둘 다 10명까지
- 참가자 목록이 차면 예비 맨 뒤로. 참가자가 취소하면 예비 1번이 참가자로 올라감
- 시각 지정 내전에서 시작 1시간 전부터 취소하면 늦은 취소(경고 대상). 단, 예비가 1명이라도 있으면 경고 없음
- 모바시 내전은 늦은 취소 없음
- 팀 지명이 시작되면(locked) 참가·취소 잠금
- 한 사람이 여러 내전에 동시에 참가 가능
- 참가 순서는 scrim_entries.id 순서 (먼저 누른 사람이 앞)

모든 변경은 한 트랜잭션으로 처리해서, 여러 사람이 동시에 눌러도 정원을 넘지 않는다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from db import KST, Database, now_iso, now_kst

RESERVE_LIMIT = 10
LATE_CANCEL_WINDOW = timedelta(hours=1)
GATHER_BEFORE = timedelta(minutes=10)   # 시각 지정: 10분 전까지 모이기 / 모바시: 다 모인 뒤 10분 안에

STATUS_LABELS = {"recruiting": "모집 중", "locked": "팀 편성 중", "finished": "종료", "cancelled": "취소됨"}


class ScrimError(Exception):
    """회원에게 그대로 보여 줄 안내 문구를 담은 오류."""


@dataclass
class Scrim:
    id: int
    guild_id: int
    title: str
    capacity: int
    start_mode: str
    start_at: str | None
    status: str
    channel_id: int | None
    message_id: int | None
    created_by: int
    created_at: str
    full_at: str | None
    locked_at: str | None
    closed_at: str | None
    closed_by: int | None

    @property
    def is_mobashi(self) -> bool:
        return self.start_mode == "mobashi"

    @property
    def start_dt(self) -> datetime | None:
        return datetime.fromisoformat(self.start_at) if self.start_at else None

    @property
    def is_open(self) -> bool:
        return self.status in ("recruiting", "locked")


@dataclass
class Roster:
    participants: list[int] = field(default_factory=list)   # 참가 순서대로 user_id
    reserves: list[int] = field(default_factory=list)


@dataclass
class JoinResult:
    status: str                 # participant / reserve
    position: int               # 그 목록에서 몇 번째인지 (1부터)
    became_full: bool = False   # 이번 참가로 처음 정원이 찼는지 → 멘션 안내


@dataclass
class LeaveResult:
    late: bool = False              # 늦은 취소 → 경고 1회 부여됨
    promoted: int | None = None     # 예비에서 참가자로 올라간 사람


# ------------------------------------------------------------------ 시각 입력

def parse_start_time(text: str, now: datetime | None = None) -> datetime:
    """'21:30' / '2130' / '12/12 21:30' → 한국 시각. 날짜가 없으면 오늘, 이미 지났으면 내일.

    날짜 없이 '10:30' 처럼 적었는데 오전 10:30 은 지났고 오후 10:30 은 아직이면 오늘 22:30 으로 본다.

    지난 시각이면 ScrimError.
    """
    now = now or now_kst()
    raw = (text or "").strip()
    m = re.fullmatch(r"(?:(\d{1,2})[/.-](\d{1,2})\s+)?(\d{1,2}):?(\d{2})", raw)
    if not m:
        raise ScrimError("시작 시각은 `21:30` 이나 `12/12 21:30` 처럼 적어 주세요.")
    month, day, hour, minute = m.groups()
    hour, minute = int(hour), int(minute)
    if hour > 23 or minute > 59:
        raise ScrimError(f"`{raw}` 는 없는 시각이에요.")
    try:
        if month:
            start = datetime(now.year, int(month), int(day), hour, minute, tzinfo=KST)
            if start < now - timedelta(days=1):   # 12월에 '1/3' 이라고 적으면 내년
                start = start.replace(year=now.year + 1)
        else:
            start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if start <= now and 1 <= hour <= 11:
                # '10:30' 처럼 12시간 표기로 적은 경우: 오늘 오후(22:30)가 아직 안 지났으면 그쪽으로
                evening = start + timedelta(hours=12)
                if evening > now:
                    start = evening
            if start <= now:
                start += timedelta(days=1)
    except ValueError:
        raise ScrimError(f"`{raw}` 는 없는 날짜예요.") from None
    if start <= now:
        raise ScrimError("이미 지난 시각이에요.")
    return start


def is_late_cancel(scrim: Scrim, now: datetime, reserves_waiting: int) -> bool:
    """참가자가 지금 취소하면 늦은 취소인지."""
    if scrim.is_mobashi or scrim.start_dt is None or reserves_waiting > 0:
        return False
    return now >= scrim.start_dt - LATE_CANCEL_WINDOW


def gather_deadline(scrim: Scrim) -> datetime | None:
    """언제까지 모여야 하는지. 시각 지정 = 시작 10분 전, 모바시 = 정원이 찬 시각 + 10분."""
    if scrim.is_mobashi:
        return datetime.fromisoformat(scrim.full_at) + GATHER_BEFORE if scrim.full_at else None
    return scrim.start_dt - GATHER_BEFORE if scrim.start_dt else None


# ------------------------------------------------------------------ 저장

_COLS = ("id, guild_id, title, capacity, start_mode, start_at, status, channel_id, message_id, created_by, "
         "created_at, full_at, locked_at, closed_at, closed_by")


class ScrimStore:
    def __init__(self, db: Database):
        self.db = db

    @property
    def conn(self):
        return self.db.conn

    async def create(self, guild_id: int, title: str, capacity: int, start_at: datetime | None,
                     created_by: int) -> Scrim:
        if capacity not in (10, 20):
            raise ScrimError("정원은 10명이나 20명이에요.")
        async with self.db._tx():
            cur = await self.conn.execute(
                """INSERT INTO scrims (guild_id, title, capacity, start_mode, start_at, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (guild_id, title, capacity, "scheduled" if start_at else "mobashi",
                 start_at.isoformat() if start_at else None, created_by, now_iso()),
            )
            scrim_id = cur.lastrowid
        return await self.get(scrim_id)

    async def get(self, scrim_id: int) -> Scrim | None:
        cur = await self.conn.execute(f"SELECT {_COLS} FROM scrims WHERE id = ?", (scrim_id,))
        row = await cur.fetchone()
        return Scrim(**dict(row)) if row else None

    async def open_scrims(self, guild_id: int) -> list[Scrim]:
        cur = await self.conn.execute(
            f"SELECT {_COLS} FROM scrims WHERE guild_id = ? AND status IN ('recruiting', 'locked') ORDER BY id",
            (guild_id,),
        )
        return [Scrim(**dict(r)) for r in await cur.fetchall()]

    async def past_scrims(self, guild_id: int, offset: int = 0, limit: int = 10) -> tuple[list[Scrim], int]:
        """끝났거나 취소된 내전 (최근 것부터)과 전체 개수."""
        cur = await self.conn.execute(
            f"""SELECT {_COLS} FROM scrims WHERE guild_id = ? AND status IN ('finished', 'cancelled')
                ORDER BY COALESCE(start_at, created_at) DESC, id DESC LIMIT ? OFFSET ?""",
            (guild_id, limit, offset),
        )
        rows = [Scrim(**dict(r)) for r in await cur.fetchall()]
        cur = await self.conn.execute(
            "SELECT COUNT(*) FROM scrims WHERE guild_id = ? AND status IN ('finished', 'cancelled')", (guild_id,)
        )
        return rows, (await cur.fetchone())[0]

    async def set_message(self, scrim_id: int, channel_id: int, message_id: int) -> None:
        async with self.db._tx():
            await self.conn.execute("UPDATE scrims SET channel_id = ?, message_id = ? WHERE id = ?",
                                    (channel_id, message_id, scrim_id))

    async def _roster(self, scrim_id: int) -> Roster:
        cur = await self.conn.execute(
            """SELECT user_id, status FROM scrim_entries
               WHERE scrim_id = ? AND status IN ('participant', 'reserve') ORDER BY id""",
            (scrim_id,),
        )
        roster = Roster()
        for r in await cur.fetchall():
            (roster.participants if r["status"] == "participant" else roster.reserves).append(r["user_id"])
        return roster

    async def roster(self, scrim_id: int) -> Roster:
        return await self._roster(scrim_id)

    async def _require(self, scrim_id: int, *, recruiting: bool = True) -> Scrim:
        scrim = await self.get(scrim_id)
        if scrim is None:
            raise ScrimError("없는 내전이에요.")
        if scrim.status == "finished":
            raise ScrimError("이미 끝난 내전이에요.")
        if scrim.status == "cancelled":
            raise ScrimError("취소된 내전이에요.")
        if recruiting and scrim.status == "locked":
            raise ScrimError("팀 지명이 시작돼서 참가·취소할 수 없어요. 운영진에게 말해 주세요.")
        return scrim

    async def join(self, scrim_id: int, user_id: int) -> JoinResult:
        async with self.db._tx():
            scrim = await self._require(scrim_id)
            roster = await self._roster(scrim_id)
            if user_id in roster.participants:
                raise ScrimError("이미 참가자 목록에 있어요.")
            if user_id in roster.reserves:
                raise ScrimError(f"이미 예비 {roster.reserves.index(user_id) + 1}번이에요.")
            if len(roster.participants) < scrim.capacity:
                status, position = "participant", len(roster.participants) + 1
            elif len(roster.reserves) < RESERVE_LIMIT:
                status, position = "reserve", len(roster.reserves) + 1
            else:
                raise ScrimError("참가자와 예비가 모두 꽉 찼어요.")
            await self.conn.execute(
                "INSERT INTO scrim_entries (scrim_id, user_id, status, joined_at) VALUES (?, ?, ?, ?)",
                (scrim_id, user_id, status, now_iso()),
            )
            became_full = status == "participant" and position == scrim.capacity and scrim.full_at is None
            if became_full:
                await self.conn.execute("UPDATE scrims SET full_at = ? WHERE id = ?", (now_iso(), scrim_id))
        return JoinResult(status, position, became_full)

    async def would_be_late(self, scrim_id: int, user_id: int, now: datetime | None = None) -> bool:
        """지금 취소하면 늦은 취소(경고)인지 미리 본다. 확인 창을 띄울지 정할 때 쓴다 (저장 안 함)."""
        scrim = await self._require(scrim_id)
        roster = await self._roster(scrim_id)
        return user_id in roster.participants and is_late_cancel(scrim, now or now_kst(), len(roster.reserves))

    async def leave(self, scrim_id: int, user_id: int, now: datetime | None = None) -> LeaveResult:
        """참가 취소. 늦은 취소면 같은 트랜잭션에서 경고 +1 을 남긴다."""
        now = now or now_kst()
        async with self.db._tx():
            scrim = await self._require(scrim_id)
            roster = await self._roster(scrim_id)
            if user_id in roster.reserves:
                await self._close_entry(scrim_id, user_id, "cancelled", now)
                return LeaveResult()
            if user_id not in roster.participants:
                raise ScrimError("이 내전에 참가하지 않았어요.")
            late = is_late_cancel(scrim, now, len(roster.reserves))
            await self._close_entry(scrim_id, user_id, "cancelled", now, late=late)
            if late:
                await self.conn.execute(
                    """INSERT INTO warnings (guild_id, user_id, delta, reason, scrim_id, memo, created_at)
                       VALUES (?, ?, 1, 'late_cancel', ?, ?, ?)""",
                    (scrim.guild_id, user_id, scrim_id, f"{scrim.title} 시작 1시간 안 취소", now.isoformat()),
                )
            promoted = None
            if roster.reserves:
                promoted = roster.reserves[0]
                await self.conn.execute(
                    """UPDATE scrim_entries SET status = 'participant', promoted_at = ?
                       WHERE scrim_id = ? AND user_id = ? AND status = 'reserve'""",
                    (now.isoformat(), scrim_id, promoted),
                )
        return LeaveResult(late, promoted)

    async def _close_entry(self, scrim_id, user_id, status, now, late=False, actor_id=None):
        await self.conn.execute(
            """UPDATE scrim_entries SET status = ?, left_at = ?, late_cancel = ?, actor_id = ?
               WHERE scrim_id = ? AND user_id = ? AND status IN ('participant', 'reserve')""",
            (status, now.isoformat(), int(late), actor_id, scrim_id, user_id),
        )

    async def lock(self, scrim_id: int, actor_id: int) -> Scrim:
        """팀 지명 시작: 참가·취소 잠금. 참가자가 정원만큼 있어야 한다."""
        async with self.db._tx():
            scrim = await self._require(scrim_id)
            roster = await self._roster(scrim_id)
            if len(roster.participants) < scrim.capacity:
                raise ScrimError(f"참가자가 {len(roster.participants)}/{scrim.capacity}명이라 아직 마감할 수 없어요.")
            await self.conn.execute("UPDATE scrims SET status = 'locked', locked_at = ? WHERE id = ?",
                                    (now_iso(), scrim_id))
        return await self.get(scrim_id)

    async def cancel(self, scrim_id: int, actor_id: int) -> Scrim:
        """운영진이 내전을 취소. 참가자에게 경고 없음."""
        async with self.db._tx():
            await self._require(scrim_id, recruiting=False)
            await self.conn.execute(
                "UPDATE scrims SET status = 'cancelled', closed_at = ?, closed_by = ? WHERE id = ?",
                (now_iso(), actor_id, scrim_id),
            )
        return await self.get(scrim_id)
