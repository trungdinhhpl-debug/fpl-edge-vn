"""Trạng thái nguồn phải đọc từ DỮ LIỆU đã ghi, không từ cấu hình máy chủ web.

Engine chạy trong GitHub Actions — nơi có ODDS_API_KEY, PLAYER_ROLES_JSON… Máy
chủ web (Render) chỉ đọc DB nên không có mấy biến đó. Suy "đã bật" từ cấu hình
của máy đang trả lời thì trang cầu thủ luôn ghi "chưa cấu hình ODDS_API_KEY"
cạnh kèo vừa lấy, và "phần điều chỉnh theo vị trí tắt" cạnh 350 vai trò đang dùng.
"""
from datetime import datetime, timezone

from sqlalchemy import select

from app.config import settings
from app.engine import roles as roles_mod
from app.models import MarketOdds, Player, PlayerGoalOdds, PlayerRole


def test_roles_from_db_do_not_claim_adjustment_is_off(db, monkeypatch):
    monkeypatch.setattr(settings, "player_roles_json", "")
    players = db.scalars(select(Player)).all()
    mid = next(p for p in players if p.element_type == 3)
    try:
        db.execute(PlayerRole.__table__.delete())
        db.add(PlayerRole(player_id=mid.id, role="RW", raw_label="Right Winger",
                          source_name="nguồn thử", fetched_at=datetime.now(timezone.utc)))
        db.commit()
        table = roles_mod.load_roles(players, db=db)
        assert table.configured is True
        assert "PLAYER_ROLES_JSON" not in (table.detail or "")
        assert "tắt" not in (table.detail or "")
    finally:
        db.execute(PlayerRole.__table__.delete())
        db.commit()


def test_without_any_role_the_missing_file_is_still_explained(db, monkeypatch):
    """Chiều ngược lại: không nguồn nào có vai trò thì câu giải thích vẫn phải còn."""
    monkeypatch.setattr(settings, "player_roles_json", "")
    players = db.scalars(select(Player)).all()
    db.execute(PlayerRole.__table__.delete())
    db.commit()
    table = roles_mod.load_roles(players, db=db)
    assert table.configured is False
    assert table.detail


def test_goal_odds_rows_mean_enabled_even_without_key(db, monkeypatch):
    from app.services.xp_detail import source_status

    monkeypatch.setattr(settings, "odds_api_key", "")
    p = db.scalars(select(Player).limit(1)).one()
    fetched = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    try:
        db.execute(PlayerGoalOdds.__table__.delete())
        db.commit()
        assert source_status(db)["market"]["enabled"] is False

        db.add(PlayerGoalOdds(fixture_id=1, player_id=p.id, gameweek=1, prob=0.3,
                              fetched_at=fetched))
        db.commit()
        market = source_status(db)["market"]
        assert market["enabled"] is True
        assert market["has_rows"] is True
        assert market["last_fetched"].startswith("2026-12-01T09:00")
    finally:
        db.execute(PlayerGoalOdds.__table__.delete())
        db.commit()


def test_model_health_market_odds_follows_stored_rows(db, monkeypatch):
    from app.api.routes.health import model_health

    monkeypatch.setattr(settings, "odds_api_key", "")
    saved = [
        {c.name: getattr(r, c.name) for c in MarketOdds.__table__.columns}
        for r in db.scalars(select(MarketOdds)).all()
    ]
    try:
        db.execute(MarketOdds.__table__.delete())
        db.commit()
        assert model_health(db)["market_odds"]["enabled"] is False

        db.add(MarketOdds(fixture_id=987654, gameweek=1, team_h=1, team_a=2,
                          lam_home=1.4, lam_away=1.1,
                          fetched_at=datetime.now(timezone.utc)))
        db.commit()
        assert model_health(db)["market_odds"]["enabled"] is True
    finally:
        db.execute(MarketOdds.__table__.delete())
        for row in saved:
            db.add(MarketOdds(**row))
        db.commit()
