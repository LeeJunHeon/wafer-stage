"""find.py - 보정한 판 사진에서 샘플 찾기. 검출 방식과 값은 v2 것 그대로(fixed_detect · refdiff), 여기서는 입력 · 출력만 맞춘다.

- 입력: 원본에서 판 영역만 잘라 위에서 본 모습으로 보정한 사진(1 mm = ppmm 픽셀). 빈 판 사진도 같은 변환으로 보정한 것.
  검출기는 안에서 샘플 긴 변이 60 픽셀이 되게 줄여서 찾는다(v2 가 쓰던 작업 해상도 그대로).
- 빈 판 사진 정렬은 두 사진이 실제로 다른 곳(샘플)을 빼고 맞춘다(refdiff._align_at - 로그에 뺀 비율 "다른 곳 14 %").
  그래도 잘 안 맞으면(v2 의 정렬 잔차 기준) 막지 않고 사진 한 장으로 찾는 방식으로 넘어간다(주의 "… · 오검출 주의" - 판 얼룩을 샘플로 잡을 수 있다). 빈 판 사진이 없어도 같다.
- 배치(layout): "free"(기본 · 샘플을 자유롭게 놓는다 - 격자 예측 없음) · "grid"(rows × cols 격자 - 빈 자리를 예측). 검출기의 튜닝 값(fixed_detect.DEFAULTS)은 그대로다.
  예전에는 검출기 기본(layout auto · 3 × 5 · emit_predicted)이 실제로 없는 자리에 "미확인" 샘플을 만들고 판 밖에도 냈다.
- 격자 예측으로만 만든 약한 후보(source = predicted)와 약한 샘플 다시 찾기로 찾은 것(source = local)은 "확인 필요"(weak)로 표시한다(부르는 쪽이 기본으로 빼 둔다).
- 약한 샘플 다시 찾기(faint - 빈 판 비교의 약한 칩 재탐색)는 부르는 쪽이 켤 때만(설정 detect_faint · 기본 끔 - 잡음 수준 얼룩이 샘플로 나왔다).
- 빈 판 정렬이 되면 반환 "shift" = 빈 판 사진 대비 사진 밀림(판 mm · 회전 °) - 기록 · 알림용(좌표는 고치지 않는다).
- 판 사각형 밖(가운데가 0 ~ 한 변 밖)의 샘플은 어떤 배치에서도 내지 않는다.
- 출력(샘플마다, 판 mm): 가운데 · 윤곽 · 가로 세로 · 넓이 · 약함 여부. 순서는 사진에서 윗줄부터 왼쪽 → 오른쪽.
- 핀 놓을 자리(pin_place): 윤곽 안에서 핀 사각형이 가장 넉넉히 들어가는 자리(같으면 가운데에 가까운 곳 - 삼각형 · 사다리꼴은 넓은 쪽으로).
- 웨이퍼(wafer=켬 · v3): 빈 판 비교의 차이 마스크 화소 전체에서 지름을 아는 원을 RANSAC 으로 찾는다(refdiff.wafer_circles - 테두리가 끊겨도 됨 · 조각 검출의 값 · 결과는 그대로).
  지름 · 둘레 덮음 · 차이 세기가 맞고 원 가운데가 판 사각형 안이면 웨이퍼 하나 → 반환 "wafer"(가운데 = 맞춘 원 · 반지름 = 설정 지름 / 2 · 맞춘 지름 "d_fit_mm") ·
  조각 후보는 내지 않는다(원 안 · 둘레 = 반사 · 먼지 / 원 밖 = 알림 "웨이퍼 · 조각 같이 놓임 · 조각 n개 무시").
  후보가 통과 못 했거나 큰 차이 덩어리가 있는데 웨이퍼가 없으면 알림 "웨이퍼 인식 실패 · <까닭> · [측정 점 편집]으로 직접 배치 가능".
  빈 판 정렬이 실패해 사진 한 장으로 찾으면 웨이퍼는 보지 않는다(큰 차이 덩어리가 보이면 알림 "빈 판 정렬 실패 · 웨이퍼 인식 불가 · 측정 점 직접 배치 가능").
"""

