"""포인트 장부 DB (SQLite).

- accounts : 회원별 포인트 계정 (잔액, 음성 누적 분)
- ledger   : 포인트 내역(원장). 모든 증감은 여기에 한 줄씩 남는다.
- shop_items : 상점 상품 (role = 역할 지급, inventory = 인벤토리에 보관하는 사용권)
- inventory  : 회원이 보관 중인 사용권 (1장 = 1줄)
"""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import aiosqlite

KST = ZoneInfo("Asia/Seoul")

SHOP_ITEMS_TABLE = """CREATE TABLE shop_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    role_id     INTEGER,                    -- 역할 상품의 역할. 사용권(inventory)은 NULL
    name        TEXT    NOT NULL,
    price       INTEGER NOT NULL CHECK (price > 0),
    description TEXT,
    duration_days INTEGER,            -- 기간제 상품(예: VIP 30일). NULL 이면 영구
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT    NOT NULL,
    kind        TEXT    NOT NULL DEFAULT 'role' CHECK (kind IN ('role', 'inventory')),
    UNIQUE (guild_id, role_id)
);"""

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS accounts (
    guild_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    balance       INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    voice_progress INTEGER NOT NULL DEFAULT 0,   -- 음챗 누적 (1분 = 100, 보너스 배율 반영)
    created_at    TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS ledger (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    amount        INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    reason        TEXT    NOT NULL,   -- voice / shop / refund / admin_grant / admin_revoke ...
    memo          TEXT,
    source_id     TEXT,               -- 중복 지급 방지용 (예: 나중에 윰미봇 결과 메시지 ID)
    actor_id      INTEGER,            -- 관리자 지급·회수를 한 사람
    created_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user
    ON ledger (guild_id, user_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_source
    ON ledger (guild_id, user_id, reason, source_id) WHERE source_id IS NOT NULL;

-- 상품 종류: role = 사면 역할 지급(즉시사용형), inventory = 사면 인벤토리에 보관(사용권)
CREATE TABLE IF NOT EXISTS shop_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    role_id     INTEGER,                    -- 역할 상품의 역할. 사용권(inventory)은 NULL
    name        TEXT    NOT NULL,
    price       INTEGER NOT NULL CHECK (price > 0),
    description TEXT,
    duration_days INTEGER,            -- 기간제 상품(예: VIP 30일). NULL 이면 영구
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT    NOT NULL,
    kind        TEXT    NOT NULL DEFAULT 'role' CHECK (kind IN ('role', 'inventory')),
    UNIQUE (guild_id, role_id)
);

-- 인벤토리: 사용권 1장 = 1줄. 개수만 저장하지 않아서 누가 언제 얻고 어디에 썼는지 남는다
CREATE TABLE IF NOT EXISTS inventory (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    item_id     INTEGER NOT NULL,            -- shop_items.id (사용권)
    status      TEXT    NOT NULL DEFAULT 'held'
                CHECK (status IN ('held', 'used', 'revoked')),   -- 보유 / 사용 / 회수
    source      TEXT    NOT NULL CHECK (source IN ('purchase', 'admin')),  -- 구매 / 관리자 지급
    actor_id    INTEGER,                     -- 지급·회수·사용취소한 관리자
    note        TEXT,                        -- 지급·회수 사유
    acquired_at TEXT    NOT NULL,
    used_at     TEXT,
    memo        TEXT                         -- 사용 메모 (예: 12월 12일 내전에서 내 챔피언(아리) 밴에서 보호)
);
CREATE INDEX IF NOT EXISTS idx_inventory_user
    ON inventory (guild_id, user_id, status, item_id);

-- 상점에서 산 기간제 역할 (만료되면 봇이 회수)
CREATE TABLE IF NOT EXISTS role_grants (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    role_id    INTEGER NOT NULL,
    expires_at TEXT    NOT NULL,
    notified   INTEGER NOT NULL DEFAULT 0,   -- 만료 임박 알림을 보냈는지
    PRIMARY KEY (guild_id, user_id, role_id)
);

-- 상점 채널에 올린 상점 패널 메시지 (서버당 1개)
CREATE TABLE IF NOT EXISTS shop_panels (
    guild_id   INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL
);

-- 랭킹 채널에 올린 랭킹 패널 메시지 (서버당 1개, 자동 갱신)
CREATE TABLE IF NOT EXISTS ranking_panels (
    guild_id   INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL
);
"""

# 번호가 붙은 DB 변경 목록. 내전 기능부터 새 표·칸은 여기 맨 뒤에 하나씩 추가한다.
# - 한 항목 = SQL 문장 묶음(tuple). 순서대로 1번, 2번 … 이고, 이미 적용한 번호는 DB에 기록돼서 다시 실행되지 않는다
# - 이미 들어간 항목은 절대 고치거나 지우지 않는다 (운영 중인 DB와 어긋남). 바꿀 게 있으면 새 항목을 추가
# - 적용 전에 DB 파일을 '<DB 파일>.before-v<번호>.bak' 으로 자동 백업한다
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # 1. 회원정보 (회원등록 이전). 회원 1명 = 1줄
    (
        """CREATE TABLE members (
            guild_id      INTEGER NOT NULL,
            user_id       INTEGER NOT NULL,
            kind          TEXT    NOT NULL CHECK (kind IN ('member', 'friend', 'alt')),  -- 회원 / 지인 / 부계정
            riot_name     TEXT,             -- Riot ID 닉네임 부분 (회원만). 예: Hide on bush
            riot_tag      TEXT,             -- Riot ID 태그 부분 (회원만). 예: KR1
            tier          TEXT,             -- I B S G P E D / M1 M2 … / GM / C (회원만)
            main_line     TEXT,             -- TOP JG MID AD SUP ALL (회원만)
            sub_line      TEXT,             -- 부라인. 없으면 NULL
            linked_name   TEXT,             -- 지인: 소개해준 회원 이름 / 부계정: 본계정 이름
            nickname      TEXT    NOT NULL, -- 등록할 때 만든 서버 닉네임
            source        TEXT    NOT NULL CHECK (source IN ('panel', 'migration')),  -- 등록 패널 / 기존 닉네임 옮김
            registered_at TEXT    NOT NULL,
            updated_at    TEXT    NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )""",
    ),
    # 2. 내전 + 참가 명단 (디스코드 내전 모집)
    (
        """CREATE TABLE scrims (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id     INTEGER NOT NULL,
            title        TEXT    NOT NULL,
            capacity     INTEGER NOT NULL CHECK (capacity IN (10, 20)),       -- 정원
            start_mode   TEXT    NOT NULL CHECK (start_mode IN ('mobashi', 'scheduled')),  -- 모바시 / 시각 지정
            start_at     TEXT,             -- 시각 지정 내전의 시작 시각 (모바시는 NULL)
            status       TEXT    NOT NULL DEFAULT 'recruiting'
                         CHECK (status IN ('recruiting', 'locked', 'finished', 'cancelled')),
                         -- 모집 중 / 팀 지명 시작(참가·취소 잠금) / 종료 / 운영진 취소
            channel_id   INTEGER,          -- 모집 패널 위치
            message_id   INTEGER,
            created_by   INTEGER NOT NULL,
            created_at   TEXT    NOT NULL,
            full_at      TEXT,             -- 처음 정원이 찬 시각 (모바시 집합 시각 계산, 멘션은 한 번만)
            locked_at    TEXT,
            closed_at    TEXT,             -- 종료·취소 시각
            closed_by    INTEGER
        )""",
        "CREATE INDEX idx_scrims_status ON scrims (guild_id, status)",
        """CREATE TABLE scrim_entries (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            scrim_id     INTEGER NOT NULL REFERENCES scrims (id),
            user_id      INTEGER NOT NULL,   -- 음수 = 테스트용 가짜 참가자
            status       TEXT    NOT NULL
                         CHECK (status IN ('participant', 'reserve', 'cancelled', 'removed')),
                         -- 참가자 / 예비 / 본인 취소 / 운영진 교체로 제외
            joined_at    TEXT    NOT NULL,
            left_at      TEXT,
            late_cancel  INTEGER NOT NULL DEFAULT 0,   -- 늦은 취소(경고 대상)였는지
            promoted_at  TEXT,                         -- 예비에서 참가자로 올라간 시각
            actor_id     INTEGER                       -- 운영진이 처리했으면 그 사람
        )""",
        "CREATE INDEX idx_entries_scrim ON scrim_entries (scrim_id, status, id)",
        # 한 내전에 같은 사람이 참가자·예비로 두 번 들어갈 수 없음 (취소 후 다시 참가는 가능)
        """CREATE UNIQUE INDEX idx_entries_active ON scrim_entries (scrim_id, user_id)
           WHERE status IN ('participant', 'reserve')""",
    ),
    # 3. 경고 내역. 경고 1번 = 1줄, 지금 경고 수 = delta 합계 (지우지 않아서 언제 왜 바뀌었는지 남음)
    (
        """CREATE TABLE warnings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            delta      INTEGER NOT NULL CHECK (delta != 0),   -- +1 경고, -1 차감 (초기화·이전은 여러 개)
            reason     TEXT    NOT NULL
                       CHECK (reason IN ('late_cancel', 'manual', 'coupon', 'clear', 'migrated', 'rejoin_reset')),
                       -- 늦은 취소 / 운영진 경고 / 경고차감권 / 운영진 해제 / 모스봇에서 옮김 / 추방 후 재입장 초기화
            scrim_id   INTEGER,          -- 늦은 취소면 그 내전
            memo       TEXT,
            actor_id   INTEGER,          -- 운영진이 처리했으면 그 사람
            created_at TEXT    NOT NULL
        )""",
        "CREATE INDEX idx_warnings_user ON warnings (guild_id, user_id)",
    ),
)


class DatabaseTooNew(Exception):
    """DB가 이 프로그램보다 새 버전일 때 (예: 새 버전을 돌렸다가 예전 코드로 되돌린 경우)."""


def now_kst() -> datetime:
    return datetime.now(KST).replace(microsecond=0)


def now_iso() -> str:
    return now_kst().isoformat()


def today_start_iso() -> str:
    return datetime.combine(now_kst().date(), time.min, tzinfo=KST).isoformat()


class InsufficientBalance(Exception):
    def __init__(self, balance: int):
        super().__init__(f"잔액 부족 (현재 {balance})")
        self.balance = balance


class DuplicateSource(Exception):
    """같은 출처(source_id)로 이미 지급된 경우."""


@dataclass
class Account:
    guild_id: int
    user_id: int
    balance: int
    voice_progress: int   # 1분 = 100
    created_at: str


@dataclass
class LedgerEntry:
    id: int
    amount: int
    balance_after: int
    reason: str
    memo: str | None
    actor_id: int | None
    created_at: str


@dataclass
class ShopItem:
    id: int
    guild_id: int
    role_id: int
    name: str
    price: int
    description: str | None
    duration_days: int | None
    active: bool
    kind: str = "role"   # role(역할 지급) / inventory(인벤토리 보관 사용권)

    @property
    def is_inventory(self) -> bool:
        return self.kind == "inventory"


@dataclass
class InventoryUse:
    item_id: int
    item_name: str
    used_at: str
    memo: str | None


@dataclass
class Member:
    guild_id: int
    user_id: int
    kind: str              # member / friend / alt
    riot_name: str | None
    riot_tag: str | None
    tier: str | None
    main_line: str | None
    sub_line: str | None
    linked_name: str | None
    nickname: str
    source: str            # panel / migration
    registered_at: str
    updated_at: str

    @property
    def riot_id(self) -> str | None:
        return f"{self.riot_name}#{self.riot_tag}" if self.riot_name and self.riot_tag else None


@dataclass
class RoleGrant:
    guild_id: int
    user_id: int
    role_id: int
    expires_at: str
    notified: bool


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        # isolation_level=None: 트랜잭션을 직접 BEGIN/COMMIT 으로 관리
        self.conn = await aiosqlite.connect(self.path, isolation_level=None)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        await self._migrate()
        await self.apply_migrations()

    async def schema_version(self) -> int:
        cur = await self.conn.execute("PRAGMA user_version")
        return (await cur.fetchone())[0]

    async def apply_migrations(self, migrations: tuple[tuple[str, ...], ...] | None = None) -> int:
        """아직 적용하지 않은 번호의 DB 변경을 차례로 적용한다. 적용한 개수를 돌려준다.

        각 번호는 한 트랜잭션으로 실행돼서, 중간에 실패하면 그 번호는 통째로 취소된다.
        """
        migrations = MIGRATIONS if migrations is None else migrations
        current = await self.schema_version()
        if current > len(migrations):
            raise DatabaseTooNew(
                f"DB 버전({current})이 이 프로그램이 아는 버전({len(migrations)})보다 높아요. "
                "최신 코드로 실행하거나, 백업 파일로 되돌려 주세요."
            )
        pending = range(current, len(migrations))
        if pending and self.path != ":memory:":
            await self._backup(f"{self.path}.before-v{current + 1}.bak")
        for index in pending:
            async with self._tx():
                for statement in migrations[index]:
                    await self.conn.execute(statement)
                # PRAGMA 는 ? 자리표시를 못 써서 숫자를 직접 넣는다 (정수만 들어감)
                await self.conn.execute(f"PRAGMA user_version = {int(index + 1)}")
        return len(pending)

    async def _backup(self, target_path: str) -> None:
        """지금 DB를 파일 하나로 복사한다 (봇이 켜져 있어도 안전한 SQLite 백업 기능 사용)."""
        async with aiosqlite.connect(target_path) as target:
            await self.conn.backup(target)

    async def _migrate(self) -> None:
        cur = await self.conn.execute("PRAGMA table_info(accounts)")
        acc_cols = {r["name"] for r in await cur.fetchall()}
        if "voice_progress" not in acc_cols:
            await self.conn.execute(
                "ALTER TABLE accounts ADD COLUMN voice_progress INTEGER NOT NULL DEFAULT 0"
            )
            if "voice_minutes" in acc_cols:
                await self.conn.execute("UPDATE accounts SET voice_progress = voice_minutes * 100")
        cur = await self.conn.execute("PRAGMA table_info(shop_items)")
        cols = {r["name"] for r in await cur.fetchall()}
        if "duration_days" not in cols:
            await self.conn.execute("ALTER TABLE shop_items ADD COLUMN duration_days INTEGER")
            cols.add("duration_days")
        if "kind" not in cols:
            await self._rebuild_shop_items()

    async def _rebuild_shop_items(self) -> None:
        """상품 종류(kind)를 넣고 role_id 를 비울 수 있게 shop_items 를 다시 만든다.

        SQLite 는 NOT NULL 을 ALTER 로 풀 수 없어서 새 테이블로 옮긴다.
        상품 번호(id)를 그대로 옮겨서 이미 올린 상점 패널의 구매 버튼이 계속 동작한다.
        """
        new_table = SHOP_ITEMS_TABLE.replace("shop_items (", "shop_items_new (", 1)
        async with self._tx():
            await self.conn.execute(new_table)
            await self.conn.execute(
                """INSERT INTO shop_items_new
                       (id, guild_id, role_id, name, price, description, duration_days, active, created_at, kind)
                   SELECT id, guild_id, role_id, name, price, description, duration_days, active, created_at, 'role'
                   FROM shop_items"""
            )
            await self.conn.execute("DROP TABLE shop_items")
            await self.conn.execute("ALTER TABLE shop_items_new RENAME TO shop_items")

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None

    @asynccontextmanager
    async def _tx(self):
        """쓰기 트랜잭션. 한 번에 하나만 실행되도록 잠금."""
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                await self.conn.execute("ROLLBACK")
                raise
            else:
                await self.conn.execute("COMMIT")

    # ------------------------------------------------------------------ 계정

    async def _ensure(self, guild_id: int, user_id: int) -> bool:
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO accounts (guild_id, user_id, created_at) VALUES (?, ?, ?)",
            (guild_id, user_id, now_iso()),
        )
        return cur.rowcount == 1

    async def ensure_account(self, guild_id: int, user_id: int) -> bool:
        """계정이 없으면 만든다. 새로 만들었으면 True."""
        async with self._tx():
            return await self._ensure(guild_id, user_id)

    async def ensure_accounts(self, guild_id: int, user_ids: list[int]) -> int:
        """여러 명의 계정을 한 번에 만든다. 새로 만든 수를 돌려준다."""
        created = 0
        async with self._tx():
            for uid in user_ids:
                created += await self._ensure(guild_id, uid)
        return created

    async def get_account(self, guild_id: int, user_id: int) -> Account:
        await self.ensure_account(guild_id, user_id)
        cur = await self.conn.execute(
            """SELECT guild_id, user_id, balance, voice_progress, created_at
               FROM accounts WHERE guild_id = ? AND user_id = ?""",
            (guild_id, user_id),
        )
        row = await cur.fetchone()
        return Account(**dict(row))

    # ------------------------------------------------------------------ 포인트 증감

    async def _balance(self, guild_id: int, user_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT balance FROM accounts WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        row = await cur.fetchone()
        return row["balance"]

    async def _apply(self, guild_id, user_id, amount, reason, memo, source_id, actor_id) -> int:
        """트랜잭션 안에서 호출. 잔액 변경 + 내역 기록."""
        await self._ensure(guild_id, user_id)
        balance = await self._balance(guild_id, user_id)
        new_balance = balance + amount
        if new_balance < 0:
            raise InsufficientBalance(balance)
        await self.conn.execute(
            "UPDATE accounts SET balance = ? WHERE guild_id = ? AND user_id = ?",
            (new_balance, guild_id, user_id),
        )
        await self.conn.execute(
            """INSERT INTO ledger
               (guild_id, user_id, amount, balance_after, reason, memo, source_id, actor_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (guild_id, user_id, amount, new_balance, reason, memo, source_id, actor_id, now_iso()),
        )
        return new_balance

    async def change_balance(
        self,
        guild_id: int,
        user_id: int,
        amount: int,
        reason: str,
        *,
        memo: str | None = None,
        source_id: str | None = None,
        actor_id: int | None = None,
    ) -> int:
        """포인트를 더하거나(+) 뺀다(-). 바뀐 잔액을 돌려준다.

        잔액이 모자라면 InsufficientBalance, 같은 source_id 로 이미 지급했으면 DuplicateSource.
        """
        try:
            async with self._tx():
                return await self._apply(guild_id, user_id, amount, reason, memo, source_id, actor_id)
        except sqlite3.IntegrityError as e:
            raise DuplicateSource() from e

    async def history(self, guild_id: int, user_id: int, limit: int = 10) -> list[LedgerEntry]:
        cur = await self.conn.execute(
            """SELECT id, amount, balance_after, reason, memo, actor_id, created_at
               FROM ledger WHERE guild_id = ? AND user_id = ?
               ORDER BY id DESC LIMIT ?""",
            (guild_id, user_id, limit),
        )
        return [LedgerEntry(**dict(r)) for r in await cur.fetchall()]

    # ------------------------------------------------------------------ 음성채팅 적립

    async def _earned_today(self, guild_id: int, user_id: int, reason: str) -> int:
        cur = await self.conn.execute(
            """SELECT COALESCE(SUM(amount), 0) AS total FROM ledger
               WHERE guild_id = ? AND user_id = ? AND reason = ? AND created_at >= ?""",
            (guild_id, user_id, reason, today_start_iso()),
        )
        return (await cur.fetchone())["total"]

    async def tick_voice(
        self,
        guild_id: int,
        members: list[tuple[int, float, str | None]],
        *,
        interval: int,
        points: int,
        daily_cap: int = 0,
    ) -> dict[int, int]:
        """음성채널에 있는 회원들의 누적을 1분어치 올린다.

        members: [(user_id, 보너스 배율, 보너스 이름)] — 배율 2.0 이면 1분에 2분어치가 쌓인다.
        누적이 interval 분에 닿을 때마다 points 만큼 지급하고 누적에서 interval 분을 뺀다.
        daily_cap > 0 이면 하루 음성 포인트 상한을 넘지 않게 지급한다.
        돌려주는 값: {user_id: 이번에 지급한 포인트}
        """
        granted: dict[int, int] = {}
        if not members:
            return granted
        threshold = interval * 100
        async with self._tx():
            for uid, mult, label in members:
                await self._ensure(guild_id, uid)
                await self.conn.execute(
                    "UPDATE accounts SET voice_progress = voice_progress + ? WHERE guild_id = ? AND user_id = ?",
                    (max(0, round(mult * 100)), guild_id, uid),
                )
                cur = await self.conn.execute(
                    "SELECT voice_progress FROM accounts WHERE guild_id = ? AND user_id = ?",
                    (guild_id, uid),
                )
                times = (await cur.fetchone())["voice_progress"] // threshold
                if times <= 0:
                    continue
                await self.conn.execute(
                    "UPDATE accounts SET voice_progress = voice_progress - ? WHERE guild_id = ? AND user_id = ?",
                    (times * threshold, guild_id, uid),
                )
                amount = points * times
                if daily_cap > 0:
                    earned = await self._earned_today(guild_id, uid, "voice")
                    amount = max(0, min(amount, daily_cap - earned))
                if amount <= 0:
                    continue
                memo = f"음성채팅 {interval}분" + (f" ({label} ×{mult:g})" if label else "")
                await self._apply(guild_id, uid, amount, "voice", memo, None, None)
                granted[uid] = amount
        return granted

    # ------------------------------------------------------------------ 상점

    @staticmethod
    def _item(row) -> ShopItem:
        d = dict(row)
        d.pop("created_at", None)
        d["active"] = bool(d["active"])
        return ShopItem(**d)

    async def upsert_item(
        self,
        guild_id: int,
        role_id: int,
        name: str,
        price: int,
        description: str | None,
        duration_days: int | None = None,
    ) -> tuple[ShopItem, bool]:
        """역할 상품을 등록한다. 이미 있던 역할이면 이름·가격·설명을 고치고 다시 판매한다.

        돌려주는 값: (상품, 새로 등록했는지)
        """
        async with self._tx():
            cur = await self.conn.execute(
                "SELECT id FROM shop_items WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
            )
            existed = await cur.fetchone() is not None
            await self.conn.execute(
                """INSERT INTO shop_items
                       (guild_id, role_id, name, price, description, duration_days, active, created_at, kind)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'role')
                   ON CONFLICT (guild_id, role_id) DO UPDATE SET
                       name = excluded.name, price = excluded.price,
                       description = excluded.description,
                       duration_days = excluded.duration_days, active = 1""",
                (guild_id, role_id, name, price, description, duration_days, now_iso()),
            )
            cur = await self.conn.execute(
                "SELECT * FROM shop_items WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
            )
            item = self._item(await cur.fetchone())
        return item, not existed

    async def deactivate_item(self, guild_id: int, item_id: int) -> ShopItem | None:
        async with self._tx():
            cur = await self.conn.execute(
                "UPDATE shop_items SET active = 0 WHERE guild_id = ? AND id = ? AND active = 1",
                (guild_id, item_id),
            )
            if cur.rowcount == 0:
                return None
        return await self.get_item(guild_id, item_id, active_only=False)

    async def list_items(self, guild_id: int) -> list[ShopItem]:
        cur = await self.conn.execute(
            "SELECT * FROM shop_items WHERE guild_id = ? AND active = 1 ORDER BY price, id",
            (guild_id,),
        )
        return [self._item(r) for r in await cur.fetchall()]

    async def get_item(self, guild_id: int, item_id: int, *, active_only: bool = True) -> ShopItem | None:
        sql = "SELECT * FROM shop_items WHERE guild_id = ? AND id = ?"
        if active_only:
            sql += " AND active = 1"
        cur = await self.conn.execute(sql, (guild_id, item_id))
        row = await cur.fetchone()
        return self._item(row) if row else None

    # ------------------------------------------------------------------ 사용권 · 인벤토리

    async def upsert_inventory_item(
        self, guild_id: int, name: str, price: int, description: str | None
    ) -> tuple[ShopItem, bool]:
        """사용권(인벤토리 보관형) 상품을 등록한다. 같은 이름이 있으면 가격·설명을 고치고 다시 판매한다.

        돌려주는 값: (상품, 새로 등록했는지)
        """
        async with self._tx():
            cur = await self.conn.execute(
                """SELECT id FROM shop_items
                   WHERE guild_id = ? AND kind = 'inventory' AND name = ?
                   ORDER BY id LIMIT 1""",
                (guild_id, name),
            )
            row = await cur.fetchone()
            if row:
                item_id = row["id"]
                await self.conn.execute(
                    "UPDATE shop_items SET price = ?, description = ?, active = 1 WHERE id = ?",
                    (price, description, item_id),
                )
            else:
                cur = await self.conn.execute(
                    """INSERT INTO shop_items
                           (guild_id, role_id, name, price, description, duration_days, active, created_at, kind)
                       VALUES (?, NULL, ?, ?, ?, NULL, 1, ?, 'inventory')""",
                    (guild_id, name, price, description, now_iso()),
                )
                item_id = cur.lastrowid
            cur = await self.conn.execute("SELECT * FROM shop_items WHERE id = ?", (item_id,))
            item = self._item(await cur.fetchone())
        return item, row is None

    async def inventory_items(self, guild_id: int, *, include_inactive: bool = True) -> list[ShopItem]:
        """사용권 상품 목록 (관리자 자동완성용). 판매 중지한 것도 기본으로 포함."""
        sql = "SELECT * FROM shop_items WHERE guild_id = ? AND kind = 'inventory'"
        if not include_inactive:
            sql += " AND active = 1"
        cur = await self.conn.execute(sql + " ORDER BY active DESC, name", (guild_id,))
        return [self._item(r) for r in await cur.fetchall()]

    async def _held_count(self, guild_id: int, user_id: int, item_id: int) -> int:
        cur = await self.conn.execute(
            """SELECT COUNT(*) AS n FROM inventory
               WHERE guild_id = ? AND user_id = ? AND item_id = ? AND status = 'held'""",
            (guild_id, user_id, item_id),
        )
        return (await cur.fetchone())["n"]

    async def held_count(self, guild_id: int, user_id: int, item_id: int) -> int:
        return await self._held_count(guild_id, user_id, item_id)

    async def held_items(self, guild_id: int, user_id: int) -> list[tuple[ShopItem, int]]:
        """회원이 보관 중인 사용권과 장수. 판매 중지한 상품도 그대로 보여준다."""
        cur = await self.conn.execute(
            """SELECT s.*, COUNT(i.id) AS held
               FROM inventory i JOIN shop_items s ON s.id = i.item_id
               WHERE i.guild_id = ? AND i.user_id = ? AND i.status = 'held'
               GROUP BY s.id ORDER BY s.name, s.id""",
            (guild_id, user_id),
        )
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            held = d.pop("held")
            out.append((self._item(d), held))
        return out

    async def purchase_inventory(
        self, guild_id: int, user_id: int, item: ShopItem
    ) -> tuple[int, int]:
        """사용권 구매: 포인트 차감과 인벤토리 추가를 한 트랜잭션으로 처리한다.

        둘 중 하나라도 실패하면 둘 다 취소된다. 돌려주는 값: (바뀐 잔액, 보유 장수)
        잔액이 모자라면 InsufficientBalance.
        """
        async with self._tx():
            balance = await self._apply(
                guild_id, user_id, -item.price, "shop", f"{item.name} 구매", None, None
            )
            await self.conn.execute(
                """INSERT INTO inventory (guild_id, user_id, item_id, status, source, acquired_at)
                   VALUES (?, ?, ?, 'held', 'purchase', ?)""",
                (guild_id, user_id, item.id, now_iso()),
            )
            held = await self._held_count(guild_id, user_id, item.id)
        return balance, held

    async def grant_items(
        self, guild_id: int, user_id: int, item_id: int, count: int, actor_id: int, note: str | None
    ) -> int:
        """관리자 지급. 포인트는 건드리지 않는다. 돌려주는 값: 보유 장수"""
        now = now_iso()
        async with self._tx():
            await self.conn.executemany(
                """INSERT INTO inventory
                       (guild_id, user_id, item_id, status, source, actor_id, note, acquired_at)
                   VALUES (?, ?, ?, 'held', 'admin', ?, ?, ?)""",
                [(guild_id, user_id, item_id, actor_id, note, now)] * count,
            )
            return await self._held_count(guild_id, user_id, item_id)

    async def revoke_items(
        self, guild_id: int, user_id: int, item_id: int, count: int, actor_id: int, note: str | None
    ) -> tuple[int, int]:
        """관리자 회수. 가장 최근에 받은 것부터 회수하고 포인트는 돌려주지 않는다.

        돌려주는 값: (실제로 회수한 장수, 남은 장수)
        """
        async with self._tx():
            cur = await self.conn.execute(
                """SELECT id FROM inventory
                   WHERE guild_id = ? AND user_id = ? AND item_id = ? AND status = 'held'
                   ORDER BY id DESC LIMIT ?""",
                (guild_id, user_id, item_id, count),
            )
            ids = [r["id"] for r in await cur.fetchall()]
            for row_id in ids:
                await self.conn.execute(
                    """UPDATE inventory SET status = 'revoked', used_at = ?, actor_id = ?, note = ?
                       WHERE id = ?""",
                    (now_iso(), actor_id, note, row_id),
                )
            return len(ids), await self._held_count(guild_id, user_id, item_id)

    async def use_item(
        self, guild_id: int, user_id: int, item_id: int, memo: str
    ) -> int | None:
        """사용권 1장 사용. 가장 오래된 것부터 쓴다.

        돌려주는 값: 남은 장수. 보유한 게 없으면 None.
        """
        async with self._tx():
            cur = await self.conn.execute(
                """SELECT id FROM inventory
                   WHERE guild_id = ? AND user_id = ? AND item_id = ? AND status = 'held'
                   ORDER BY id LIMIT 1""",
                (guild_id, user_id, item_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await self.conn.execute(
                "UPDATE inventory SET status = 'used', used_at = ?, memo = ? WHERE id = ?",
                (now_iso(), memo, row["id"]),
            )
            return await self._held_count(guild_id, user_id, item_id)

    async def used_on_day(self, guild_id: int, user_id: int, item_id: int, memo_prefix: str) -> int:
        """같은 날짜(메모 앞부분이 같은) 사용 기록 수. 같은 내전에 두 번 쓴 걸 운영진이 알아보게 한다."""
        cur = await self.conn.execute(
            """SELECT COUNT(*) AS n FROM inventory
               WHERE guild_id = ? AND user_id = ? AND item_id = ? AND status = 'used'
                 AND memo LIKE ? ESCAPE '\\'""",
            (guild_id, user_id, item_id,
             memo_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"),
        )
        return (await cur.fetchone())["n"]

    async def cancel_last_use(
        self, guild_id: int, user_id: int, item_id: int, actor_id: int, note: str | None
    ) -> tuple[str | None, int] | None:
        """가장 최근 사용 1건을 취소해 다시 보유 상태로 돌린다.

        돌려주는 값: (취소한 사용 메모, 보유 장수). 사용 기록이 없으면 None.
        """
        async with self._tx():
            cur = await self.conn.execute(
                """SELECT id, memo FROM inventory
                   WHERE guild_id = ? AND user_id = ? AND item_id = ? AND status = 'used'
                   ORDER BY used_at DESC, id DESC LIMIT 1""",
                (guild_id, user_id, item_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await self.conn.execute(
                """UPDATE inventory SET status = 'held', used_at = NULL, memo = NULL,
                       actor_id = ?, note = ?
                   WHERE id = ?""",
                (actor_id, note, row["id"]),
            )
            return row["memo"], await self._held_count(guild_id, user_id, item_id)

    async def recent_uses(self, guild_id: int, user_id: int, limit: int = 5) -> list[InventoryUse]:
        cur = await self.conn.execute(
            """SELECT i.item_id, s.name AS item_name, i.used_at, i.memo
               FROM inventory i JOIN shop_items s ON s.id = i.item_id
               WHERE i.guild_id = ? AND i.user_id = ? AND i.status = 'used'
               ORDER BY i.used_at DESC, i.id DESC LIMIT ?""",
            (guild_id, user_id, limit),
        )
        return [InventoryUse(**dict(r)) for r in await cur.fetchall()]

    # ------------------------------------------------------------------ 상점 패널

    async def get_panel(self, guild_id: int) -> tuple[int, int] | None:
        """(channel_id, message_id)"""
        cur = await self.conn.execute(
            "SELECT channel_id, message_id FROM shop_panels WHERE guild_id = ?", (guild_id,)
        )
        row = await cur.fetchone()
        return (row["channel_id"], row["message_id"]) if row else None

    async def set_panel(self, guild_id: int, channel_id: int, message_id: int) -> None:
        async with self._tx():
            await self.conn.execute(
                """INSERT INTO shop_panels (guild_id, channel_id, message_id) VALUES (?, ?, ?)
                   ON CONFLICT (guild_id) DO UPDATE SET
                       channel_id = excluded.channel_id, message_id = excluded.message_id""",
                (guild_id, channel_id, message_id),
            )

    async def delete_panel(self, guild_id: int) -> None:
        async with self._tx():
            await self.conn.execute("DELETE FROM shop_panels WHERE guild_id = ?", (guild_id,))

    # ------------------------------------------------------------------ 랭킹

    async def balance_board(self, guild_id: int) -> list[tuple[int, int]]:
        """보유 포인트 순위. [(user_id, 잔액)] 잔액 많은 순 (0P 제외).

        잔액이 같으면 지금 점수에 먼저 도달한 사람(마지막 포인트 변동이 더 이른 사람)이 앞.
        """
        cur = await self.conn.execute(
            """SELECT a.user_id, a.balance,
                      (SELECT MAX(l.id) FROM ledger l
                        WHERE l.guild_id = a.guild_id AND l.user_id = a.user_id) AS last_change
               FROM accounts a
               WHERE a.guild_id = ? AND a.balance > 0
               ORDER BY a.balance DESC, last_change, a.user_id""",
            (guild_id,),
        )
        return [(r["user_id"], r["balance"]) for r in await cur.fetchall()]

    async def get_ranking_panel(self, guild_id: int) -> tuple[int, int] | None:
        """(channel_id, message_id)"""
        cur = await self.conn.execute(
            "SELECT channel_id, message_id FROM ranking_panels WHERE guild_id = ?", (guild_id,)
        )
        row = await cur.fetchone()
        return (row["channel_id"], row["message_id"]) if row else None

    async def set_ranking_panel(self, guild_id: int, channel_id: int, message_id: int) -> None:
        async with self._tx():
            await self.conn.execute(
                """INSERT INTO ranking_panels (guild_id, channel_id, message_id) VALUES (?, ?, ?)
                   ON CONFLICT (guild_id) DO UPDATE SET
                       channel_id = excluded.channel_id, message_id = excluded.message_id""",
                (guild_id, channel_id, message_id),
            )

    async def delete_ranking_panel(self, guild_id: int) -> None:
        async with self._tx():
            await self.conn.execute("DELETE FROM ranking_panels WHERE guild_id = ?", (guild_id,))

    # ------------------------------------------------------------------ 기간제 역할

    @staticmethod
    def _grant(row) -> RoleGrant:
        d = dict(row)
        d["notified"] = bool(d["notified"])
        return RoleGrant(**d)

    async def get_grant(self, guild_id: int, user_id: int, role_id: int) -> RoleGrant | None:
        cur = await self.conn.execute(
            "SELECT * FROM role_grants WHERE guild_id = ? AND user_id = ? AND role_id = ?",
            (guild_id, user_id, role_id),
        )
        row = await cur.fetchone()
        return self._grant(row) if row else None

    async def list_grants(self, guild_id: int, user_id: int) -> list[RoleGrant]:
        cur = await self.conn.execute(
            "SELECT * FROM role_grants WHERE guild_id = ? AND user_id = ? ORDER BY expires_at",
            (guild_id, user_id),
        )
        return [self._grant(r) for r in await cur.fetchall()]

    async def extend_grant(
        self, guild_id: int, user_id: int, role_id: int, days: int, *, from_now: bool = False
    ) -> str:
        """기간을 days 일 늘린다. 아직 안 끝난 기간이 있으면 그 끝에서부터, 없으면 지금부터.

        from_now=True 면 남은 기간을 무시하고 지금부터 계산. 새 만료 시각(ISO)을 돌려준다.
        """
        async with self._tx():
            cur = await self.conn.execute(
                "SELECT expires_at FROM role_grants WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                (guild_id, user_id, role_id),
            )
            row = await cur.fetchone()
            start = now_kst()
            if row and not from_now:
                current = datetime.fromisoformat(row["expires_at"])
                if current > start:
                    start = current
            expires = (start + timedelta(days=days)).isoformat()
            await self.conn.execute(
                """INSERT INTO role_grants (guild_id, user_id, role_id, expires_at, notified)
                   VALUES (?, ?, ?, ?, 0)
                   ON CONFLICT (guild_id, user_id, role_id) DO UPDATE SET
                       expires_at = excluded.expires_at, notified = 0""",
                (guild_id, user_id, role_id, expires),
            )
        return expires

    async def delete_grant(self, guild_id: int, user_id: int, role_id: int) -> bool:
        async with self._tx():
            cur = await self.conn.execute(
                "DELETE FROM role_grants WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                (guild_id, user_id, role_id),
            )
            return cur.rowcount > 0

    async def expired_grants(self) -> list[RoleGrant]:
        cur = await self.conn.execute(
            "SELECT * FROM role_grants WHERE expires_at <= ?", (now_iso(),)
        )
        return [self._grant(r) for r in await cur.fetchall()]

    async def grants_to_notify(self, within_days: int) -> list[RoleGrant]:
        limit = (now_kst() + timedelta(days=within_days)).isoformat()
        cur = await self.conn.execute(
            "SELECT * FROM role_grants WHERE notified = 0 AND expires_at > ? AND expires_at <= ?",
            (now_iso(), limit),
        )
        return [self._grant(r) for r in await cur.fetchall()]

    async def mark_notified(self, guild_id: int, user_id: int, role_id: int) -> None:
        async with self._tx():
            await self.conn.execute(
                "UPDATE role_grants SET notified = 1 WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                (guild_id, user_id, role_id),
            )

    # ------------------------------------------------------------------ 회원정보 (회원등록)

    _MEMBER_COLS = (
        "guild_id, user_id, kind, riot_name, riot_tag, tier, main_line, sub_line, "
        "linked_name, nickname, source, registered_at, updated_at"
    )

    async def save_member(self, guild_id: int, user_id: int, reg, source: str) -> None:
        """등록 정보를 저장한다. 이미 있으면 새 정보로 바꾸고, 처음 등록한 시각은 그대로 둔다.

        reg = registration.Registration (오류 없는 것)
        """
        now = now_iso()
        async with self._tx():
            await self.conn.execute(
                f"""INSERT INTO members ({self._MEMBER_COLS})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (guild_id, user_id) DO UPDATE SET
                        kind = excluded.kind, riot_name = excluded.riot_name, riot_tag = excluded.riot_tag,
                        tier = excluded.tier, main_line = excluded.main_line, sub_line = excluded.sub_line,
                        linked_name = excluded.linked_name, nickname = excluded.nickname,
                        source = excluded.source, updated_at = excluded.updated_at""",
                (guild_id, user_id, reg.kind, reg.riot_name, reg.riot_tag, reg.tier, reg.main_line,
                 reg.sub_line, reg.linked_name, reg.nickname, source, now, now),
            )

    async def import_members(self, guild_id: int, items: list[tuple[int, object]]) -> int:
        """기존 닉네임에서 읽은 회원을 한 번에 저장한다. 이미 DB에 있는 사람은 건너뛴다.

        items = [(user_id, Registration), ...]. 새로 저장한 수를 돌려준다.
        """
        now = now_iso()
        added = 0
        async with self._tx():
            for user_id, reg in items:
                cur = await self.conn.execute(
                    f"""INSERT OR IGNORE INTO members ({self._MEMBER_COLS})
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'migration', ?, ?)""",
                    (guild_id, user_id, reg.kind, reg.riot_name, reg.riot_tag, reg.tier, reg.main_line,
                     reg.sub_line, reg.linked_name, reg.nickname, now, now),
                )
                added += cur.rowcount
        return added

    async def get_member(self, guild_id: int, user_id: int) -> Member | None:
        cur = await self.conn.execute(
            f"SELECT {self._MEMBER_COLS} FROM members WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cur.fetchone()
        return Member(**dict(row)) if row else None

    async def get_members(self, guild_id: int, user_ids: list[int]) -> dict[int, Member]:
        """여러 명의 회원정보를 한 번에. 등록 안 된 사람은 빠진다."""
        if not user_ids:
            return {}
        marks = ",".join("?" * len(user_ids))
        cur = await self.conn.execute(
            f"SELECT {self._MEMBER_COLS} FROM members WHERE guild_id = ? AND user_id IN ({marks})",
            (guild_id, *user_ids),
        )
        return {r["user_id"]: Member(**dict(r)) for r in await cur.fetchall()}

    async def member_ids(self, guild_id: int) -> set[int]:
        cur = await self.conn.execute("SELECT user_id FROM members WHERE guild_id = ?", (guild_id,))
        return {r["user_id"] for r in await cur.fetchall()}

    async def count_members(self, guild_id: int) -> dict[str, int]:
        """종류별 등록 인원. 예: {'member': 120, 'friend': 8, 'alt': 3}"""
        cur = await self.conn.execute(
            "SELECT kind, COUNT(*) AS n FROM members WHERE guild_id = ? GROUP BY kind", (guild_id,)
        )
        return {r["kind"]: r["n"] for r in await cur.fetchall()}

    # ------------------------------------------------------------------ 경고

    async def recent_warnings(self, guild_id: int, user_id: int, limit: int = 4) -> list[dict]:
        """최근 경고 내역 (새 것부터). 각 줄: delta, reason, memo, scrim_id, actor_id, created_at"""
        cur = await self.conn.execute(
            """SELECT delta, reason, memo, scrim_id, actor_id, created_at FROM warnings
               WHERE guild_id = ? AND user_id = ? ORDER BY id DESC LIMIT ?""",
            (guild_id, user_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def warning_count(self, guild_id: int, user_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(delta), 0) FROM warnings WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        return max(0, (await cur.fetchone())[0])
