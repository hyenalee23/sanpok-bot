"""경고 공개 채널 공지 모양 테스트."""
from warning_notice import build_warning_embed


def fields(embed):
    return {f.name: f.value for f in embed.fields}


def test_first_warning_looks_like_mossbot():
    e = build_warning_embed(target_name="Hide on bush#KR1 D MID", target_mention="<@1>", target_avatar=None,
                            actor_mention="<@9> (자동)", reason="내전 늦은 취소", delta=1, total=1, previous=[])
    f = fields(e)
    assert e.title == "Hide on bush#KR1 D MID님에게 경고 1회를 추가했습니다."
    assert f["👮 담당자"] == "· <@9> (자동)" and f["👤 대상자"] == "· <@1>"
    assert f["📌 현재 누적 경고 수"] == "· 1회 (+1)"
    assert f["📜 최근 경고 기록 (3개만 표시됨)"] == "· 최근 기록이 없습니다."
    assert "2번 더" in f["❗ 곧 서버에서 추방됩니다! ❗"]


def test_third_warning_and_history():
    prev = [{"delta": 1, "reason": "manual", "memo": "노쇼", "created_at": "2026-12-09T21:00:00+09:00"},
            {"delta": 1, "reason": "late_cancel", "memo": None, "created_at": "2026-12-01T20:10:00+09:00"}]
    e = build_warning_embed(target_name="a", target_mention="<@1>", target_avatar=None, actor_mention="<@9>",
                            reason="x", delta=1, total=3, previous=prev)
    f = fields(e)
    assert f["📜 최근 경고 기록 (3개만 표시됨)"] == "· 12/09 21:00 (+1) 노쇼\n· 12/01 20:10 (+1) 내전 늦은 취소"
    assert "운영진 확인 후" in f["❗ 추방 대상입니다! ❗"]