import time

import cv2
import numpy as np

from app.vision import fixed_detect, refdiff

PARAMS = {"fixed": {}}                              # v2 기본값 그대로(fixed_detect.DEFAULTS)
GAIN_MAX = 4.0                                      # 밝기 맞추기 배율 한도(1/4 ~ 4 배)
ROW_K = 0.6                                        # 줄 묶기: 가운데 y 가 샘플 긴 변의 이 배 안이면 같은 줄
WAFER_RIM_MM = 3.0                                 # 웨이퍼 원 둘레(반지름 + 이 값) 안의 조각 후보는 반사 · 먼지로 버린다
WAFER_OUTLINE_N = 120                              # 반환하는 원 둘레 점 수
BIG_PPMM = 1.0                                     # 정렬 실패 때 큰 차이 덩어리 확인: 이 배율(px/mm)로 줄여서 본다
BIG_Z = 6.0                                        # 그때 차이 기준(채널 강건 z 의 √Σz²)
BIG_FRAC = 0.25                                    # 덩어리 넓이가 웨이퍼 넓이의 이 비율 이상이면 "웨이퍼일 수 있음"


def _quiet(*_a, **_k):
    pass


def layout_params(layout="free", rows=3, cols=5, faint=False):
    """검출기에 넘길 배치 값(튜닝 값은 DEFAULTS 그대로 · 배치와 약한 칩 재탐색 켜기만 덮는다)."""
    if layout == "grid":
        p = {"fixed": {"layout": "grid", "grid_rows": int(rows), "grid_cols": int(cols), "emit_predicted": True}}
    else:
        p = {"fixed": {"layout": "free", "emit_predicted": False}}
    p["fixed"]["ref_faint_on"] = bool(faint)
    return p


