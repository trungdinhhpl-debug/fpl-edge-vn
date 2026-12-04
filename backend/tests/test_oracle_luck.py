"""Bảng may/xui của trang Siêu tiên tri.

Giữ nguyên ba điều:
  * may/xui = điểm thật − (điểm tiên tri + bonus thật): bonus không bao giờ được
    tính là may hay xui;
  * phần chênh tách đúng hai nguồn — dứt điểm (tấn công) và thủng lưới (phòng
    ngự) — và hai nguồn cộng lại bằng tổng;
  * người đá ít bị loại, một vòng lấy số liệu hỏng không kéo sập cả bảng.
"""
import pytest
from sqlalchemy import select

from app.services import oracle
from app.services.oracle import luck_table, round_state

# bản thật — conftest thay `oracle.fpl_round_status` bằng bản không gọi mạng
_real_fpl_round_status = oracle.fpl_round_status


def _fx(mins, extra=None):
    """Một trận trong `explain` của FPL; điểm ra sân tự suy từ phút."""
    stats = [{"identifier": "minutes", "points": 2 if mins >= 60 else 1, "value": mins}]
    stats += [{"identifier": k, "points": p, "value": 1} for k, p in (extra or {}).items()]
    return [{"fixture": 1, "stats": stats}]


def _el(mins, xg=0.0, xa=0.0, xgc=0.0, goals=0, assists=0, extra=None, total=None):
    explain = _fx(mins, extra)
    stats = {"minutes": mins, "expected_goals": f"{xg:.2f}",
             "expected_assists": f"{xa:.2f}", "expected_goals_conceded": f"{xgc:.2f}",
             "goals_scored": goals, "assists": assists}
    stats["total_points"] = total if total is not None else sum(
        s["points"] for s in explain[0]["stats"]
    )
    return {"stats": stats, "explain": explain}


def test_luck_table_signs_split_and_filters(db):
    from app.models import Gameweek, Player

    try:
        for g in db.scalars(select(Gameweek)).all():
            g.finished = False
        gw1, gw2, gw3 = (db.get(Gameweek, i) for i in (1, 2, 3))
        assert None not in (gw1, gw2, gw3), "seed demo phải có vòng 1–3"
        for g in (gw1, gw2, gw3):
            g.finished, g.data_checked = True, True
        db.flush()       # phiên test tắt autoflush

        fwds = db.scalars(select(Player).where(Player.element_type == 4).limit(3)).all()
        defs = db.scalars(select(Player).where(Player.element_type == 2).limit(1)).all()
        assert len(fwds) == 3 and len(defs) == 1
        unlucky, lucky, cameo = fwds
        defender = defs[0]

        def week():
            return {
                # xG 1.0 mỗi trận, không ghi bàn: xui ~4 điểm/trận
                unlucky.id: _el(90, xg=1.0),
                # xG 0.1, ghi 1 bàn + 3 bonus: may ~3.6 điểm/trận, bonus KHÔNG tính
                lucky.id: _el(90, xg=0.1, goals=1,
                              extra={"goals_scored": 4, "bonus": 3}),
                # đá 20 phút mỗi vòng: dưới ngưỡng 60 phút/vòng → bị loại
                cameo.id: _el(20, xg=0.9),
                # hậu vệ: đội đối phương tạo 2.0 xG mà vẫn sạch lưới → may phòng ngự
                defender.id: _el(90, xgc=2.0, extra={"clean_sheets": 4}),
            }

        def fake_live(gw, cacheable):
            if gw == 3:
                raise RuntimeError("FPL 503")
            return week()

        out = luck_table(db, last=3, live=fake_live)
        assert out["gameweeks"] == [1, 2]
        assert out["gameweeks_failed"] == [3]
        assert out["min_minutes"] == 120

        rows = {r["id"]: r for r in out["players"]}
        assert cameo.id not in rows
        assert set(rows) == {unlucky.id, lucky.id, defender.id}

        u = rows[unlucky.id]
        assert u["luck"] == pytest.approx(-8.0, abs=0.05)
        assert u["attack_luck"] == pytest.approx(-8.0, abs=0.05)
        assert u["defence_luck"] == 0
        assert u["goals"] == 0 and u["xg"] == pytest.approx(2.0)

        lk = rows[lucky.id]
        assert lk["bonus"] == 6
        # thật = 2×(2 + 4 + 3) = 18; đáng được = 2×(2 + 0.4) + 6 bonus = 10.8
        assert lk["actual"] == 18
        assert lk["deserved"] == pytest.approx(10.8, abs=0.05)
        assert lk["luck"] == pytest.approx(7.2, abs=0.05)

        d = rows[defender.id]
        assert d["defence_luck"] > 0 and d["attack_luck"] == 0
        assert d["luck"] == pytest.approx(d["defence_luck"], abs=0.05)

        # sắp xếp: xui nhất đứng đầu
        assert out["players"][0]["id"] == unlucky.id
        lucks = [r["luck"] for r in out["players"]]
        assert lucks == sorted(lucks)

        # tổng hai nguồn bằng phần chênh (không có khoản thứ ba lọt vào)
        for r in out["players"]:
            assert r["attack_luck"] + r["defence_luck"] == pytest.approx(r["luck"], abs=0.11)
    finally:
        db.rollback()


