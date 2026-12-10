"""회원등록 규칙 (ghost-bot register.py 에서 그대로 옮김).

디스코드 화면과 상관없는 '글자 규칙'만 모아 둔 파일이다. 등록 패널(cogs/register.py)과
기존 회원 옮기기, 테스트가 함께 쓴다.

- 회원 닉네임 형식:  {Riot ID} {티어} {라인}   예) Hide on bush#KR1 D MID/TOP
- 지인 닉네임 형식:  {소개해준 회원 이름} 지인
- 부계정 닉네임 형식: {본계정 이름} 부계정
- 티어는 단계 숫자를 버리고 한 글자(I B S G P E D / GM / C). 마스터는 점수 100 단위 구간(M1, M2 …)
"""
from __future__ import annotations

import math
import re
from urllib.parse import quote
from dataclasses import dataclass, field

# ------------------------------------------------------------------ 설정 (ghost-bot 과 같아야 함)
MEMBER_NICK_FORMAT = "{riot_id} {tier} {lines}"  # 예: Hide on bush#KR1 D MID/TOP
FRIEND_NICK_FORMAT = "{name} 지인"  # name = 소개해준 회원 닉네임
ALT_NICK_FORMAT = "{name} 부계정"  # name = 본계정 이름
LINE_SEPARATOR = "/"  # 주라인과 부라인 사이
NICK_MAX = 32  # 디스코드 서버 닉네임 최대 길이
MASTER_BAND = 100  # 마스터 점수 구간 크기 (0~100 → M1, 101~200 → M2 ...)

KIND_MEMBER, KIND_FRIEND, KIND_ALT = "member", "friend", "alt"
KIND_LABELS = {KIND_MEMBER: "회원등록", KIND_FRIEND: "지인등록", KIND_ALT: "부계정 등록"}

# ------------------------------------------------------------------ 티어 / 라인 규칙
TIER_ALIASES = {
    "I": ["i", "iron", "아이언"],
    "B": ["b", "bronze", "브론즈", "브론"],
    "S": ["s", "silver", "실버"],
    "G": ["g", "gold", "골드"],
    "P": ["p", "plat", "plat.", "platinum", "플레", "플래", "플래티넘", "플레티넘", "플래티늄", "플레티늄"],
    "E": ["e", "emerald", "에메", "에메랄드"],
    "D": ["d", "dia", "diamond", "다이아", "다이아몬드", "다야"],
    "M": ["m", "master", "마스터"],
    "GM": ["gm", "grandmaster", "grandmasters", "그마", "그랜드마스터", "그랜마"],
    "C": ["c", "ch", "chall", "challenger", "챌", "챌린저", "첼", "첼린저"],
}
TIER_LOOKUP = {alias: code for code, aliases in TIER_ALIASES.items() for alias in aliases}

LINE_ALIASES = {
    "TOP": ["top", "탑"],
    "JG": ["jg", "jug", "jungle", "jungler", "정글"],
    "MID": ["mid", "middle", "미드"],
    "AD": ["ad", "adc", "bot", "bottom", "원딜", "바텀", "봇"],
    "SUP": ["sup", "supp", "support", "서폿", "서포터", "서포트"],
    "ALL": ["all", "올", "올라인"],
}
LINE_LOOKUP = {alias: code for code, aliases in LINE_ALIASES.items() for alias in aliases}
LINE_CODES = frozenset(LINE_ALIASES)
LINE_HELP = "TOP / JG / MID / AD / SUP / ALL"
BLANK_WORDS = {"", "-", "x", "없음", "없어요", "none"}  # 부라인 칸에 '없음' 뜻으로 적는 말

MASTER_NEEDS_SCORE = "마스터는 점수(LP)까지 적어주세요. 예: M 250"
ALL_ONLY_MAIN = "ALL은 주라인에만 적어주세요"

