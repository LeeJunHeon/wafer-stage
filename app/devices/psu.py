"""psu.py - TEC 전원 장치(GPIB · 모델 모름). 가열 장치 TEC(heat_source = tec)일 때만 쓴다.

기존 LabVIEW 프로그램(K2110 and K2450 for VO2_20250703.vi)은 GPIB0::6::INSTR · max volt 14 V 로 이 장비를 썼다.
전원 장치 명령은 별도 하위 VI 라 모델 · 명령어를 모른다(아이콘에 VSET · OFF 로 보임) → 명령은 설정의 틀(tec_cmd_*)로 보낸다:
  빈 칸 = 보내지 않음 · {v} 전압 · {a} 전류(str.format) · 기본은 SCPI(VOLT {v:.3f} · CURR {a:.3f} · OUTP ON/OFF · MEAS:VOLT? · MEAS:CURR?).
VISA 층(visa_kind · VisaError · VisaUnavailable · 시간 초과 · visa.log 기록)은 meters 와 같이 쓴다. 시리얼(ASRL) 주소는 거절한다.
전압은 언제나 0 ≤ v ≤ tec_max_volt 로 자른 뒤 보낸다 - 이보다 큰 전압은 어떤 길로도 나가지 않는다.
"""

import re
import time

from app.devices import meters
from app.devices.meters import VisaError, VisaUnavailable

NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")    # 글자에 붙은 채널 번호(V1 · I1)는 값이 아니다
URGENT_MS = 1000                                    # 비상정지 · 종료 · 차단 때 끄기 명령의 시간 한도(ms)
TMPL_KEYS = ("tec_cmd_idn", "tec_cmd_init", "tec_cmd_volt", "tec_cmd_curr", "tec_cmd_on", "tec_cmd_off", "tec_cmd_meas_v", "tec_cmd_meas_i")


def first_number(txt):
    """응답에서 첫 숫자(예 "4.180" · "4.180V" · "V1 4.18" · "I1 0.512" · "VOLT 4.18" · "+4.18E+00"). 못 읽으면 None."""
    v = meters.parse_float(txt)
    if v is not None:
        return v
    m = NUM_RE.search(str(txt or ""))
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


class TecPsu(meters._Dev):
    NAME = "PSU"

    def __init__(self, addr, cfg):
        super().__init__(addr)
        self.cfg = cfg                              # Config(또는 dict) - 최대 전압 · 전류 한도는 쓸 때마다 읽는다
        self.t = {}                                 # 명령 틀(열 때 settings 에서 읽는다)
        self.v_set = 0.0                            # 마지막으로 보낸 전압(V)
        self.out = False                            # 마지막으로 보낸 출력 상태
        self._warned = set()                        # 이 연결에서 한 번만 남긴 주의(읽기 실패 등)

    # ---- 틀 ----
    def _fmt(self, key, **kw):
        tmpl = str(self.t.get(key) or "").strip()
        if not tmpl:
            return ""
        try:
            return tmpl.format(**kw)
        except (KeyError, IndexError, ValueError) as e:
            raise VisaError("명령 틀 오류 · %s · %s" % (key, str(e)[:30]))

    def _warn(self, key, text):
        if key in self._warned:
            return
        self._warned.add(key)
        fn = meters.WARN
        if fn is not None:
            try:
                fn(text)
            except Exception:                                       # noqa: BLE001
                pass

    def max_volt(self):
        return float(self.cfg["tec_max_volt"])

    # ---- 연결 ----
    def open(self):
        """열기 → 이름 조회(틀이 비면 생략) → 시작 명령(비면 생략) → 안전 상태(전압 0 → 출력 끔) → 전류 한도(tec_max_a > 0 일 때)."""
        if meters.visa_kind(self.addr) == "시리얼":
            raise VisaError("시리얼 포트는 전원 장치로 사용 불가")
        self.t = {k: str(self.cfg[k] or "") for k in TMPL_KEYS}
        self._warned = set()
        t0 = time.monotonic()
        try:
            self.res = meters._rm().open_resource(self.addr)
        except VisaUnavailable:
            raise
        except Exception as e:                                      # noqa: BLE001
            meters._log(self.NAME, self.addr, "open", "", None, time.monotonic() - t0, e)
            raise VisaError("장비 열기 실패 · %s · %s" % (self.addr, str(e)[:40]))
        meters._log(self.NAME, self.addr, "open", "", "ok", time.monotonic() - t0, None)
        try:
            self.res.timeout = meters.VISA_TIMEOUT_MS
        except Exception:                                           # noqa: BLE001
            pass
        try:
            q = self._fmt("tec_cmd_idn")
            self.idn = self.query(q) if q else "이름 조회 안 함"
            cmd = self._fmt("tec_cmd_init")
            if cmd:
                self.write(cmd)
            self.set_volt(0.0)
            self.output(False)
            a = float(self.cfg["tec_max_a"])
            if a > 0:
                cmd = self._fmt("tec_cmd_curr", a=a)
                if cmd:
                    self.write(cmd)
        except VisaError:
            self.close()
            raise
        return self.idn

    # ---- 출력 ----
    def set_volt(self, v):
        """0 ≤ v ≤ tec_max_volt 로 잘라 보낸다. 반환 = 보낸 전압."""
        v = max(0.0, min(self.max_volt(), float(v)))
        cmd = self._fmt("tec_cmd_volt", v=v)
        if cmd:
            self.write(cmd)
        self.v_set = v
        return v

    def output(self, on):
        cmd = self._fmt("tec_cmd_on" if on else "tec_cmd_off")
        if cmd:
            self.write(cmd)
        self.out = bool(on)

    def read(self):
        """(V | None, I | None). 틀이 비었거나 응답을 숫자로 못 읽거나 조회가 실패하면 None(멈추지 않음 · 연결마다 주의 한 번)."""
        out = []
        for key, name in (("tec_cmd_meas_v", "전압"), ("tec_cmd_meas_i", "전류")):
            q = self._fmt(key)
            if not q:
                out.append(None)
                continue
            try:
                r = self.query(q)
            except VisaError as e:
                self._warn(key, "TEC 전원 장치 %s 읽기 실패 · %s · 명령 틀 확인" % (name, str(e)[:40]))
                out.append(None)
                continue
            v = first_number(r)
            if v is None:
                self._warn(key, "TEC 전원 장치 %s 응답 숫자 아님 · %s · 명령 틀 확인" % (name, str(r)[:30]))
            out.append(v)
        return out[0], out[1]

    def off_urgent(self, wait_s=1.0):
        """비상정지 · 종료 · 차단용: 전압 0 · 출력 끔을 짧은 시간 한도로. 장비 잠금은 wait_s 만 기다리고 못 얻으면 잠금 없이 쓴다(끄는 것이 먼저다).
        둘 중 하나라도 실패하면 VisaError(둘 다 시도한 뒤)."""
        got = self.lock.acquire(timeout=wait_s)
        res = self.res
        old = None
        err = None
        try:
            if res is not None:
                try:
                    old = res.timeout
                    res.timeout = URGENT_MS
                except Exception:                                   # noqa: BLE001
                    old = None
            for fn in (lambda: self.set_volt(0.0), lambda: self.output(False)):
                try:
                    fn()
                except VisaError as e:
                    err = err or e
        finally:
            if res is not None and old is not None:
                try:
                    res.timeout = old
                except Exception:                                   # noqa: BLE001
                    pass
            if got:
                self.lock.release()
        if err is not None:
            raise err


__all__ = ["TecPsu", "first_number", "VisaError", "VisaUnavailable"]
