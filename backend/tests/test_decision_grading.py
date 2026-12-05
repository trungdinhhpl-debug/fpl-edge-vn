"""Chấm khuyến nghị đã lưu bằng điểm thật — số dựng sẵn, đáp số tính tay.

Bản trước của trang Chất lượng mô hình không có phần chấm nào: có khuyến nghị
đã lưu thì luôn in "chưa cái nào rơi vào vòng đã kết thúc", kể cả khi vòng đã
xong từ lâu. Các test dưới đây khoá PHÉP CHẤM (thay người tự động, băng đội phó,
hit, bỏ trùng, lưu sau deadline) bằng dữ liệu có đáp số biết trước.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app import scoring
from app.models import (
    Gameweek,
    OptimizationRun,
    Player,
    PlayerGameweekStat,
    ProjectionSnapshot,
)
from app.services.decision_grading import best_xi, play_week
from app.services.model_performance import decision_metrics

GK, DEF, MID, FWD = 1, 2, 3, 4


# ------------------------------------------------------------- luật ra sân ----
def _team():
    """1 GK, 4 DEF, 4 MID, 2 FWD đá chính; dự bị GK, DEF, MID, FWD."""
    pos = {1: GK, 2: DEF, 3: DEF, 4: DEF, 5: DEF, 6: MID, 7: MID, 8: MID, 9: MID,
           10: FWD, 11: FWD, 12: GK, 13: DEF, 14: MID, 15: FWD}
    return list(range(1, 12)), [12, 13, 14, 15], pos


def test_autosub_takes_first_bench_player_who_keeps_a_legal_shape():
    starting, bench, pos = _team()
    week = {p: (2, 90) for p in range(1, 16)}
    week[9] = (0, 0)              # một tiền vệ không đá
    week[13] = (6, 90)            # hậu vệ dự bị đầu tiên: 5-3-2 vẫn hợp lệ
    # 10 người × 2 + 6 (người vào thay) + 2 (băng đội trưởng của số 10)
    assert play_week(starting, bench, 10, 11, pos, week) == 10 * 2 + 6 + 2


def test_goalkeeper_is_only_replaced_by_goalkeeper():
    starting, bench, pos = _team()
    week = {p: (2, 90) for p in range(1, 16)}
    week[1] = (0, 0)              # thủ môn chính không đá
    week[12] = (0, 0)             # thủ môn dự bị cũng không -> không ai thay được
    week[13] = (9, 90)            # hậu vệ dự bị KHÔNG được vào thay thủ môn
    assert play_week(starting, bench, 10, None, pos, week) == 10 * 2 + 2


def test_captain_armband_moves_to_vice_only_when_captain_did_not_play():
    starting, bench, pos = _team()
    week = {p: (2, 90) for p in range(1, 16)}
    week[10] = (0, 0)
    week[11] = (7, 90)
    week[13] = week[14] = (0, 0)  # hai người dự bị đầu không đá
    week[15] = (1, 90)            # tiền đạo dự bị vào thay số 10
    assert play_week(starting, bench, 10, 11, pos, week) == 9 * 2 + 7 + 1 + 7


def test_best_xi_is_legal_and_picks_the_captain_by_xp():
    _, _, pos = _team()
    squad = list(range(1, 16))
    xp = {p: 2.0 for p in squad}
    xp[14] = 9.0                  # tiền vệ dự bị cao nhất -> vào XI và đeo băng
    xp[9] = 0.0
    xi, bench, cap, vice = best_xi(squad, pos, xp)
    assert len(xi) == 11 and 14 in xi and 9 not in xi
    assert cap == 14
    assert pos[bench[0]] == GK    # thủ môn dự bị đứng đầu ghế như FPL


# ----------------------------------------------------------- tích hợp ---------
def _pick(players, t, n, skip=()):
    out = [p.id for p in players if p.element_type == t and p.id not in skip][:n]
    assert len(out) == n
    return out


def _deadline(gw: int) -> datetime:
    """DB demo đặt deadline theo ngày chạy seed — đặt lại cho đáp số cố định."""
    return datetime(2026, 8, 21, 17, 30, tzinfo=timezone.utc) + timedelta(days=7 * (gw - 1))


def _run(kind, gw, params, result, created):
    return OptimizationRun(
        kind=kind, start_gw=gw, horizon=1, model_version="t",
        params_json=json.dumps(params), result_json=json.dumps(result),
        created_at=created,
    )


def test_saved_recommendations_are_graded_against_real_points(db):
    before = datetime(2026, 8, 1, tzinfo=timezone.utc)       # trước deadline GW1
    after = datetime(2026, 8, 22, tzinfo=timezone.utc)       # sau deadline GW1

    players = db.scalars(select(Player).order_by(Player.id)).all()
    g = _pick(players, GK, 2)
    d = _pick(players, DEF, 5)
    m = _pick(players, MID, 5)
    f = _pick(players, FWD, 3)
    starting = [g[0], *d[:4], *m[:4], *f[:2]]
    bench = [g[1], d[4], m[4], f[2]]
    squad = starting + bench
    x = _pick(players, DEF, 1, skip=squad)[0]
    y, z = _pick(players, MID, 2, skip=squad)

    try:
        db.execute(delete(OptimizationRun))
        db.execute(delete(PlayerGameweekStat))
        db.execute(delete(ProjectionSnapshot).where(ProjectionSnapshot.gameweek <= 5))
        avg = {1: 40, 2: 10, 3: 10, 4: 10, 5: 10}
        for gw in db.scalars(select(Gameweek)).all():
            gw.finished = gw.id in avg
            gw.average_entry_score = avg.get(gw.id, 0)
            gw.deadline_time = _deadline(gw.id)

        def stat(pid, gw, pts, mins=90):
            db.add(PlayerGameweekStat(player_id=pid, gameweek=gw, fixture_id=900_000 + gw,
                                      minutes=mins, total_points=pts))

        # GW1: cả đội 2 điểm; m[3] không đá; DEF dự bị 6; đội trưởng f[0] 10
        for pid in squad:
            pts = {m[3]: 0, d[4]: 6, f[0]: 10}.get(pid, 2)
            stat(pid, 1, pts, 0 if pid == m[3] else 90)
        stat(x, 1, 8)
        stat(z, 1, 3)                                    # y không có dòng = 0 điểm
        # GW2–5: cả đội 1 điểm; GW2 riêng m[4] ghi 5
        for gw in (2, 3, 4, 5):
            for pid in squad:
                stat(pid, gw, 5 if (gw == 2 and pid == m[4]) else 1)
        # xP đóng băng GW2: m[4] cao nhất, m[3] thấp nhất -> XI GW2 khác XI đã khuyên
        for pid in squad:
            xp = {m[4]: 9.0, m[3]: 0.0, g[1]: 1.0}.get(pid, 2.0)
            db.add(ProjectionSnapshot(season=scoring.SEASON, gameweek=2, player_id=pid,
                                      xp=xp, model_version="t", is_locked=True,
                                      captured_at=before))

        other = squad[:-1] + [x]
        nxt = {"status": "Optimal", "gameweek": 1}
        db.add_all([
            # A: ra d[0] (2) vào x (8), không hit -> +6; bấm hai lần = một khuyến nghị
            _run("next_gw", 1, {"squad_ids": squad},
                 {**nxt, "transfers_out": [d[0]], "transfers_in": [x], "hits": 0,
                  "hit_cost": 0}, before),
            _run("next_gw", 1, {"squad_ids": squad},
                 {**nxt, "transfers_out": [d[0]], "transfers_in": [x], "hits": 0,
                  "hit_cost": 0}, before.replace(day=2)),
            # B: ra m[0], m[1] (4) vào y, z (0 + 3), một hit -> 3 − 4 − 4 = −5
            _run("next_gw", 1, {"squad_ids": other},
                 {**nxt, "transfers_out": [m[0], m[1]], "transfers_in": [y, z],
                  "hits": 1, "hit_cost": 4}, before),
            # C: khuyên giữ nguyên -> không vào điểm ròng
            _run("next_gw", 1, {"squad_ids": list(reversed(squad))},
                 {**nxt, "transfers_out": [], "transfers_in": [], "hits": 0,
                  "hit_cost": 0}, before),
            # D: lưu sau deadline -> không chấm
            _run("next_gw", 1, {"squad_ids": other[1:] + [y]},
                 {**nxt, "transfers_out": [m[2]], "transfers_in": [y], "hits": 0,
                  "hit_cost": 0}, after),
        ])
        lineup = {
            "status": "Optimal",
            "starting": [{"id": i} for i in starting],
            "bench": [{"id": i} for i in bench],
            "captain": f[0], "vice_captain": f[1], "squad_ids": squad,
        }
        db.add(_run("free_hit", 1, {}, {**lineup, "gameweek": 1, "xi_xp": 50.0}, before))
        # Bấm lại với một tiền đạo dự bị khác: 14/15 người trùng -> CÙNG một quyết
        # định, không phải mẫu thứ hai. (f[2] không vào sân nên điểm vẫn 44.)
        w = _pick(players, FWD, 1, skip=squad + [x, y, z])[0]
        near = {**lineup, "bench": [{"id": i} for i in bench[:3] + [w]],
                "squad_ids": squad[:-1] + [w]}
        db.add(_run("free_hit", 1, {}, {**near, "gameweek": 1}, before.replace(day=3)))
        db.add(_run("wildcard", 1, {}, {**lineup, "gameweeks": [1, 2, 3, 4, 5, 6]}, before))
        db.flush()

        rows = {r["metric"]: r for r in decision_metrics(db)["rows"]}

        net = rows["Điểm transfer ròng sau hit"]["result"]
        assert net["status"] == "ok"
        assert net["n"] == 2                                  # A (bỏ trùng) + B
        assert net["value"] == pytest.approx((6 - 5) / 2)
        assert "1 lần khuyên giữ nguyên" in net["note"]
        values = sorted(x["value"] for x in rows["Điểm transfer ròng sau hit"]["details"])
        assert values == [-5, 6]

        rate = rows["Tỷ lệ transfer tốt hơn roll"]["result"]
        assert rate["value"] == pytest.approx(0.5)

        # Free Hit GW1: 9 người × 2 + f[0] 10 + d[4] vào thay m[3] 6 + băng 10 = 44
        fh = rows["Điểm Free Hit tăng thêm"]["result"]
        assert fh["status"] == "ok"
        assert fh["value"] == pytest.approx(44 - 40)
        assert fh["n"] == 1                                  # hai đội gần trùng = một
        assert "1 quyết định độc lập từ 2 đội đã chấm" in fh["note"]
        fh_row = rows["Điểm Free Hit tăng thêm"]
        assert fh_row["by_version"] == [
            {"version": "t", "value": 4.0, "decisions": 1, "runs": 2, "current": False},
        ]
        assert fh_row["details"][0]["label"].startswith("2 đội gần trùng, từ +4 đến +4")
        # Engine đang chạy chưa có đội nào được chấm -> phải nói thẳng ra.
        assert "chưa có đội Free Hit nào được chấm" in fh_row["note"]
        assert "mới nhất là t" in fh_row["note"]

        # Wildcard: GW1 44; GW2 xếp theo xP đóng băng -> m[4] vào XI, đeo băng:
        # 10 × 1 + 5 + 5 = 20; GW3–5 đội đã khuyên: 11 + 1 = 12 mỗi vòng.
        wc = rows["Wildcard gain sau 5 vòng"]["result"]
        assert wc["status"] == "ok"
        assert wc["value"] == pytest.approx((44 + 20 + 36) - (40 + 40))
    finally:
        db.rollback()


def test_waiting_reason_names_the_round_it_waits_for(db):
    try:
        db.execute(delete(OptimizationRun))
        for gw in db.scalars(select(Gameweek)).all():
            gw.finished = False
            gw.deadline_time = _deadline(gw.id)
        db.add(_run("wildcard", 3, {}, {
            "status": "Optimal", "gameweeks": [3, 4, 5],
            "starting": [], "bench": [], "squad_ids": [1, 2, 3],
        }, datetime(2026, 8, 1, tzinfo=timezone.utc)))
        db.flush()
        rows = {r["metric"]: r for r in decision_metrics(db)["rows"]}
        why = rows["Wildcard gain sau 5 vòng"]["result"]["unlock"]
        assert "GW7" in why                     # 3 + 5 − 1: cần đủ 5 vòng
        assert "chưa cái nào rơi vào" not in why
    finally:
        db.rollback()


def _g(gw, value, ids, version="xp-0.6.0"):
    from app.services.decision_grading import Graded

    return Graded(gw=gw, value=value, label=f"đội {value}",
                  debug={"model_version": version,
                         "squad": [{"id": i} for i in ids]})


def test_near_duplicate_squads_are_one_decision():
    """25 đội Wildcard GW1 trên production chung trung bình 9,8/15 người — đếm
    từng lần bấm là đếm một quyết định nhiều lần."""
    from app.services.decision_grading import independent

    base = list(range(1, 16))
    clusters = independent([
        _g(1, -30, base),
        _g(1, -20, base[:12] + [16, 17, 18]),          # chung 12/15 -> cùng cụm
        _g(1, 10, base[:11] + [16, 17, 18, 19]),       # chung 11/15 -> cụm mới
        _g(1, 5, base, version="xp-0.10.0"),            # khác engine -> cụm mới
        _g(2, 0, base),                                 # khác vòng -> cụm mới
    ])
    assert [(c.gw, c.version, len(c.members), c.value) for c in clusters] == [
        (1, "xp-0.6.0", 2, -25),
        (1, "xp-0.6.0", 1, 10),
        (1, "xp-0.10.0", 1, 5),
        (2, "xp-0.6.0", 1, 0),
    ]


def test_versions_sort_by_number_not_by_text():
    from app.services.decision_grading import version_key

    assert sorted(["xp-0.10.0", "xp-0.9.0", "xp-0.6.0", "xp-0.18.0"], key=version_key) \
        == ["xp-0.6.0", "xp-0.9.0", "xp-0.10.0", "xp-0.18.0"]


def test_settings_are_written_next_to_the_score():
    """Đội khoá ba người là quyết định của người bấm — điểm phải ghi kèm điều đó."""
    from app.services.decision_grading import settings_text

    assert settings_text("wildcard", {"mode": "aggressive", "horizon": 8, "budget": 1000,
                                      "locked": [1, 2], "excluded": [], "eo_weight": 1.0}) \
        == "đuổi hạng, tối ưu 8 vòng, khoá 2, EO +1"
    assert settings_text("free_hit", {"mode": "max_ep", "budget": 950}) == "tối đa điểm, £95.0m"


def test_decisions_endpoint_is_read_only_and_checks_kind():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    r = client.get("/api/model/decisions/wildcard")
    assert r.status_code == 200
    assert {"saved", "distinct", "graded"} <= set(r.json())
    assert client.get("/api/model/decisions/long_term").status_code == 404
