"""운영진 확인.

운영진 = .env 의 STAFF_ROLE_IDS 역할(운영진·리더·매니저) 중 하나라도 가진 사람.
내전 개최, 웹 보드 편집, 경고 관리처럼 운영진만 하는 일은 모두 이 기준 하나로 판단한다.
(기존 포인트·상점·랭킹 관리 명령어는 지금처럼 '서버 관리' 권한 기준을 그대로 쓴다.)
"""
from collections.abc import Iterable

import discord
from discord import app_commands

from config import settings

NOT_STAFF_MESSAGE = "⛔ 운영진만 쓸 수 있어요."


def has_staff_role(role_ids: Iterable[int], staff_role_ids: Iterable[int] | None = None) -> bool:
    """가진 역할 ID 중에 운영진 역할이 하나라도 있으면 True. 웹에서도 이 함수를 쓴다."""
    staff = frozenset(settings.staff_role_ids if staff_role_ids is None else staff_role_ids)
    return any(rid in staff for rid in role_ids)


def is_staff(user: discord.abc.User | None) -> bool:
    """디스코드 회원이 운영진인지. 서버 밖(DM)에서 온 사용자는 운영진이 아니다."""
    if not isinstance(user, discord.Member):
        return False
    return has_staff_role(r.id for r in user.roles)


class NotStaff(app_commands.CheckFailure):
    """운영진이 아닌 사람이 운영진 명령어를 썼을 때."""


def staff_only():
    """슬래시 명령어에 붙이는 표시: @staff_only()

    운영진이 아니면 명령어가 실행되지 않고, bot.py 의 오류 처리에서 안내 문구를 보낸다.
    """

    async def predicate(interaction: discord.Interaction) -> bool:
        if not is_staff(interaction.user):
            raise NotStaff(NOT_STAFF_MESSAGE)
        return True

    return app_commands.check(predicate)
