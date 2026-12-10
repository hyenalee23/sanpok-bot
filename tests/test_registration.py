"""회원등록 규칙 테스트. 앞부분은 ghost-bot tests/test_register.py 와 같은 사례 (규칙이 그대로 옮겨졌는지)."""
import pytest

from registration import (KIND_ALT, KIND_FRIEND, KIND_MEMBER, build_member, build_simple, opgg_url,
                          parse_member_nickname, parse_simple_nickname)

RIOT = "Hide on bush#KR1"


@pytest.mark.parametrize("tier, main, sub, expected", [
    ("d", "mid", "top", "D MID/TOP"),
    ("다이아2", "미드", "", "D MID"),
    ("플레1", "sup", "ad", "P SUP/AD"),
    ("M 250", "jg", "", "M3 JG"),
    ("마스터 100점", "TOP", "-", "M1 TOP"),
    ("M101", "MID", "", "M2 MID"),
    ("M0", "AD", "", "M1 AD"),
    ("M3", "AD", "", "M1 AD"),
    ("그마", "jg", "sup", "GM JG/SUP"),
    ("P", "ALL", "TOP", "P ALL"),
    ("G", "AD", "AD", "G AD"),
    ("골드 4", "원딜", "서폿", "G AD/SUP"),
    ("챌1", "정글", "", "C JG"),
    ("마스터 1250 LP", "bot", "", "M13 AD"),
])
def test_spec_cases(tier, main, sub, expected):
    reg = build_member(RIOT, tier, main, sub)
    assert reg.errors == []
    assert reg.nickname == f"{RIOT} {expected}"


@pytest.mark.parametrize("tier, main, sub, message", [
    ("M", "MID", "", "마스터는 점수(LP)까지"),
    ("S", "MID", "ALL", "ALL은 주라인에만"),
    ("S", "", "TOP", "주라인을 적어주세요"),
    ("다이아몬드요", "MID", "", "티어를 알 수 없어요"),
    ("S", "원딜러", "", "주라인을 알 수 없어요"),
])
def test_errors(tier, main, sub, message):
    reg = build_member(RIOT, tier, main, sub)
    assert reg.nickname is None
    assert any(message in e for e in reg.errors)


def test_all_errors_collected_at_once():
    reg = build_member("닉네임만", "M", "", "ALL")
    assert len(reg.errors) == 4  # 닉네임, 마스터 점수, 주라인, 부라인 ALL


def test_riot_id_spacing_normalized():
    assert build_member("  Hide  on bush # KR1 ", "d", "mid").nickname == "Hide on bush#KR1 D MID"


def test_too_long_nickname():
    reg = build_member("가나다라마바사아자차카타파하가나다라#KR1", "M 999", "MID", "TOP")
    assert reg.nickname is None and "32자" in reg.errors[0]


def test_friend_and_alt():
    assert build_simple("Hide on bush", KIND_FRIEND).nickname == "Hide on bush 지인"
    assert build_simple(" Hide  on bush ", KIND_ALT).nickname == "Hide on bush 부계정"


# ---- 새로 추가: DB에 저장되는 칸

def test_member_fields_for_db():
    reg = build_member("Hide on bush#KR1", "다이아", "미드", "탑")
    assert (reg.kind, reg.riot_name, reg.riot_tag, reg.tier, reg.main_line, reg.sub_line) == (
        KIND_MEMBER, "Hide on bush", "KR1", "D", "MID", "TOP")
    assert build_member(RIOT, "P", "ALL", "TOP").sub_line is None   # ALL 이면 부라인 없음
    assert build_member(RIOT, "G", "AD", "AD").sub_line is None     # 같은 라인 두 번이면 하나만
    assert build_simple("Hide on bush#KR1", KIND_FRIEND).linked_name == "Hide on bush"


def test_opgg_url():
    assert opgg_url("Hide on bush", "KR1") == "https://op.gg/ko/lol/summoners/kr/Hide%20on%20bush-KR1"
    assert opgg_url("페이커", "KR1") == "https://op.gg/ko/lol/summoners/kr/%ED%8E%98%EC%9D%B4%EC%BB%A4-KR1"


# ---- 새로 추가: 기존 닉네임 읽기

@pytest.mark.parametrize("nick, riot, tier, main, sub", [
    ("Hide on bush#KR1 D MID/TOP", "Hide on bush#KR1", "D", "MID", "TOP"),
    ("페이커#KR1 C MID", "페이커#KR1", "C", "MID", None),
    ("a b c#tag GM JG/SUP", "a b c#tag", "GM", "JG", "SUP"),
    ("나#KR2 M13 AD", "나#KR2", "M13", "AD", None),
    ("올라인#0001 P ALL", "올라인#0001", "P", "ALL", None),
])
def test_parse_member_nickname(nick, riot, tier, main, sub):
    reg = parse_member_nickname(nick)
    assert reg is not None
    assert (reg.riot_id, reg.tier, reg.main_line, reg.sub_line, reg.nickname) == (riot, tier, main, sub, nick)


@pytest.mark.parametrize("nick", [
    "Hide on bush",                 # 태그·티어·라인 없음
    "Hide on bush D MID",           # 태그 없음
    "Hide on bush#KR1 다이아 MID",   # 티어 표기가 다름
    "Hide on bush#KR1 D 미드",       # 라인 표기가 다름
    "Hide on bush#KR1 D MID/ALL",   # ALL 은 주라인에만
    "Hide on bush#KR1 D ALL/TOP",
    "Hide on bush#KR1 M MID",       # 마스터 구간 숫자 없음
    "Hide on bush#KR1 D2 MID",      # 단계 숫자
    "#KR1 D MID",
    "",
])
def test_parse_member_nickname_rejects(nick):
    assert parse_member_nickname(nick) is None


def test_every_panel_nickname_can_be_read_back():
    """등록 패널이 만든 닉네임은 옮기기에서 항상 같은 정보로 다시 읽혀야 한다."""
    for tier in ("I", "골드", "M 250", "그마", "챌"):
        for main, sub in (("mid", "top"), ("ALL", ""), ("정글", "서폿"), ("AD", "")):
            made = build_member("Hide  on bush#KR 1", tier, main, sub)
            read = parse_member_nickname(made.nickname)
            assert read is not None
            assert (read.riot_id, read.tier, read.main_line, read.sub_line) == (
                made.riot_id, made.tier, made.main_line, made.sub_line)


def test_parse_simple_nickname():
    assert parse_simple_nickname("Hide on bush 지인", KIND_FRIEND).linked_name == "Hide on bush"
    assert parse_simple_nickname("Hide on bush 부계정", KIND_ALT).linked_name == "Hide on bush"
    assert parse_simple_nickname("Hide on bush 부계정", KIND_FRIEND) is None
    assert parse_simple_nickname("지인", KIND_FRIEND) is None