def find_samples(cur, empty, ppmm, margin_mm=0.0, log=None, layout="free", rows=3, cols=5, faint=False, wafer=None):
    """cur · empty = 보정한 판 사진(BGR, 같은 크기, 새겨진 사각형 바깥을 margin_mm 만큼 더 담은 것). empty 는 None 이어도 된다.
    wafer = None(웨이퍼 안 봄) | {"d_mm", "tol_mm"}(웨이퍼 인식 켬).
    반환 {"samples": [...], "notes": [주의 문구], "path": "빈 판 비교" | "사진 한 장", "ms": 걸린 시간,
    "shift": 빈 판 사진 대비 밀림 {"dx", "dy", "mm"(판 mm), "rot"(°)} | None(정렬 안 됨),
    "wafer": {"center": [x, y] 판 mm, "d_mm"(설정 지름), "d_fit_mm"(맞춘 지름), "resid_mm", "cover", "outline": 원 둘레 점(판 mm)} | None}. 샘플 좌표는 판 mm(사각형 꼭짓점 A = 0, 0)."""
    t0 = time.perf_counter()
    lg = log or _quiet
    params = layout_params(layout, rows, cols, faint)
    if wafer:
        params["fixed"].update({"wafer_on": True, "wafer_d_mm": float(wafer["d_mm"]), "wafer_tol_mm": float(wafer["tol_mm"])})
    mm_px = 1.0 / float(ppmm)
    H, W = cur.shape[:2]
    m = int(round(float(margin_mm) * ppmm))
    valid = np.zeros((H, W), np.uint8)                              # 찾을 곳 = 새겨진 사각형 안(v2 의 판 영역과 같다). 경계 근처 후보는 검출기가 뺀다
    valid[m:H - m, m:W - m] = 255
    area = [[m, m], [W - m, m], [W - m, H - m], [m, H - m]]
    notes = []
    res = None
    shift = None
    path = "사진 한 장"
    if empty is not None and empty.shape == cur.shape:
        bright = None
        try:
            empty, bright = match_light(empty, cur, valid)               # 정렬 전에 밝기 · 대비를 맞춘다(문을 열어 빛이 바뀌면 정렬이 실패했다)
            a = refdiff.align(empty, cur, valid)
        except cv2.error as e:
            a = {"ok": False, "msg": str(e).splitlines()[0][:60], "resid": 9.9}
        if a["ok"]:
            ref_w = refdiff.warp_ref_roi(empty, a["M"], (0, 0, W, H))
            res = refdiff.detect_crop(cur, ref_w, valid, mm_px, params, area, lg)
            path = "빈 판 비교"
            lg("빈 판 사진 정렬 · 이동 %.1f, %.1f px · 잔차 %.2f · 다른 곳 %.0f %%" % (a["dx"], a["dy"], a["resid"], 100.0 * float(a.get("excl") or 0.0)))
            shift = {"dx": round(float(a["dx"]) * mm_px, 2), "dy": round(float(a["dy"]) * mm_px, 2),
                     "mm": round(float(np.hypot(a["dx"], a["dy"])) * mm_px, 2), "rot": round(float(a["theta_deg"]), 2)}
        else:
            why = "밝기 차이 %s %% · 잔차 %s · 이동 %s px" % ("—" if bright is None else "%.0f" % bright, "%.2f" % a["resid"] if a.get("resid") is not None else "—",
                                                     "%.0f" % float(np.hypot(a.get("dx") or 0.0, a.get("dy") or 0.0)) if "dx" in a else "—")
            notes.append("빈 판 사진 불일치 · 사진 한 장으로 검출 · 오검출 주의 · %s" % why)
            lg("빈 판 사진 정렬 실패 · %s · %s" % (a.get("msg", ""), why))
            if wafer and big_blob(cur, empty, valid, ppmm, float(wafer["d_mm"])):
                notes.append("빈 판 정렬 실패 · 웨이퍼 인식 불가 · 측정 점 직접 배치 가능")
                lg("빈 판 정렬 실패 · 큰 차이 덩어리 있음 · 웨이퍼 인식 안 함")
    if res is None:
        res = fixed_detect.detect(cur, params, mm_px, valid, None, area, lg)
    L = float(res.diag.get("chip_long_px") or (fixed_detect.DEFAULTS["chip_mm"] * ppmm)) * mm_px       # 샘플 긴 변(mm)
    out = []
    size_x, size_y = (W - 2 * m) * mm_px, (H - 2 * m) * mm_px          # 판 사각형 한 변(mm)
    outside = 0
    for sm in res.samples:
        px, py = float(sm["x_px"]) * mm_px - margin_mm, float(sm["y_px"]) * mm_px - margin_mm
        if not (0.0 <= px <= size_x and 0.0 <= py <= size_y):
            outside += 1                                                # 판 사각형 밖: 내지 않는다
            continue
        cnt = np.asarray(sm["_cnt"], np.float32).reshape(-1, 1, 2)
        poly = cv2.approxPolyDP(cnt, 0.15 * ppmm, True).reshape(-1, 2)                                 # 0.15 mm 안에서 꼭짓점을 줄인다
        if len(poly) < 3:
            poly = cnt.reshape(-1, 2)
        out.append({
            "plate": [round(float(sm["x_px"]) * mm_px - margin_mm, 2), round(float(sm["y_px"]) * mm_px - margin_mm, 2)],
            "outline": [[round(float(x) * mm_px - margin_mm, 2), round(float(y) * mm_px - margin_mm, 2)] for x, y in poly],
            "w": float(sm["w_mm"]), "h": float(sm["h_mm"]), "area": float(sm["area_mm2"]),
            "source": sm["source"], "weak": sm["source"] in ("predicted", "local"),
        })
    out = order_rows(out, L)
    if outside:
        lg("판 밖 후보 %d개 제외" % outside)
    wf = None
    if wafer and path == "빈 판 비교":
        wf, why = pick_wafer(res.diag.get("wafer") or [], mm_px, margin_mm, size_x, size_y, float(wafer["d_mm"]), lg)
        if wf is None and not why and int(res.diag.get("big_blobs") or 0) > 0:
            why = "원 둘레 못 찾음"                                       # 웨이퍼만 한 차이는 있는데 원이 안 맞음
        if wf is None and why:
            notes.append("웨이퍼 인식 실패 · %s · [측정 점 편집]으로 직접 배치 가능" % why)
            lg("웨이퍼 인식 실패 · %s" % why)
    if wf is not None:
        r = wf["d_mm"] / 2.0
        far = [s for s in out if float(np.hypot(s["plate"][0] - wf["center"][0], s["plate"][1] - wf["center"][1])) > r + WAFER_RIM_MM]
        if len(out) > len(far):
            lg("웨이퍼 안 · 둘레 조각 후보 %d개 버림(반사 · 먼지)" % (len(out) - len(far)))
        if far:
            notes.append("웨이퍼 · 조각 같이 놓임 · 조각 %d개 무시" % len(far))
            lg("웨이퍼 밖 조각 후보 %d개 무시 · 섞어 재기 미지원" % len(far))
        out = []
    if any(s["weak"] for s in out):
        notes.append("미확인 샘플 %d개 · 확인 필요" % sum(1 for s in out if s["weak"]))
    return {"samples": out, "notes": notes, "path": path, "ms": round((time.perf_counter() - t0) * 1000.0), "shift": shift, "wafer": wf}


