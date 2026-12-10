"""내전 보드 웹 서버. 봇이 켜질 때 같이 켜진다 (WEB_BASE_URL 이 있을 때).

주소
- /scrims            내전 목록 (누구나)
- /scrims/<번호>      내전 보드 보기 모드 (누구나, 실시간 갱신)
- /scrims/<번호>/edit 운영진 편집 화면 (운영진이 아니면 권한 없음 화면)
- /records           전적 (다음 업데이트)
- /login /auth/callback /logout   디스코드 로그인
- /api/scrims/<번호>  보드 데이터(JSON), /ws/scrims/<번호> 실시간 갱신(웹소켓)

Caddy 가 HTTPS 를 받아서 WEB_HOST:WEB_PORT(기본 127.0.0.1:8080)로 넘겨 준다.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import weakref
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web
from jinja2 import Environment, FileSystemLoader, select_autoescape

from config import settings
from scrims import ScrimStore
from staff import has_staff_role
from web import session, views

log = logging.getLogger("sanpok.web")

HERE = Path(__file__).parent
DISCORD_API = "https://discord.com/api/v10"
STATE_COOKIE = "lolibang_oauth_state"
PAGE_SIZE = 10


class WebServer:
    def __init__(self, bot):
        self.bot = bot
        self.store = ScrimStore(bot.db)
        self.secret = (settings.web_session_secret or secrets.token_hex(32)).encode()
        self.secure_cookie = settings.web_base_url.startswith("https://")
        self.env = Environment(loader=FileSystemLoader(HERE / "templates"),
                               autoescape=select_autoescape(["html"]))
        self.sockets: dict[int, weakref.WeakSet] = {}
        self.runner: web.AppRunner | None = None
        self.app = self.build_app()

    # ---------------------------------------------------------------- 켜기 / 끄기

    def build_app(self) -> web.Application:
        app = web.Application()
        app.add_routes([
            web.get("/", self.home),
            web.get("/scrims", self.scrim_list),
            web.get("/scrims/{id:\\d+}", self.board),
            web.get("/scrims/{id:\\d+}/edit", self.board_edit),
            web.get("/records", self.records),
            web.get("/api/scrims/{id:\\d+}", self.api_scrim),
            web.get("/ws/scrims/{id:\\d+}", self.ws_scrim),
            web.get("/login", self.login),
            web.get("/auth/callback", self.auth_callback),
            web.get("/logout", self.logout),
            web.static("/static", HERE / "static"),
        ])
        return app

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, settings.web_host, settings.web_port).start()
        log.info("웹 서버 시작: http://%s:%s (바깥 주소 %s)", settings.web_host, settings.web_port,
                 settings.web_base_url)

    async def stop(self) -> None:
        for group in self.sockets.values():
            for ws in list(group):
                await ws.close()
        if self.runner:
            await self.runner.cleanup()

    # ---------------------------------------------------------------- 공통

    @property
    def guild(self) -> discord.Guild | None:
        if settings.guild_id:
            return self.bot.get_guild(settings.guild_id)
        return self.bot.guilds[0] if self.bot.guilds else None

    def current_user(self, request: web.Request) -> dict | None:
        """로그인한 사람: {id, name, avatar, staff}. 운영진 여부는 매번 디스코드 역할로 다시 확인."""
        data = session.verify(request.cookies.get(session.COOKIE_NAME), self.secret)
        if not data:
            return None
        user = {"id": data["uid"], "name": data.get("name", ""), "avatar": data.get("avatar"), "staff": False}
        guild = self.guild
        member = guild.get_member(int(data["uid"])) if guild else None
        if member is not None:
            user["name"] = member.display_name
            user["avatar"] = member.display_avatar.url
            user["staff"] = has_staff_role(r.id for r in member.roles)
        return user

    def render(self, request: web.Request, template: str, status: int = 200, **ctx) -> web.Response:
        ctx.setdefault("user", self.current_user(request))
        ctx.setdefault("path", request.path_qs)
        html = self.env.get_template(template).render(**ctx)
        return web.Response(text=html, content_type="text/html", status=status)

    def not_found(self, request, text="없는 내전이에요.") -> web.Response:
        return self.render(request, "message.html", status=404, title="찾을 수 없어요", text=text)

    async def build_state(self, scrim) -> dict:
        roster = await self.store.roster(scrim.id)
        ids = roster.participants + roster.reserves
        infos = await self.bot.db.get_members(scrim.guild_id, ids)
        guild = self.bot.get_guild(scrim.guild_id)
        avatars = {}
        for uid in ids:
            member = guild.get_member(uid) if guild and uid > 0 else None
            if member is not None:
                avatars[uid] = member.display_avatar.replace(size=64).url
        return views.scrim_state(scrim, roster, infos, avatars)

    async def load_scrim(self, request):
        scrim = await self.store.get(int(request.match_info["id"]))
        guild = self.guild
        if scrim is None or (guild and scrim.guild_id != guild.id):
            return None
        return scrim

    # ---------------------------------------------------------------- 화면

    async def home(self, request):
        raise web.HTTPFound("/scrims")

    async def scrim_list(self, request):
        guild = self.guild
        if guild is None:
            return self.render(request, "message.html", title="준비 중이에요", text="봇이 아직 서버에 접속하지 않았어요.")
        try:
            page = max(1, int(request.query.get("page", "1")))
        except ValueError:
            page = 1
        cards = []
        for s in await self.store.open_scrims(guild.id):
            cards.append(views.list_card(s, await self.store.roster(s.id)))
        past, total = await self.store.past_scrims(guild.id, (page - 1) * PAGE_SIZE, PAGE_SIZE)
        pages = max(1, -(-total // PAGE_SIZE))
        return self.render(request, "list.html", tab="board", cards=cards,
                           past=[views.past_row(s) for s in past], total=total, page=min(page, pages), pages=pages)

    async def board(self, request):
        scrim = await self.load_scrim(request)
        if scrim is None:
            return self.not_found(request)
        state = await self.build_state(scrim)
        return self.render(request, "board.html", tab="board", state=state, edit=False,
                           share_url=f"{settings.web_base_url}/scrims/{scrim.id}")

    async def board_edit(self, request):
        user = self.current_user(request)
        if user is None:
            raise web.HTTPFound("/login?" + urlencode({"next": request.path}))
        if not user["staff"]:
            return self.render(request, "no_permission.html", status=403, tab="board", user=user,
                               view_url=f"/scrims/{request.match_info['id']}")
        # 편집 기능(드래그)은 4단계에서 붙인다. 지금은 보기 화면과 같음
        raise web.HTTPFound(f"/scrims/{request.match_info['id']}")

    async def records(self, request):
        return self.render(request, "message.html", tab="records", title="전적 페이지는 곧 열려요",
                           text="내전 결과가 쌓이면 여기서 참여·승·패·승률을 볼 수 있어요.")

    # ---------------------------------------------------------------- 데이터 · 실시간

    async def api_scrim(self, request):
        scrim = await self.load_scrim(request)
        if scrim is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response(await self.build_state(scrim))

    async def ws_scrim(self, request):
        scrim = await self.load_scrim(request)
        if scrim is None:
            raise web.HTTPNotFound()
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self.sockets.setdefault(scrim.id, weakref.WeakSet()).add(ws)
        await ws.send_json({"type": "state", "state": await self.build_state(scrim)})
        async for _ in ws:   # 보기 모드는 받기만 한다 (편집 명령은 4단계)
            pass
        return ws

    async def notify(self, scrim_id: int) -> None:
        """내전이 바뀌었을 때 보고 있는 화면 모두에 새 상태를 보낸다."""
        group = self.sockets.get(scrim_id)
        if not group:
            return
        scrim = await self.store.get(scrim_id)
        if scrim is None:
            return
        payload = {"type": "state", "state": await self.build_state(scrim)}
        await asyncio.gather(*(ws.send_json(payload) for ws in list(group) if not ws.closed),
                             return_exceptions=True)

    # ---------------------------------------------------------------- 디스코드 로그인

    def redirect_uri(self) -> str:
        return f"{settings.web_base_url}/auth/callback"

    def set_cookie(self, response, name, value, max_age):
        response.set_cookie(name, value, max_age=max_age, httponly=True, secure=self.secure_cookie,
                            samesite="Lax", path="/")

    async def login(self, request):
        if not settings.discord_client_secret or not self.bot.application_id:
            return self.render(request, "message.html", title="로그인 준비 중이에요",
                               text="운영진이 디스코드 로그인 설정을 마치면 쓸 수 있어요.")
        nxt = request.query.get("next", "/scrims")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/scrims"
        state = secrets.token_urlsafe(24)
        url = "https://discord.com/oauth2/authorize?" + urlencode({
            "client_id": self.bot.application_id, "redirect_uri": self.redirect_uri(),
            "response_type": "code", "scope": "identify", "state": state, "prompt": "none",
        })
        response = web.HTTPFound(url)
        self.set_cookie(response, STATE_COOKIE, session.sign({"state": state, "next": nxt}, self.secret), 600)
        raise response

    async def auth_callback(self, request):
        saved = session.verify(request.cookies.get(STATE_COOKIE), self.secret)
        if not saved or request.query.get("state") != saved.get("state") or "code" not in request.query:
            return self.render(request, "message.html", status=400, title="로그인하지 못했어요",
                               text="다시 로그인해 주세요.")
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(f"{DISCORD_API}/oauth2/token", data={
                    "client_id": str(self.bot.application_id), "client_secret": settings.discord_client_secret,
                    "grant_type": "authorization_code", "code": request.query["code"],
                    "redirect_uri": self.redirect_uri(),
                }) as resp:
                    resp.raise_for_status()
                    token = (await resp.json())["access_token"]
                async with http.get(f"{DISCORD_API}/users/@me",
                                    headers={"Authorization": f"Bearer {token}"}) as resp:
                    resp.raise_for_status()
                    me = await resp.json()
        except (aiohttp.ClientError, KeyError) as e:
            log.warning("디스코드 로그인 실패: %s", e)
            return self.render(request, "message.html", status=502, title="로그인하지 못했어요",
                               text="디스코드와 연결하지 못했어요. 잠시 뒤 다시 해 주세요.")
        avatar = (f"https://cdn.discordapp.com/avatars/{me['id']}/{me['avatar']}.png?size=64"
                  if me.get("avatar") else None)
        cookie = session.sign({"uid": me["id"], "name": me.get("global_name") or me.get("username"),
                               "avatar": avatar}, self.secret)
        response = web.HTTPFound(saved.get("next") or "/scrims")
        self.set_cookie(response, session.COOKIE_NAME, cookie, session.MAX_AGE)
        response.del_cookie(STATE_COOKIE, path="/")
        log.info("웹 로그인: %s (%s)", me.get("username"), me["id"])
        raise response

    async def logout(self, request):
        response = web.HTTPFound("/scrims")
        response.del_cookie(session.COOKIE_NAME, path="/")
        raise response
