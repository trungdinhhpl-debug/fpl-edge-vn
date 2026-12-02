"""Siêu tiên tri — khoá phần toán điểm kỳ vọng sau trận và phép thử "phút thật".

Hai điều cần giữ nguyên:
  * điểm tiên tri chỉ dùng thứ ĐÃ XẢY RA nhưng KHÔNG lấy bonus hay 11m hỏng (hai
    thứ đó lọt kết quả dứt điểm vào "dự báo");
  * trang không gọi mạng thật trong test, và một vòng lấy số liệu hỏng không kéo
    sập cả báo cáo.
"""
import math

import pytest
from sqlalchemy import select

from app.services.oracle import (
    expected_appearance,
    expected_half_conceded,
    oracle_points,
    oracle_report,
    xp_with_actual_minutes,
)


def _explain(*fixtures):
    """explain giống FPL: mỗi trận một mục, phút nằm trong identifier 'minutes'."""
    out = []
    for fid, mins, extra in fixtures:
        stats = [{"identifier": "minutes", "points": 2 if mins >= 60 else 1, "value": mins}]
        stats += [
            {"identifier": k, "points": p, "value": 1} for k, p in (extra or {}).items()
        ]
        out.append({"fixture": fid, "stats": stats})
    return out


# ------------------------------------------------------------------ toán -------
def test_expected_half_conceded_matches_brute_force():
    assert expected_half_conceded(0.0) == 0.0
    for lam in (0.3, 1.0, 2.4):
        brute = sum(
            (k // 2) * math.exp(-lam) * lam ** k / math.factorial(k) for k in range(60)
        )
        assert expected_half_conceded(lam) == pytest.approx(brute, rel=1e-9)


def test_oracle_points_full_match_defender():
    stats = {"expected_goals": "0.20", "expected_assists": "0.10",
             "expected_goals_conceded": "1.00"}
    explain = _explain((1, 90, {"defensive_contribution": 2}))
    got = oracle_points(stats, explain, element_type=2)

    assert got["appearance"] == 2
    assert got["goals"] == pytest.approx(6 * 0.2)
    assert got["assists"] == pytest.approx(3 * 0.1)
    assert got["clean_sheet"] == pytest.approx(4 * math.exp(-1.0))
    assert got["conceded"] == pytest.approx(-expected_half_conceded(1.0))
    assert got["realized"] == 2
    assert got["total"] == pytest.approx(
        2 + 1.2 + 0.3 + 4 * math.exp(-1.0) - expected_half_conceded(1.0) + 2
    )


def test_oracle_points_sub_cameo_gets_no_clean_sheet():
    stats = {"expected_goals": "0", "expected_assists": "0",
             "expected_goals_conceded": "0.1"}
    got = oracle_points(stats, _explain((1, 20, None)), element_type=2)
    assert got["appearance"] == 1
    assert got["clean_sheet"] == 0


def test_oracle_points_zero_minutes_is_zero():
    got = oracle_points({"expected_goals": "0.5"}, _explain((1, 0, None)), 4)
    assert got["total"] == 0


def test_oracle_excludes_bonus_and_missed_penalties():
    """Bonus theo BPS, BPS theo bàn thật; 11m hỏng đã nằm trong xG. Lấy vào là gian lận kép."""
    stats = {"expected_goals": "0.79"}
    explain = _explain((1, 90, {"bonus": 3, "penalties_missed": -2, "yellow_cards": -1}))
    got = oracle_points(stats, explain, element_type=4)
    assert got["realized"] == -1          # chỉ thẻ vàng
    assert got["total"] == pytest.approx(2 + 4 * 0.79 - 1)


def test_oracle_double_gameweek_splits_xgc_by_minutes():
    """Vòng đôi: stats là TỔNG hai trận, sạch lưới phải tính riêng từng trận."""
    stats = {"expected_goals_conceded": "2.00"}
    got = oracle_points(stats, _explain((1, 90, None), (2, 90, None)), element_type=2)
    assert got["appearance"] == 4
    assert got["clean_sheet"] == pytest.approx(2 * 4 * math.exp(-1.0))


# ------------------------------------------------------- phép thử phút thật ----
def test_actual_minutes_zero_means_zero_points():
    assert xp_with_actual_minutes(6.0, 85, 0.95, [0]) == 0.0
    assert xp_with_actual_minutes(6.0, 85, 0.95, []) == 0.0


def test_actual_minutes_more_minutes_more_points():
    a = xp_with_actual_minutes(5.0, 85, 0.95, [30])
    b = xp_with_actual_minutes(5.0, 85, 0.95, [90])
    assert 0 < a < b
    # người dự bị mô hình cho ít phút, nhưng thật ra đá trọn trận: phải tăng mạnh
    bench = xp_with_actual_minutes(1.0, 25, 0.15, [90])
    assert bench > 2.0


def test_expected_appearance_bounds():
    assert expected_appearance(0, 0) == 0
    assert 1.7 < expected_appearance(88, 0.97) <= 2.0
    assert expected_appearance(20, 0.0) == pytest.approx(1.0)


def test_constant_form_is_not_scored():
    """Vòng 1: FPL đặt form = 0 cho mọi người. Top-10 của một hằng số là thứ tự
    đọc từ database, không phải dự báo — phải để trống, không in 20%."""
    from app.services.oracle import _Row, _score

    rows = [
        _Row(gw=1, model_version="t", xp=float(i), form=0.0, actual=float(i % 9),
             minutes=90, oracle=float(i), xp_minutes=float(i), snapshot_actual=None)
        for i in range(40)
    ]
    sc = _score(rows, "form")
    assert sc["spearman"] is None and sc["top10_gw_mean"] is None and sc["mae"] is None
    assert _score(rows, "model")["top10_gw_mean"] is not None


def test_diagnostics_uses_only_odds_fetched_before_deadline(db):
    """Giá lấy sau deadline đã biết đội hình — đưa vào là so gian lận."""
    from datetime import datetime, timedelta, timezone

    from app import scoring
    from app.models import (
        Gameweek,
        Player,
        PlayerGoalOdds,
        PlayerProjection,
        ProjectionSnapshot,
    )
    from app.services.oracle import diagnostics

    try:
        db.query(ProjectionSnapshot).delete()
        db.query(PlayerGoalOdds).delete()
        db.query(PlayerProjection).filter(PlayerProjection.gameweek == 1).delete()
        gw = db.get(Gameweek, 1)
        gw.finished, gw.data_checked = True, True
        dl = datetime(2026, 8, 21, 17, 30, tzinfo=timezone.utc)
        gw.deadline_time = dl
        players = db.scalars(select(Player).limit(40)).all()
        live = {}
        for i, p in enumerate(players):
            stats = {"expected_goals": f"{0.02 * i:.2f}", "minutes": 90, "starts": 1,
                     "total_points": 2 + i % 4}
            live[p.id] = {"stats": stats, "explain": _explain((1, 90, None))}
            db.add(ProjectionSnapshot(
                season=scoring.SEASON, gameweek=1, player_id=p.id, xp=3.0,
                xmins=85.0, p_start=0.9, model_version="t", is_locked=True,
                captured_at=dl - timedelta(hours=5),
            ))
            # nửa trước deadline, nửa sau
            fetched = dl - timedelta(hours=10) if i % 2 == 0 else dl + timedelta(hours=1)
            db.add(PlayerGoalOdds(
                fixture_id=1, player_id=p.id, gameweek=1, prob=0.0,
                prob_raw=0.05 + 0.01 * i, fetched_at=fetched,
            ))
            # Thành phần xP: 32 dòng đầu cùng lần chạy với bản đóng băng (xP khớp),
            # 4 dòng là lần chạy khác (xP lệch) -> phải bị loại, 4 dòng không có.
            if i < 32:
                db.add(PlayerProjection(
                    player_id=p.id, gameweek=1, xp=3.0, xp_appearance=1.8,
                    xp_goals=0.6, xp_assists=0.3, xp_clean_sheet=0.2, xp_saves=0.0,
                    xp_bonus=0.2, xp_defcon=0.1, xp_negative=-0.2, model_version="t",
                ))
            elif i % 2 == 0:
                db.add(PlayerProjection(player_id=p.id, gameweek=1, xp=5.0,
                                        model_version="t"))
        db.flush()

        out = diagnostics(db, live=lambda g, c: live)
        assert out["freshness"][0]["hours_before_deadline"] == pytest.approx(5.0)
        assert out["goal_odds"]["rows_before_deadline"] == 20
        assert out["goal_odds"]["all"]["n"] == 20
        assert out["minutes"]["summary"]["rows"] == 40

        bias = out["bias"]
        assert bias["components_matched"] == 32
        assert bias["components_mismatched"] == 4          # i = 32, 34, 36, 38
        overall = bias["all"]["overall"]
        assert overall["n"] == 40
        assert overall["n_with_components"] == 32
        # explain chỉ có 90 phút = 2 điểm ra sân, không bàn, không kiến tạo
        comps = overall["components"]
        assert comps["appearance"]["gap"] == pytest.approx(0.2)
        assert comps["goals"]["gap"] == pytest.approx(-0.6)
        assert comps["other"]["model"] == pytest.approx(0.0, abs=1e-9)
        assert bias["latest_version"]["version"] == "t"
        assert [b["position"] for b in bias["all"]["by_position"]] == ["GK", "DEF", "MID", "FWD"]
    finally:
        db.rollback()


def test_actual_components_and_version_order():
    from app.services.oracle import _version_key, actual_components

    explain = _explain(
        (1, 90, {"goals_scored": 5, "bonus": 3, "yellow_cards": -1, "mystery_stat": 1}),
        (2, 30, {"assists": 3}),
    )
    got = actual_components(explain)
    assert got["appearance"] == 3          # 2 (90') + 1 (30')
    assert got["goals"] == 5 and got["assists"] == 3 and got["bonus"] == 3
    assert got["negative"] == -1
    assert got["other"] == 1               # identifier lạ không bị mất
    # so phiên bản theo SỐ: 0.14 mới hơn 0.9
    assert _version_key("xp-0.14.0") > _version_key("xp-0.9.0")


# ------------------------------------------------------------------ báo cáo ----
def test_report_ladder_and_failed_gameweek(db):
    """Dữ liệu dựng sẵn: điểm thật = đúng điểm tiên tri, nên tiên tri phải đứng đầu.

    Một nhóm cầu thủ mô hình cho xP cao nhưng thật ra ngồi dự bị — đó là lỗi
    phút thi đấu, nên phép thử "phút thật" phải sửa được phần đó.
    """
    from app import scoring
    from app.models import Gameweek, Player, ProjectionSnapshot

    try:
        db.query(ProjectionSnapshot).delete()
        gw1 = db.get(Gameweek, 1)
        gw2 = db.get(Gameweek, 2)
        assert gw1 is not None and gw2 is not None, "seed demo phải có vòng 1 và 2"
        gw1.finished, gw1.data_checked = True, True
        gw2.finished, gw2.data_checked = True, True

        players = db.scalars(select(Player).limit(40)).all()
        assert len(players) == 40
        live = {}
        for i, p in enumerate(players):
            benched = i % 5 == 0
            xg = 0.02 * i
            mins = 0 if benched else 90
            stats = {"expected_goals": f"{xg:.2f}", "expected_assists": "0",
                     "expected_goals_conceded": "1.5", "minutes": mins}
            explain = _explain((1, mins, None))
            stats["total_points"] = round(
                oracle_points(stats, explain, p.element_type)["total"]
            )
            live[p.id] = {"stats": stats, "explain": explain}
            db.add(ProjectionSnapshot(
                season=scoring.SEASON, gameweek=1, player_id=p.id,
                # mô hình: đúng thứ tự xG nhưng không biết ai dự bị
                xp=3.0 + 0.02 * i + (2.0 if benched else 0.0),
                xmins=80.0, p_start=0.9, baseline_form=float(i % 7),
                model_version="xp-test", is_locked=True,
            ))
            # vòng 2 có snapshot nhưng lấy số liệu hỏng
            db.add(ProjectionSnapshot(
                season=scoring.SEASON, gameweek=2, player_id=p.id, xp=1.0,
                xmins=80.0, p_start=0.9, model_version="xp-test", is_locked=True,
            ))
        db.flush()

        def fake_live(gw, cacheable):
            if gw == 2:
                raise RuntimeError("FPL 503")
            return live

        out = oracle_report(db, live=fake_live)
        assert out["sample"]["gameweeks"] == [1]
        assert out["sample"]["gameweeks_failed"] == [2]
        assert out["sample"]["n"] == 40

        ladder = {x["key"]: x for x in out["ladder"]}
        assert ladder["oracle"]["spearman"] > 0.95
        assert ladder["model_minutes"]["spearman"] > ladder["model"]["spearman"]
        assert ladder["oracle"]["top10_gw_mean"] >= ladder["model"]["top10_gw_mean"]
        assert out["gap"] is not None
        assert 0 < out["gap"]["minutes_closed"] <= 1

        # thước chấm: chấm mô hình bằng điểm tiên tri cũng phải ra số
        assert out["ruler"]["model_vs_oracle"] is not None
        assert out["by_gameweek"][0]["gameweek"] == 1
    finally:
        db.rollback()