def test_luck_table_window_takes_latest_finished(db):
    from app.models import Gameweek

    try:
        for g in db.scalars(select(Gameweek)).all():
            g.finished, g.is_current = False, False
        for i in (1, 2, 3):
            db.get(Gameweek, i).finished = True
        db.get(Gameweek, 4).is_current = True      # vòng 4 đang đá dở
        db.flush()
        seen = []

        def fake_live(gw, cacheable):
            seen.append(gw)
            return {}

        out = luck_table(db, last=2, live=fake_live)
        assert sorted(seen) == [2, 3]
        assert out["gameweeks"] == [2, 3]
        assert out["players"] == []
        assert out["in_progress_gameweek"] == 4

        db.get(Gameweek, 4).finished = True       # FPL chốt xong vòng 4
        db.flush()
        out = luck_table(db, last=1, live=fake_live)
        assert out["gameweeks"] == [4]
        assert out["in_progress_gameweek"] is None
    finally:
        db.rollback()


def _stale_db(db):
    """DB như lúc chưa sync: vòng 1–3 chốt, vòng 4 đang là vòng hiện tại, chưa chốt."""
    from app.models import Gameweek

    for g in db.scalars(select(Gameweek)).all():
        g.finished, g.data_checked, g.is_current = False, False, False
    for i in (1, 2, 3):
        g = db.get(Gameweek, i)
        g.finished, g.data_checked = True, True
    db.get(Gameweek, 4).is_current = True
    db.flush()


def test_luck_table_takes_round_fpl_closed_before_sync(db):
    """FPL đã chốt vòng 4 mà DB chưa sync: bảng phải có vòng 4 ngay."""
    try:
        _stale_db(db)
        seen = []

        def fake_live(gw, cacheable):
            seen.append((gw, cacheable))
            return {}

        def fpl():
            return {4: {"finished": True, "data_checked": True, "is_current": True},
                    5: {"finished": False, "data_checked": False, "is_current": False}}

        out = luck_table(db, last=1, live=fake_live, status=fpl)
        assert out["gameweeks"] == [4]
        assert seen == [(4, True)]          # FPL đã soát → được cache
        assert out["in_progress_gameweek"] is None

        # không hỏi được FPL → như cũ, theo DB
        seen.clear()
        out = luck_table(db, last=1, live=fake_live, status=lambda: None)
        assert out["gameweeks"] == [3]
        assert out["in_progress_gameweek"] == 4
    finally:
        db.rollback()


def test_round_state_merges_fpl_without_dropping_db_rounds(db):
    try:
        _stale_db(db)
        rs = round_state(db, status=lambda: {
            3: {"finished": False, "data_checked": False, "is_current": False},
            4: {"finished": True, "data_checked": False, "is_current": False},
            5: {"finished": False, "data_checked": False, "is_current": True},
        })
        # vòng 3 FPL trả thiếu cờ vẫn giữ; vòng 4 chốt nhưng chưa soát → không cache
        assert rs.finished == {1: True, 2: True, 3: True, 4: False}
        assert rs.current == 5                # FPL đã sang vòng 5, DB còn ghi vòng 4
        assert rs.deadlines[4] is not None
    finally:
        db.rollback()


def test_fpl_round_status_parses_caches_and_survives_errors(monkeypatch):
    import app.providers.fpl_client as fc

    calls = []

    class FakeClient:
        fail = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def bootstrap_static(self):
            calls.append(1)
            if FakeClient.fail:
                raise RuntimeError("FPL 503")
            return {"events": [
                {"id": 13, "finished": True, "data_checked": True, "is_current": True},
                {"id": 14, "finished": False, "data_checked": False, "is_next": True},
            ]}

    monkeypatch.setattr(fc, "FPLClient", FakeClient)
    monkeypatch.setattr(oracle, "_ROUND_STATUS_CACHE", {})
    clock = [1000.0]
    monkeypatch.setattr(oracle.time, "monotonic", lambda: clock[0])

    st = _real_fpl_round_status()
    assert st == {13: {"finished": True, "data_checked": True, "is_current": True},
                  14: {"finished": False, "data_checked": False, "is_current": False}}
    clock[0] += 10
    assert _real_fpl_round_status() == st and len(calls) == 1      # trong TTL: cache

    clock[0] += oracle.ROUND_STATUS_TTL_SECONDS
    FakeClient.fail = True
    assert _real_fpl_round_status() is None                       # lỗi → None, rơi về DB
    clock[0] += 10
    assert _real_fpl_round_status() is None and len(calls) == 2    # lỗi cũng nghỉ một lúc
    clock[0] += oracle.ROUND_STATUS_RETRY_SECONDS
    FakeClient.fail = False
    assert _real_fpl_round_status() == st and len(calls) == 3


def test_snapshot_rows_only_finished_gameweeks(db):
    from app import scoring
    from app.models import Gameweek, Player, ProjectionSnapshot
    from app.services.oracle import SNAPSHOT_FIELDS, snapshot_rows

    try:
        db.query(ProjectionSnapshot).delete()
        for g in db.scalars(select(Gameweek)).all():
            g.finished = False
        db.get(Gameweek, 1).finished = True
        p = db.scalars(select(Player).limit(1)).one()
        for gw in (1, 2):                       # vòng 2 chưa đá xong -> không xuất
            db.add(ProjectionSnapshot(
                season=scoring.SEASON, gameweek=gw, player_id=p.id, xp=3.21,
                p_start=0.876, xmins=74.5, model_version="xp-test", is_locked=True,
                actual_points=6, actual_minutes=90, actual_started=True,
            ))
        db.flush()

        out = snapshot_rows(db)
        assert out["gameweeks"] == [1]
        assert out["fields"] == list(SNAPSHOT_FIELDS)
        (row,) = out["rows"]
        rec = dict(zip(out["fields"], row))
        assert rec["player_id"] == p.id and rec["team_id"] == p.team_id
        assert rec["p_start"] == 0.876 and rec["actual_started"] is True
    finally:
        db.rollback()
