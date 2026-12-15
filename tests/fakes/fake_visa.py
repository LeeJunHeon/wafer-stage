"""fake_visa.py - 가짜 측정 장비(Keithley 2110 · 2450)와 열 · VO2 모델. 실제 VISA 를 열지 않는다.

  - K2110 · K2450 의 SCPI 명령을 흉내 낸다(매뉴얼 문법 그대로 - 모르는 명령은 오류 큐에 쌓고 응답하지 않는다).
  - 열 모델(Lab): 히트건 켜짐/꺼짐 · 쿨러 켜짐 · 지연(열전대 1차 지연). 시간은 clock() 으로 받는다(시뮬레이션 배율 적용).
  - VO2 저항 모델: 가열 약 66 °C · 냉각 약 58 °C 에서 3e5 ↔ 2e2 Ω 로 바뀌는 고리(히스테리시스).
  - 오류 조작(lab.fault): tc_open(열전대 끊김) · disconnect(연결 끊김) · ilim(전류 한도 걸림) · slow(느린 응답 s) ·
    range_flag("" | "once" | "latch" - 출력이 켜진 채 범위를 낮추면 다음 :READ? 의 한도 표시가 1 · 값은 정상 · latch 는 *RST 까지 계속)
  - K2450 전류 한도(실장비와 같게): 고정 범위 R 에서 :SOUR:VOLT:ILIM x 는 0.106 R ≤ x ≤ 1.05 R 만 받는다(매뉴얼 "Source limits" 표 · 12-80) -
    밖이면 한도 그대로 + 오류 큐 5077 "Cannot change source Limit for measure range"(2026-11-26 실장비) ·
    :SENS:CURR:RANG R 을 받으면 한도가 1.06 R 보다 크면 1.06 R 로 낮추고(실측 2026-11-25 · 올려도 되돌리지 않음) 0.106 R 보다 작으면 0.106 R 로 올린다(둘 다 오류 없음) ·
    자동 범위에서는 범위가 한도를 바꾸지 않고 ILIM 도 그대로 받는다 · *RST = 자동 범위 · 한도 0.1 A · *CLS = 오류 큐 비움 ·
    lab.fault["ilim_frozen"] = ILIM 쓰기 · RANG 의 한도 변경을 모두 무시(한도를 다시 걸 수 없는 장비) ·
    전류가 지금 한도를 넘으면 한도 값 + 한도 표시 · :SOUR:VOLT:ILIM? · :SENS:CURR:RANG? 에 지금 값.
  - K2450 읽기 :READ? "defbuffer1", READ, SOUR, SOURSTAT → "전류,전압,상태"(전압 = 2단자 설정 전압 · 전류 한도에 걸리면 전류 × 저항 · 4단자는 감지 핀이 본 전압) ·
    lab.fault["no_vread"] = 그 형식에 응답 없음(시간 초과 - 프로그램이 :READ? 로 되돌아가는지 본다) · :READ? 는 전류만.
  - 4단자 감지 모델 lab.sense_frac(None = 정상 · 0~1 = 감지 두 핀이 FORCE 전압 중 보는 비율): FORCE 전압 = min(설정 ÷ frac, 한계) ·
    한계 = 과전압 보호 단계(걸려 있으면) · 없으면 설정 + 10 V(매뉴얼 FORCE–SENSE 선 사이 최대 5 V × 2) · 전류 = FORCE ÷ (시료 + rc) · 읽히는 전압 = FORCE × frac ·
    보호 단계에 닿으면 PROT:TRIP 1. 감지 핀이 떠 있는 접촉(핀 n < 4)도 frac 0 과 같다.
  - K2450 실장비 흉내 고르기: lab.over_mode("limit"(기본 · 실장비) - 한도에 묶인 값 그대로 | "over" - 고정 범위의 105 % 를 넘으면 9.91E37 |
    "clamp" - 부호 × 1.05 × 범위 + 한도 표시 - 둘은 시험용) ·
    lab.first_gain(출력을 켠 뒤 첫 :READ? 값에 (1 + first_gain) - 기본 0)
  - 읽기 시간: lab.read_dt(공통) · read_dt_t(온도) · read_dt_r(저항) - 값은 읽기 구간 한가운데의 것 · 읽는 동안 Lab 전체 잠금을 쥐지 않아 두 장비를 동시에 읽는다
  - 핀이 접촉 높이에 있지 않으면 열전대가 공기 온도를 잰다(lab.pin_down() 이 False).
  - 스테이션 켠 직후 튐(lab.kick_c · kick_rise_s · kick_tau_s · kick_fn = 켠 뒤 지난 초 | None - conftest 가 시험용 히트건 since_on 을 꽂는다):
    열전대 값 + kick_c × 모양(s < kick_rise_s 면 s ÷ kick_rise_s · 그 뒤 exp(−(s − kick_rise_s) ÷ kick_tau_s)) · 스테이션이 꺼져 있으면 0 · 기본 kick_c 0(없음)
    (2026-11-26 실장비: 켠 뒤 5 초 100 % 유지로 약 8초에 +42 °C)
  - 접촉 찾기 흉내(lab.probe · pos_fn): K2450 이 스테이지의 실제 X · Y · Z 를 보고 답한다. 샘플마다 표면 높이 · 크기 · 저항,
    샘플 밖은 알루미늄 판(lab.probe["plate_z"] 아래로 내려가면 단락), 핀 4개 중 FORCE 두 개가 먼저(표면), SENSE 두 개는 lag4 만큼 더 내려가야 닿는다.
    2단자 = 시료 + 접촉 저항(rc) · 4단자 = 시료(네 핀 모두 닿음) / 감지 핀이 떠 있으면 전압 소스가 출력을 올려 과전압 보호(PROT)에 걸린다.

사용: install(lab) 로 app.devices.meters.RM_FACTORY 에 꽂는다. 시험은 Lab 을 직접 만들어 쓴다.
"""

