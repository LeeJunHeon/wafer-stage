"""refdiff.py - 빈 판 사진과 비교해 샘플 찾기 · 두 사진 정렬.

v2 core/refdiff.py 를 그대로 옮긴 것이다. **실제 사진으로 맞춘 방식과 값이라 바꾸지 않는다** - 예외는 정렬(_align_at)의 "다른 곳 빼기" 하나.
빈 판 사진을 지금 사진에 맞추고(고역 통과 → 위상 상관 초기값 → ECC 유클리드: 이동 + 회전) 두 사진의 차이로 샘플을 찾는다.
정렬은 두 사진이 실제로 다른 곳(샘플)을 빼고 맞춘다(v3): 샘플은 고역 영상에서 판 무늬보다 세서(고역 표준편차 빈 판 1.60 · 샘플 9개 2.80)
판 전체로 맞추면 ECC 가 샘플에 끌려갔다(2026-11-23 측정 PC: 1/4 해상도 이동 12.7 px · 회전 0.65° - 실제 0.3, 1.6 px · 잔차 0.83 → 사진 한 장 검출 → 얼룩을 샘플로).
정렬 뒤 차이가 잡음의 CHG_K 배를 넘는 곳을 넓혀 빼고 다시 맞춘다(CHG_ROUNDS 번) → 같은 사진 잔차 0.39 · 이동 0.3, 1.6 px · 9개.
판의 긁힘 · 얼룩 · 조명 기울기는 두 사진에 똑같이 있어 차이에서 사라지므로 사진 한 장으로 찾는 것(fixed_detect)보다 반투명 샘플에 강하다.

  align(ref, cur, mask)           → {"M": 2x3 기준→현재, "dx", "dy", "theta_deg", "resid", "ok"}
  diff_d(ref_w, cur, L_px, ...)   → d 영상(채널별 강건 z 의 √Σz², 조명 기울기 제거)
  detect_crop(...)                 → FixedResult(샘플 dict: fixed_detect 와 같은 키 + source)
  wafer_circles(...)               → 큰 덩어리(웨이퍼 후보)마다 맞춘 원(v3 · 4인치 웨이퍼 - 조각 검출의 값 · 결과는 그대로)

v3 에서는 두 사진 모두 판 영역만 잘라 보정한 사진이다. 정렬이 안 맞아도(잔차 RESID_FAIL 이상) 막지 않는다 - 부르는 쪽(find.py)이
사진 한 장으로 찾는 방식으로 넘어간다.
"""

import math
import time

import cv2
import numpy as np

from app.vision import fixed_detect as fd

ALIGN_SCALE = 0.25            # 정렬은 1/4 해상도로
HP_SIGMA = 10.0               # 고역 통과(원본 - 가우시안 σ10) 뒤 σ1.5 로 다시 흐림
FAINT_MIN_RATIO = 0.6         # 약한 칩 면적 하한(예상 칩 면적 배)
RING_RATIO = 1.0              # 약한 칩: 테두리 평균 d / 내부 평균 d 가 이 이상
# 정렬 잔차 = 기준(M⁻¹·x) 과 현재(x) 고역 영상 차이의 표준편차 / 현재 표준편차. 근거(2026-11-05 정답 6장, 바른 M): 0.23~0.47.
# 일부러 틀린 M(진짜에서 20 px / 40 px 어긋남): 0.87~0.98 / 1.11~1.31, 항등(이동 14~17 px 장): 0.67~0.97. 그 사이에 둔다.
# 샘플을 빼고 맞춘 뒤(v3 · 2026-11-23 사진): 바른 정렬 0.39 · 20 px 어긋남 0.91~0.98 · 40 px 1.2 · 전혀 다른 사진 1.2~1.4 → 두 기준은 그대로 둔다.
# 2026-11-19 사진 쌍(샘플 1개 · 실제 19 px 밀림)은 0.74 → 0.45.
GROW_MAX_TAKEN = 0.6          # 대신 당할 후보는 예상 칩 면적의 이 배보다 작은 것(반쪽)만 - 온전한 칩은 건드리지 않는다
GROW_RATIO = 1.5              # 약한 칩 덩어리가 이미 찾은 후보 면적의 이 배 이상이면 그 후보를 대신한다(반쪽만 잡힌 반투명 칩)
RESCUE_MAX_ASPECT = 3.0       # 긁힘 떼어 내고 되살린 덩어리의 종횡비 상한(긁힘 덩어리는 길쭉하다)
RESID_FAIL = 0.75             # 이 이상이면 정렬 실패(바른 최대 0.47 과 틀린 최소 0.87 사이)
RESID_EARLY = 0.55            # 이보다 작으면 1/4 해상도 결과로 끝낸다(바른 최대 0.47 위)
MAX_SHIFT_FRAC = 0.12         # 위상 상관 초기값이 프레임의 이 비율보다 크면 정렬 실패로 본다
CHG_K = 4.0                   # 정렬 뒤 차이가 잡음(남긴 곳의 강건 σ)의 이 배보다 크면 "두 사진이 다른 곳"
CHG_GROW_PX = 11              # 다른 곳을 이만큼(작업 해상도 px · 타원 지름) 넓혀서 뺀다 - 고역 통과(σ 10)의 번짐
CHG_MAX_FRAC = 0.5            # 뺄 곳이 이 비율을 넘으면 빼지 않는다(사진이 통째로 다른 경우)
CHG_ROUNDS = 2                # 빼고 다시 맞추는 횟수
# 웨이퍼(v3): 조각 검출이 "큰 덩어리"로 세고 버리는 덩어리만 따로 본다(조각 검출의 값 · 결과는 바꾸지 않는다)
WAFER_RESID_FRAC = 0.01       # 윤곽 점의 원 거리 잔차 중앙값 ≤ 지름 × 이 값(플랫이 있어도 중앙값이라 통과)
WAFER_OUT_K = 3.0             # 원 맞춤: 잔차가 강건 σ 의 이 배를 넘는 윤곽 점(플랫 · 잡음)은 빼고 다시 맞춘다
WAFER_OUT_MIN_PX = 1.0        # 그 기준의 하한(작업 해상도 px)
WAFER_EDGE_WIN_PX = 8.0       # 반지름 다듬기: 맞춘 원 둘레 ± 이 폭(작업 px)에서 차이 d 가 가장 큰 반지름(경계)을 찾는다
WAFER_MIN_PTS = 20            # 윤곽 점이 이보다 적으면 원을 맞추지 않는다


