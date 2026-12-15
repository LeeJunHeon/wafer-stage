"""4인치 웨이퍼 측정: 빈 판 비교로 웨이퍼 원 인식(app/vision/refdiff.py · find.py) · 핀 크기 격자 측정 점(app/prep.py) · 점마다 R–T 기록(app/jobs/run.py).
가짜 세계에 웨이퍼 한 장을 놓는다(World.place_wafer - 기본 세계는 그대로 조각 샘플 9개)."""

import csv
import json
import math
import re

import numpy as np
import pytest

from app.jobs.run import DONE
from app.safety import Rejected
from app.vision import find as find_mod
from app import geometry as geo
from tests.conftest import SEARCH, wait_for

FAST = 200.0
RAMP = dict(run_heat_rate_c_min=20.0, run_cool_rate_c_min=20.0)
WAFER = dict(px=78.0, py=76.0, d=100.0)
GRID = dict(pin_long_mm=10.0, pin_short_mm=2.0, wafer_gap_long_mm=2.0, wafer_gap_short_mm=4.0, wafer_edge_mm=5.0, wafer_diam_mm=100.0)


def _wafer_ctrl(ready_ctrl, **cfg):
    ctrl = ready_ctrl(**dict(GRID, **cfg))
    ctrl.world.place_wafer(**WAFER)
    return ctrl


def _overlap(a, b):
    """두 볼록 사각형(꼭짓점 목록)이 넓이를 두고 겹치는가(분리축 - 닿기만 하면 겹침 아님)."""
    for poly in (a, b):
        for i in range(len(poly)):
            x0, y0 = poly[i]
            x1, y1 = poly[(i + 1) % len(poly)]
            nx, ny = y1 - y0, x0 - x1
            pa = [nx * x + ny * y for x, y in a]
            pb = [nx * x + ny * y for x, y in b]
            if max(pa) <= min(pb) + 1e-6 or max(pb) <= min(pa) + 1e-6:
                return False
    return True


# ---------------------------------------------------------------------------
def test_wafer_found_by_empty_plate_compare(ready_ctrl):
    """a. 웨이퍼 한 장: 지름 · 가운데가 ±1 mm 안 · 조각 샘플 0개(모든 점이 측정 점)."""
    ctrl = _wafer_ctrl(ready_ctrl)
    r = ctrl.run_command("samples_find")
    wf = ctrl.prep.wafer
    assert wf is not None, "웨이퍼를 찾아야 한다: %s" % r["notes"]
    assert abs(wf["d_mm"] - WAFER["d"]) <= 1.0, wf
    assert math.hypot(wf["center"][0] - WAFER["px"], wf["center"][1] - WAFER["py"]) <= 1.0, wf
    assert ctrl.prep.samples and all(s.get("spot") for s in ctrl.prep.samples), "조각 샘플이 없어야 한다"
    assert not any("조각" in n for n in r["notes"]), r["notes"]
    st = ctrl.state.get("wafer")
    assert st and st["edge_r"] == pytest.approx(wf["d_mm"] / 2 - 5.0, abs=0.01)


def test_default_world_has_no_wafer_and_same_chips(ready_ctrl):
    """b. 기본 세계(조각 9개): 웨이퍼 없음 · 웨이퍼 인식을 켜도 끈 것과 같은 조각 결과(같은 사진으로 비교)."""
    ctrl = ready_ctrl()
    ctrl.run_command("samples_find")
    assert ctrl.prep.wafer is None
    assert not any(s.get("spot") for s in ctrl.prep.samples)
    cur, emp = ctrl.prep.photo_rect(), ctrl.prep.empty_rect()
    c = ctrl.cfg
    kw = dict(layout=c["sample_layout"], rows=c["sample_grid_rows"], cols=c["sample_grid_cols"], faint=c["detect_faint"])
    off = find_mod.find_samples(cur, emp, geo.RECT_PPMM, geo.RECT_MARGIN_MM, **kw)
    on = find_mod.find_samples(cur, emp, geo.RECT_PPMM, geo.RECT_MARGIN_MM, wafer={"d_mm": 100.0, "tol_mm": 4.0}, **kw)
    assert on["wafer"] is None and off["wafer"] is None
    assert len(on["samples"]) == len(off["samples"]) >= 8
    assert repr(on["samples"]) == repr(off["samples"]), "웨이퍼 인식이 조각 결과를 바꾸면 안 된다"
    assert on["notes"] == off["notes"] and on["path"] == off["path"]