import math
import threading
import time

from app.devices import meters as inst

T_AMB = 25.0
OVER = "+9.91000000E+37"
TOP_FRAC = 1.06                                               # 2450 이 RANG 을 받으면 스스로 낮추는 한도 = 범위의 106 %(실측 2026-11-25)
SET_FRAC = 1.05                                               # 고정 범위에서 보낼 수 있는 가장 큰 한도 = 범위의 105 %(매뉴얼 표 · 넘으면 5077)
MIN_FRAC = 0.106                                              # 고정 범위에서 한도는 범위의 10.6 % 이상(매뉴얼 12-80)


class Lab:
    """열 + 시료 모델. heater_fn / cooler_fn / pin_down_fn 은 콜백(앱이 릴레이 · 위치에서 읽어 준다).

    world(tests/fakes/world.py)가 있으면 샘플마다 온도 · 전이 상태를 따로 둔다: 히트건은 헤드 아래 샘플만 데우고, 쿨러는 그 구역의 릴레이가
    켜진 샘플만 식힌다. 열전대 · K2450 은 핀이 닿은 샘플의 값을 읽는다(핀이 떠 있으면 공기 온도 · 열린 회로, 샘플 밖 금속 판이면 단락).
    world 가 없으면 예전처럼 시료 하나(위치와 무관)다.
    """

    def __init__(self, clock=None, sleep=None, heater_fn=None, cooler_fn=None, pin_down_fn=None, world=None, relays_fn=None, pos_fn=None):
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.heater_fn = heater_fn or (lambda: False)
        self.cooler_fn = cooler_fn or (lambda: False)
        self.pin_down = pin_down_fn or (lambda: True)
        self.world = world
        self.relays_fn = relays_fn          # 켜진 릴레이 번호들(1부터) - world 의 쿨러 구역 판단용
        self.pos_fn = pos_fn or (lambda: None)     # 실제 스테이지 (x, y, z) mm - 앱이 꽂는다
        self.t_amb = T_AMB
        self.t_heat = 125.0            # 히트건 켠 채 오래 두면 가는 온도
        self.t_cool = 10.0             # 쿨러만 켜면 가는 온도
        self.tau = 60.0                # 판 온도 시정수(s)
        self.tau_sensor = 1.5          # 열전대 지연(s)
        self.tau_heater = 8.0          # 히트건 바람이 식는 시간(s) - 끈 뒤에도 몇 도 더 오른다
        self.g = 0.0                   # 히트건 세기(0~1)
        self.cell0 = {"T": T_AMB, "m": 0.0}        # 시료 하나(world 없음 · 헤드가 샘플 위가 아님)
        self.cells = []                # world 샘플마다 {"T", "m"}
        self.Ts = T_AMB                # 열전대 값
        self.air = T_AMB
        self.t_up, self.t_down, self.width = 66.0, 58.0, 1.6
        self.r_hi, self.r_lo = 3.0e5, 2.0e2
        self.t_last = self.clock()
        self.fault = {"tc_open": False, "disconnect": False, "ilim": False, "slow": 0.0, "range_flag": ""}
        self.over_mode = "limit"       # 고정 범위 넘음: limit = 한도(≤ 1.06 × 범위)에 묶인 값(실장비) · over = 105 % 넘으면 9.91E37 · clamp = 1.05 × 범위 값 + 한도 표시
        self.first_gain = 0.0          # 출력을 켠 뒤 첫 :READ? 값의 어긋남 비율
        self._rflag = False            # range_flag: 다음 :READ? 의 한도 표시
        self._first = False            # 출력을 켠 뒤 아직 안 읽음
        self.out_on = False
        self.volt = 1.0
        self.ilim = 0.01
        self.lock = threading.RLock()
        self.dev = {}
        self.read_dt = 0.25            # 읽기 한 번에 걸리는 장비 시간(s)
        self.read_dt_t = None          # 온도(K2110 READ?) 읽기 시간 - None 이면 read_dt
        self.read_dt_r = None          # 저항(K2450 :READ?) 읽기 시간 - None 이면 read_dt
        self.tripped = False
        self.cable = "REAR"            # 케이블은 K2450 뒷면 단자에 꽂혀 있다 - 앞면 단자 설정이면 열린 회로
        self.term = "FRON"             # K2450 현재 단자 설정(*RST 뒤 앞면)
        self.addrs = None              # VISA 목록(None = ADDRS) - 주소 찾기 시험이 바꾼다
        self.opened = []               # 연 주소 순서(시험)
        self.rc = 2.0e3                # 2단자로 잴 때 더해지는 접촉 저항(Ω)
        self.ovp_tripped = False
        self.prot_v = None             # :SOUR:VOLT:PROT 단계(V) - None = 걸지 않음(공장값 없음)
        self.lead_ohm = 20.0           # 2단자로 잴 때 함께 재지는 리드 · 접촉 저항(4단자는 빠진다) - 위치와 무관한 흉내에서도 2단자 > 4단자
        self.heater_log = []           # 시험: 히트건이 켜지고 꺼진 시각 (clock, on)
        self.sense_frac = None         # 4단자 감지 핀이 FORCE 전압 중 보는 비율(None = 정상)
        self.vmeas = None              # 마지막 읽기의 실제 전압(읽기 형식 "전류,전압,상태" 의 전압)
        self.kick_c = 0.0              # 스테이션 켠 직후 튐의 크기(°C) - 0 = 없음
        self.kick_rise_s = 6.0         # 튐이 꼭대기까지 오르는 시간(s)
        self.kick_tau_s = 12.0         # 꼭대기 뒤 줄어드는 시정수(s)
        self.kick_fn = None            # 스테이션을 켠 뒤 지난 초 | None(꺼짐)
        self._heat_prev = False
        # TEC(가열 장치 TEC 시험만 - 기본은 꺼져 있어 히트건 시험은 그대로): 판 밑 TEC 가 판 전체를 데우거나 식힌다
        self.tec = False               # True 면 판 밑에 TEC 가 있는 세계(주위 온도 tec_amb)
        self.tec_amb = 24.0            # TEC 세계의 주위 온도(°C)
        self.tec_heat_c_v = 6.0        # 가열 극성 1 V 당 정지 온도 오름(°C/V) - 14 V 면 주위 + 84 °C
        self.tec_cool_c_v = 1.5        # 냉각 극성 1 V 당 정지 온도 내림(°C/V)
        self.tec_pol_fn = lambda: 0    # 극성: +1 가열 · −1 냉각 · 0 끊김(시험이 극성 보드 · 릴레이에서 읽어 준다)
        self.psu_addr = "GPIB0::6::INSTR"
        self.psu_v = 0.0               # 전원 장치 설정 전압
        self.psu_a = 0.0               # 전원 장치 전류 한도(0 = 없음)
        self.psu_out = False
        self.psu_r = 2.0               # TEC 저항(Ω) - 읽는 전류 = 전압 ÷ 저항
        self.psu_log = []              # 받은 명령 (시계, 명령)
        self.psu_fault = {"dead": False}   # dead = 응답 · 쓰기 모두 오류(통신 끊김)

    def dt_of(self, kind):
        """읽기 한 번의 장비 시간(s): kind "t" 온도 · "r" 저항."""
        v = self.read_dt_t if kind == "t" else self.read_dt_r
        return float(self.read_dt if v is None else v)

    # ---- 시료 상태 ---------------------------------------------------
    def _cell(self, i):
        if i is None or self.world is None:
            return self.cell0
        while len(self.cells) < len(self.world.samples):
            self.cells.append({"T": self.tec_amb if self.tec else self.t_amb, "m": 0.0})
        return self.cells[i]

    def _par(self, i):
        if i is None or self.world is None:
            return self.r_hi, self.r_lo, self.t_up, self.t_down
        s = self.world.samples[i]
        return s["r_hi"], s["r_lo"], s["t_up"], s["t_down"]

    def _where(self):
        """(헤드 아래 샘플 번호 | None, 핀이 닿은 샘플 번호 | None, world.touch 결과 | None)."""
        w = self.world
        pos = self.pos_fn() if w is not None else None
        if w is None or pos is None:
            return None, None, None
        t = w.touch(*pos)
        under = w.sample_at(pos[0], pos[1])
        return under, (t[1] if t[0] > 0 and t[1] is not None else None), t

    @property
    def T(self):
        return self._cell(self._where()[0])["T"]

    @T.setter
    def T(self, v):
        self._cell(self._where()[0])["T"] = float(v)

    @property
    def m(self):
        return self._cell(self._where()[0])["m"]

    # ---- 물리 ------------------------------------------------------
    def _step(self):
        now = self.clock()
        dt = now - self.t_last
        self.t_last = now
        if dt <= 0:
            return
        power, any_cool = max(0.0, min(1.0, float(self.heater_fn()))), bool(self.cooler_fn())     # 히트건 출력(0~1 - 열선 출력 % 의 시간 평균)
        heat = power > 0
        if heat != self._heat_prev:
            self._heat_prev = heat
            self.heater_log.append((now, heat))
        w = self.world
        under, touching, _t = self._where()
        on = set(self.relays_fn()) if (w is not None and self.relays_fn is not None) else None
        keys = [None] + (list(range(len(w.samples))) if w is not None else [])
        n = max(1, int(dt / 0.25))
        d = dt / n
        amb = self.tec_amb if self.tec else self.t_amb
        shift = self._tec_shift()
        k = 1.0 - math.exp(-d / self.tau)
        for _ in range(n):
            self.g += (power - self.g) * (1.0 - math.exp(-d / self.tau_heater))
            for key in keys:
                c = self._cell(key)
                cooled = any_cool if (key is None or on is None) else (w.zone_relay(key) in on)
                base = (self.t_cool if cooled else amb) + shift
                target = base + (self.t_heat - base) * self.g if key == under else base
                prev = c["T"]
                c["T"] += (target - c["T"]) * k
                _rh, _rl, t_up, t_down = self._par(key)
                if c["T"] > prev:
                    c["m"] = max(c["m"], _sig((c["T"] - t_up) / self.width))
                elif c["T"] < prev:
                    c["m"] = min(c["m"], _sig((c["T"] - t_down) / self.width))
            cur = self._cell(under)["T"]
            self.air += (amb + 0.25 * (cur - amb) - self.air) * (1.0 - math.exp(-d / 20.0))
            if w is None:
                seen = cur if self.pin_down() else self.air
            else:
                seen = self._cell(touching)["T"] if touching is not None else self.air
            self.Ts += (seen - self.Ts) * (1.0 - math.exp(-d / self.tau_sensor))

    def _tec_shift(self):
        """TEC 가 정지 온도를 미는 양(°C): 극성 × 전압 × 계수(출력이 켜져 있을 때만)."""
        if not self.tec or not self.psu_out or self.psu_v <= 0:
            return 0.0
        pol = int(self.tec_pol_fn() or 0)
        v = self.psu_v
        if self.psu_a > 0:
            v = min(v, self.psu_a * self.psu_r)
        return v * (self.tec_heat_c_v if pol > 0 else -self.tec_cool_c_v if pol < 0 else 0.0)

    def _kick(self):
        """스테이션 켠 직후 튐(°C): 열전대 값에 더한다."""
        if not self.kick_c or self.kick_fn is None:
            return 0.0
        s = self.kick_fn()
        if s is None:
            return 0.0
        s = float(s)
        if s < self.kick_rise_s:
            return self.kick_c * s / max(1e-9, self.kick_rise_s)
        return self.kick_c * math.exp(-(s - self.kick_rise_s) / max(1e-9, self.kick_tau_s))

    def temp(self):
        with self.lock:
            self._step()
            return self.Ts + self._kick()

    def resistance(self, i="under"):
        """시료 저항(Ω). i 를 안 주면 헤드 아래 샘플(없으면 시료 하나)."""
        with self.lock:
            self._step()
            if i == "under":
                i = self._where()[0]
            c = self._cell(i)
            r_hi, r_lo, _u, _d = self._par(i)
            lg = math.log10(r_hi) * (1.0 - c["m"]) + math.log10(r_lo) * c["m"]
            # 절연 쪽은 온도가 오르면 완만히 줄어든다
            lg -= 0.004 * max(0.0, c["T"] - 25.0) * (1.0 - c["m"])
            return 10.0 ** lg

    def probe_touch(self):
        """접촉 흉내: (닿은 핀 수 0 · 2 · 4, 시료 저항 Ω | None, 단락). 실제 스테이지 위치로 판단한다. world 가 없으면 None(위치와 무관)."""
        _under, _touching, t = self._where()
        if t is None:
            return None
        n, i, short = t
        if short:
            return 4, 0.5, True
        return n, (self.resistance(i) if i is not None else None), False

    def read_current(self, rng, auto, rsen=False):
        """(전류 문자열, 한도 걸림). 범위 넘으면(수동 범위) 9.91E37 · 한도 걸리면 한도 전류."""
        pt = self.probe_touch()
        if pt is not None:
            return self._read_probe(pt, rng, auto, rsen)
        r = self.resistance() + (0.0 if rsen else self.lead_ohm)
        self.vmeas = self.volt if self.out_on else 0.0
        self.ovp_tripped = False
        if rsen and self.sense_frac is not None and self.out_on:   # 4단자 · 감지 핀이 FORCE 전압의 일부만 본다
            i = self._sense_drive(self.resistance(), float(self.sense_frac))
        else:
            i = self.volt / r if self.out_on else 0.0
        if self.term != self.cable[:4]:
            i = 2.0e-12 if self.out_on else 0.0           # 열린 회로: 누설 전류만
        self.tripped = False
        if self.fault["ilim"] and self.out_on:
            self.tripped = True
            self.vmeas = self.ilim * r
            return "%+.8E" % self.ilim
        if i > self.ilim:
            self.tripped = True
            i = self.ilim
            self.vmeas = i * r
        return self._over(i, rng, auto)

    def _sense_drive(self, ohm, frac):
        """4단자 · 감지 핀이 FORCE 전압의 frac 만 본다: FORCE = min(설정 ÷ frac, 한계) · 전류 = FORCE ÷ (시료 + rc) · 읽히는 전압 = FORCE × frac.
        한계 = 과전압 보호 단계(걸려 있으면 - 닿으면 PROT:TRIP 1) · 없으면 설정 + 10 V."""
        lim = self.prot_v if self.prot_v else abs(self.volt) + 10.0
        force = lim if frac <= 0 else min(abs(self.volt) / frac, lim)
        if self.prot_v and force >= self.prot_v - 1e-12:
            self.ovp_tripped = True
        self.vmeas = force * max(0.0, frac)
        return force / (ohm + float(self.rc))

    def _over(self, i, rng, auto):
        """고정 범위에서 범위의 105 % 를 넘으면: over_mode over = 9.91E37 · clamp = 부호 × 1.05 × 범위 + 한도 표시 ·
        limit(실장비) = 그대로(전류는 이미 한도 ≤ 1.06 × 범위에 묶였다)."""
        if not auto and abs(i) > rng * 1.05 and self.over_mode != "limit":
            if self.over_mode == "clamp":
                self.tripped = True
                return "%+.8E" % math.copysign(1.05 * rng, i)
            return OVER
        return "%+.8E" % i

    def read_2450(self, rng, auto, rsen):
        """:READ? 한 번: first_gain(켠 뒤 첫 읽기) · range_flag(범위를 낮춘 뒤 한도 표시)를 얹는다."""
        txt = self.read_current(rng, auto, rsen=rsen)
        if self._first:
            self._first = False
            if self.first_gain and txt != OVER:
                txt = "%+.8E" % (float(txt) * (1.0 + float(self.first_gain)))
        if self._rflag:
            self.tripped = True
            if self.fault.get("range_flag") != "latch":
                self._rflag = False
        return txt

    def _read_probe(self, pt, rng, auto, rsen):
        n, ohm, short = pt
        rc = float(self.rc)
        self.tripped = False
        self.ovp_tripped = False
        self.vmeas = self.volt if self.out_on else 0.0
        if not self.out_on:
            return "%+.8E" % 0.0
        if self.term != self.cable[:4]:
            return "%+.8E" % 2.0e-12                       # 단자 설정이 케이블과 다르다: 열린 회로
        r_path = None                                         # 전류 한도에 걸렸을 때 실제 전압 = 전류 × 이 저항
        if short:
            i = self.volt / ohm
            r_path = ohm
        elif n == 0 or ohm is None:
            i = 2.0e-12
        elif not rsen:
            i = self.volt / (ohm + rc)                        # 2단자: FORCE 두 핀(시료 + 접촉 저항)
            r_path = ohm + rc
        elif n == 4 and self.sense_frac is None:
            i = self.volt / ohm                               # 4단자 · 네 핀 모두: 시료 전압을 맞춤
            r_path = ohm
        else:                                                 # 4단자 · 감지 핀이 떠 있음(frac 0) 또는 일부만 봄(sense_frac): 출력이 올라 과전압 보호에 걸린다
            i = self._sense_drive(ohm, 0.0 if n < 4 else float(self.sense_frac))
        if self.fault["ilim"] or abs(i) > self.ilim:
            self.tripped = True
            i = self.ilim
            if r_path is not None:
                self.vmeas = i * r_path
        return self._over(i, rng, auto)


