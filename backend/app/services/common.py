"""Shared service helpers: gameweek resolution, projection loading, team lookup."""
from __future__ import annotations

import json
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    ExpectedMinutes,
    Fixture,
    Gameweek,
    Player,
    PlayerProjection,
    Team,
)
from app.scoring import position_name
from app.services.departures import player_departed


def iso_utc(dt) -> str | None:
    """ISO-8601 kèm múi giờ rõ ràng. `None` vào thì `None` ra.

    SQLite không lưu `tzinfo`, nên mọi `DateTime` đọc ra khỏi DB đều **naive** và
    `.isoformat()` phát ra `"2026-08-21T17:30:00"` — không `Z`, không offset. Theo
    chuẩn ECMAScript, `new Date()` với chuỗi date-time không có offset phải hiểu là
    GIỜ ĐỊA PHƯƠNG, nên ở +07 mọi mốc thời gian trên web lệch đúng 7 tiếng: đo được
    "9 giờ trước" cho một lần chạy mô hình mới 1.7 giờ, và **đồng hồ đếm ngược hạn
    chót thiếu 7 tiếng** — mốc nguy hiểm nhất trong cả sản phẩm.

    Mọi thứ ghi vào các cột này đều là UTC (`datetime.now(timezone.utc)` ở phía ta,
    và FPL API cũng phát UTC), nên gắn UTC vào lúc đọc là khôi phục thông tin đã
    biết chứ không phải suy đoán. Giá trị đã có `tzinfo` thì giữ nguyên.
    """
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is None:
        from datetime import timezone

        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def team_lookup(db: Session) -> dict[int, Team]:
    return {t.id: t for t in db.scalars(select(Team)).all()}


def current_gameweek(db: Session) -> Gameweek | None:
    return db.scalar(select(Gameweek).where(Gameweek.is_current.is_(True)))


def next_gameweek(db: Session) -> Gameweek | None:
    nxt = db.scalar(select(Gameweek).where(Gameweek.is_next.is_(True)))
    if nxt:
        return nxt
    cur = current_gameweek(db)
    if cur:
        return db.get(Gameweek, cur.id + 1)
    return db.scalars(
        select(Gameweek).where(Gameweek.finished.is_(False)).order_by(Gameweek.id)
    ).first()


def pair_moves_by_position(out_ids: list[int], in_ids: list[int],
                           position_of: dict[int, int]) -> list[tuple[int, int | None]]:
    """Ghép mỗi người bán với một người mua CÙNG vị trí.

    Bộ giải trả về hai tập không thứ tự. Ghép theo chỉ số (zip) có thể in ra
    "bán hậu vệ, mua tiền vệ" — một nước FPL không cho làm. Ràng buộc đội hình
    bảo đảm số người mỗi vị trí khớp nhau, nên ghép trong từng vị trí luôn được.
    """
    remaining = list(in_ids)
    pairs: list[tuple[int, int | None]] = []
    for o in out_ids:
        match = next((i for i in remaining
                      if position_of.get(i) is not None
                      and position_of.get(i) == position_of.get(o)), None)
        if match is None and remaining:
            match = remaining[0]
        if match is not None:
            remaining.remove(match)
        pairs.append((o, match))
    return pairs


def planning_start_gw(db: Session) -> int:
    nxt = next_gameweek(db)
    return nxt.id if nxt else 1


def projections_for_gw(db: Session, gw: int) -> dict[int, PlayerProjection]:
    rows = db.scalars(
        select(PlayerProjection).where(PlayerProjection.gameweek == gw)
    ).all()
    return {r.player_id: r for r in rows}


def xmins_for_gw(db: Session, gw: int) -> dict[int, ExpectedMinutes]:
    rows = db.scalars(
        select(ExpectedMinutes).where(ExpectedMinutes.gameweek == gw)
    ).all()
    return {r.player_id: r for r in rows}


def horizon_xp(db: Session, gws: list[int]) -> dict[int, float]:
    rows = db.scalars(
        select(PlayerProjection).where(PlayerProjection.gameweek.in_(gws))
    ).all()
    out: dict[int, float] = defaultdict(float)
    for r in rows:
        out[r.player_id] += r.xp
    return out


def gw_fixture_count_by_team(db: Session, gw: int) -> dict[int, int]:
    row = db.get(Gameweek, gw)
    if row and row.fixture_count_by_team:
        return {int(k): v for k, v in json.loads(row.fixture_count_by_team).items()}
    return {}


def blank_double_gws(db: Session, from_gw: int, to_gw: int) -> dict[int, dict]:
    """Return {gw: {"blank": [team_ids], "double": [team_ids]}} in a range."""
    out: dict[int, dict] = {}
    for gw in range(from_gw, to_gw + 1):
        counts = gw_fixture_count_by_team(db, gw)
        if not counts:
            continue
        blanks = [tid for tid, c in counts.items() if c == 0]
        doubles = [tid for tid, c in counts.items() if c >= 2]
        if blanks or doubles:
            out[gw] = {"blank": blanks, "double": doubles}
    return out


def player_public(p: Player, team: Team | None) -> dict:
    """Base player fields shared by every response."""
    return {
        "id": p.id,
        "code": p.code,
        "name": p.web_name,
        "full_name": f"{p.first_name} {p.second_name}".strip(),
        "team_id": p.team_id,
        "team": team.short_name if team else "",
        "team_name": team.name if team else "",
        "position": position_name(p.element_type),
        "element_type": p.element_type,
        "price": round(p.now_cost / 10.0, 1),
        "selected_by_percent": p.selected_by_percent,
        "status": p.status,
        # Đã rời CLB là một trạng thái KHÁC với "không sẵn sàng": người chấn
        # thương sẽ trở lại, người đã sang Al Hilal thì không. Gắn ngay ở đây để
        # mọi phản hồi có cầu thủ đều phân biệt được, không phải đoán qua `news`.
        "departed": player_departed(p),
        "chance_of_playing": p.chance_of_playing_next_round,
        "news": p.news,
        "total_points": p.total_points,
        "form": p.form,
        "minutes": p.minutes,
        "photo_code": p.photo_code,
        "penalties_order": p.penalties_order,
    }
