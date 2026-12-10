"""환경 변수(.env)에서 설정을 읽어 옵니다."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def _float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    return float(value) if value else default


# 형식이 틀린 설정 값. 봇이 켜질 때 경고로 남긴다 (bot.py setup_hook)
config_warnings: list[str] = []


def _role_multipliers(name: str) -> dict[int, float]:
    """'역할ID:배율,역할ID:배율' → {역할ID: 배율}. 형식이 틀린 항목은 건너뛰고 경고를 남긴다."""
    result: dict[int, float] = {}
    for part in os.getenv(name, "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            role_id, mult = part.split(":")
            result[int(role_id)] = float(mult)
        except ValueError:
            config_warnings.append(f"{name} 의 '{part}' 는 '역할ID:배율' 형식이 아니라 무시했어요.")
    return result


def _int_list(name: str) -> frozenset[int]:
    """'ID,ID' → {ID}. 숫자가 아닌 항목은 건너뛰고 경고를 남긴다."""
    result: set[int] = set()
    for part in os.getenv(name, "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            result.add(int(part))
        except ValueError:
            config_warnings.append(f"{name} 의 '{part}' 는 숫자 ID가 아니라 무시했어요.")
    return frozenset(result)


@dataclass(frozen=True)
class Settings:
    token: str
    guild_id: int
    db_path: str
    log_channel_id: int
    log_voice: bool        # 음챗 자동 적립도 로그 채널에 남길지
    ranking_exclude_role_ids: frozenset[int]  # 이 역할이 있는 회원은 랭킹에서 뺌 (지인·부계정 등)
    # 내전
    staff_role_ids: frozenset[int]  # 운영진으로 보는 역할 (운영진·리더·매니저). 내전 개최·웹 편집·경고 관리
    test_tools: bool                # 테스트 서버 전용 도구(가짜 참가자 채우기 등)를 켤지. 롤이방에서는 0
    scrim_forum_channel_id: int     # 내전 모집 포럼 채널. 내전마다 이 포럼에 글이 하나씩 생김
    warning_channel_id: int         # 경고 공개 채널. 경고가 생기면 여기에 공지 (비우면 공지 안 함)
    # 웹 (내전 보드). WEB_BASE_URL 이 비어 있으면 웹을 켜지 않음
    web_base_url: str               # 바깥에서 들어오는 주소. 예: https://lolibang.duckdns.org
    web_host: str                   # 웹 서버가 열리는 곳. Caddy 를 쓰면 127.0.0.1 그대로
    web_port: int
    discord_client_secret: str      # 디스코드 로그인용 (개발자 포털 → OAuth2 → Client Secret)
    web_session_secret: str         # 로그인 쿠키 서명용 아무 긴 글자. 비우면 봇을 켤 때마다 다시 로그인해야 함
    # 회원등록 (ghost-bot 에서 이전. ghost-bot .env 와 같은 값)
    member_role_id: int             # 회원등록 때 주는 역할
    friend_role_id: int             # 지인등록 때 주는 역할
    alt_role_id: int                # 부계정 등록 때 주는 역할
    register_remove_role_ids: frozenset[int]  # 등록할 때 빼는 역할 (예: 미등록)
    register_log_channel_id: int    # 등록 기록 채널. 비우면 운영진 로그 채널(LOG_CHANNEL_ID)
    # 음성채팅 적립
    voice_interval_min: int
    voice_points: int
    voice_daily_cap: int
    voice_exclude_channel_ids: frozenset[int]
    # 보너스 배율 (음챗 + 앞으로 붙는 내전·외전·이벤트 활동 포인트에 적용)
    bonus_roles: dict[int, float]
    booster_multiplier: float


settings = Settings(
    token=os.getenv("DISCORD_TOKEN", ""),
    guild_id=_int("GUILD_ID", 0),
    db_path=os.getenv("DB_PATH", "sanpok.db"),
    log_channel_id=_int("LOG_CHANNEL_ID", 0),
    log_voice=_int("LOG_VOICE", 1) != 0,
    ranking_exclude_role_ids=_int_list("RANKING_EXCLUDE_ROLE_IDS"),
    staff_role_ids=_int_list("STAFF_ROLE_IDS"),
    test_tools=_int("TEST_TOOLS", 0) != 0,
    scrim_forum_channel_id=_int("SCRIM_FORUM_CHANNEL_ID", 0),
    warning_channel_id=_int("WARNING_CHANNEL_ID", 0),
    web_base_url=os.getenv("WEB_BASE_URL", "").strip().rstrip("/"),
    web_host=os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
    web_port=_int("WEB_PORT", 8080),
    discord_client_secret=os.getenv("DISCORD_CLIENT_SECRET", "").strip(),
    web_session_secret=os.getenv("WEB_SESSION_SECRET", "").strip(),
    member_role_id=_int("MEMBER_ROLE_ID", 0),
    friend_role_id=_int("FRIEND_ROLE_ID", 0),
    alt_role_id=_int("ALT_ROLE_ID", 0),
    register_remove_role_ids=_int_list("REGISTER_REMOVE_ROLE_IDS"),
    register_log_channel_id=_int("REGISTER_LOG_CHANNEL_ID", 0),
    voice_interval_min=_int("VOICE_INTERVAL_MIN", 10),
    voice_points=_int("VOICE_POINTS", 1),
    voice_daily_cap=_int("VOICE_DAILY_CAP", 0),
    voice_exclude_channel_ids=_int_list("VOICE_EXCLUDE_CHANNEL_IDS"),
    bonus_roles={
        **_role_multipliers("BONUS_ROLES"),
        # VIP 역할 ID 를 넣으면 VIP_MULTIPLIER(기본 2배) 적용
        **({_int("VIP_ROLE_ID", 0): _float("VIP_MULTIPLIER", 2.0)} if _int("VIP_ROLE_ID", 0) else {}),
    },
    booster_multiplier=_float("BOOSTER_MULTIPLIER", 1.5),
)

if not settings.staff_role_ids:
    config_warnings.append("STAFF_ROLE_IDS 가 비어 있어서 아무도 운영진 명령어(내전 등)를 쓸 수 없어요.")

if settings.web_base_url and not settings.discord_client_secret:
    config_warnings.append("DISCORD_CLIENT_SECRET 이 비어 있어서 웹에서 디스코드 로그인을 할 수 없어요. (보기는 돼요)")
if settings.web_base_url and not settings.web_session_secret:
    config_warnings.append("WEB_SESSION_SECRET 이 비어 있어서 봇을 다시 켜면 웹 로그인이 풀려요.")
