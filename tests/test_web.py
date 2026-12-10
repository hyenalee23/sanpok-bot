"""웹 보드 테스트: 로그인 쿠키, 화면용 데이터, 실제 주소 응답."""
import asyncio
import dataclasses
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

import config
from config import settings
from db import Database
from registration import build_member
from web import session, views

SECRET = b"test-secret"
GUILD_ID = 555
STAFF_ROLE = 1574046838997262477


def run(coro):
    return asyncio.run(coro)


# ---- 로그인 쿠키

def test_cookie_roundtrip():
    token = session.sign({"uid": "1", "name": "혜나"}, SECRET)
    data = session.verify(token, SECRET)
    assert data["uid"] == "1" and data["name"] == "혜나"


def test_cookie_rejects_tampering_and_expiry():
    token = session.sign({"uid": "1"}, SECRET)
    raw, mac = token.rsplit(".", 1)
    forged = session.sign({"uid": "2"}, SECRET).rsplit(".", 1)[0] + "." + mac
    assert session.verify(forged, SECRET) is None
    assert session.verify(token, b"other") is None
    assert session.verify(token, SECRET, now=time.time() + session.MAX_AGE + 10) is None
    assert session.verify(None, SECRET) is None
    assert session.verify("garbage", SECRET) is None


# ---- 화면용 데이터

@pytest.mark.parametrize("code, key, label", [
    ("D", "diamond", "다이아"), ("E", "emerald", "에메랄드"), ("M1", "master", "마스터"),
    ("M3", "master", "마스터 3구간"), ("GM", "grandmaster", "그랜드마스터"), (None, "unranked", "언랭"),
])
def test_tier_info(code, key, label):
    assert views.tier_info(code) == {"key": key, "label": label}


def test_player_card_without_registration():
    card = views.player(-3, None, None)
    assert card["id"] == "-3" and card["avatar"] == views.DEFAULT_AVATAR and card["opgg"] is None


# ---- 실제 주소 (가짜 봇으로 웹 서버 띄우기)

class FakeMember:
    def __init__(self, uid, roles=()):
        self.id = uid
        self.display_name = f"멤버{uid}"
        self.roles = [SimpleNamespace(id=r) for r in roles]
        self.display_avatar = SimpleNamespace(url="https://cdn/a.png", replace=lambda **k: SimpleNamespace(url="https://cdn/a64.png"))


class FakeGuild:
    id = GUILD_ID

    def __init__(self, members):
        self.members = {m.id: m for m in members}

    def get_member(self, uid):
        return self.members.get(uid)


class FakeBot:
    application_id = 42

    def __init__(self, db, guild):
        self.db = db
        self.guilds = [guild]
        self._guild = guild

    def get_guild(self, gid):
        return self._guild if gid == GUILD_ID else None


def use_settings(monkeypatch, **changes):
    """설정은 바꿀 수 없게 돼 있어서, 바꾼 복사본을 각 파일에 넣는다."""
    import staff
    import web.server
    new = dataclasses.replace(settings, **changes)
    for module in (config, staff, web.server):
        monkeypatch.setattr(module, "settings", new)


async def make_client(tmp_path, monkeypatch, members=()):
    from web.server import WebServer
    use_settings(monkeypatch, guild_id=GUILD_ID, web_session_secret=SECRET.decode(),
                 web_base_url="https://example.test", staff_role_ids=frozenset({STAFF_ROLE}),
                 discord_client_secret="s")
    db = Database(str(tmp_path / "w.db"))
    await db.connect()
    bot = FakeBot(db, FakeGuild(members))
    server = WebServer(bot)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    return db, server, client


async def seed(server, db):
    store = server.store
    a = await store.create(GUILD_ID, "금요 내전", 10, None, 1)
    await db.save_member(GUILD_ID, 101, build_member("Hide on bush#KR1", "D", "MID", "TOP"), "panel")
    await store.join(a.id, 101)
    await store.join(a.id, -1)
    b = await store.create(GUILD_ID, "취소된 내전", 10, None, 1)
    await store.cancel(b.id, 1)
    return a, b


def login_cookie(uid):
    return {session.COOKIE_NAME: session.sign({"uid": str(uid), "name": "x"}, SECRET)}


def test_pages(tmp_path, monkeypatch):
    async def go():
        db, server, client = await make_client(tmp_path, monkeypatch)
        try:
            a, b = await seed(server, db)
            r = await client.get("/scrims")
            text = await r.text()
            assert r.status == 200 and "금요 내전" in text and "취소된 내전" in text

            r = await client.get(f"/scrims/{a.id}")
            assert r.status == 200 and "금요 내전" in await r.text()

            r = await client.get(f"/api/scrims/{a.id}")
            state = await r.json()
            assert state["participants"][0]["riotId"] == "Hide on bush#KR1"
            assert state["participants"][0]["opgg"].startswith("https://op.gg/")
            assert len(state["participants"]) == 2 and state["stageText"] == "모집 중 (2/10명)"

            assert (await client.get("/scrims/9999")).status == 404
            assert (await client.get("/api/scrims/9999")).status == 404
            assert (await client.get("/records")).status == 200
            assert (await client.get("/static/css/app.css")).status == 200
        finally:
            await client.close()
            await db.close()
    run(go())


def test_edit_requires_staff(tmp_path, monkeypatch):
    async def go():
        members = [FakeMember(7), FakeMember(8, roles=[STAFF_ROLE])]
        db, server, client = await make_client(tmp_path, monkeypatch, members)
        try:
            a, _ = await seed(server, db)
            r = await client.get(f"/scrims/{a.id}/edit", allow_redirects=False)
            assert r.status == 302 and r.headers["Location"].startswith("/login")

            client.session.cookie_jar.update_cookies(login_cookie(7))
            r = await client.get(f"/scrims/{a.id}/edit", allow_redirects=False)
            assert r.status == 403

            client.session.cookie_jar.clear()
            client.session.cookie_jar.update_cookies(login_cookie(8))
            r = await client.get(f"/scrims/{a.id}/edit", allow_redirects=False)
            assert r.status == 302 and r.headers["Location"] == f"/scrims/{a.id}"
        finally:
            await client.close()
            await db.close()
    run(go())


def test_login_redirect_and_bad_callback(tmp_path, monkeypatch):
    async def go():
        db, server, client = await make_client(tmp_path, monkeypatch)
        try:
            r = await client.get("/login?next=//evil.example", allow_redirects=False)
            assert r.status == 302 and r.headers["Location"].startswith("https://discord.com/oauth2/authorize")
            query = parse_qs(urlsplit(r.headers["Location"]).query)
            assert query["redirect_uri"] == ["https://example.test/auth/callback"]
            assert "lolibang_oauth_state" in r.cookies
            r = await client.get("/auth/callback?code=x&state=wrong")
            assert r.status == 400
        finally:
            await client.close()
            await db.close()
    run(go())


def test_websocket_gets_live_updates(tmp_path, monkeypatch):
    async def go():
        db, server, client = await make_client(tmp_path, monkeypatch)
        try:
            a, _ = await seed(server, db)
            ws = await client.ws_connect(f"/ws/scrims/{a.id}")
            first = await ws.receive_json(timeout=5)
            assert len(first["state"]["participants"]) == 2
            await server.store.join(a.id, -2)
            await server.notify(a.id)
            second = await ws.receive_json(timeout=5)
            assert len(second["state"]["participants"]) == 3
            await ws.close()
        finally:
            await client.close()
            await db.close()
    run(go())