def _hp(gray):
    g = gray.astype(np.float32)
    return cv2.GaussianBlur(g - cv2.GaussianBlur(g, (0, 0), HP_SIGMA), (0, 0), 1.5)


def _align_at(ref, cur, mask, scale):
    """기준(ref) → 현재(cur) 유클리드 변환 M(2x3, 원해상도 px). mask = 정렬에 쓸 곳(255) - 제외 영역 · 칩이 있을 법한 곳은 뺀다.

    두 사진이 실제로 다른 곳(샘플)은 빼고 맞춘다: 맞춘 뒤 차이 |d| > CHG_K × σ(남긴 곳의 강건 σ = 1.4826 × MAD)인 곳을
    CHG_GROW_PX 넓혀 빼고(뺄 곳이 CHG_MAX_FRAC 를 넘으면 빼지 않음) 위상 상관 초기값부터 다시 ECC - CHG_ROUNDS 번.
    반환: {"ok", "M", "dx", "dy", "theta_deg", "resid", "init", "msg", "excl"}. 정렬 실패(상관이 약하거나 변위가 너무 큼)면 ok False.
    resid = 정렬 뒤 고역 영상 차이의 표준편차 / 현재 고역 영상 표준편차(둘 다 남긴 곳 · 0 에 가까울수록 잘 맞음) · excl = 뺀 비율(0~1).
    """
    h, w = cur.shape[:2]
    a = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY)
    b = cv2.cvtColor(cur, cv2.COLOR_BGR2GRAY)
    sa = cv2.resize(a, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    sb = cv2.resize(b, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ha, hb = _hp(sa), _hp(sb)
    sm = None
    if mask is not None:
        sm = cv2.resize(mask, (sa.shape[1], sa.shape[0]), interpolation=cv2.INTER_NEAREST)
    win = cv2.createHanningWindow((ha.shape[1], ha.shape[0]), cv2.CV_32F)
    (dx0, dy0), cc = cv2.phaseCorrelate(ha, hb, win)          # ha 를 hb 에 맞추려면 (dx0, dy0) 만큼 옮긴다
    out = {"ok": False, "M": np.array([[1.0, 0, 0], [0, 1.0, 0]]), "dx": 0.0, "dy": 0.0, "theta_deg": 0.0,
           "resid": 9.9, "init": [dx0 / scale, dy0 / scale], "msg": "", "excl": 0.0}
    if abs(dx0) > MAX_SHIFT_FRAC * ha.shape[1] or abs(dy0) > MAX_SHIFT_FRAC * ha.shape[0]:
        out["msg"] = "위상 상관 이동이 너무 큼 (%.0f, %.0f px)" % (dx0 / scale, dy0 / scale)
        return out
    size = (hb.shape[1], hb.shape[0])
    base = np.ones_like(hb, bool) if sm is None else (sm > 0)   # 남길 곳의 바탕 = 찾을 곳 - 가장자리 8 px
    base[:8, :] = base[-8:, :] = False
    base[:, :8] = base[:, -8:] = False
    n_base = max(1, int(base.sum()))
    init = np.array([[1.0, 0, dx0], [0, 1.0, dy0]], np.float32)
    warp = init.copy()
    use, excl = base, 0.0
    kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (CHG_GROW_PX, CHG_GROW_PX))
    crit = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 80, 1e-6)
    for r in range(CHG_ROUNDS + 1):
        d = cv2.warpAffine(ha, warp, size, flags=cv2.INTER_LINEAR) - hb      # M = 기준→현재 이므로 기준(M⁻¹·x) = 정방향 warp
        du = d[use]
        sigma = 1.4826 * float(np.median(np.abs(du - np.median(du)))) + 1e-6
        chg = cv2.dilate((np.abs(d) > CHG_K * sigma).astype(np.uint8), kern) > 0
        new = base & ~chg
        frac = 1.0 - float(new.sum()) / n_base
        if frac <= CHG_MAX_FRAC:
            use, excl = new, frac
        if r == CHG_ROUNDS:
            break
        try:
            _cc, w2 = cv2.findTransformECC(ha, hb, init.copy(), cv2.MOTION_EUCLIDEAN, crit,
                                           use.astype(np.uint8) * 255, 5)
            warp = w2
        except cv2.error as e:
            out["msg"] = "정밀 정렬 실패 · 이동만 보정 (%s)" % str(e).splitlines()[0][:50]
            warp = init                                         # 위상 상관 초기값만으로 계속(ECC 가 중간에 망가뜨린 변환은 쓰지 않는다)
            break
    Ms = np.asarray(warp, np.float64)
    M = Ms.copy()
    M[:, 2] = Ms[:, 2] / scale                                  # 이동만 원해상도로(회전 · 평행이동은 닮음 변환이라 선형부는 그대로)
    th = math.degrees(math.atan2(M[1, 0], M[0, 0]))
    # 잔차: 정렬한 기준 고역 영상과 현재 고역 영상의 차이(남긴 곳만)
    d = cv2.warpAffine(ha, Ms.astype(np.float32), size, flags=cv2.INTER_LINEAR) - hb
    resid = float(np.std(d[use])) / (float(np.std(hb[use])) + 1e-6)
    out.update({"M": M, "dx": float(M[0, 2]), "dy": float(M[1, 2]), "theta_deg": th, "resid": resid,
                "ok": bool(resid < RESID_FAIL and np.isfinite(resid)), "msg": out["msg"], "excl": excl})
    if not out["ok"] and not out["msg"]:
        out["msg"] = "정렬 잔차가 큼 (%.2f)" % resid
    return out