# 닉네임에 들어간 티어 표기 (DB 저장값과 같음)
TIER_CODE_RE = re.compile(r"(?:I|B|S|G|P|E|D|GM|C|M[1-9]\d*)")


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower()


def parse_tier(text: str) -> str:
    """티어 입력을 표기(D, M3, GM ...)로 바꾼다. 알 수 없으면 ValueError(안내 문구)."""
    raw = _squash(text)
    raw = re.sub(r"(점|lp)$", "", raw)
    m = re.fullmatch(r"(\D+?)(\d*)", raw)
    code = TIER_LOOKUP.get(m.group(1)) if m else None
    if code is None:
        shown = (text or "").strip() or "(빈칸)"
        raise ValueError(f"티어를 알 수 없어요: `{shown}` (예: D, P, G / 마스터는 M 250)")
    digits = m.group(2)
    if code != "M":
        return code  # 단계 숫자는 버린다
    if not digits:
        raise ValueError(MASTER_NEEDS_SCORE)
    score = int(digits)
    return f"M{max(1, math.ceil(score / MASTER_BAND))}"


def parse_line(text: str, label: str) -> str | None:
    """라인 입력을 코드(TOP, JG ...)로 바꾼다. 빈칸이면 None, 알 수 없으면 ValueError."""
    raw = _squash(text)
    if raw in BLANK_WORDS:
        return None
    code = LINE_LOOKUP.get(raw)
    if code is None:
        raise ValueError(f"{label}을 알 수 없어요: `{text.strip()}` ({LINE_HELP} 중에서 적어주세요)")
    return code


def parse_riot_id(text: str) -> str:
    """'닉네임#태그'를 다듬는다. 형식이 틀리면 ValueError."""
    name, sep, tag = re.sub(r"\s+", " ", text or "").strip().partition("#")
    name, tag = name.strip(), tag.strip().replace(" ", "")
    if not sep or not name or not tag or "#" in tag:
        raise ValueError("닉네임#태그 형식으로 적어주세요. 예) Hide on bush#KR1")
    return f"{name}#{tag}"


def split_riot_id(riot_id: str) -> tuple[str, str]:
    """'Hide on bush#KR1' → ('Hide on bush', 'KR1')"""
    name, _, tag = riot_id.partition("#")
    return name, tag


def opgg_url(riot_name: str, riot_tag: str) -> str:
    """Riot ID 로 OP.GG 전적 페이지 주소를 만든다 (API 없이 링크만)."""
    return f"https://op.gg/ko/lol/summoners/kr/{quote(riot_name, safe='')}-{quote(riot_tag, safe='')}"


def parse_name(text: str) -> str:
    """이름만 받는다. 태그(#...)를 붙여 적어도 떼어낸다. 비어 있으면 ValueError."""
    name = re.sub(r"\s+", " ", (text or "").split("#")[0]).strip()
    if not name:
        raise ValueError("이름을 적어주세요.")
    return name


@dataclass
class Registration:
    """등록 결과. errors 가 비어 있으면 성공이고, 나머지 칸이 DB에 저장된다."""
    nickname: str | None
    errors: list[str] = field(default_factory=list)
    kind: str = KIND_MEMBER
    riot_id: str | None = None      # 회원만
    tier: str | None = None         # 회원만
    main_line: str | None = None    # 회원만
    sub_line: str | None = None     # 회원만 (없으면 None, 주라인이 ALL 이면 항상 None)
    linked_name: str | None = None  # 지인: 소개해준 회원 이름 / 부계정: 본계정 이름

    @property
    def riot_name(self) -> str | None:
        return split_riot_id(self.riot_id)[0] if self.riot_id else None

    @property
    def riot_tag(self) -> str | None:
        return split_riot_id(self.riot_id)[1] if self.riot_id else None


def _too_long(nick: str, what: str) -> str | None:
    if len(nick) > NICK_MAX:
        return (f"서버 닉네임은 {NICK_MAX}자까지만 돼요. 지금 {len(nick)}자예요: `{nick}`\n"
                f"{what} 줄여서 다시 등록해주세요.")
    return None