def _sig(x):
    if x < -30:
        return 0.0
    if x > 30:
        return 1.0
    return 1.0 / (1.0 + math.exp(-x))


# --------------------------------------------------------------------------
class _Res:
    """pyvisa 리소스처럼 write / query / close / timeout 을 낸다."""

    def __init__(self, lab, kind, addr):
        self.lab, self.kind, self.addr = lab, kind, addr
        self.timeout = 5000
        self.rlock = threading.Lock()                         # 장비마다 한 번에 한 읽기(읽는 동안 Lab 전체 잠금은 쥐지 않는다 - 두 장비를 동시에 읽을 수 있다)
        self.err = []
        self.open_ = True
        self.s = {"range": 1e-3, "auto": False, "func": "CURR", "terminal": "FRON", "rsen": False, "nplc": 1.0, "avg_n": 1, "avg_on": False,
                  "tc_type": "?", "rjun": "?", "unit": "?", "trip_q": False}

    def _gate(self):
        lab = self.lab
        if not self.open_:
            raise inst.VisaError("closed")
        if lab.fault.get("disconnect"):
            raise TimeoutError("VI_ERROR_TMO (시뮬레이션: 연결 끊김)")
        slow = float(lab.fault.get("slow") or 0.0)
        if slow > 0:
            lim = float(self.timeout or 5000) / 1000.0
            if slow > lim:                                    # pyvisa 처럼: 응답이 시간 한도보다 늦으면 VI_ERROR_TMO
                time.sleep(lim)
                raise TimeoutError("VI_ERROR_TMO (시뮬레이션: 응답 %.1f s > 한도 %.1f s)" % (slow, lim))
            time.sleep(slow)

    def close(self):
        self.open_ = False

    def write(self, cmd):
        self._gate()
        c = cmd.strip()
        u = c.upper().replace(" ", "")
        lab, s = self.lab, self.s
        if self.kind == "2450":
            self._w2450(c, u)
        else:
            self._w2110(c, u)

    # ---- K2450 ----
    def _w2450(self, c, u):
        lab, s = self.lab, self.s
        if u == "*CLS":
            self.err.clear()
        elif u == "*RST":
            s.update(range=1e-3, auto=True, avg_on=False, avg_n=1, terminal="FRON", rsen=False)     # 2450 공장값: 전류 측정 자동 범위
            lab.out_on = False
            lab.ilim, lab.volt = 0.1, 0.0
            lab.term = "FRON"
            lab.prot_v = None                                 # 공장값: 과전압 보호 없음
            lab.ovp_tripped = False
            lab._rflag = lab._first = False
        elif u.startswith(":ROUT:TERM"):
            arg = u.split("TERM", 1)[1]
            if arg.startswith(("FRON", "REAR")):
                s["terminal"] = arg[:4]
                if lab.out_on:                              # 매뉴얼: 출력이 켜진 채 단자를 바꾸면 출력이 꺼진다
                    lab.out_on = False
                lab.term = arg[:4]
            else:
                self.err.append("bad terminals")
        elif u.startswith(":SENS:CURR:RSEN"):
            s["rsen"] = u.endswith("ON")
        elif u == ":SOUR:FUNC VOLT" or u == ":SOUR:FUNCVOLT" or u.startswith(":SOUR:FUNC"):
            pass
        elif u.startswith(":SOUR:VOLT:PROT") and not u.endswith("?"):
            arg = u.split(":SOUR:VOLT:PROT", 1)[1].lstrip(":LEV")
            if arg == "NONE":
                lab.prot_v = None
            elif arg.startswith("PROT") and arg[4:].isdigit() and int(arg[4:]) in (2, 5, 10, 20, 40, 60, 80, 100, 120, 140, 160, 180):
                lab.prot_v = float(arg[4:])
            else:
                self.err.append("bad protection: " + c)
        elif u.startswith(":SOUR:VOLT:ILIM"):
            x = float(u.split("ILIM", 1)[1])
            r = s["range"]
            if lab.fault.get("ilim_frozen"):
                pass                                          # 한도를 받지 않는 장비(시험용)
            elif not s["auto"] and not (MIN_FRAC * r * (1 - 1e-9) <= x <= SET_FRAC * r * (1 + 1e-9)):
                self.err.append('5077,"Cannot change source Limit for measure range %g amps;1;0 0"' % r)     # 고정 범위: [0.106 R, 1.05 R] 밖은 거절(한도 그대로)
            else:
                lab.ilim = x
        elif u.startswith(":SOUR:VOLT") and not u.endswith("?"):
            lab.volt = float(u.split(":SOUR:VOLT", 1)[1])
        elif u.startswith(":SENS:FUNC"):
            s["func"] = "CURR"
        elif u.startswith(":SENS:CURR:RANG:AUTO"):
            s["auto"] = u.endswith("ON")
        elif u.startswith(":SENS:CURR:RANG"):
            new = float(u.split("RANG", 1)[1])
            if lab.out_on and new < s["range"] * (1 - 1e-9) and lab.fault.get("range_flag"):
                lab._rflag = True                             # 출력이 켜진 채 범위를 낮춤 → 다음 읽기의 한도 표시
            s["range"] = new
            if not s["auto"] and not lab.fault.get("ilim_frozen"):
                if lab.ilim > TOP_FRAC * new:
                    lab.ilim = TOP_FRAC * new                 # 고정 범위: 한도를 1.06 × 범위로 낮춘다(범위를 올려도 되돌리지 않는다)
                elif lab.ilim < MIN_FRAC * new:
                    lab.ilim = MIN_FRAC * new                 # 0.106 × 범위보다 작으면 올린다(오류 큐에 안 남김)
        elif u.startswith(":SENS:CURR:NPLC"):
            s["nplc"] = float(u.split("NPLC", 1)[1])
        elif u.startswith(":SENS:CURR:AVER:TCON"):
            s["tcon"] = u.split("TCON", 1)[1]
        elif u.startswith(":SENS:CURR:AVER:COUN"):
            s["avg_n"] = int(float(u.split("COUN", 1)[1]))
        elif u.startswith(":SENS:CURR:AVER"):
            s["avg_on"] = u.endswith("ON")
        elif u == ":SENS:AZER:ONCE":
            pass
        elif u.startswith(":OUTP"):
            on = u.endswith("ON")
            lab._first = on and (lab._first or not lab.out_on)
            lab.out_on = on
        else:
            self.err.append("unknown: " + c)

    # ---- K2110 ----
    def _w2110(self, c, u):
        s = self.s
        if u == "*CLS":
            self.err.clear()
        elif u == "*RST":
            s["unit"] = "?"
        elif u in ('SENS:FUNC"TCO"', 'SENS:FUNC"TCOUPLE"'):
            s["func"] = "TCO"
        elif u.startswith("SENS:TCO:TYPE"):
            s["tc_type"] = u.split("TYPE", 1)[1]
        elif u.startswith("SENS:TCO:RJUN:RSEL"):
            s["rjun"] = u.split("RSEL", 1)[1]
        elif u == "UNITCEL":
            s["unit"] = "C"
        else:
            self.err.append("unknown: " + c)

    def query(self, cmd):
        self._gate()
        u = cmd.strip().upper().replace(" ", "")
        lab, s = self.lab, self.s
        if u == "*IDN?":
            return ("KEITHLEY INSTRUMENTS,MODEL 2450,SIM0001,1.7.0\n" if self.kind == "2450" else "KEITHLEY INSTRUMENTS INC.,MODEL 2110,SIM0002,02.03-02.03-02.02\n")
        if u == "SYST:ERR?":                                 # 실제 장비 응답 형식: 2110 '+0, "No error"' · 2450 '0,"No error;0;0"'
            if self.err:
                e = self.err.pop(0)
                if e[:1].isdigit():
                    return e + "\n"                           # 장비 오류(번호로 시작) 그대로
                return '-113,"Undefined header; %s"\n' % e
            return '+0, "No error"\n' if self.kind == "2110" else '0,"No error;0;0"\n'
        if u == "*LANG?":
            return "SCPI\n" if getattr(lab, "lang", "SCPI") == "SCPI" else "TSP\n"
        if self.kind == "2110" and u == "READ?":               # 읽은 값 = 읽기 구간 한가운데의 값(실장비는 구간 동안 적분 · 평균한다)
            with self.rlock:
                dt = lab.dt_of("t")
                lab.sleep(dt / 2.0)
                v = OVER if lab.fault.get("tc_open") else "%+.8E" % lab.temp()
                lab.sleep(dt / 2.0)
                return v
        if self.kind == "2450" and u == ":READ?":
            with self.rlock:
                dt = lab.dt_of("r")
                lab.sleep(dt / 2.0)
                v = lab.read_2450(s["range"], s["auto"], s["rsen"])
                lab.sleep(dt / 2.0)
                return v
        if self.kind == "2450" and u == ':READ?"DEFBUFFER1",READ,SOUR,SOURSTAT':     # 전류 · 실제 전압 · 상태
            if lab.fault.get("no_vread"):
                self.err.append("unknown query: " + cmd)
                raise TimeoutError("VI_ERROR_TMO (시험: 이 읽기 형식에 응답 없음)")
            with self.rlock:
                dt = lab.dt_of("r")
                lab.sleep(dt / 2.0)
                v = lab.read_2450(s["range"], s["auto"], s["rsen"])
                lab.sleep(dt / 2.0)
                vm = lab.vmeas if lab.vmeas is not None else lab.volt
                return "%s,%+.8E,%d" % (v.strip(), vm if v != OVER else lab.volt, 0)
        if self.kind == "2450" and u == ":SOUR:VOLT:ILIM:TRIP?":
            return "1" if lab.tripped else "0"
        if self.kind == "2450" and u == ":SOUR:VOLT:ILIM?":
            return "%.6E" % lab.ilim
        if self.kind == "2450" and u == ":SENS:CURR:RANG?":
            return "%.6E" % s["range"]
        if self.kind == "2450" and u == ":SOUR:VOLT:PROT:TRIP?":
            return "1" if lab.ovp_tripped else "0"
        if self.kind == "2450" and u == ":ROUT:TERM?":
            return s["terminal"] + chr(10)
        if self.kind == "2450" and u == ":OUTP?":
            return "1" if lab.out_on else "0"
        self.err.append("unknown query: " + cmd)
        return "0"


