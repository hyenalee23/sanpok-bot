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


def _word_list(name: str, default: str) -> tuple[str, ...]:
    """'단어,단어' → ('단어', '단어'). 설정이 아예 없으면 default, 빈 값이면 없음."""
    value = os.getenv(name)
    if value is None:
        value = default
    return tuple(w.strip() for w in value.split(",") if w.strip())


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
    ranking_exclude_words: tuple[str, ...]  # 이름에 이 단어가 있으면 랭킹에서 뺌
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
    ranking_exclude_words=_word_list("RANKING_EXCLUDE_NAMES", "지인,부계정"),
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