def build_member(riot_id: str, tier: str, main: str, sub: str = "") -> Registration:
    """회원등록 입력 4칸을 모두 검사한다. 틀린 항목은 errors에 한꺼번에 모은다."""
    errors: list[str] = []
    values = {}
    for key, fn in (("riot_id", lambda: parse_riot_id(riot_id)), ("tier", lambda: parse_tier(tier))):
        try:
            values[key] = fn()
        except ValueError as e:
            errors.append(str(e))

    main_code = sub_code = None
    try:
        main_code = parse_line(main, "주라인")
        if main_code is None:
            errors.append(f"주라인을 적어주세요 ({LINE_HELP})")
    except ValueError as e:
        errors.append(str(e))
    try:
        sub_code = parse_line(sub, "부라인")
        if sub_code == "ALL":
            errors.append(ALL_ONLY_MAIN)
    except ValueError as e:
        errors.append(str(e))

    if errors:
        return Registration(None, errors)
    if main_code == "ALL" or sub_code == main_code:
        sub_code = None
    lines = f"{main_code}{LINE_SEPARATOR}{sub_code}" if sub_code else main_code
    nick = MEMBER_NICK_FORMAT.format(riot_id=values["riot_id"], tier=values["tier"], lines=lines)
    problem = _too_long(nick, "닉네임#태그 부분을")
    if problem:
        return Registration(None, [problem])
    return Registration(nick, [], KIND_MEMBER, values["riot_id"], values["tier"], main_code, sub_code)


def build_simple(name: str, kind: str) -> Registration:
    """지인등록·부계정 등록. kind = KIND_FRIEND 또는 KIND_ALT"""
    fmt = FRIEND_NICK_FORMAT if kind == KIND_FRIEND else ALT_NICK_FORMAT
    try:
        clean = parse_name(name)
    except ValueError as e:
        return Registration(None, [str(e)], kind)
    nick = fmt.format(name=clean)
    problem = _too_long(nick, "이름을")
    if problem:
        return Registration(None, [problem], kind)
    return Registration(nick, [], kind, linked_name=clean)


# ------------------------------------------------------------------ 기존 닉네임 읽기 (회원 옮기기용)

def parse_member_nickname(nick: str) -> Registration | None:
    """회원 닉네임('Hide on bush#KR1 D MID/TOP')을 칸별로 나눈다. 형식이 안 맞으면 None.

    Riot 닉네임에는 띄어쓰기가 들어갈 수 있어서, 뒤에서부터 라인 → 티어 순서로 떼어낸다.
    """
    parts = (nick or "").strip().rsplit(" ", 2)
    if len(parts) != 3:
        return None
    riot_part, tier, lines = parts
    if not TIER_CODE_RE.fullmatch(tier):
        return None
    main, _, sub = lines.partition(LINE_SEPARATOR)
    if main not in LINE_CODES or (sub and (sub not in LINE_CODES or sub == "ALL")):
        return None
    if main == "ALL" and sub:
        return None
    try:
        riot_id = parse_riot_id(riot_part)
    except ValueError:
        return None
    if riot_id != riot_part.strip():
        return None  # 'Hide on bush # KR1' 처럼 등록 패널이 만들 수 없는 모양
    sub_line = sub if sub and sub != main else None
    return Registration(nick.strip(), [], KIND_MEMBER, riot_id, tier, main, sub_line)


def parse_simple_nickname(nick: str, kind: str) -> Registration | None:
    """지인·부계정 닉네임('Hide on bush 지인')에서 이름을 꺼낸다. 형식이 안 맞으면 None."""
    suffix = " 지인" if kind == KIND_FRIEND else " 부계정"
    nick = (nick or "").strip()
    if not nick.endswith(suffix) or not nick[: -len(suffix)].strip():
        return None
    return Registration(nick, [], kind, linked_name=nick[: -len(suffix)].strip())