class FakePsu:
    """시험용 TEC 전원 장치(SCPI 만): *IDN? · *RST · *CLS · VOLT v · CURR a · OUTP ON|OFF · OUTP? · MEAS:VOLT? · MEAS:CURR? · SYST:ERR?.
    모르는 명령은 오류 큐에 -113 · 읽는 전류 = 전압 ÷ lab.psu_r(출력 켜짐 · 한도 있으면 한도까지)."""

    def __init__(self, lab, addr):
        self.lab, self.addr = lab, addr
        self.timeout = 5000
        self.err = []
        self.open_ = True

    def _gate(self, cmd):
        lab = self.lab
        if not self.open_:
            raise inst.VisaError("closed")
        if lab.psu_fault.get("dead"):
            raise TimeoutError("VI_ERROR_TMO")
        with lab.lock:
            lab._step()
            lab.psu_log.append((lab.clock(), cmd))

    def write(self, cmd):
        self._gate(cmd)
        lab = self.lab
        u = cmd.strip().upper()
        tok = u.split()
        with lab.lock:
            if u in ("*RST",):
                lab.psu_v, lab.psu_out = 0.0, False
            elif u == "*CLS":
                self.err.clear()
            elif tok and tok[0] in ("VOLT", ":VOLT", "SOUR:VOLT", ":SOUR:VOLT") and len(tok) == 2:
                lab.psu_v = float(tok[1])
            elif tok and tok[0] in ("CURR", ":CURR", "SOUR:CURR", ":SOUR:CURR") and len(tok) == 2:
                lab.psu_a = float(tok[1])
            elif tok and tok[0] in ("OUTP", ":OUTP") and len(tok) == 2 and tok[1] in ("ON", "1", "OFF", "0"):
                lab.psu_out = tok[1] in ("ON", "1")
            else:
                self.err.append('-113,"Undefined header"')

    def _amp(self):
        lab = self.lab
        if not lab.psu_out:
            return 0.0
        a = lab.psu_v / lab.psu_r
        return min(a, lab.psu_a) if lab.psu_a > 0 else a

    def query(self, cmd):
        self._gate(cmd)
        lab = self.lab
        u = cmd.strip().upper()
        if u == "*IDN?":
            return "TEST,PSU-1,0001,1.0"
        if u == "SYST:ERR?":
            return self.err.pop(0) if self.err else '+0,"No error"'
        if u in ("OUTP?", ":OUTP?"):
            return "1" if lab.psu_out else "0"
        if u in ("MEAS:VOLT?", ":MEAS:VOLT?"):
            return "%.4f" % (lab.psu_v if lab.psu_out else 0.0)
        if u in ("MEAS:CURR?", ":MEAS:CURR?"):
            return "%.4f" % self._amp()
        if u in ("VOLT?", ":VOLT?"):
            return "%.4f" % lab.psu_v
        self.err.append('-113,"Undefined header"')
        return "0"

    def close(self):
        self.open_ = False