def align(ref, cur, mask=None, scales=(ALIGN_SCALE, 0.5)):
    """기준 → 현재 정렬. 1/4 해상도로 먼저 하고, 실패하거나 잔차가 크면 1/2 해상도로 다시(가는 긁힘이 많은 판) - 잔차가 더 작은 쪽을 쓴다."""
    best = None
    for sc in scales:
        a = _align_at(ref, cur, mask, sc)
        if best is None or (a["ok"], not a["msg"], -a["resid"]) > (best["ok"], not best["msg"], -best["resid"]):
            best = a
        if best["ok"] and best["resid"] < RESID_EARLY and not best["msg"]:
            break
    return best


def warp_ref_roi(ref, M, roi):
    """기준을 현재 사진 좌표 ROI (x0, y0, x1, y1) 에 맞춰 잘라 낸다(M = 기준→현재)."""
    x0, y0, x1, y1 = roi
    Mr = np.asarray(M, np.float64).copy()
    Mr[0, 2] -= x0
    Mr[1, 2] -= y0
    return cv2.warpAffine(ref, Mr, (x1 - x0, y1 - y0), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _odd(n):
    n = int(round(n))
    return max(3, n | 1)


def diff_d(ref_w, cur, valid, L_px, sigma=1.5, k_chips=3.0):
    """기준(정렬됨)과 현재의 Lab 채널별 차이 → 완만한 성분(medianBlur, 칩 길이 x k) 제거 → 강건 z → d = √Σz². 반환 (d, 채널 σ)."""
    a = cv2.GaussianBlur(cv2.cvtColor(ref_w, cv2.COLOR_BGR2LAB).astype(np.float32), (0, 0), sigma)
    b = cv2.GaussianBlur(cv2.cvtColor(cur, cv2.COLOR_BGR2LAB).astype(np.float32), (0, 0), sigma)
    diff = b - a
    vm = valid > 0
    k = min(_odd(k_chips * L_px), _odd(min(valid.shape[:2]) - 2))
    d2 = np.zeros(valid.shape[:2], np.float32)
    sig = []
    for c in range(3):
        ch = diff[:, :, c]
        base = cv2.medianBlur(np.clip(np.rint(ch + 128.0), 0, 255).astype(np.uint8), k).astype(np.float32) - 128.0
        r = ch - base
        sel = r[vm] if vm.any() else r.ravel()
        med = float(np.median(sel))
        mad = float(np.median(np.abs(sel - med))) * 1.4826
        s = max(fd.MAD_FLOOR, mad)
        z = (r - med) / s
        d2 += z * z
        sig.append(round(s, 2))
    d = np.sqrt(d2)
    d[~vm] = 0.0
    return d, sig


def _fill_holes(m):
    """바깥에서 flood fill 한 뒤 반전 = 내부 구멍. 닫힌 테두리를 면으로 메운다."""
    h, w = m.shape
    pad = cv2.copyMakeBorder(m, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    ff = pad.copy()
    cv2.floodFill(ff, np.zeros((h + 4, w + 4), np.uint8), (0, 0), 255)
    holes = cv2.bitwise_not(ff)[1:-1, 1:-1]
    return cv2.bitwise_or(m, holes)


def cut_thin(m, L_work, k):
    """가는 선(긁힘) 떼어 내기: 반지름 r = L_work x k 인 원판으로 열고, 열린 덩어리를 r 만큼만 되살린다(원래 마스크 안에서만 - 칩 모서리는 복원, 긴 긁힘은 뿌리 r 만 남음)."""
    r = int(round(L_work * float(k)))
    if r < 2:
        return m
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    op = cv2.morphologyEx(m, cv2.MORPH_OPEN, se)
    return cv2.bitwise_and(cv2.dilate(op, se), m)


def _components(mask, d, exp_area, cfg, L_work=60.0, bigs=None):
    """모양 필터를 통과한 후보와 칩 크기 범위 밖 큰 덩어리 수. 후보 dict 는 fixed_detect.components 와 같은 키.
    bigs(목록)를 주면 큰 덩어리마다 {"x", "y", "m"(그 덩어리 마스크 0/255), "area"} 를 담는다(웨이퍼 후보 - 결과는 그대로)."""
    ko, kc = int(cfg["ref_open"]), int(cfg["ref_close"])
    m = mask
    if str(cfg.get("ref_order", "close_first")) == "close_first":
        # 반투명 칩은 테두리만 차이로 보인다 - 얇은 테두리가 open 에 지워지기 전에 닫고 구멍을 메운 뒤 연다
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((kc, kc), np.uint8))
        m = _fill_holes(m)
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((ko, ko), np.uint8))
    else:
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((ko, ko), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((kc, kc), np.uint8))
        m = _fill_holes(m)
    n, lab, stats, cent = cv2.connectedComponentsWithStats((m > 0).astype(np.uint8), 8)
    lo, hi = [float(v) for v in cfg["ref_area_ratio"]]
    out, big = [], 0
    for i in range(1, n):
        area = float(stats[i, cv2.CC_STAT_AREA])
        if area > hi * exp_area:
            big += 1
            if bigs is not None:
                bx, by, bw, bh = (int(stats[i, k]) for k in (cv2.CC_STAT_LEFT, cv2.CC_STAT_TOP, cv2.CC_STAT_WIDTH, cv2.CC_STAT_HEIGHT))
                bigs.append({"x": bx, "y": by, "m": (lab[by:by + bh, bx:bx + bw] == i).astype(np.uint8) * 255, "area": area})
            continue
        if area < lo * exp_area:
            continue
        bx, by, bw, bh = (int(stats[i, k]) for k in (cv2.CC_STAT_LEFT, cv2.CC_STAT_TOP, cv2.CC_STAT_WIDTH, cv2.CC_STAT_HEIGHT))
        sub = (lab[by:by + bh, bx:bx + bw] == i).astype(np.uint8)
        cs, _ = cv2.findContours(sub, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not cs:
            continue
        cnt = max(cs, key=cv2.contourArea)
        pts = cnt.reshape(-1, 2) + [bx, by]
        hull = cv2.convexHull(pts.astype(np.int32))
        ha = cv2.contourArea(hull)
        if ha < 1:
            continue
        sol = area / ha
        (rcx, rcy), (rw, rh), ang = cv2.minAreaRect(hull)
        long_, short_ = max(rw, rh), max(1e-6, min(rw, rh))
        ok = sol >= float(cfg["ref_min_solidity"]) and long_ / short_ <= float(cfg["ref_max_aspect"])
        if not ok and True:
            th = cut_thin(sub * 255, L_work, cfg["ref_thin_k"])
            ys2, xs2 = np.nonzero(th)
            if len(xs2) >= lo * exp_area:
                a2 = float(len(xs2))
                cs2, _ = cv2.findContours(th, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
                cnt2 = max(cs2, key=cv2.contourArea)
                hull2 = cv2.convexHull(cnt2)
                ha2 = cv2.contourArea(hull2)
                (_a, _b), (rw2, rh2), ang2 = cv2.minAreaRect(hull2)
                if ha2 > 1 and a2 / ha2 >= float(cfg["ref_min_solidity"]) and max(rw2, rh2) / max(1e-6, min(rw2, rh2)) <= RESCUE_MAX_ASPECT                         and a2 <= hi * exp_area and float(np.median(d[ys2 + by, xs2 + bx])) >= float(cfg["ref_seed"]):
                    er2 = cv2.erode(th, np.ones((9, 9), np.uint8))
                    ring2, inner2 = (th > 0) & (er2 == 0), er2 > 0
                    dd2 = d[by:by + bh, bx:bx + bw]
                    if inner2.any() and ring2.any() and float(dd2[ring2].mean()) < float(dd2[inner2].mean()) * RING_RATIO:
                        out.append({"cx": float(cent[i][0]), "cy": float(cent[i][1]), "area": area, "long": long_, "short": short_,
                                    "sol": sol, "fill": area / max(1e-6, rw * rh), "asp": long_ / short_, "ok": False,
                                    "strength": float(np.median(d[np.nonzero(sub)[0] + by, np.nonzero(sub)[1] + bx])), "hull": hull.reshape(-1, 2), "ang": float(ang)})
                        continue
                    cy2, cx2 = float(ys2.mean()), float(xs2.mean())
                    out.append({"cx": cx2 + bx, "cy": cy2 + by, "area": a2, "long": max(rw2, rh2), "short": min(rw2, rh2), "sol": a2 / ha2,
                                "fill": a2 / max(1e-6, rw2 * rh2), "asp": max(rw2, rh2) / max(1e-6, min(rw2, rh2)), "ok": True,
                                "strength": float(np.median(d[ys2 + by, xs2 + bx])), "hull": hull2.reshape(-1, 2) + [bx, by], "ang": float(ang2),
                                "rescued": True})
                    continue
        ys, xs = np.nonzero(sub)
        out.append({"cx": float(cent[i][0]), "cy": float(cent[i][1]), "area": area, "long": long_, "short": short_,
                    "sol": sol, "fill": area / max(1e-6, rw * rh), "asp": long_ / short_, "ok": ok,
                    "strength": float(np.median(d[ys + by, xs + bx])), "hull": hull.reshape(-1, 2), "ang": float(ang)})
    return out, big


def drop_near_edge(cands, valid, cfg, L_work):
    """감지 영역 경계(valid 의 바깥)에서 ref_edge_k x 칩 길이 안에 껍질이 닿은 후보를 뺀다. 반환: (남은 후보, 뺀 개수)."""
    dist = cv2.distanceTransform((valid > 0).astype(np.uint8), cv2.DIST_L2, 3)
    band = float(cfg["ref_edge_k"]) * L_work
    keep, dropped = [], 0
    for c in cands:
        hh = c["hull"]
        dmin = float(min(dist[min(max(int(y), 0), dist.shape[0] - 1), min(max(int(x), 0), dist.shape[1] - 1)] for x, y in hh))
        if dmin < band:
            dropped += 1
        else:
            keep.append(c)
    return keep, dropped


def faint_chips(d_soft, d_hard, exp_area, taken, cfg, L_work):
    """약한 칩 재탐색: σ2 로 흐린 d 를 낮은 기준으로 다시 이진화해(ref_faint 부터 1.0 위까지) 닫힌 테두리를 면으로 메운 덩어리 중 칩 크기 범위인 것을 찾는다.
    반투명 칩은 내부 차이가 없고 테두리만 보이므로 테두리가 내부보다 d 가 높아야 한다(ring/inner >= RING_RATIO). taken = 이미 찾은 후보 (cx, cy, 면적).
    새 칩은 그대로의 덩어리에서만 찾고, 긁힘을 떼어 낸 덩어리(cut_thin)는 이미 찾은 후보가 칩의 반쪽이었을 때 그 후보를 대신하는 데에만 쓴다(grow)."""
    lo, hi = [float(v) for v in cfg["ref_area_ratio"]]
    lo = max(lo, FAINT_MIN_RATIO)                          # 약한 칩은 작은 얼룩과 구분이 어려워 더 큰 것만
    base = float(cfg["ref_faint"])
    out = []
    centers = [(t[0], t[1]) for t in taken]
    areas = {i: t[2] for i, t in enumerate(taken)}
    grown = set()
    for th in (base + 1.0, base + 0.5, base):
        m0 = (d_soft > th).astype(np.uint8) * 255
        m0 = cv2.morphologyEx(m0, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        m0 = _fill_holes(m0)
        m0 = cv2.morphologyEx(m0, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        for thin in (False, True):
            m = cut_thin(m0, L_work, cfg["ref_thin_k"]) if thin else m0
            n, lab, stats, cent = cv2.connectedComponentsWithStats((m > 0).astype(np.uint8), 8)
            for i in range(1, n):
                area = float(stats[i, cv2.CC_STAT_AREA])
                if not (lo * exp_area <= area <= hi * exp_area):
                    continue
                bw, bh = int(stats[i, cv2.CC_STAT_WIDTH]), int(stats[i, cv2.CC_STAT_HEIGHT])
                if max(bw, bh) > 2.2 * L_work or max(bw, bh) < 0.4 * L_work:
                    continue
                bx, by = int(stats[i, cv2.CC_STAT_LEFT]), int(stats[i, cv2.CC_STAT_TOP])
                sub = (lab[by:by + bh, bx:bx + bw] == i).astype(np.uint8)
                cs, _ = cv2.findContours(sub, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
                if not cs:
                    continue
                cnt = max(cs, key=cv2.contourArea)
                hull = cv2.convexHull(cnt)
                ha = cv2.contourArea(hull)
                if ha < 1 or area / ha < float(cfg["ref_min_solidity"]):
                    continue
                (rcx, rcy), (rw, rh), ang = cv2.minAreaRect(hull)
                long_, short_ = max(rw, rh), max(1e-6, min(rw, rh))
                if long_ / short_ > float(cfg["ref_max_aspect"]):
                    continue
                cx, cy = float(cent[i][0]), float(cent[i][1])
                near = [j for j, t in enumerate(centers) if math.hypot(cx - t[0], cy - t[1]) < 0.6 * L_work]
                grow_idx = None
                if near:
                    # 이미 찾은 후보가 이 덩어리의 일부(테두리가 끊겨 반쪽만 잡힘)면 더 큰 덩어리로 바꾼다
                    j0 = near[0]
                    if j0 < len(taken) and len(near) == 1 and j0 not in grown and areas.get(j0, 1e9) < GROW_MAX_TAKEN * exp_area and area >= GROW_RATIO * areas.get(j0, 1e9):
                        grow_idx = j0
                    else:
                        continue
                elif thin:
                    continue                                    # 떼어 낸 덩어리는 새 칩을 만들지 않는다(오검출 증가: 164607 · 174202 각 +1)
                er = cv2.erode(sub, np.ones((9, 9), np.uint8))
                ring, inner = (sub > 0) & (er == 0), er > 0
                if not inner.any() or not ring.any():
                    continue
                dd = d_soft[by:by + bh, bx:bx + bw]
                if grow_idx is None and float(dd[ring].mean()) < float(dd[inner].mean()) * RING_RATIO:
                    continue                                    # 대신하는 덩어리는 이미 모양 · 세기를 통과한 후보를 품고 있어 테두리 검사를 건너뛴다
                pts = hull.reshape(-1, 2) + [bx, by]
                out.append({"cx": cx, "cy": cy, "area": area, "long": long_, "short": short_, "sol": area / ha,
                            "fill": area / max(1e-6, rw * rh), "asp": long_ / short_, "ok": True,
                            "strength": float(dd[ring].mean()), "hull": pts, "ang": float(ang), "grow": grow_idx})
                if grow_idx is not None:
                    grown.add(grow_idx)
                else:
                    centers.append((cx, cy))
    return out


def detect_crop(crop, ref_crop, valid, mm_px, params, area_poly=None, log=print):
    """감지 영역 crop(현재) 과 정렬한 기준 crop 의 차이로 칩을 찾는다 → FixedResult(샘플 좌표 = crop 원해상도 px, fixed_detect 와 같은 dict + source).

    배치(layout auto|grid)는 fixed_detect.decide_grid 가 판단한다 - 격자가 맞으면 빈 칸을 예측(weak)하고, 격자에 안 맞는 후보도 샘플로 유지한다.
    """
    t_all = time.perf_counter()
    cfg = fd.cfg_of(params)
    H0, W0 = crop.shape[:2]
    res = fd.FixedResult()
    res.wafer = fd.Wafer(found=False, surface="plate", mm_per_px=float(mm_px), scale_source="settings")
    L_orig = float(cfg["chip_mm"]) / max(mm_px, 1e-9)
    Lw = float(cfg["work_long_px"])
    s = min(1.0, Lw / L_orig)
    if s < 0.999:
        sz = (max(32, int(round(W0 * s))), max(32, int(round(H0 * s))))
        cs = cv2.resize(crop, sz, interpolation=cv2.INTER_AREA)
        rs = cv2.resize(ref_crop, sz, interpolation=cv2.INTER_AREA)
        vs = cv2.resize(valid, sz, interpolation=cv2.INTER_NEAREST)
        s = sz[0] / float(W0)
    else:
        cs, rs, vs, s = crop, ref_crop, valid, 1.0
    Lw_real = L_orig * s
    t0 = time.perf_counter()
    d, sig = diff_d(rs, cs, vs, Lw_real, k_chips=3.0)
    t_d = time.perf_counter() - t0
    exp_area = 0.35 * Lw_real * Lw_real
    mask = (d > float(cfg["ref_seed"])).astype(np.uint8) * 255
    bigs = [] if cfg.get("wafer_on") else None
    cands, big = _components(mask, d, exp_area, cfg, Lw_real, bigs)
    good, n_edge = drop_near_edge([c for c in cands if c["ok"]], vs, cfg, Lw_real)
    if cfg.get("ref_faint_on", True):                               # 약한 칩 재탐색(끄면 잡음 수준 얼룩을 올리지 않는다 - 차이 세기 2.6 얼룩이 샘플로 나온 일)
        soft = cv2.GaussianBlur(d, (0, 0), 2.0)
        faint, _n2 = drop_near_edge(faint_chips(soft, d, exp_area, [(c["cx"], c["cy"], c["area"]) for c in good], cfg, Lw_real), vs, cfg, Lw_real)
    else:
        faint = []
    drop = {f["grow"] for f in faint if f.get("grow") is not None}
    if drop:
        good = [c for i, c in enumerate(good) if i not in drop]
    log("기준 차이  : 채널 σ %s · 후보 %d · 모양 통과 %d · 경계 근처 %d · 약한 칩 %d · 큰 덩어리 %d" % (sig, len(cands), len(good), n_edge, len(faint), big))
    warnings = []
    ap = None if area_poly is None else (np.asarray(area_poly, np.float64) * s).astype(np.float32).reshape(-1, 1, 2)
    allc = [(c, "detected", False) for c in good] + [(c, "local", True) for c in faint]
    grid, why = fd.decide_grid([(c["cx"], c["cy"]) for c, _s, _w in allc], cfg, ap)
    if str(cfg["layout"]) == "grid" and grid is None and why:
        warnings.append(why)
    samples = []
    n_pred = 0
    if grid is None:
        log("배치      : %s" % (why or "자동 판단 → 자유 배치"))
        for c, src, weak in allc:
            samples.append(fd._make_sample(c, s, mm_px, src, weak, W0, H0))
    else:
        log("격자      : %dx%d · 인라이어 %d/%d · 간격 %.1f px(원본)" % (grid["ni"], grid["nj"], grid["n_inl"], len(allc), grid["spacing"] / s))
        tol = 0.5 * grid["spacing"]
        taken = {}
        extra = []
        for c, src, weak in allc:
            best = None
            for key, p in grid["slots"].items():
                dd = math.hypot(c["cx"] - p[0], c["cy"] - p[1])
                if dd < tol and (best is None or dd < best[0]):
                    best = (dd, key)
            if best is not None and (best[1] not in taken or c["strength"] > taken[best[1]][0]["strength"]):
                if best[1] in taken:
                    extra.append(taken[best[1]])
                taken[best[1]] = (c, src, weak)
            else:
                extra.append((c, src, weak))
        for key in sorted(grid["slots"], key=lambda kk: (kk[1], kk[0])):
            if key in taken:
                c, src, weak = taken[key]
                sm = fd._make_sample(c, s, mm_px, src, weak, W0, H0)
            elif bool(cfg["emit_predicted"]):
                n_pred += 1
                sm = fd._predicted_sample(grid["slots"][key], grid["u"], Lw_real, exp_area, s, mm_px, W0, H0)
            else:
                continue
            sm["_slot"] = key
            samples.append(sm)
        for c, src, weak in extra:
            samples.append(fd._make_sample(c, s, mm_px, src, weak, W0, H0))
        if extra:
            warnings.append("격자 밖 후보 %d개 유지 · 확인 필요" % len(extra))
        if n_pred:
            warnings.append("예측 %d (확인 필요)" % n_pred)
    samples.sort(key=lambda sm: (round(sm["y_px"] / max(L_orig, 1.0)), sm["x_px"]))
    for i, sm in enumerate(samples, 1):
        sm["no"] = i
    res.samples, res.warnings = samples, warnings
    cnt = {k: sum(1 for x in samples if x["source"] == k) for k in ("detected", "local", "predicted")}
    res.detect_ms = (time.perf_counter() - t_all) * 1000.0
    res.diag = {"chip_long_px": round(L_orig, 1), "scale": round(s, 4), "sources": cnt, "big_blobs": big, "sigma": sig,
                "grid": None if grid is None else {"inliers": grid["n_inl"], "n_good": len(allc), "spacing_px": round(grid["spacing"] / s, 1),
                                                    "uv": [(grid["u"] / s).tolist(), (grid["v"] / s).tolist()]},
                "time_ms": {"diff": round(t_d * 1000.0, 1)}, "path": "ref"}
    if bigs is not None:
        res.diag["wafer"] = wafer_circles(bigs, d, s, mm_px, cfg)        # 큰 덩어리마다 원(crop 원해상도 px) - 고르기는 부르는 쪽(find.py)
    log("출처      : 검출 %d · 보완 %d · 예측 %d · 시간 %.0f ms (차이 %.0f)" % (cnt["detected"], cnt["local"], cnt["predicted"], res.detect_ms, t_d * 1000.0))
    return res


def _circle_lsq(pts):
    """윤곽 점 최소제곱 원(x² + y² + Dx + Ey + F = 0). 반환 (cx, cy, r) | None."""
    x, y = pts[:, 0], pts[:, 1]
    A = np.column_stack([x, y, np.ones_like(x)])
    sol, *_ = np.linalg.lstsq(A, -(x * x + y * y), rcond=None)
    cx, cy = -sol[0] / 2.0, -sol[1] / 2.0
    r2 = cx * cx + cy * cy - sol[2]
    if not np.isfinite(r2) or r2 <= 0:
        return None
    return float(cx), float(cy), float(math.sqrt(r2))


def fit_circle(pts):
    """원 맞춤: 전체로 한 번 → 원에서 크게 벗어난 점(잔차 > max(WAFER_OUT_K × 강건 σ, WAFER_OUT_MIN_PX) - 플랫 · 잡음)을 빼고 다시(두 번).
    반환 {"cx", "cy", "r", "resid_med"(모든 윤곽 점의 |원 거리 잔차| 중앙값), "n", "used"} | None. 단위 = 입력 단위."""
    pts = np.asarray(pts, np.float64).reshape(-1, 2)
    if len(pts) < 3:
        return None
    c = _circle_lsq(pts)
    if c is None:
        return None
    keep = np.ones(len(pts), bool)
    for _ in range(2):
        r = np.hypot(pts[:, 0] - c[0], pts[:, 1] - c[1]) - c[2]
        sig = 1.4826 * float(np.median(np.abs(r - np.median(r))))
        k = np.abs(r - float(np.median(r))) <= max(WAFER_OUT_K * sig, WAFER_OUT_MIN_PX)
        if k.sum() < max(3, len(pts) // 2):
            break
        c2 = _circle_lsq(pts[k])
        if c2 is None:
            break
        c, keep = c2, k
    r = np.abs(np.hypot(pts[:, 0] - c[0], pts[:, 1] - c[1]) - c[2])
    return {"cx": c[0], "cy": c[1], "r": c[2], "resid_med": float(np.median(r)), "n": int(len(pts)), "used": int(keep.sum())}


def _edge_radius(d, cx, cy, r0):
    """반지름 다듬기: 차이 d 는 경계 안팎으로 번지고 경계에서 가장 크다(가운데 · 바깥은 완만한 성분을 빼서 0 에 가깝다).
    덩어리 마스크의 바깥 윤곽은 번진 만큼 밖에 있어 지름이 커 보인다 → 맞춘 원 둘레 ± WAFER_EDGE_WIN_PX 의 화소를 반지름 0.25 px 칸으로 모아 평균 d 가 가장 큰 반지름."""
    H, W = d.shape[:2]
    win = WAFER_EDGE_WIN_PX
    x0, x1 = max(0, int(cx - r0 - win - 1)), min(W, int(cx + r0 + win + 2))
    y0, y1 = max(0, int(cy - r0 - win - 1)), min(H, int(cy + r0 + win + 2))
    if x1 <= x0 or y1 <= y0:
        return r0
    yy, xx = np.mgrid[y0:y1, x0:x1]
    rho = np.hypot(xx - cx, yy - cy)
    sel = np.abs(rho - r0) <= win
    if sel.sum() < 50:
        return r0
    bins = np.round((rho[sel] - (r0 - win)) / 0.25).astype(np.int64)
    n = int(bins.max()) + 1
    sums = np.bincount(bins, weights=d[y0:y1, x0:x1][sel].astype(np.float64), minlength=n)
    cnt = np.bincount(bins, minlength=n)
    prof = np.where(cnt > 0, sums / np.maximum(cnt, 1), 0.0)
    prof = np.convolve(prof, np.ones(5) / 5.0, mode="same")          # 0.25 px 칸 5개(1.25 px) 평균
    return float(r0 - win + 0.25 * int(np.argmax(prof)))


def wafer_circles(bigs, d, s, mm_px, cfg):
    """큰 덩어리마다: 구멍 메우기(연마 웨이퍼는 천장 · 조명이 비쳐 안쪽 일부가 판처럼 보인다) → 바깥 윤곽 → 원 맞춤(fit_circle) → 반지름 다듬기(_edge_radius).
    사진은 판 mm 로 보정된 것이라 타원이 아니라 원으로 맞춘다. 통과 = 지름이 wafer_d_mm ± wafer_tol_mm 이고 잔차 중앙값 ≤ 지름 × WAFER_RESID_FRAC
    (원 가운데가 판 사각형 안인지는 부르는 쪽이 본다). 반환 [{"cx", "cy"(crop 원해상도 px), "r_px", "d_mm", "resid_mm", "area_mm2", "ok", "why"}] - 넓은 것부터."""
    out = []
    k = float(mm_px) / max(float(s), 1e-9)                           # 작업 px → mm
    D, tol = float(cfg.get("wafer_d_mm", 100.0)), float(cfg.get("wafer_tol_mm", 4.0))
    for b in bigs:
        m = _fill_holes(b["m"])
        cs, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not cs:
            continue
        cnt = max(cs, key=cv2.contourArea)
        pts = cnt.reshape(-1, 2).astype(np.float64) + [b["x"], b["y"]]
        if len(pts) < WAFER_MIN_PTS:
            continue
        f = fit_circle(pts)
        if f is None:
            continue
        r = _edge_radius(d, f["cx"], f["cy"], f["r"] + 0.5)          # +0.5: 윤곽 점은 경계 화소의 가운데
        d_mm, resid_mm = 2.0 * r * k, f["resid_med"] * k
        why = []
        if abs(d_mm - D) > tol:
            why.append("지름 %.1f mm" % d_mm)
        if resid_mm > WAFER_RESID_FRAC * d_mm:
            why.append("잔차 %.2f mm" % resid_mm)
        out.append({"cx": f["cx"] / s, "cy": f["cy"] / s, "r_px": r / s, "d_mm": round(d_mm, 2), "resid_mm": round(resid_mm, 3),
                    "area_mm2": round(float(b["area"]) * k * k, 1), "ok": not why, "why": " · ".join(why)})
    out.sort(key=lambda c: -c["area_mm2"])
    return out