def test_auto_grid_layout(ready_ctrl):
    """c. 지름 100 · 핀 10 × 2 · 틈 2 / 4 · 가장자리 5: 모든 사각형이 반지름 45 안 · 겹침 없음 · 개수 = 손으로 센 73 · 지그재그 순서."""
    ctrl = ready_ctrl(**GRID)
    p = ctrl.prep
    p.wafer = {"center": [WAFER["px"], WAFER["py"]], "d_mm": 100.0, "resid_mm": 0.0,
               "outline": [[WAFER["px"] + 50 * math.cos(a), WAFER["py"] + 50 * math.sin(a)] for a in np.linspace(0, 2 * math.pi, 60, endpoint=False)]}
    r = ctrl.run_command("wafer_fill")
    sp = p.samples
    # 손으로 센 수: 핀 가운데 (12 i, 6 j) mm 에서 네 꼭짓점 (±5, ±1) 이 모두 반지름 45 안인 칸 = 73
    assert r["n"] == 73 and len(sp) == 73
    o = np.array([WAFER["px"], WAFER["py"]])
    for s in sp:
        assert all(np.hypot(*(np.array(q) - o)) <= 45.0 + 0.02 for q in s["outline"]), s["name"]
        assert re.fullmatch(r".+-r\d\dc\d\d", s["name"]) and s["spot"]["kind"] == "grid"
        assert s["xy"] is not None and s["use"]
    for i in range(len(sp)):
        for j in range(i + 1, len(sp)):
            assert not _overlap(sp[i]["outline"], sp[j]["outline"]), (sp[i]["name"], sp[j]["name"])
    assert [s["id"] for s in sp] == list(range(1, 74)), "id 1..n"
    # 가운데 칸 하나가 웨이퍼 가운데
    assert min(math.hypot(s["plate"][0] - o[0], s["plate"][1] - o[1]) for s in sp) < 0.02
    # 지그재그: 줄이 위(왼쪽 위 시작)부터 차례로 · 줄 안의 칸은 한 방향 · 다음 줄은 반대 방향
    rows = []
    for s in sp:
        if not rows or rows[-1][0] != s["spot"]["r"]:
            rows.append((s["spot"]["r"], []))
        rows[-1][1].append(s["spot"]["c"])
    assert [r for r, _ in rows] == sorted({s["spot"]["r"] for s in sp}), "줄은 한 번씩 차례로"
    for k, (_, cols) in enumerate(rows):
        assert cols == sorted(cols, reverse=bool(k % 2)), "지그재그: %d번째 줄 %s" % (k, cols)
    # 화면에서도 첫 줄이 위 · 줄 안에서 첫 칸이 왼쪽(문 기준 화면)
    v = {s["id"]: p._vplate(s["plate"]) for s in sp}
    first = [s for s in sp if s["spot"]["r"] == rows[0][0]]
    last = [s for s in sp if s["spot"]["r"] == rows[-1][0]]
    assert max(v[s["id"]][1] for s in first) < min(v[s["id"]][1] for s in last)
    assert v[first[0]["id"]][0] <= v[first[-1]["id"]][0]


def test_spot_edit_rules_without_wafer(ready_ctrl):
    """d. 직접 배치는 웨이퍼 없이도 됨 · 판 밖 · 겹침 · 가장자리 여유 밖 · 없는 점 거절 · id 는 다시 매기지 않고 최대 + 1."""
    ctrl = ready_ctrl(**GRID)
    p = ctrl.prep
    assert p.wafer is None and not p.samples
    with pytest.raises(Rejected, match="웨이퍼 인식 필요"):
        ctrl.run_command("wafer_fill")
    a = ctrl.run_command("spot_add", {"x": 60.0, "y": 60.0})
    assert a["id"] == 1 and a["name"].endswith("-m01")
    b = ctrl.run_command("spot_add", {"x": 100.0, "y": 100.0})
    assert b["id"] == 2 and b["name"].endswith("-m02")
    s1 = p.samples[0]
    assert s1["spot"]["kind"] == "manual" and s1["spot"]["rel"] is None and s1["xy"] is not None and s1["use"]
    with pytest.raises(Rejected, match="판 사각형 밖"):
        ctrl.run_command("spot_add", {"x": -1.0, "y": 60.0})
    with pytest.raises(Rejected, match="다른 점과 겹침"):
        ctrl.run_command("spot_add", {"x": 60.5, "y": 60.5})
    with pytest.raises(Rejected, match="다른 점과 겹침"):
        ctrl.run_command("spot_move", {"id": 2, "x": 60.3, "y": 60.3})
    m = ctrl.run_command("spot_move", {"id": 2, "x": 90.0, "y": 95.0})
    assert m["id"] == 2 and p.samples[1]["plate"] == [90.0, 95.0] and p.samples[1]["name"] == b["name"]
    with pytest.raises(Rejected, match="해당 점 없음"):
        ctrl.run_command("spot_remove", {"id": 99})
    ctrl.run_command("spot_remove", {"id": 1})
    c = ctrl.run_command("spot_add", {"x": 40.0, "y": 40.0})
    assert c["id"] == 3, "id 는 다시 매기지 않는다(최대 + 1)"
    assert [s["id"] for s in p.samples] == [2, 3]
    # 웨이퍼가 있으면 가장자리 여유 밖 거절
    p.wafer = {"center": [WAFER["px"], WAFER["py"]], "d_mm": 100.0, "resid_mm": 0.0, "outline": []}
    with pytest.raises(Rejected, match="웨이퍼 가장자리 여유 밖"):
        ctrl.run_command("spot_add", {"x": WAFER["px"] + 46.0, "y": WAFER["py"]})
    ctrl.run_command("spots_clear")
    assert p.samples == []