def pick_wafer(cands, mm_px, margin_mm, size_x, size_y, d_mm, log=_quiet):
    """웨이퍼 후보(refdiff.wafer_circles - crop px · 하나) 가 통과(지름 · 둘레 덮음 · 차이 세기)하고 원 가운데가 판 사각형 안이면 → (판 mm 웨이퍼 dict, "") · 아니면 (None, 까닭 | "").
    가운데는 맞춘 원 · 반지름(격자 · 가장자리 여유 원 · 화면 · 기록)은 설정 지름 d_mm / 2 - 맞춘 지름은 통과 확인 · 로그 · 기록("d_fit_mm")에만.
    로그 "웨이퍼 인식 · 지름 99.4 mm (설정 100 mm) · 덮음 92 %" · 통과 못 한 후보는 까닭 한 줄. 까닭이 없으면(웨이퍼로 볼 원 없음) ""."""
    for c in cands:
        cx, cy = float(c["cx"]) * mm_px - margin_mm, float(c["cy"]) * mm_px - margin_mm
        why = c.get("why") or ""
        if not why and not (0.0 <= cx <= size_x and 0.0 <= cy <= size_y):
            why = "가운데가 판 사각형 밖"
        if not c.get("ok") or why:
            log("웨이퍼 후보 제외 · 맞춘 지름 %.1f mm · 덮음 %.0f %% · %s" % (float(c.get("d_fit_mm") or 0.0), 100.0 * float(c.get("cover") or 0.0), why))
            return None, why
        r = float(d_mm) / 2.0
        th = np.linspace(0.0, 2.0 * np.pi, WAFER_OUTLINE_N, endpoint=False)
        wf = {"center": [round(cx, 2), round(cy, 2)], "d_mm": round(float(d_mm), 2), "d_fit_mm": round(float(c["d_fit_mm"]), 2),
              "resid_mm": round(float(c["resid_mm"]), 3), "cover": round(float(c["cover"]), 3),
              "outline": [[round(cx + r * float(np.cos(t)), 2), round(cy + r * float(np.sin(t)), 2)] for t in th]}
        log("웨이퍼 인식 · 지름 %.1f mm (설정 %g mm) · 덮음 %.0f %% · 잔차 %.2f mm" % (wf["d_fit_mm"], float(d_mm), 100.0 * wf["cover"], wf["resid_mm"]))
        return wf, ""
    return None, ""


