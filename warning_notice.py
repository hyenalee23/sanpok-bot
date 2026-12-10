"""경고 공개 채널 공지 (모스봇 경고 공지와 같은 모양).

경고가 생길 때마다(늦은 취소, 앞으로 운영진 수동 경고 등) WARNING_CHANNEL_ID 채널에 올린다.
사유 · 담당자 · 대상자 · 현재 누적 경고 수 · 최근 경고 기록(3개) · 추방까지 남은 횟수
"""
from datetime import datetime

import discord

WARNING_LIMIT = 3          # 이만큼 쌓이면 추방 대상 (추방은 운영진이 확정)
RECENT_SHOWN = 3

REASON_LABELS = {
    "late_cancel": "내전 늦은 취소",
    "manual": "운영진 경고",
    "coupon": "경고차감권 사용",
    "clear": "운영진 해제",
    "migrated": "모스봇 경고 옮김",
    "rejoin_reset": "재입장 초기화",
}


def _record_line(row: dict) -> str:
    when = datetime.fromisoformat(row["created_at"]).strftime("%m/%d %H:%M")
    sign = f"+{row['delta']}" if row["delta"] > 0 else str(row["delta"])
    text = row["memo"] or REASON_LABELS.get(row["reason"], row["reason"])
    return f"· {when} ({sign}) {text}"


def build_warning_embed(
    *,
    target_name: str,          # 제목에 쓸 이름 (예: 서버 닉네임)
    target_mention: str,       # 대상자 칸 (멘션)
    target_avatar: str | None,
    actor_mention: str,        # 담당자 칸. 자동이면 봇 멘션 + '(자동)'
    reason: str,
    delta: int,
    total: int,                # 이번 경고까지 합친 누적
    previous: list[dict],      # 이번 경고를 뺀 최근 기록 (새 것부터)
) -> discord.Embed:
    verb = "추가했습니다" if delta > 0 else "차감했습니다"
    embed = discord.Embed(
        title=f"{target_name}님에게 경고 {abs(delta)}회를 {verb}.",
        color=discord.Color.orange() if delta > 0 else discord.Color.green(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="📌 사유", value=reason, inline=False)
    embed.add_field(name="👮 담당자", value=f"· {actor_mention}", inline=True)
    embed.add_field(name="👤 대상자", value=f"· {target_mention}", inline=True)
    sign = f"+{delta}" if delta > 0 else str(delta)
    embed.add_field(name="📌 현재 누적 경고 수", value=f"· {total}회 ({sign})", inline=False)
    recent = "\n".join(_record_line(r) for r in previous[:RECENT_SHOWN]) or "· 최근 기록이 없습니다."
    embed.add_field(name=f"📜 최근 경고 기록 ({RECENT_SHOWN}개만 표시됨)", value=recent, inline=False)
    left = WARNING_LIMIT - total
    if left <= 0:
        embed.add_field(name="❗ 추방 대상입니다! ❗",
                        value=f"· 경고 {WARNING_LIMIT}회가 쌓여서 운영진 확인 후 서버에서 추방됩니다.", inline=False)
    elif delta > 0:
        embed.add_field(name="❗ 곧 서버에서 추방됩니다! ❗",
                        value=f"· 경고를 {left}번 더 받으면 경고 누적으로 인해 서버에서 추방됩니다.", inline=False)
    if target_avatar:
        embed.set_thumbnail(url=target_avatar)
    embed.set_footer(text="샌폭봇 경고 시스템")
    return embed