def test_wafer_points_measured_to_the_end(ready_ctrl):
    """e. 웨이퍼 측정 점 3개만 남겨 끝까지: 점마다 .dat · summary.csv 웨이퍼 열 · run.json 의 spot · wafer · 측정 중 · 측정한 점 편집 거절."""
    ctrl = _wafer_ctrl(ready_ctrl, time_scale=FAST, **dict(SEARCH, **RAMP))
    ctrl.run_command("samples_find")
    assert ctrl.prep.wafer is not None
    o = ctrl.prep.wafer["center"]
    near = sorted(ctrl.prep.samples, key=lambda s: math.hypot(s["plate"][0] - o[0], s["plate"][1] - o[1]))[:3]
    keep = {s["id"] for s in near}
    ctrl.run_command("sample_use_all", {"use": False})
    for sid in keep:
        ctrl.run_command("sample_use", {"id": sid, "use": True})
    r = ctrl.run_command("run_start")
    assert r["n"] == 3
    with pytest.raises(Rejected):
        ctrl.run_command("spot_add", {"x": 20.0, "y": 140.0})
    with pytest.raises(Rejected):
        ctrl.run_command("wafer_fill")
    assert wait_for(lambda: not ctrl.runner.active, 60), "측정이 끝나지 않았다"
    run = ctrl.runner
    folder = run.folder
    names = [run.items[i]["name"] for i in run.order]
    assert all(run.items[i]["status"] == DONE for i in run.order), [(run.items[i]["name"], run.items[i]["status"], run.items[i]["reason"]) for i in run.order]
    for nm in names:
        assert re.fullmatch(r".+-r\d\dc\d\d", nm)
        assert (folder / ("%s_0.10V_0.dat" % nm)).stat().st_size > 60
        assert (folder / ("%s_0.10V_merged.dat" % nm)).is_file()
    with open(folder / "summary.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0][-4:] == ["웨이퍼 X(mm)", "웨이퍼 Y(mm)", "줄", "칸"]
    for row in rows[1:]:
        assert row[-4] != "" and row[-3] != "" and int(row[-2]) >= 1 and int(row[-1]) >= 1
        assert abs(float(row[-4])) < 30 and abs(float(row[-3])) < 30
    meta = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    assert meta["wafer"]["d_mm"] == pytest.approx(100.0, abs=1.0) and len(meta["wafer"]["center"]) == 2
    assert meta["wafer"]["pin_mm"] == [10.0, 2.0] and meta["wafer"]["long_rel"] is not None
    for s in meta["samples"]:
        assert s["spot"]["kind"] == "grid" and s["spot"]["r"] >= 1 and len(s["spot"]["rel"]) == 2
    # 측정한 점은 옮기기 · 지우기 거절 · 자동 채우기 · 전부 지우기도 거절(재촬영 뒤 가능)
    sid = run.order[0]
    with pytest.raises(Rejected, match="측정한 점은 수정 불가"):
        ctrl.run_command("spot_move", {"id": sid, "x": 20.0, "y": 140.0})
    with pytest.raises(Rejected, match="측정한 점은 수정 불가"):
        ctrl.run_command("spot_remove", {"id": sid})
    with pytest.raises(Rejected, match="측정한 점 있음"):
        ctrl.run_command("wafer_fill")
    with pytest.raises(Rejected, match="측정한 점 있음"):
        ctrl.run_command("spots_clear")
    # 측정 결과 탭이 읽는 기록에도 spot · wafer
    from app import results
    rec = results.load_record(ctrl.cfg.data_path(), meta_id(folder))
    assert rec["wafer"]["d_mm"] == meta["wafer"]["d_mm"] and all(s["spot"] for s in rec["samples"])


def meta_id(folder):
    return folder.parent.name + "/" + folder.name