ADDRS = ["ASRL4::INSTR", "ASRL5::INSTR", "USB0::0x05E6::0x2110::SIM0002::INSTR", "GPIB0::18::INSTR", "GPIB0::6::INSTR"]


class FakeRM:
    def __init__(self, lab):
        self.lab = lab
        # 장비 PC 목록처럼: 시리얼 포트(ASRL - 스테이지 · 예전 보드)가 섞여 있다. 앱은 이것을 열면 안 된다(열면 오류로 남긴다)
        if getattr(lab, "addrs", None) is None:
            lab.addrs = list(ADDRS)
        self.opened = []                                     # 시험: 연 주소 순서

    @property
    def addrs(self):
        return self.lab.addrs

    def list_resources(self):
        return tuple(self.addrs)

    def open_resource(self, addr):
        self.opened.append(addr)
        self.lab.opened.append(addr)
        if self.lab.fault.get("disconnect"):
            raise TimeoutError("연결 안 됨")
        if addr.upper().startswith("ASRL"):
            raise RuntimeError("시리얼 포트를 측정 장비로 열었음 (시험 실패)")
        if addr not in self.addrs and not inst.usb_no_serial(addr):   # 일련번호 없는 USB 주소는 실제 NI-VISA 처럼 첫 장비로 열린다
            raise RuntimeError("VI_ERROR_RSRC_NFOUND %s" % addr)
        if getattr(self.lab, "tec", False) and addr == self.lab.psu_addr:      # TEC 세계에서만 전원 장치 주소를 전원 장치로 연다
            r = FakePsu(self.lab, addr)
            self.lab.dev["psu"] = r
            return r
        if "2450" in addr or addr.startswith("GPIB"):
            r = _Res(self.lab, "2450", addr)
        elif "2110" in addr or addr.startswith("USB"):
            r = _Res(self.lab, "2110", addr)
        else:
            raise ValueError("알 수 없는 주소 %s" % addr)
        self.lab.dev[r.kind] = r
        return r


def install(lab):
    inst.RM_FACTORY = lambda: FakeRM(lab)
    return lab


def uninstall():
    inst.RM_FACTORY = None
