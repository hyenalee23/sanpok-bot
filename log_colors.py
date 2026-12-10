"""운영진 로그 채널의 유형별 색상. 임베드 왼쪽 세로 줄 색으로 보인다.

| 색 | 유형 |
| --- | --- |
| 파랑 | 🎙️ 음챗 자동 적립 |
| 초록 | ➕ 관리자 지급 |
| 주황 | ➖ 관리자 회수 |
| 노랑 | 🛒 상점 구매·연장 |
| 빨강 | ⚠️ 오류·환불 |
| 보라 | ⌛ 기간 만료 / ↩️ 재입장 복구 / ♾️ 기간 해제 |
| 회색 | 🏷️ 상품 등록·수정 / 🗑️ 판매 중단 / 📌 패널 게시 |
| 청록 | 🎟️ 사용권 사용 / 🎁 지급 / ↩️ 회수 / ♻️ 사용 취소 |
| 남색 | 📝 회원등록 / 📥 기존 회원 옮기기 (등록 기록 채널을 따로 정하지 않았을 때) |
"""
import discord


class LogColor:
    VOICE = discord.Color.blue()
    ADMIN_GRANT = discord.Color.green()
    ADMIN_REVOKE = discord.Color.orange()
    SHOP = discord.Color.gold()
    ERROR = discord.Color.red()
    ROLE = discord.Color.purple()
    SETTINGS = discord.Color.light_grey()
    ITEM = discord.Color.teal()
    MEMBER = discord.Color.blurple()
