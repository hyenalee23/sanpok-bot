"""기존 회원 옮기기: 지금 서버 닉네임을 읽어서 회원정보로 바꾼다 (ghost-bot → 샌폭봇).

디스코드와 상관없는 계산만 있다. 화면(버튼·메시지)은 cogs/register.py 에 있다.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from registration import (KIND_ALT, KIND_FRIEND, KIND_MEMBER, Registration, parse_member_nickname,
                          parse_simple_nickname)


@dataclass
class Person:
    """서버 회원 1명의 필요한 정보만."""
    user_id: int
    display_name: str   # 서버 닉네임 (없으면 디스코드 이름)
    role_ids: frozenset[int]
    bot: bool = False


@dataclass
class ImportPlan:
    ready: list[tuple[Person, Registration]] = field(default_factory=list)   # 옮길 사람
    already: list[Person] = field(default_factory=list)                      # 이미 DB에 있음 → 건너뜀
    bad: list[tuple[Person, str]] = field(default_factory=list)              # 형식이 안 맞음 (재등록 필요)
    unregistered: int = 0                                                    # 등록 역할이 없음

    def count(self, kind: str) -> int:
        return sum(1 for _, reg in self.ready if reg.kind == kind)


KIND_NAMES = {KIND_MEMBER: "회원", KIND_FRIEND: "지인", KIND_ALT: "부계정"}


def plan_import(
    people: Iterable[Person],
    *,
    member_role_id: int,
    friend_role_id: int,
    alt_role_id: int,
    existing_ids: set[int],
) -> ImportPlan:
    """누구를 어떻게 옮길지 계산한다 (저장은 하지 않음).

    등록 역할로 종류를 정한다: 회원 역할 → 회원 닉네임 형식, 지인·부계정 역할 → '이름 지인/부계정' 형식.
    역할이 여러 개면 회원 → 지인 → 부계정 순서로 본다.
    """
    plan = ImportPlan()
    for p in people:
        if p.bot:
            continue
        if member_role_id and member_role_id in p.role_ids:
            kind = KIND_MEMBER
        elif friend_role_id and friend_role_id in p.role_ids:
            kind = KIND_FRIEND
        elif alt_role_id and alt_role_id in p.role_ids:
            kind = KIND_ALT
        else:
            plan.unregistered += 1
            continue
        if p.user_id in existing_ids:
            plan.already.append(p)
            continue
        if kind == KIND_MEMBER:
            reg = parse_member_nickname(p.display_name)
            reason = "회원 닉네임 형식(닉네임#태그 티어 라인)이 아니에요"
        else:
            reg = parse_simple_nickname(p.display_name, kind)
            reason = f"'이름 {KIND_NAMES[kind]}' 형식이 아니에요"
        if reg is None:
            plan.bad.append((p, f"{KIND_NAMES[kind]} 역할이 있지만 {reason}"))
        else:
            plan.ready.append((p, reg))
    return plan


def plan_report(plan: ImportPlan) -> str:
    """운영진에게 첨부 파일로 보낼 전체 명단 (글자)."""
    lines = ["[형식이 안 맞는 사람: 재등록 필요]"]
    lines += [f"- {p.display_name} (ID {p.user_id}): {why}" for p, why in plan.bad] or ["- 없음"]
    lines += ["", "[옮겨질 사람]"]
    for p, reg in plan.ready:
        if reg.kind == KIND_MEMBER:
            detail = f"Riot ID {reg.riot_id} · 티어 {reg.tier} · 라인 {reg.main_line}" + (
                f"/{reg.sub_line}" if reg.sub_line else "")
        else:
            detail = f"{KIND_NAMES[reg.kind]} · {reg.linked_name}"
        lines.append(f"- {p.display_name} (ID {p.user_id}): {detail}")
    if not plan.ready:
        lines.append("- 없음")
    if plan.already:
        lines += ["", "[이미 등록돼 있어서 건너뜀]"]
        lines += [f"- {p.display_name} (ID {p.user_id})" for p in plan.already]
    return "\n".join(lines) + "\n"
