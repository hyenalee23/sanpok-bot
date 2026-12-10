"""DB 번호별 변경(마이그레이션) 테스트."""
import asyncio
import os

import pytest

from db import Database, DatabaseTooNew

V1 = ("CREATE TABLE sample (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",)
V2 = ("ALTER TABLE sample ADD COLUMN memo TEXT",)


def run(coro):
    return asyncio.run(coro)


async def _open(path):
    db = Database(str(path))
    await db.connect()
    return db


def test_fresh_db_has_existing_tables_and_version_0(tmp_path):
    async def go():
        db = await _open(tmp_path / "t.db")
        try:
            cur = await db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            tables = {r[0] for r in await cur.fetchall()}
            assert {"accounts", "ledger", "shop_items", "inventory"} <= tables
            assert await db.schema_version() == 0
        finally:
            await db.close()
    run(go())


def test_migrations_apply_in_order_once_and_back_up(tmp_path):
    path = tmp_path / "t.db"

    async def go():
        db = await _open(path)
        try:
            await db.change_balance(1, 2, 50, "admin_grant")  # 기존 데이터가 있는 DB
            assert await db.apply_migrations((V1,)) == 1
            assert await db.schema_version() == 1
            assert os.path.exists(f"{path}.before-v1.bak")

            assert await db.apply_migrations((V1, V2)) == 1   # 1번은 건너뛰고 2번만
            assert await db.apply_migrations((V1, V2)) == 0   # 다시 해도 아무 일 없음
            await db.conn.execute("INSERT INTO sample (name, memo) VALUES ('a', 'b')")
            assert (await db.get_account(1, 2)).balance == 50  # 기존 포인트는 그대로
        finally:
            await db.close()
    run(go())


def test_failed_migration_is_rolled_back(tmp_path):
    async def go():
        db = await _open(tmp_path / "t.db")
        try:
            broken = ("CREATE TABLE half (id INTEGER)", "THIS IS NOT SQL")
            with pytest.raises(Exception):
                await db.apply_migrations((broken,))
            assert await db.schema_version() == 0
            cur = await db.conn.execute("SELECT name FROM sqlite_master WHERE name = 'half'")
            assert await cur.fetchone() is None   # 반쯤 만들어진 표가 남지 않음
        finally:
            await db.close()
    run(go())


def test_db_newer_than_code_is_refused(tmp_path):
    async def go():
        db = await _open(tmp_path / "t.db")
        try:
            await db.apply_migrations((V1, V2))
            with pytest.raises(DatabaseTooNew):
                await db.apply_migrations((V1,))
        finally:
            await db.close()
    run(go())
