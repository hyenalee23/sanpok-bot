"""웹 화면에 보낼 데이터 만들기 (DB → 화면용 글자). 디스코드·HTML 과 상관없는 부분이라 테스트하기 쉽다."""
from __future__ import annotations

from datetime import datetime

from registration import opgg_url
from scrims import STATUS_LABELS, Roster, Scrim

WEEKDAYS = "월화수목금토일"
DEFAULT_AVATAR = "/static/img/avatar-default.png"

LINE_LABELS = {"TOP": "탑", "JG": "정글", "MID": "미드", "AD": "원딜", "SUP": "서폿", "ALL": "올라인"}
TIERS = {  # 표기 → (엠블럼·색 이름, 한글)
    "I": ("iron", "아이언"), "B": ("bronze", "브론즈"), "S": ("silver", "실버"), "G": ("gold", "골드"),
    "P": ("platinum", "플래티넘"), "E": ("emerald", "에메랄드"), "D": ("diamond", "다이아"),
    "GM": ("grandmaster", "그랜드마스터"), "C": ("challenger", "챌린저"),
}


def fmt_when(dt: datetime) -> str:
    return f"{dt.month}/{dt.day}({WEEKDAYS[dt.weekday()]}) {dt:%H:%M}"


def tier_info(code: str | None) -> dict:
    if not code:
        return {"key": "unranked", "label": "언랭"}
    if code.startswith("M") and code != "M" and code[1:].isdigit():
        return {"key": "master", "label": f"마스터 {code[1:]}구간" if code != "M1" else "마스터"}
    key, label = TIERS.get(code, ("unranked", code))
    return {"key": key, "label": label}


def lines_text(main: str | None, sub: str | None) -> str:
    parts = [LINE_LABELS.get(x, x) for x in (main, sub) if x]
    return " / ".join(parts)


def player(user_id: int, info, avatar_url: str | None) -> dict:
    """참가자 카드 1장."""
    if info is None:
        return {"id": str(user_id), "name": "(등록 정보 없음)", "riotId": None, "opgg": None,
                "tier": tier_info(None), "lines": "", "avatar": avatar_url or DEFAULT_AVATAR, "captain": False}
    return {
        "id": str(user_id),   # 디스코드 ID 는 자바스크립트 숫자로 정확히 못 담아서 글자로
        "name": info.riot_name or info.nickname,
        "riotId": info.riot_id,
        "opgg": opgg_url(info.riot_name, info.riot_tag) if info.riot_name and info.riot_tag else None,
        "tier": tier_info(info.tier),
        "lines": lines_text(info.main_line, info.sub_line),
        "avatar": avatar_url or DEFAULT_AVATAR,
        "captain": False,
    }


def steps_for(scrim: Scrim) -> list[str]:
    return ["팀장 선택", "팀 편성", "조 편성", "결과 입력"] if scrim.capacity == 20 else ["팀장 선택", "팀 편성", "결과 입력"]


def current_step(scrim: Scrim) -> int | None:
    """지금 단계 번호 (0부터). 모집 중이면 None, 끝났으면 단계 수(모두 완료)."""
    if scrim.status == "recruiting":
        return None
    if scrim.status == "finished":
        return len(steps_for(scrim))
    if scrim.status == "locked":
        return 0   # 팀 편성 단계는 다음 업데이트에서 이어짐
    return None


def stage_text(scrim: Scrim, roster: Roster) -> str:
    step = current_step(scrim)
    steps = steps_for(scrim)
    if scrim.status == "recruiting":
        return f"모집 중 ({len(roster.participants)}/{scrim.capacity}명)"
    if scrim.status == "cancelled":
        return "취소됨"
    if step is not None and step < len(steps):
        return f"{steps[step]} ({len(steps)}단계 중 {step + 1}단계)"
    return "종료"


def when_text(scrim: Scrim) -> str:
    if scrim.start_at:
        return f"{fmt_when(scrim.start_dt)} · 시각 지정"
    created = datetime.fromisoformat(scrim.created_at)
    return f"{fmt_when(created)} 열림 · 모바시"


def scrim_state(scrim: Scrim, roster: Roster, infos: dict, avatars: dict) -> dict:
    """보드 화면 전체 데이터. 웹소켓으로도 이 모양 그대로 보낸다."""
    return {
        "id": scrim.id,
        "title": scrim.title,
        "status": scrim.status,
        "statusLabel": STATUS_LABELS[scrim.status],
        "capacity": scrim.capacity,
        "when": when_text(scrim),
        "steps": steps_for(scrim),
        "currentStep": current_step(scrim),
        "stageText": stage_text(scrim, roster),
        "participants": [player(u, infos.get(u), avatars.get(u)) for u in roster.participants],
        "reserves": [player(u, infos.get(u), avatars.get(u)) for u in roster.reserves],
    }


def list_card(scrim: Scrim, roster: Roster) -> dict:
    """내전 목록의 진행 중 카드."""
    return {
        "id": scrim.id, "title": scrim.title, "status": scrim.status, "statusLabel": STATUS_LABELS[scrim.status],
        "when": f"{fmt_when(scrim.start_dt) if scrim.start_dt else '모바시'} · {scrim.capacity}명",
        "stage": stage_text(scrim, roster),
        "captains": "아직 없어요",
    }


def past_row(scrim: Scrim) -> dict:
    dt = scrim.start_dt or datetime.fromisoformat(scrim.created_at)
    return {
        "id": scrim.id, "date": fmt_when(dt), "title": scrim.title, "capacity": scrim.capacity,
        "cancelled": scrim.status == "cancelled",
    }
