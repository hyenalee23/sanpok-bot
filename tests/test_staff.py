"""운영진 확인 테스트."""
import asyncio
from types import SimpleNamespace

import discord
import pytest

import staff

STAFF = {1574046838997262477, 1577264893927751693, 1574046838997262478}


def test_has_staff_role():
    assert staff.has_staff_role([111, 1577264893927751693], STAFF)   # 리더
    assert staff.has_staff_role([1574046838997262478], STAFF)        # 매니저
    assert not staff.has_staff_role([111, 222], STAFF)
    assert not staff.has_staff_role([], STAFF)
    assert not staff.has_staff_role([1574046838997262477], set())    # 설정이 비어 있으면 아무도 아님


def _fake_member(monkeypatch, role_ids):
    """진짜 디스코드 연결 없이 역할만 가진 회원을 만든다."""
    member = object.__new__(discord.Member)
    roles = [SimpleNamespace(id=r) for r in role_ids]
    monkeypatch.setattr(discord.Member, "roles", property(lambda _: roles))
    return member


def test_is_staff(monkeypatch):
    monkeypatch.setattr(staff, "settings", SimpleNamespace(staff_role_ids=frozenset(STAFF)))
    assert staff.is_staff(_fake_member(monkeypatch, [999, 1574046838997262477]))
    assert not staff.is_staff(_fake_member(monkeypatch, [999]))
    # 서버 밖(DM)에서 온 사용자
    assert not staff.is_staff(SimpleNamespace(roles=[SimpleNamespace(id=1574046838997262477)]))
    assert not staff.is_staff(None)


def test_staff_only_blocks_non_staff(monkeypatch):
    check = staff.staff_only()(lambda: None).__discord_app_commands_checks__[0]
    monkeypatch.setattr(staff, "is_staff", lambda user: user == "운영진")
    assert asyncio.run(check(SimpleNamespace(user="운영진"))) is True
    with pytest.raises(staff.NotStaff):
        asyncio.run(check(SimpleNamespace(user="일반 회원")))
