"""기존 회원 옮기기 계산 테스트."""
from member_import import Person, plan_import, plan_report
from registration import KIND_ALT, KIND_FRIEND, KIND_MEMBER

MEMBER, FRIEND, ALT, OTHER = 10, 20, 30, 99


def person(uid, name, *roles, bot=False):
    return Person(uid, name, frozenset(roles), bot)


def test_plan_import_sorts_people():
    people = [
        person(1, "Hide on bush#KR1 D MID/TOP", MEMBER),
        person(2, "그냥닉네임", MEMBER),                       # 형식 안 맞음
        person(3, "Hide on bush 지인", FRIEND),
        person(4, "Hide on bush 부계정", ALT),
        person(5, "아무개", OTHER),                            # 등록 역할 없음
        person(6, "샌폭봇", MEMBER, bot=True),                  # 봇은 무시
        person(7, "이미등록#KR1 G AD", MEMBER),                 # DB에 이미 있음
        person(8, "Hide on bush#KR1 D MID", MEMBER, FRIEND),   # 역할 두 개 → 회원 우선
    ]
    plan = plan_import(people, member_role_id=MEMBER, friend_role_id=FRIEND, alt_role_id=ALT,
                       existing_ids={7})
    assert [p.user_id for p, _ in plan.ready] == [1, 3, 4, 8]
    assert (plan.count(KIND_MEMBER), plan.count(KIND_FRIEND), plan.count(KIND_ALT)) == (2, 1, 1)
    assert [p.user_id for p, _ in plan.bad] == [2]
    assert [p.user_id for p in plan.already] == [7]
    assert plan.unregistered == 1

    report = plan_report(plan)
    assert "그냥닉네임" in report and "Riot ID Hide on bush#KR1 · 티어 D · 라인 MID/TOP" in report


def test_unset_friend_alt_roles_are_ignored():
    plan = plan_import([person(1, "x 지인", FRIEND)], member_role_id=MEMBER, friend_role_id=0,
                       alt_role_id=0, existing_ids=set())
    assert plan.unregistered == 1 and not plan.ready