def big_blob(cur, empty, valid, ppmm, wafer_d_mm):
    """빈 판 정렬이 실패했을 때: 정렬 없이 두 사진(밝기 맞춤 뒤) 차이에 웨이퍼만 한 덩어리가 있는가(알림용 - 좌표에 쓰지 않는다).
    BIG_PPMM 로 줄여 Lab 채널별 강건 z 의 √Σz² > BIG_Z → 열기 → 가장 큰 연결요소 넓이 ≥ 웨이퍼 넓이 × BIG_FRAC."""
    try:
        f = BIG_PPMM / float(ppmm)
        ref, _b = match_light(empty, cur, valid)
        a = cv2.resize(ref, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        b = cv2.resize(cur, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        v = cv2.resize(valid, (a.shape[1], a.shape[0]), interpolation=cv2.INTER_NEAREST) > 0
        diff = cv2.cvtColor(b, cv2.COLOR_BGR2LAB).astype(np.float32) - cv2.cvtColor(a, cv2.COLOR_BGR2LAB).astype(np.float32)
        d2 = np.zeros(v.shape, np.float32)
        for ch in range(3):
            x = diff[:, :, ch]
            sel = x[v]
            med = float(np.median(sel))
            sd = max(1.0, 1.4826 * float(np.median(np.abs(sel - med))))
            d2 += ((x - med) / sd) ** 2
        m = ((np.sqrt(d2) > BIG_Z) & v).astype(np.uint8)
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        n, _lab, stats, _c = cv2.connectedComponentsWithStats(m, 8)
        if n <= 1:
            return False
        area_mm2 = float(stats[1:, cv2.CC_STAT_AREA].max()) / (BIG_PPMM * BIG_PPMM)
        return area_mm2 >= BIG_FRAC * np.pi * (wafer_d_mm / 2.0) ** 2
    except cv2.error:
        return False


def match_light(ref, cur, valid):
    """빈 판 사진(ref)의 밝기를 지금 사진(cur)에 맞춘다: 찾을 곳(valid) 안 채널마다 중앙값의 비 g = median(cur) ÷ median(ref)
    (ref 중앙값이 0 에 가까우면 1 · 1/GAIN_MAX ~ GAIN_MAX 로 자름)를 ref 채널에 곱한다.
    까닭: 조명이 바뀌면 화소 값은 곱으로 변하고, 중앙값은 판의 일부만 차지하는 샘플에 거의 안 흔들린다. 예전(평균 · 표준편차 맞춤)은
    지금 사진의 샘플이 표준편차를 키워 빈 판 사진의 대비를 1.16~1.23 배(시험용 장비) · 1.08~1.11 배(2026-11-23 사진) · 진한 샘플 20개를 더하면 3.3 배로 늘려
    차이 영상에 판 무늬가 남았다(샘플 0개 · 정렬 실패). 중앙값 배율로: 시험용 장비 9개(잔차 0.05) · 실제 사진 9개(0.38) · 진한 샘플 20개 더한 사진 29개 ·
    ×0.8 · ×1.15 + 5 · ×1.3 · 감마 0.85 · 채널별(B ×1.1 · R ×0.9) 모두 9개 · 빈 판 대 빈 판 ×1.2 는 0개.
    반환 (맞춘 ref, 맞추기 전 밝기 차이 % = |평균 차이| ÷ ref 평균). 검출기의 값(v2)은 그대로 - 입력만 맞춘다."""
    m = valid > 0
    out = ref.astype(np.float32).copy()
    c32 = cur.astype(np.float32)
    mr_all, mc_all = float(out[m].mean()), float(c32[m].mean())
    for ch in range(out.shape[2] if out.ndim == 3 else 1):
        a = out[:, :, ch] if out.ndim == 3 else out
        b = c32[:, :, ch] if c32.ndim == 3 else c32
        ma, mb = float(np.median(a[m])), float(np.median(b[m]))
        g = mb / ma if ma > 1e-6 else 1.0
        a *= min(GAIN_MAX, max(1.0 / GAIN_MAX, g))
    diff = abs(mc_all - mr_all) / max(1e-6, mr_all) * 100.0
    return np.clip(out, 0, 255).astype(np.uint8), diff


def order_rows(samples, long_mm):
    """사진에서 윗줄부터, 줄 안에서는 왼쪽 → 오른쪽. 가운데 y 가 가까운 것끼리 한 줄로 묶는다."""
    rows = []
    for s in sorted(samples, key=lambda q: q["plate"][1]):
        if rows and abs(s["plate"][1] - rows[-1]["y"]) <= ROW_K * long_mm:
            rows[-1]["items"].append(s)
            rows[-1]["y"] = sum(q["plate"][1] for q in rows[-1]["items"]) / len(rows[-1]["items"])
        else:
            rows.append({"y": s["plate"][1], "items": [s]})
    out = []
    for r in rows:
        out.extend(sorted(r["items"], key=lambda q: q["plate"][0]))
    return out


PIN_RES_MM = 0.05                                   # 핀 놓을 자리 격자(mm)


def pin_place(outline, center, long_dir, long_mm, short_mm, margin_mm):
    """핀(긴 쪽 long_mm × 짧은 쪽 short_mm · 긴 쪽 = long_dir 판 좌표 단위 벡터)을 놓을 자리. outline · center = 판 mm.
    다 들어가는 자리가 있으면 윤곽 경계까지 가장 넉넉한 곳(clear 최대 - PIN_RES_MM 안은 같게 봄), 없으면 가장 많이 겹치는 곳 · 후보 중 center 에 가장 가까운 점.
    반환 {"at": [x, y] 판 mm, "fits": 다 들어가고 clear ≥ margin_mm, "inside": 겹친 비율 최대(0~1), "clear": 다 들어갈 때 가장 넉넉한 거리(mm) · 아니면 0}."""
    cx, cy = float(center[0]), float(center[1])
    pts = np.asarray(outline, np.float64).reshape(-1, 2)
    if len(pts) < 3:
        return {"at": [cx, cy], "fits": False, "inside": 0.0, "clear": 0.0}
    ux, uy = float(long_dir[0]), float(long_dir[1])
    n = max(1e-9, (ux * ux + uy * uy) ** 0.5)
    ux, uy = ux / n, uy / n
    vx, vy = -uy, ux
    rel = pts - (cx, cy)
    q = np.stack([rel[:, 0] * ux + rel[:, 1] * uy, rel[:, 0] * vx + rel[:, 1] * vy], axis=1)      # 핀 좌표(x = 긴 쪽 · y = 그 수직)
    res = PIN_RES_MM
    pad = long_mm / 2.0 + 1.0
    x0, y0 = float(q[:, 0].min()) - pad, float(q[:, 1].min()) - pad
    W = int(np.ceil((float(q[:, 0].max()) + pad - x0) / res)) + 1
    H = int(np.ceil((float(q[:, 1].max()) + pad - y0) / res)) + 1
    img = np.zeros((H, W), np.uint8)
    poly = np.round((q - (x0, y0)) / res * 16.0).astype(np.int32).reshape(-1, 1, 2)            # 1/16 화소 정밀도(shift 4)
    cv2.fillPoly(img, [poly], 1, lineType=cv2.LINE_8, shift=4)
    kw = int(round(long_mm / res)) | 1
    kh = int(round(short_mm / res)) | 1
    inside = cv2.boxFilter(img.astype(np.float32), -1, (kw, kh), normalize=True, borderType=cv2.BORDER_CONSTANT)
    dist = cv2.distanceTransform(img, cv2.DIST_L2, 5) * res
    clear = cv2.erode(dist, np.ones((kh, kw), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0)
    imax, cmax = float(inside.max()), float(clear.max())
    full = imax >= 0.999 and cmax > 0
    cand = (clear >= cmax - res) if full else (inside >= imax - 0.005)
    ys, xs = np.nonzero(cand)
    gx, gy = x0 + xs * res, y0 + ys * res                                                       # 격자점의 핀 좌표(center = 0, 0)
    k = int(np.argmin(gx * gx + gy * gy))
    a, b = float(gx[k]), float(gy[k])
    return {"at": [cx + a * ux + b * vx, cy + a * uy + b * vy], "fits": bool(full and cmax >= margin_mm),
            "inside": imax, "clear": cmax if full else 0.0}
