"""Lỗi tìm được khi soát toàn bộ các tab ngày 04/12/2026.

  * Dòng dự báo của vòng ĐÃ QUA vẫn ở trong `player_projections` (engine chỉ
    xoá–ghi lại các vòng sắp tới). Trang cầu thủ lấy horizon[0] làm "vòng tới"
    nên đọc GW1 suốt mùa; Lịch chip ghi "Tầm dự báo: GW1–21".
  * "Tối ưu vòng tới" ghép người bán/mua bằng zip → in ra nước khác vị trí.
  * Nguồn Championship: ngưỡng 6.000 phút chỉ đúng trước mùa.
"""
from sqlalchemy import select

from app.models import Gameweek, Player, PlayerProjection
from app.services.chip_calendar import projection_horizon
from app.services.common import pair_moves_by_position, planning_start_gw
from app.services.players import player_detail


def _start_at(db, gw: int) -> None:
    for g in db.scalars(select(Gameweek)).all():
        g.is_next = g.id == gw
        g.is_current = g.id == gw - 1
    db.flush()


def test_player_detail_and_chip_horizon_skip_past_rounds(db):
    try:
        pid = db.scalars(select(PlayerProjection.player_id)).first()
        assert pid is not None, "seed demo phải có dự báo"
        gws = sorted(db.scalars(
            select(PlayerProjection.gameweek).where(PlayerProjection.player_id == pid)
        ).all())
        start = gws[0] + 1                      # coi vòng nhỏ nhất là vòng đã qua
        _start_at(db, start)
        assert planning_start_gw(db) == start

        d = player_detail(db, pid)
        assert d["horizon"], "vẫn còn các vòng sắp tới"
        assert d["horizon"][0]["gameweek"] == start
        assert all(h["gameweek"] >= start for h in d["horizon"])
        # kết luận "xP 5 vòng" tính trên đúng 5 vòng sắp tới
        assert d["verdict"]["xp_next5"] == round(sum(h["xp"] for h in d["horizon"][:5]), 1)

        lo, hi = projection_horizon(db)
        assert lo == start and hi == max(gws)
    finally:
        db.rollback()


def test_transfers_pair_within_position():
    pos = {1: 2, 2: 3, 10: 3, 20: 2}            # 1,20 hậu vệ · 2,10 tiền vệ
    # bộ giải trả về hai tập không thứ tự: zip sẽ ghép DEF→MID, MID→DEF
    assert pair_moves_by_position([1, 2], [10, 20], pos) == [(1, 20), (2, 10)]
    # thiếu thông tin vị trí: vẫn ghép hết, không mất nước nào
    assert pair_moves_by_position([1, 99], [10, 20], pos) == [(1, 20), (99, 10)]
    assert pair_moves_by_position([1], [], pos) == [(1, None)]


def test_next_gw_explanations_pair_by_position(db, monkeypatch):
    from app.services import team as team_svc

    defs = db.scalars(select(Player).where(Player.element_type == 2).limit(2)).all()
    mids = db.scalars(select(Player).where(Player.element_type == 3).limit(2)).all()
    d_out, d_in = defs
    m_out, m_in = mids

    def fake_solver(*_a, **_k):
        return {"transfers_out": [d_out.id, m_out.id],
                "transfers_in": [m_in.id, d_in.id],        # thứ tự "sai" như bộ giải
                "starting": [], "captain": None}

    monkeypatch.setattr(team_svc, "next_gw_transfer", fake_solver)
    monkeypatch.setattr(team_svc, "_compare_roll_vs_act", lambda *a, **k: {})
    res = team_svc.optimize_next_gw(db, [d_out.id, m_out.id], bank=0, free_transfers=2)
    pairs = {(e["out"]["id"], e["in"]["id"]) for e in res["explanations"]}
    assert pairs == {(d_out.id, d_in.id), (m_out.id, m_in.id)}


def test_championship_keeps_this_seasons_promoted_teams_mid_season(db, monkeypatch):
    """Giữa mùa mọi đội đều vượt 6.000 phút; đội đã nhận diện cho mùa này vẫn là
    đội mới lên hạng, không phải "0 đội khớp → error" ở mỗi lượt sync."""
    import app.providers.championship as champ
    from app.config import settings
    from app.ingestion import fpl_sync
    from app.models import ChampionshipStats, Fixture, Team

    try:
        monkeypatch.setattr(settings, "championship_enabled", True)
        first = db.scalars(select(Fixture).where(Fixture.kickoff_time.isnot(None))
                           .order_by(Fixture.kickoff_time)).first()
        season = champ.season_code(first.kickoff_time.year)
        team = db.scalars(select(Team)).first()
        for p in db.scalars(select(Player)).all():
            p.minutes = 1200                         # mọi đội đã đá ~13 vòng
        db.query(ChampionshipStats).delete()
        db.add(ChampionshipStats(
            team_id=team.id, source_team_name=team.name, season=season, played=46,
            goals_for=80, goals_against=40, attack_index=1.2, defence_index=1.1,
            source_name="football-data.co.uk", source_url="x",
        ))
        db.flush()

        Row = type("Row", (), {})
        row = Row()
        row.name, row.played, row.goals_for, row.goals_against = team.name, 46, 90, 30
        row.gf_per_game, row.ga_per_game = 90 / 46, 30 / 46
        other = Row()
        other.name, other.played, other.goals_for, other.goals_against = "Nobody FC", 46, 50, 60
        other.gf_per_game, other.ga_per_game = 50 / 46, 60 / 46
        monkeypatch.setattr(champ, "fetch_championship_table",
                            lambda year: ([row, other], "https://example.invalid"))
        monkeypatch.setattr(db, "commit", db.flush)

        out = fpl_sync.sync_championship(db)
        assert out["matched"] == 1
        stats = db.scalars(select(ChampionshipStats)).one()
        assert stats.goals_for == 90                 # được làm mới, không chỉ giữ nguyên
    finally:
        db.rollback()
