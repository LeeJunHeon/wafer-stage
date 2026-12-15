"""control.py - 명령을 받아 안전 규칙을 지나 장비에 보낸다. 서버와 시험이 같은 입구(run_command)를 쓴다.

거절은 Rejected(쉬운 한국어 한 문장). 이동은 한 번에 하나만(이동 잠금) - 여러 단계 이동(Z 올리기 → X · Y)이 다른 이동과 섞이지 않게 한다.
"""

import json
import ntpath
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from app import config as config_mod
from app import contact as contact_mod
from app.calib import Calib
from app.config import Config
from app.devices import meters
from app.devices.camera import Camera, CameraError
from app.devices import stage as stage_mod
from app.devices.stage import PPMM, Stage, StageError
from app.devices import linx as linx_mod
from app.devices.psu import TecPsu
from app.logs import Logs
from app.jobs.run import DONE as RUN_DONE, FAIL as RUN_FAIL, SKIPPED as RUN_SKIPPED, STOPPED as RUN_STOPPED, Runner
from app.heaterlog import HeaterLog
from app.jobs.temptest import TempTest
from app.jobs.tour import Tour
from app.prep import Prep
from app.safety import BY_MANUAL, BY_RUN, Rejected, Safety, TecError
from app.state import ALARM, NOTICE, State

N_RELAY = config_mod.N_RELAY

AXES = "xyz"
# K2450 을 쓰는 쪽(사용권 - 한 번에 하나). 거절 글 "저항계 사용 중 · <누가>" 에 그대로 쓴다
USE_CONTACT, USE_ONCE, USE_MONITOR, USE_RUN, USE_RAW = "접촉 탐색", "1회 측정", "연속 측정", "자동 측정", "직접 명령"

# 스테이지 직접 명령은 **허용 목록**이다(막을 명령을 적는 방식은 빠진 명령이 그대로 통과한다).
# 펌웨어 V11(firmware/stage_v11/stage_v11.ino handleLine)의 명령을 하나씩 확인해 "읽기만 하는 것" 만 골랐다. 값이 붙으면 거절한다(한 낱말만).
#   st   printST()                      파싱용 상태 한 줄 - 아무것도 바꾸지 않는다
#   p    printStatus() + printWiring()  사람용 상태 · 배선 표 - 바꾸지 않는다
#   rs   printRS()                      릴레이 상태 한 줄 - 바꾸지 않는다
#   wd   wdCmd() 값 없이                 지금 통신 감시 시간만 찍는다(값을 주면 감시 시간을 바꾼다 - wd 0 은 감시를 끈다)
#   ?    모르는 명령 → 도움말            명령 목록을 찍는다 - 바꾸지 않는다
# 허용하지 않는 것과 까닭:
#   이동      fz home gx gy gz g mx my mz jx jy jz x y x1 x2 rx ry fx fy   (x1 · x2 는 X 모터 하나만 움직여 갠트리를 튼다)
#   원점 · 위치 z zx zy zz sp forget save                                   (원점을 몰래 바꾸거나 EEPROM 을 쓴다)
#   릴레이    r <n> <1|0> · r all 0                                         (안전 규칙 3 을 돌아간다 - 버튼을 쓴다)
#   파라미터  v a b w e                                                     (v · a · b 는 값이 없으면 상태만 찍지만 p 가 같은 것을 보여 준다.
#                                                                           w 는 값이 없으면 0 으로 바꾼다. e 1 은 모터를 풀고 원점을 지운다)
#   '!' 는 지금처럼 비상정지로 처리한다.
STAGE_RAW_OK = ("st", "p", "rs", "wd", "?")
RAW_STAGE_NO = "직접 명령은 읽기만 가능 · 이동 · 원점 · 릴레이 · 설정은 버튼 사용"
# 측정 장비 직접 명령은 조회(…?)만. 조회 모양이어도 장비를 움직이는 것은 뺀다(머리글 앞부분으로 가린다):
#   MEAS…?  기능 · 범위를 다시 설정하고 잰다(K2110 은 열전대 설정이 풀린다)   *TST? · *CAL?  자가 시험 · 교정
#   K2450 의 READ? · INIT 는 소스를 써서 재는 동작이다 - 재는 것은 [1회 측정] 버튼으로 한다
METER_RAW_NO_HEAD = {"k2450": ("MEAS", "READ", "INIT", "*TST", "*CAL"), "k2110": ("MEAS", "INIT", "*TST", "*CAL")}
RAW_METER_NO = "직접 명령은 조회만 가능 · 출력과 설정은 버튼 사용"
# 송풍 · 열선 릴레이는 개별 릴레이 버튼 · 쿨러 경로로 켜고 끄지 않는다(히트건 인터락: 송풍을 먼저 켜고 열선을 켜면 히트건이 오류를 낸다).
RELAY_HEATER_NO = "히트건 릴레이 · 히트건 버튼 사용"
# 가열 장치 TEC 의 극성 · 차단 릴레이도 개별 릴레이 버튼으로 바꾸지 않는다(극성은 0 V 에서만 · 차단 릴레이는 TEC 켜기 · 끄기 순서가 정한다).
RELAY_TEC_NO = "TEC 릴레이 · TEC 버튼 사용"
# 연결할 때 배너의 EEPROM 줄(stage.parse_eeprom) → 초기 설정 2 의 한 줄 · 로그
EEPROM_TEXT = {"restored": "마지막 저장 위치 복원 · 꺼진 동안 손으로 밀었다면 원점 다시",
               "unsaved": "지난 종료 때 위치 저장 안 됨 · 원점 다시 설정",
               "none": "위치 기록 없음 · 원점 설정 필요"}


def meter_raw_ok(target, line) -> bool:
    """측정 장비 직접 명령이 조회인가: 한 줄에 명령 하나(';' 로 잇지 않는다) · 머리글(첫 낱말)이 '?' 로 끝난다 · 장비를 움직이는 조회가 아니다."""
    line = str(line).strip()
    if not line or ";" in line:
        return False
    head = line.split()[0].upper()
    if not head.endswith("?"):
        return False
    return not head.lstrip(":").startswith(METER_RAW_NO_HEAD.get(target, ()))


CAMERA_SCAN = (0, 1, 2, 3)                                         # 카메라 목록을 만들 때 열어 보는 번호


def serial_ports():
    """이 컴퓨터의 시리얼 포트 [(이름, 장치 설명)]. 목록만 읽는다 - 포트를 열지 않는다(여는 것은 사람이 고른 하나뿐이다)."""
    try:
        from serial.tools import list_ports
        return sorted((str(p.device), str(p.description or "")) for p in list_ports.comports())
    except Exception:                                               # noqa: BLE001
        return []


def port_label(name, desc):
    """선택 상자에 보일 글: "COM5 · Arduino Mega 2560". 설명 끝의 "(COM5)" 는 떼고, 설명이 없으면 이름만."""
    d = re.sub(r"\s*\(%s\)\s*$" % re.escape(name), "", str(desc or "").strip(), flags=re.I).strip()
    return name if not d or d.lower() in ("n/a", name.lower()) else "%s · %s" % (name, d)


def open_serial(name):
    import serial
    return serial.Serial(name, 115200, timeout=0.2, write_timeout=1.0)


class Controller:
    def __init__(self, cfg: Optional[Config] = None, clock=None, sleep=None, open_port=None):
        """장비를 꽂는 자리: open_port(이름) → 시리얼 포트 객체(기본 open_serial) · clock() · sleep(초)(기본 time.monotonic · time.sleep) ·
        meters.RM_FACTORY(VISA 관리자) · camera.open_capture(카메라 열기). 시험은 이 자리에 시험용 장비와 시계를 꽂는다."""
        self.cfg = cfg or Config().load()
        self.clock = clock or time.monotonic                        # 안전 규칙 · 측정이 쓰는 시계(초)
        self.sleep = sleep or time.sleep                            # 측정이 읽는 간격을 기다릴 때 쓴다
        self.state = State()
        self.logs = Logs(self.cfg.data_path())
        self.safety = Safety(self.cfg, self.state, self.clock)
        self.stage = Stage(open_port or open_serial, gen_ok=self.safety.gen_ok, log=self.logs.serial,
                           on_event=self._stage_event, on_status=self._stage_status)
        self.k2110: Optional[meters.K2110] = None
        self.k2450: Optional[meters.K2450] = None
        self.camera = Camera(log=self.logs.app, on_event=self._camera_event)
        self.calib = Calib(self.cfg.data_path())
        self.prep = Prep(self)
        self.runner = Runner(self)                                  # 측정(app/jobs/run.py)
        self.temptest = TempTest(self)                              # 온도 시험(app/jobs/temptest.py - 수동 제어 탭)
        self.tour = Tour(self)                                      # 자동 순회(app/jobs/tour.py - 수동 제어 탭 · 샘플마다 이동 → 접촉 높이 → 머묾)
        self.heaterlog = HeaterLog(self)                            # 히트건을 쓰는 동안의 기록(app/heaterlog.py)
        self.heater_trip = ""                                       # 안전 규칙이 열선을 마지막으로 끈 이유
        self.heater_trips = 0                                       # 안전 규칙이 열선을 끈 횟수(측정이 "안전 규칙이 먼저 껐다" 를 알아챈다)
        self._heater_lock = threading.RLock()                       # 히트건 켜고 끄는 순서는 한 번에 하나(켜기 · 끄기 · 안전 감시 · 송풍 늦게 끄기)
        self._heater_starting = False                               # 켜기 순서(열선 → 대기 → 송풍) 진행 중
        self._heater_by = None                                      # 지금 보내는 "열선 켜기"의 주체(수동 · 측정) - 릴레이 상태가 읽히는 순간에 쓴다
        self._heater_why = None                                     # 지금 보내는 "전부 끄기"의 까닭(로그용)
        self._heater_active = False                                 # 송풍 또는 열선이 켜져 있다(릴레이 상태로 안다)
        self._heater_off_logged = False                             # 이번 "히트건 끔" 을 이미 로그에 적었다(송풍이 늦게 꺼질 때 두 번 적지 않게)
        self._element_off_t = None                                  # 열선을 마지막으로 끈 시각(clock) - 송풍은 여기서 heater_fan_after_s 뒤에 끈다
        self._fan_off_at = None                                     # 송풍을 끌 시각(clock). 없으면 None
        self._boot_until = None                                     # 스테이션(송풍)을 새로 켠 뒤 열선 100 % 유지가 끝나는 시각(clock) · 아니면 None
        self._boot_pending = None                                   # 유지 중에 들어온 마지막 출력 %(끝나는 순간 적용)
        self.heat_q = 1.0                                           # 목표선 제어가 배운 배율(RelayHeater.q) - 프로그램을 켜면 1
        # 가열 장치 TEC(heat_source = tec): 전원 장치 · 극성 보드 · 극성 전환 · 출력 상태(tec_* 함수 한 곳)
        self.open_linx = linx_mod.open_linx                         # 극성 보드(LINX) 포트 여는 함수 - 장비를 꽂는 자리(시험은 시험용 보드를 꽂는다)
        self.tec_psu: Optional[TecPsu] = None
        self.tec_board: Optional[linx_mod.LinxBoard] = None
        self.tec_pol = linx_mod.TecPolarity(self.cfg, lambda: self.tec_board, self._tec_relay)
        self._tec = {"out": False, "pct": 0.0, "volt": 0.0, "v": None, "i": None, "t": None, "by": None}    # 출력 · 출력 %(부호) · 보낸 전압 · 읽은 V · A · 읽은 시각
        self._tec_flip_t = None                                     # 마지막 극성 전환 시각(clock) - tec_flip_min_s
        self.tec_q = 1.0                                            # TEC 목표선 제어가 배운 배율(TecHeater.q · 히트건과 따로) - 프로그램을 켜면 1
        self._fan_off_epoch = None                                  # 같은 시각(화면용 epoch)
        self._folder_picker = None                                  # 폴더 선택 창을 띄우는 함수(창으로 실행했을 때 run.py 가 넘긴다)
        self._cam_lock = threading.Lock()                           # 카메라 열기(연결 · 목록용 열어 보기)는 한 번에 하나
        self._k2450_cv = threading.Condition()                      # K2450 사용권(한 번에 한 기능)
        self._k2450_user = None                                     # 지금 K2450 을 쓰는 쪽(USE_*). 없으면 None
        self._scan_lock = threading.Lock()                          # 장비 목록 읽기는 한 번에 하나
        self._motion = threading.Lock()
        self._halt_lock = threading.Lock()                          # 이동 정지(세대 올림 → '!' → st)는 한 번에 하나 · 끝날 때까지 잡는다
        self._plock = threading.Lock()                              # 조그 대기 칸 · 현재 이동 종류
        self._cur_kind = None
        self._jog_pending = None                                    # 대기 칸 하나: {"axis", "mm"}
        self._monitor_on = False
        self._alive = True
        self._shut = False                                          # 종료 처리는 한 번만(창 닫기 · 서버 종료가 둘 다 부른다)
        self._shut_lock = threading.Lock()
        self._quit_fn = None                                        # 창 닫기 함수(창으로 실행했을 때만 - set_quit)
        self._file_saver = None                                     # 파일 저장 위치 고르기(창으로 실행했을 때만 - set_file_saver)
        self.ui_clients = 0                                         # 연결된 화면(WebSocket) 수 - 없으면 창 X 를 확인 없이 닫는다
        self._threads = []
        meters.LOG = self.logs.visa
        meters.WARN = lambda t: self.logs.app(t, "warn")            # K2450 전압 되읽기 형식 거절 등
        self.logs.on_health = self._log_health                    # 로그 쓰기 실패 → 경보 "로그 저장 실패" (다시 써지면 내림)
        self.logs.start_line(self.cfg.data_path())
        for n in self.cfg.loaded_notes:
            self.logs.app(n, "warn")
            self.state.alarm("config", n, NOTICE)
        self._apply_migration()
        self.state.set("hw", {"find_push_mm": stage_mod.FIND_PULSE / PPMM, "find_gap_mm": stage_mod.FIND_GAP_PULSE / PPMM})
        self.publish_cfg()
        self.prep.publish()
        self.runner.publish()
        self.temptest.publish()
        self.tour.publish()
        # 측정 시작 조건(gate)의 입력이 바뀌는 길을 여기 한 곳에 모은다 → gate_inputs_changed:
        #   state 의 devices(장비 연결 · 끊김 · 오류) · homed(세 축 원점) · estop_locked(비상정지) · cfg(접촉 높이 등 설정) /
        #   calib 저장(판 영역 · 좌표 보정 · 접촉 높이 기록) / prep.pos_block(헤드 위치 확인)
        self.state.watch(("devices", "homed", "estop_locked", "cfg"), self.gate_inputs_changed)
        self.calib.on_change = self.gate_inputs_changed
        self._start_threads()

    # ------------------------------------------------------------------
    # 연결
    # ------------------------------------------------------------------
    def list_devices(self):
        """이 컴퓨터의 장비 목록(선택 상자용). 포트 · 측정 장비는 목록만 읽고 열지 않는다.
        카메라는 0~3 번을 잠깐 열어 보고 열리는 것만 넣는다. 연결 중인 카메라 번호는 열어 보지 않고 그대로 넣는다."""
        blocked = self.cfg["blocked_ports"]                         # 사용 안 할 포트: 목록에는 보이지만 고를 수 없다(화면이 꺼 둔다)
        ports = [{"value": n, "label": port_label(n, d) + (" (사용 안 함)" if config_mod.port_blocked(n, blocked) else ""),
                  "blocked": config_mod.port_blocked(n, blocked)} for n, d in serial_ports()]
        visa, note = meters.list_resources()
        cams, closed = [], []
        c = self.cfg
        for i in CAMERA_SCAN:
            with self._cam_lock:                                    # 연결([연결] · 자동 연결)과 겹치지 않게 번호 하나씩
                if self.camera.connected and str(i) == self.state.get("devices", "camera", "target"):
                    size = tuple(self.camera.info.get("actual") or (0, 0))
                else:
                    size = self.camera.probe(i, c["camera_width"], c["camera_height"], c["camera_fourcc"])
            if size is None:
                closed.append(str(i))
            else:
                cams.append({"value": i, "label": "%d · %d×%d" % (i, size[0], size[1]) if size[0] and size[1] else str(i)})
        self.logs.app("장비 목록 · 포트 %d · 측정 장비 %d · 카메라 %s%s" % (
            len(ports), len(visa), " ".join(str(x["value"]) for x in cams) or "없음", " (열기 실패 %s)" % " ".join(closed) if closed else ""))
        return {"ports": ports, "visa": [{"value": a, "label": a} for a in visa], "cameras": cams, "note": note}

    def refresh_devices(self):
        """[새로고침]: 세 목록을 뒤에서 다시 읽는다(카메라를 열어 보느라 몇 초 걸릴 수 있다). 바로 돌아오고 결과는 state.devlist 에 온다."""
        if not self._scan_lock.acquire(blocking=False):
            return {"busy": True}                                   # 이미 읽는 중
        self.state.update("devlist", busy=True)

        def work():
            try:
                self.state.update("devlist", busy=False, t=time.time(), **self.list_devices())
            except Exception as e:                                  # noqa: BLE001 - 목록을 못 읽어도 프로그램은 계속 돈다
                self.logs.app("장비 목록 읽기 오류 · %s: %s" % (type(e).__name__, e), "error")
                self.logs.exc("장비 목록 읽기")
                self.state.update("devlist", busy=False, note="장비 목록 읽기 실패")
            finally:
                self._scan_lock.release()

        threading.Thread(target=work, daemon=True, name="device-list").start()
        return {"busy": True}

    def connect_stage(self, port: Optional[str] = None):
        port = (port or self.cfg["stage_port"]).strip()
        if not port:
            raise Rejected("스테이지 포트 선택 필요")
        if self.stage.connected:
            raise Rejected("스테이지 이미 연결됨")
        if config_mod.port_blocked(port, self.cfg["blocked_ports"]):   # 다른 장비가 쓰는 포트(열면 그 장비가 재시작한다): [연결] · 자동 연결 모두 열지 않는다
            why = "%s 사용 안 함 · 다른 포트 선택 필요" % port
            self.state.set_device("stage", "오류", why, port)
            self.logs.app("스테이지 연결 거절 · %s 는 사용 안 할 포트" % port, "warn")
            raise Rejected(why)
        self.state.set_device("stage", "연결 중", "", port)
        try:
            speed = (self.cfg["move_speed_pps"], self.cfg["move_accel_pps2"], self.cfg["move_start_pps"])
            fan, el = self._roles()[:2]
            self.stage.connect(port, speed, self.cfg["watchdog_ms"], heater=(fan, el) + self._out_cfg())
        except StageError as e:
            self.state.set_device("stage", "오류", str(e), port)
            detail = getattr(e, "detail", "")                       # 포트 열기 실패: 화면은 한글 한 줄, 원래 예외 전체는 로그에
            self.logs.app("스테이지 연결 실패 · %s%s" % (e, " · " + detail if detail else ""), "warn")
            raise Rejected(str(e))
        self.state.set_device("stage", "연결", "", port, "펌웨어 %s · %s" % (self.stage.firmware, port))
        self._remember(stage_port=port)
        self.state.clear_alarm("stage_lost")
        self._stage_status()
        self.logs.app("스테이지 연결 · %s · 펌웨어 %s" % (port, self.stage.firmware))
        if self.stage.heat_capable or self.tec_mode():               # 가열 장치 TEC 는 열선 출력 펌웨어가 필요 없다
            self.state.clear_alarm("fw_heat")
        else:                                                       # V11: 이동 · 쿨러는 되고 열선 출력 % 가 필요한 일은 거절한다
            self.state.alarm("fw_heat", stage_mod.FW_NEED, NOTICE)
            self.logs.app("스테이지 펌웨어 %s · 열선 출력 제어 불가 · %s" % (self.stage.firmware, stage_mod.FW_NEED), "warn")
        self._note_eeprom(self.stage.eeprom)
        return {"port": port, "firmware": self.stage.firmware}

    def _note_eeprom(self, code):
        """배너의 EEPROM 상태를 화면 상태(state.stage_mem - 초기 설정 2 의 한 줄)와 로그에 둔다. 복원된 위치는 촬영 위치의 헤드 마커 확인이 검사한다."""
        text = EEPROM_TEXT.get(code, "")
        self.state.set("stage_mem", {"code": code, "text": text})
        if code:
            self.logs.app("스테이지 위치 기억 · %s" % text, "info" if code == "restored" else "warn")

    def disconnect_stage(self):
        """[연결 끊기]: 닫을 때와 같은 순서 - 측정 · 온도 시험 정지 → 이동 멈춤(st 로 확인) → 릴레이 끄기 → 핀 맨 위 → 위치 저장 → 스테이지 닫기."""
        self._stop_jobs("연결 끊기")
        if self._tec["out"]:                                        # 차단 · 극성 릴레이가 꺼지기 전에 TEC 부터 끈다
            self.tec_off_urgent("스테이지 연결 끊기", cut=False)
        if self.tec_pol.mode == "relay":
            self.tec_pol.cur = None
        if self.stage.connected:
            self._halt_motion("연결 끊기")
            self._heater_why = "연결 끊기"                           # 릴레이를 끄기 전에 까닭을 정해 둔다(_heater_sync 가 "릴레이 꺼짐 감지" 대신 이 까닭으로 한 번)
            try:
                self.stage.relays_off(None, prio=0)
            except StageError as e:
                self.logs.app("연결 끊기 · 릴레이 끄기 실패 · %s" % e, "error")
            finally:
                self._heater_why = None
            self._park_pin("연결 끊기")
            self.save_position("연결 끊기")
        self.stage.disconnect()
        self.state.set_device("stage", "끊김", "", "")
        self._heater_sync("스테이지 연결 끊기", force_off=True)
        self._set_move(None)

    # ---- 위치 저장(save) ----
    # 펌웨어 V11 은 위치를 RAM 에만 두고 EEPROM 에는 "save 이후 움직였는가" 만 적는다(첫 이동 때 ok=0 · save 때 ok=1).
    # 포트를 열면 보드가 재시작하고 ok=0 이면 "save 하지 않고 꺼짐 → 위치 불신" 으로 세 축 원점이 없어진다.
    # 그래서 정상 종료 · [연결 끊기] · 측정이 끝나 정리(핀 맨 위)까지 마친 때 save 한다. 이동마다 하지 않는다(EEPROM 수명 - 저장 1회 + 다음 첫 이동 1회).
    def _stop_jobs(self, why):
        """측정 · 온도 시험 · 자동 순회를 멈추고 정리가 끝나기를 기다린다(닫기 · 연결 끊기 앞)."""
        if self.tour.active:
            self.tour.stop()                                        # 남은 단계를 버리고 핀 맨 위로 올린 뒤 끝난다
            self.tour.join(timeout=20)
        if self.runner.active:
            self.runner._stop = True
            self.runner.join(timeout=20)
        if self.temptest.active:
            self.temptest._stop = True
            self.temptest.join(timeout=20)

    def _halt_motion(self, why):
        """대기 조그 · 줄 선 이동을 버리고, 이동 중이면 [정지] 와 같은 방법('!' 바로)으로 멈춘 뒤 st 로 위치를 확인한다."""
        self.safety.cancel_pending()
        with self._plock:
            self._jog_pending = None
        if self.stage.moving:
            try:
                self.stage.bang()
                self.logs.app("%s · 이동 중이라 정지" % why, "warn")
            except StageError as e:
                self.logs.app("%s · 정지 신호 실패 · %s" % (why, e), "error")
        try:
            self.stage.call("st", None, stage_mod.is_st, 3.0 + stage_mod.LINE_TIMEOUT_S, prio=0)   # 끊긴 이동이 끝난 뒤의 위치
        except StageError as e:
            self.logs.app("%s · 위치 읽기 실패 · %s" % (why, e), "warn")

    def _park_pin(self, why):
        """닫기 · [연결 끊기]: 핀 맨 위(Z 0) - 판 위에 내려간 채 꺼지지 않게. 비상정지 잠금이면 움직이지 않는다 · Z 원점이 없으면 못 한다.
        실패하면 로그를 남기고 그 자리로 위치 저장을 계속한다(닫기를 막지 않는다)."""
        st = self.stage
        if not st.connected:
            return
        if self.safety.locked:
            self.logs.app("핀 올리기 건너뜀 · %s · 비상정지 잠금" % why, "warn")
            return
        if not st.homed.get("z"):
            self.logs.app("핀 올리기 건너뜀 · %s · Z 원점 없음" % why, "warn")
            return
        g = self.safety.generation
        try:
            z = st.read_status(g)["pos"]["z"]
            if z != 0:
                st.goto("z", 0, g)
                st.read_status(g)
                self.logs.app("핀 맨 위 · %s · Z %.3f → 0 mm" % (why, z / PPMM))
        except StageError as e:
            self.logs.app("핀 올리기 실패 · %s · %s · 그 위치로 저장" % (why, e), "error")

    def save_position(self, why: str) -> bool:
        """위치 저장: save → st 로 DIRTY=0 확인. 스테이지가 응답하고 이동이 멈춰 있을 때만. 원점 없는 축이 있어도 한다(펌웨어가 원점 여부까지 적는다).
        비상정지 잠금 중(해제 전)에는 하지 않는다 - 무슨 일이 있었는지 확인 전이므로 다음 실행 때 원점을 다시 잡게 한다. 결과는 로그 한 줄. 실패해도 Rejected 를 내지 않는다."""
        st = self.stage
        if not st.connected:
            self.logs.app("위치 저장 건너뜀 · %s · 스테이지 연결 안 됨" % why, "warn")
            return False
        if self.safety.locked:
            self.logs.app("위치 저장 건너뜀 · %s · 비상정지 잠금(해제 전) · 다음 실행 때 원점 다시" % why, "warn")
            return False
        if st.moving:
            self.logs.app("위치 저장 건너뜀 · %s · 이동 중" % why, "warn")
            return False
        try:
            st.save(None)
            st.read_status(None)
        except StageError as e:
            self.logs.app("위치 저장 실패 · %s · %s" % (why, e), "error")
            return False
        if st.dirty is not False:
            self.logs.app("위치 저장 실패 · %s · 저장 뒤에도 DIRTY=1" % why, "error")
            return False
        pos = {a: (None if st.pos.get(a) is None else st.pos[a] / PPMM) for a in AXES}
        self.logs.app("위치 저장 · %s · X %s · Y %s · Z %s mm" % (why, *("—" if pos[a] is None else "%.3f" % pos[a] for a in AXES)))
        return True

    def connect_meter(self, kind: str, addr: Optional[str] = None):
        if kind not in ("k2110", "k2450"):
            raise Rejected("알 수 없는 장비")
        cls = meters.K2110 if kind == "k2110" else meters.K2450
        addr = (addr or self.cfg["%s_addr" % kind]).strip()
        if meters.visa_kind(addr) == "시리얼":
            raise Rejected("시리얼 포트는 측정 장비로 사용 불가")
        self._close_meter(kind)
        self.state.set_device(kind, "연결 중", "", addr)
        dev = cls(addr)
        try:
            dev.open()
            if kind == "k2110":
                dev.configure()
            else:
                ok, why = dev.check_scpi()
                if not ok:
                    dev.close()
                    raise meters.VisaError(why)
        except meters.VisaUnavailable as e:
            self.state.set_device(kind, "오류", "드라이버 없음", addr)
            raise Rejected(str(e))
        except meters.VisaError as e:
            self.state.set_device(kind, "오류", str(e), addr)
            self.logs.app("%s 연결 실패 · %s" % (kind, e), "warn")
            raise Rejected(str(e))
        setattr(self, kind, dev)
        self.state.set_device(kind, "연결", "", addr, dev.idn)
        self._remember(**{"%s_addr" % kind: addr})
        self.logs.app("%s 연결 · %s" % (kind, dev.idn))
        return {"addr": addr, "idn": dev.idn}

    def disconnect_meter(self, kind: str):
        self._close_meter(kind)
        self.state.set_device(kind, "끊김", "", "")

    def _close_meter(self, kind):
        dev = getattr(self, kind)
        setattr(self, kind, None)
        if dev is not None:
            if kind == "k2450":
                try:
                    dev.output_off_urgent(1.0)
                except meters.VisaError:
                    pass
            dev.close()

    # ------------------------------------------------------------------
    # 스테이지 → 상태
    # ------------------------------------------------------------------
    def _stage_status(self):
        s = self.stage
        for ax in AXES:
            p = s.pos.get(ax)
            self.state.set("pos", ax, None if p is None else round(p / PPMM, 3))
            self.state.set("homed", ax, bool(s.homed.get(ax)))
        self.state.set("dirty", s.dirty)
        for i, r in enumerate(s.relays):
            self.state.set("relays", i, r)
        self._heater_sync()

    def _heater_sync(self, why: Optional[str] = None, force_off: bool = False):
        """릴레이 상태(st · rs 로 읽은 것)를 안전 감시 · 화면 상태에 반영한다. 스테이지 일꾼 스레드에서도 불린다(잠그지 않는다).
        열선이 켜지고 꺼진 것 → 안전 감시(열선 연속 시간 · 차단 온도 · 온도 못 읽음). 송풍 또는 열선 → "히트건 켜짐"(X · Y 이동 거절).
        force_off = 통신 끊김 · 연결 끊기 · 보드 재시작(릴레이는 보드가 끈다 - 상태를 몰라도 꺼진 것으로 본다).
        로그: 히트건이 켜지는 것은 켠 쪽(heater_on)이 "히트건 켬 · 수동|측정" 으로, 끄는 것은 끈 쪽이 까닭과 함께 적는다.
        여기서는 그 밖의 길(통신 감시 · 보드 재시작 · 직접 끈 것)만 "릴레이 꺼짐 감지" 등으로 적는다."""
        fan, el, _ = self._roles()
        r = self.stage.relays
        fv, ev = (False, False) if force_off else (r[fan - 1], r[el - 1])
        tec = self.tec_mode()                                       # TEC: 안전 감시의 "열선" 은 TEC 출력이 정한다(_tec_safety) - 릴레이로 덮지 않는다
        if tec:
            pass
        elif ev is True and self.safety.element_on_t is None:
            self.safety.element_turned_on(self._heater_by or self.safety.heater_by or BY_RUN)     # 누가 켰는지 모르면 측정 쪽 규칙(더 엄한 쪽)
        elif ev is False and self.safety.element_on_t is not None:
            self.safety.element_turned_off()
            self._element_off_t = self.clock()
        if ev is False and self._element_off_t is None:
            self._element_off_t = self.clock()
        if ev is False or fv is False:                              # 열선 · 송풍이 꺼졌다(끄기 · 차단 · 비상정지 · 통신 끊김): 켜기 유지도 끝
            self._boot_until = self._boot_pending = None
        p = self.stage.heat_pct if (self.stage.heat_capable and not force_off) else None
        if not tec:
            self.safety.element_full(ev is True and (p is None or p >= int(self.cfg["heater_full_pct"])))     # 열선 연속 최대 시간은 거의 최대 출력일 때만
        active = fv is True or ev is True
        if active and not self._heater_active:
            self._heater_active = True
            self._heater_off_logged = False
            self.state.set("heater_on_since", time.time())
            if self._heater_by is None:
                self.logs.app("히트건 켬 · 릴레이 켜짐 감지")
        elif not active and self._heater_active and fv is False and ev is False:
            self._heater_active = False
            if not tec:
                self.safety.heater_released()
            self._fan_off_at = self._fan_off_epoch = None
            self.state.set("heater_on_since", None)
            if not self._heater_off_logged:
                self.logs.app("히트건 끔 · %s" % (why or self._heater_why or "릴레이 꺼짐 감지"))
            self._heater_off_logged = False
        self._publish_heater(fv, ev)

    def _publish_heater(self, fv=None, ev=None):
        """화면용 히트건 상태: 송풍 · 열선(True · False · None 모름) · 송풍을 끌 시각(epoch - 화면이 남은 초를 센다)."""
        if fv is None and ev is None:
            fan, el, _ = self._roles()
            fv, ev = self.stage.relays[fan - 1], self.stage.relays[el - 1]
        self.state.set("heater", {"fan": fv, "element": ev, "fan_off_at": self._fan_off_epoch,
                                  "pct": self.heater_pct() if self.stage.connected else None, "heat_fw": bool(self.stage.heat_capable),
                                  "boot_left": round(self.boot_left(), 1), "boot_pending": self._boot_pending,
                                  "method": self.stage.method_text() if self.stage.heat_capable else "",
                                  "sync": dict(self.stage.heat_sync, cfg=self.cfg["heater_sync"], rot=self.stage.heat_rot) if self.stage.heat_capable else None,
                                  **({"source": "tec", "tec": self._tec_view()} if self.tec_mode() else {})})     # 히트건이면 예전 그대로(키도 같게)

    def _apply_migration(self):
        """예전 settings.json 을 지금 규칙으로 옮긴 것(config._migrate)을 로그에 한 줄씩 남기고 파일에 저장한다.
        쿨러 배치를 기본값으로 되돌렸으면 초기 설정 7 을 미완료로 한다(다시 켜 보고 정해야 한다)."""
        cfg = self.cfg
        for n in getattr(cfg, "migrated", []):
            self.logs.app("설정 이행 · %s" % n, "warn")
        if getattr(cfg, "cooler_reset", False):
            self.calib.clear_cooler()
        if getattr(cfg, "migrated", []):
            try:
                cfg.save()
            except OSError as e:
                self.logs.app("설정 저장 실패 · %s" % e, "warn")

    def _roles(self):
        """릴레이 역할 (송풍, 열선, [쿨러 …]). 그 밖의 릴레이는 미배정."""
        c = self.cfg
        return int(c["heater_fan_relay"]), int(c["heater_element_relay"]), [int(n) for n in c["cooler_relays"]]

    def _tec_relays(self):
        """가열 장치 TEC 의 극성(Mega 릴레이 방식) · 차단 릴레이 번호(0 = 없음은 뺌). 히트건이면 빈 목록."""
        if not self.tec_mode():
            return []
        c = self.cfg
        out = [int(c["tec_cut_relay"])]
        if c["tec_polarity_mode"] == "relay":
            out.append(int(c["tec_polarity_relay"]))
        return [n for n in out if n]

    def _relay_is_on(self, n) -> bool:
        return self.stage.relays[n - 1] is True

    def _heater_on(self) -> bool:
        """히트건 켜짐 = 송풍 또는 열선이 켜짐(X · Y 이동 거절의 기준)."""
        fan, el, _ = self._roles()
        if self.tec_mode():                                         # TEC 출력은 X · Y 이동을 막지 않는다(안전 감시의 "열선" 은 TEC 출력)
            return self._relay_is_on(fan) or self._relay_is_on(el)
        return self.safety.element_on_t is not None or self._relay_is_on(fan) or self._relay_is_on(el)

    def _element_on(self) -> bool:
        return self._relay_is_on(self._roles()[1])

    def _fan_on(self) -> bool:
        return self._relay_is_on(self._roles()[0])

    def _stage_event(self, kind: str, text: str):
        """일꾼 스레드에서 온다 - 오래 걸리는 일은 새 스레드로 넘긴다."""
        if kind == "reboot":
            threading.Thread(target=self._board_reboot, args=(text,), daemon=True, name="reboot").start()
        elif kind == "eeprom":
            self._note_eeprom(text)
        elif kind == "wd_trip":
            self.state.alarm("wd", "통신 끊김 · 릴레이 차단", NOTICE)
            self.logs.app("통신 감시 작동 · %s" % text, "warn")
            self._tec_off_bg("통신 감시 작동")
        elif kind == "lost":
            self.state.set_device("stage", "오류", "통신 끊김 · " + text[:40], self.stage.port_name)
            self.state.alarm("stage_lost", "스테이지 연결 끊김", ALARM)
            self._heater_sync("통신 끊김", force_off=True)
            self.logs.app("스테이지 통신 끊김 · %s" % text, "error")
            self._tec_off_bg("스테이지 통신 끊김")

    def _tec_off_bg(self, why):
        """스테이지 통신 끊김 · 통신 감시 · 보드 재시작: 보드는 릴레이(차단 · 극성)를 껐다 → TEC 도 꺼진 것으로 보고 전원 장치에도 끄기를 보낸다(스레드 - 일꾼을 막지 않게)."""
        if self.tec_psu is None and not self._tec["out"]:
            return
        if self.tec_pol.mode == "relay":
            self.tec_pol.cur = None                                 # 보드가 극성 릴레이를 껐다 - 극성 모름
        threading.Thread(target=self.tec_off_urgent, args=(why, False), daemon=True, name="tec-off").start()

    def _board_reboot(self, text):
        """보드가 다시 시작됐다: 비상정지와 같이 잠그고, wd 를 다시 보내고, 위치 확인 경보를 낸다."""
        self.safety.begin_estop()
        self.state.alarm("reboot", "보드 재시작 · 위치 확인 필요", ALARM)
        self.logs.app("보드 재시작 감지 · %s" % text, "error")
        self._heater_sync("보드 재시작", force_off=True)
        self._tec_off_bg("보드 재시작")
        try:
            self.stage.call("wd %d" % int(self.cfg["watchdog_ms"]), None, lambda ln: "통신 감시" in ln, 3.0, prio=0)
            self.stage.read_relays()
            self.stage.read_status()
        except StageError as e:
            self.logs.app("재시작 뒤 정리 실패 · %s" % e, "warn")

    # ------------------------------------------------------------------
    # 비상정지
    # ------------------------------------------------------------------
    def estop(self, source: str = "화면"):
        """어떤 일 중이든 기다리지 않는다: 세대 올리기 → '!' → (이동이 멈추면) r all 0 → K2450 출력 끄기."""
        t0 = time.monotonic()
        heater_was_on = self._heater_on()
        pct0 = self.heater_pct() if self.stage.heat_capable else 0
        self.safety.begin_estop()                                   # 세대 올림 · 잠금 · 히트건 감시는 이 순간부터 "꺼짐"
        self._fan_off_at = self._fan_off_epoch = None               # 송풍도 r all 0 이 같이 끈다(늦게 끄기 없음)
        self.state.set("heater_on_since", None)
        if heater_was_on:
            self._heater_off_logged = True
            self.logs.app("히트건 끔 · 비상정지")
        self.runner.on_estop()                                      # 측정도 멈춘다(정리는 측정 스레드가: 히트건 · 출력 · 쿨러 끔, 핀은 그대로)
        self.temptest.on_estop()                                    # 온도 시험도 바로 끝난다(기록 · 요약은 저장)
        with self._plock:
            self._jog_pending = None                                # 대기 중이던 조그를 지운다
        self._monitor_stop("비상정지")
        banged = False
        try:
            banged = self.stage.bang()
        except StageError as e:
            self.state.alarm("estop_io", "비상정지 신호 전송 실패 · 모터 전원 직접 차단 필요", ALARM)
            self.logs.app("비상정지 신호 실패 · %s" % e, "error")
        self.logs.app("비상정지 (%s) · '!' %s · %.1f ms" % (source, "전송" if banged else "못 보냄", (time.monotonic() - t0) * 1000))
        if self.tec_psu is not None or self._tec["out"]:            # TEC: 전원 장치 바로 끄기(차단 · 극성 릴레이는 아래 r all 0 이 끈다)
            if self.tec_pol.mode == "relay":
                self.tec_pol.cur = None
            if not self.tec_off_urgent("비상정지", cut=False):
                self.state.alarm("estop_tec", "TEC 출력 끄기 실패 · 전원 장치에서 직접 차단 필요", ALARM)
        if banged:
            try:
                self.stage.submit("r all 0", None, stage_mod.is_rs, 3.0, prio=0).result(timeout=10)
            except Exception as e:                                  # noqa: BLE001
                self.state.alarm("estop_relay", "릴레이 끄기 실패 · 히트건과 쿨러 전원 직접 차단 필요", ALARM)
                self.logs.app("비상정지 뒤 릴레이 끄기 실패 · %s" % e, "error")
        self._heater_sync("비상정지", force_off=True)
        if banged:
            self._after_bang(pct0, "비상정지")                       # r all 0 의 rs 로도 맞지만 출력 % 까지 다시 읽는다
        dev = self.k2450
        if dev is not None:
            try:
                dev.output_off_urgent(1.0)
            except Exception as e:                                  # noqa: BLE001
                self.state.alarm("estop_k2450", "K2450 출력 끄기 실패 · 장비에서 직접 차단 필요", ALARM)
                self.logs.app("비상정지 뒤 K2450 출력 끄기 실패 · %s" % e, "error")
        return {"locked": True}

    def estop_release(self):
        """비상정지 해제: 위치와 릴레이 상태를 다시 읽기만 한다. 릴레이 · K2450 출력은 꺼진 채, 버려진 이동은 버려진 채, 측정은 중지된 채로 둔다.
        정지 직후(ESTOP_HOLD_S)에는 받지 않는다."""
        why = self.safety.reject_release()
        if why:
            raise Rejected(why)
        if self.stage.connected:
            try:
                self.stage.call("st", None, stage_mod.is_st, 3.0, prio=0)
                self.stage.read_relays()
            except StageError as e:
                raise Rejected("위치 읽기 실패로 해제 불가 · %s" % e)
        self.safety.release()
        self.state.clear_alarm("estop_io", "estop_relay", "estop_k2450", "estop_tec")
        self.logs.app("비상정지 풀림 · 위치를 다시 읽음")
        return {"locked": False}

    # ------------------------------------------------------------------
    # 이동
    # ------------------------------------------------------------------
    def _need_stage(self):
        if not self.stage.connected:
            raise Rejected("스테이지 연결 안 됨")

    def _set_move(self, what, target=None, pending=None):
        """이동 중 정보(펌웨어는 이동 중 위치를 알려 주지 않는다). 끝나면 None."""
        self.state.set("move", None if what is None else {"what": what, "target": target, "pending": pending})

    @contextmanager
    def _moving(self, what, target=None, lock=True):
        if lock and not self._motion.acquire(blocking=False):
            raise Rejected("이동 중")
        self.state.set("busy", what)
        self._set_move(what, target)
        try:
            yield
        except Rejected:
            raise
        except stage_mod.Discarded:
            raise Rejected(self._cancel_text())
        except stage_mod.MoveAborted:                               # '!' 로 끊겼다: 비상정지면 위치 확인을 알리고, 이동 정지면 취소만 알린다
            raise Rejected("이동 중단 · 위치 확인 필요" if self.safety.locked else "정지로 취소됨")
        except stage_mod.StageRejected as e:
            raise Rejected(str(e))
        except StageError as e:
            raise Rejected("스테이지 오류 · %s" % e)
        finally:
            self.state.set("busy", "")
            self._set_move(None)
            if lock:
                self._motion.release()

    def _cancel_text(self):
        """세대가 바뀌어 버려진 명령의 거절 글: 비상정지(잠김) / 이동 정지."""
        return "비상정지로 취소됨" if self.safety.locked else "정지로 취소됨"

    def motion_stop(self, source: str = "화면"):
        """이동 정지: 이동만 멈추고 잠그지 않는다(비상정지와 다르다).
        1) 세대를 올려 대기 중인 조그 · 줄 서 있는 이동 · 여러 걸음 이동의 남은 걸음을 버린다 2) '!' 를 줄 서지 않고 바로 쓴다 3) st 로 위치를 다시 읽는다.
        원점 · 릴레이 · 히트건 · K2450 출력은 건드리지 않는다. 접촉 탐색 중이었다면 탐색이 스스로 끝나며 출력을 끈다(핀은 그 자리).
        멈춰 있을 때 불러도 된다. 명령 줄을 거치지 않게 서버는 새 스레드에서 부른다(/api/stop)."""
        if self.run_active():
            raise Rejected("측정 중 · 측정 중지 또는 비상정지 사용")
        self._need_stage()
        with self._halt_lock:                                       # 자동 순회는 이 정지가 끝난 뒤에 핀을 올린다(세대는 이 잠금 안에서 바뀐다)
            return self._motion_stop(source)

    def _motion_stop(self, source):
        t0 = time.monotonic()
        pct0 = self.heater_pct() if self.stage.heat_capable else 0     # '!' 를 받으면 펌웨어 V13 가 열선 출력을 0 으로 만든다 - 뒤에서 rs 로 맞춘다
        self.safety.cancel_pending()
        with self._plock:
            self._jog_pending = None
        try:
            banged = self.stage.bang()
        except StageError as e:
            self.logs.app("이동 정지 (%s) · '!' 전송 실패 · %s" % (source, e), "error")
            raise Rejected("정지 신호 전송 실패 · 비상정지 사용")
        self.logs.app("이동 정지 (%s) · '!' %s · %.1f ms" % (source, "전송" if banged else "못 보냄", (time.monotonic() - t0) * 1000))
        try:
            self.stage.call("st", None, stage_mod.is_st, 3.0, prio=0)   # 끊긴 이동이 끝난 뒤의 위치를 다시 읽는다
        except StageError as e:
            raise Rejected("위치 읽기 실패 · %s" % e)
        self._after_bang(pct0, "정지")
        return {"pos": dict(self.state.get("pos")), "locked": self.safety.locked}

    def _after_bang(self, pct0, why):
        """'!' 뒤: 펌웨어 V13 는 열선 출력을 0 으로 만든다 → rs 를 다시 읽어 화면 · 안전 감시의 히트건(출력 % · 열선)을 맞춘다.
        출력이 0 이 됐으면 로그 한 줄. 온도 시험이 도는 중이면 시험의 제어기는 실제 출력(heater_pct)과 비교해 다시 보낸다(LineControl.decide)."""
        if not self.stage.heat_capable:
            return
        try:
            self.stage.read_relays(None)
        except StageError as e:
            self.logs.app("%s 뒤 릴레이 상태 읽기 실패 · %s" % (why, e), "warn")
            return
        self._heater_sync()
        if pct0 > 0 and self.heater_pct() == 0:
            self.logs.app("%s로 열선 출력 0 · 이전 %d %%" % (why, pct0), "warn")

    def _mm(self, ax):
        p = self.stage.pos.get(ax)
        return None if p is None else p / PPMM

    def jog(self, axis: str, mm: float):
        """조그. 이동 중에 들어온 조그는 대기 칸 하나에 받아 두었다가 지금 이동이 끝나면 이어서 한다
        (같은 축 · 같은 방향이면 거리를 더하고, 다르면 대기를 새 것으로 바꾼다). 비상정지는 대기를 지운다."""
        axis = str(axis).lower()
        if axis not in AXES:
            raise Rejected("축은 x · y · z 중 하나")
        self._need_stage()
        mm = float(mm)
        if stage_mod.mm_to_pulse(mm) == 0:
            raise Rejected("이동 거리 너무 짧음")
        why = self.safety.reject_move(axis in "xy", self._heater_on()) or self._reject_xy_jog(axis)
        if why:
            raise Rejected(why)
        if not self._motion.acquire(blocking=False):
            with self._plock:
                if self._cur_kind != "jog":
                    raise Rejected("이동 중")
                p = self._jog_pending
                if p and p["axis"] == axis and (p["mm"] > 0) == (mm > 0):
                    p["mm"] += mm
                else:
                    self._jog_pending = {"axis": axis, "mm": mm}
                self._publish_pending()
            return {"queued": True}
        with self._plock:
            self._cur_kind = "jog"
        item = {"axis": axis, "mm": mm}
        try:
            while item is not None:
                self._jog_once(item["axis"], item["mm"])
                with self._plock:
                    item, self._jog_pending = self._jog_pending, None
                    if item is None:
                        self._cur_kind = None
                        self._motion.release()                      # 대기가 없을 때만, 대기 칸 검사와 같은 잠금 안에서 놓는다
                        return {"pos": dict(self.state.get("pos"))}
                    self._publish_pending()
        except BaseException:
            with self._plock:
                self._jog_pending = None
                self._cur_kind = None
                self._motion.release()
            self._set_move(None)
            raise

    def _publish_pending(self):
        mv = self.state.get("move")
        if mv is not None:
            self.state.set("move", dict(mv, pending=self._jog_pending and dict(self._jog_pending)))

    def _reject_xy_jog(self, axis):
        """X · Y 조그 잠금(safety.reject_xy_jog): 핀이 접촉 높이 근처면 X · Y 조그를 거절한다. Z 조그 · 자동 이동(goto 는 Z 를 먼저 올린다)에는 쓰지 않는다."""
        if axis not in "xy":
            return None
        return self.safety.reject_xy_jog(self._mm("z"), bool(self.stage.homed.get("z")))

    def _jog_once(self, axis, mm):
        g = self.safety.generation
        pulses = stage_mod.mm_to_pulse(mm)
        why = self.safety.reject_move(axis in "xy", self._heater_on()) or self._reject_xy_jog(axis)     # 대기 칸에서 꺼낸 조그도 그 순간 Z 로 다시 본다
        if why:
            raise Rejected(why)
        cur = self._mm(axis)
        if self.stage.homed.get(axis) and cur is not None:
            why = self.safety.reject_target(axis, cur + pulses / PPMM, True)
            if why:
                raise Rejected(why)
        if axis == "z" and pulses > 0:                              # 수동 Z 하강 한도(켜져 있을 때만): 한도 아래로 가는 조그는 통째로 거절한다
            why = self.safety.reject_z_down(None if cur is None else cur + pulses / PPMM, bool(self.stage.homed.get("z")))
            if why:
                raise Rejected(why)
        tgt = {a: self._mm(a) for a in AXES}
        if tgt[axis] is not None:
            tgt[axis] = round(tgt[axis] + pulses / PPMM, 3)
        word = ("하강" if pulses > 0 else "상승") if axis == "z" else ("+" if pulses > 0 else "−")
        head = "조그 · %s%s %.2f mm" % (axis.upper(), " " + word if axis == "z" else word, abs(pulses) / PPMM)
        try:
            with self._moving("조그 %s" % axis.upper(), tgt, lock=False):
                self.stage.jog(axis, pulses, g)
        except Exception:
            self.logs.app("%s · %s %s → %s · 정지" % (head, axis.upper(), "—" if cur is None else "%.3f" % cur, "—" if self._mm(axis) is None else "%.3f" % self._mm(axis)))
            raise
        self.logs.app("%s · %s %s → %s" % (head, axis.upper(), "—" if cur is None else "%.3f" % cur, "—" if self._mm(axis) is None else "%.3f" % self._mm(axis)))

    def goto(self, x: float, y: float, z: Optional[float] = None):
        """좌표로 가기: Z 맨 위 → st 로 Z=0 확인 → X → Y → (z 가 있으면) Z."""
        self._need_stage()
        x, y = float(x), float(y)
        z = None if z is None else float(z)
        homed = self.stage.homed
        miss = [a.upper() for a in AXES if not homed.get(a)] if z is not None else [a.upper() for a in "xyz" if not homed.get(a)]
        if miss:
            raise Rejected("%s 원점 필요 (초기 설정 2)" % " · ".join(miss))
        for ax, v in (("x", x), ("y", y)) + ((("z", z),) if z is not None else ()):
            why = self.safety.reject_target(ax, v, True)
            if why:
                raise Rejected(why)
        if z is not None and z > 0:                                 # 수동 Z 하강 한도: 움직이기 전에 명령 전체를 거절한다(측정은 Z 값을 주지 않는다)
            why = self.safety.reject_z_down(z, True)
            if why:
                raise Rejected(why)
        g = self.safety.generation
        why = self.safety.reject_move(True, self._heater_on())
        if why:
            raise Rejected(why)
        with self._moving("좌표 이동 중", {"x": round(x, 3), "y": round(y, 3), "z": round(z if z else 0.0, 3)}):
            self._z_top_checked(g)
            why = self.safety.reject_move(True, self._heater_on())     # 기다리는 동안 히트건이 켜졌을 수 있다
            if why:
                raise Rejected(why)
            self.stage.goto("x", stage_mod.mm_to_pulse(x), g)
            self.stage.goto("y", stage_mod.mm_to_pulse(y), g)
            if z is not None and z > 0:
                self.stage.goto("z", stage_mod.mm_to_pulse(z), g)
        return {"pos": dict(self.state.get("pos"))}

    def _z_top_checked(self, g):
        """Z 를 맨 위로 올리고 st 로 Z=0 을 확인한다. 확인되지 않으면 X · Y 를 움직이지 않는다."""
        st = self.stage.read_status(g)
        if st["pos"]["z"] != 0:
            self.stage.goto("z", 0, g)
            st = self.stage.read_status(g)
        if not self.safety.z_is_top(st["pos"]["z"]):
            raise Rejected("Z 맨 위 확인 실패")

    def manual_goto(self, x: float, y: float, z: Optional[float] = None):
        """화면 [이동] · [촬영 위치로 이동](명령 goto): goto + 로그 한 줄 "좌표 이동 · X 43.0 · Y 37.0 → 끝 X … · Y … · Z …"(측정 · 순회의 이동은 남기지 않는다)."""
        head = "좌표 이동 · X %.1f · Y %.1f%s" % (float(x), float(y), "" if z is None else " · Z %.1f" % float(z))
        try:
            r = self.goto(x, y, z)
        except Rejected as e:
            self.logs.app("%s → 멈춤 · %s · %s" % (head, e, self._pos_text()))
            raise
        self.logs.app("%s → 끝 %s" % (head, self._pos_text()))
        return r

    def manual_z_top(self):
        """화면 [핀 상승](명령 z_top): z_top + 로그 한 줄."""
        z0 = self._mm("z")
        try:
            self.z_top()
        except Rejected as e:
            self.logs.app("좌표 이동 · 핀 상승 → 멈춤 · %s · %s" % (e, self._pos_text()))
            raise
        self.logs.app("좌표 이동 · 핀 상승 · Z %s → 끝 %s" % ("—" if z0 is None else "%.3f" % z0, self._pos_text()))
        return {"pos": dict(self.state.get("pos"))}

    def z_top(self):
        self._need_stage()
        if not self.stage.homed.get("z"):
            raise Rejected("Z 원점 필요 (초기 설정 2)")
        g = self.safety.generation
        why = self.safety.reject_move(False, False)
        if why:
            raise Rejected(why)
        with self._moving("핀 상승 중", {"x": self._mm("x"), "y": self._mm("y"), "z": 0.0}):
            self.stage.goto("z", 0, g)
        return {"pos": dict(self.state.get("pos"))}

    def set_origin(self, axis: str, mode: str = "here"):
        """mode: here = 지금 자리를 원점으로 · end = 끝단까지 밀어서 잡기. 끝나면 save."""
        axis = str(axis).lower()
        if mode not in ("here", "end"):
            raise Rejected("원점 방식 오류")
        if axis == "all" and mode == "here":                        # 세 축 모두 등록
            self.set_origin("xy", "here")
            return self.set_origin("z", "here")
        if axis not in (tuple(AXES) + (("xy",) if mode == "here" else ())):
            raise Rejected("축은 x · y · z 중 하나")
        self._need_stage()
        self._no_run("원점 설정")
        xy_push = mode == "end" and axis in "xy"
        if xy_push and not self.stage.homed.get("z"):
            raise Rejected("Z 원점 필요")           # 핀이 내려간 채 X · Y 를 밀면 판을 긁을 수 있다
        g = self.safety.generation
        why = self.safety.reject_move(xy_push, self._heater_on())
        if why:
            raise Rejected(why)
        with self._moving("원점 설정 중", None):
            if xy_push:
                self._z_top_checked(g)                              # 자동 이동과 같이: Z 맨 위 + st 로 Z=0 확인
                why = self.safety.reject_move(True, self._heater_on())
                if why:
                    raise Rejected(why)
            if mode == "here":
                self.stage.set_here(axis, g)
            else:
                self.stage.find_end(axis, g)
            self.stage.save(g)
            self.stage.read_status(g)
        self.calib.set_origin(axis, mode)                           # 등록한 때 · 방법(초기 설정 2단계 목록에 보인다)
        self.logs.app("원점 등록 · %s · %s · 등록 뒤 X %s · Y %s · Z %s mm" % (
            " · ".join(a.upper() for a in axis), "현재 위치" if mode == "here" else "끝단 접촉",
            *("—" if self._mm(a) is None else "%.3f" % self._mm(a) for a in AXES)))
        self.prep.clear_pos_check()                                 # 원점을 다시 맞추면 위치 확인 경보가 풀린다
        self.prep.publish()
        return {"homed": dict(self.state.get("homed"))}

    # ------------------------------------------------------------------
    # 릴레이: 역할(송풍 · 열선 · 쿨러)은 설정이 정한다(heater_fan_relay · heater_element_relay · cooler_relays).
    # 개별 릴레이 버튼은 쿨러만 켠다. 송풍 · 열선은 히트건 함수(heater_*)로만 켜고 끈다. 미배정 릴레이는 켜지 않는다(끄기는 된다).
    # ------------------------------------------------------------------
    def relay_on(self, n: int):
        """쿨러 릴레이 켜기(수동 제어 탭 · 초기 설정 7 · 측정의 쿨러)."""
        n = self._relay_no(n)
        self._need_stage()
        fan, el, cool = self._roles()
        if n in (fan, el):
            raise Rejected(RELAY_HEATER_NO)
        if n in self._tec_relays():
            raise Rejected(RELAY_TEC_NO)
        if n not in cool:
            raise Rejected("R%d 미배정 · 쿨러 릴레이 아님" % n)
        why = self.safety.reject_relay_on()
        if why:
            raise Rejected(why)
        self._switch(n, True, self.safety.generation)
        return {"relays": list(self.state.get("relays"))}

    def relay_off(self, n: int):
        """쿨러 · 미배정 릴레이 끄기(끄기는 비상정지 뒤에도 된다). 송풍 · 열선은 히트건 [끄기] 로(끄는 순서가 있다)."""
        n = self._relay_no(n)
        self._need_stage()
        fan, el, _ = self._roles()
        if n in (fan, el):
            raise Rejected(RELAY_HEATER_NO)
        if n in self._tec_relays():
            raise Rejected(RELAY_TEC_NO)
        self._switch(n, False, None)
        return {"relays": list(self.state.get("relays"))}

    def relays_off(self):
        """[전체 끄기]: 히트건은 끄는 순서대로(열선 끔 → 송풍은 heater_fan_after_s 뒤), 그 밖의 릴레이는 바로 끈다.
        온도 시험 중이면 시험을 [정지] 하고 그 정리(히트건 끄는 순서 · 쿨러 끔)가 끝나기를 기다린 뒤 나머지를 끈다 - 끄기는 언제나 된다."""
        if self.temptest.active:
            self.temptest.stop()
            self.temptest.join(timeout=10)
        if self.tec_mode() and (self._tec["out"] or self.tec_psu is not None):     # TEC 는 바로 끈다(0 V → 출력 끔 → 차단 릴레이 → 극성 가열)
            if self._tec["out"]:
                self.tec_off(BY_MANUAL, "전체 끄기", ramp=False)
            if not self.stage.connected:
                return {"relays": list(self.state.get("relays"))}
        self._need_stage()
        self.heater_off(BY_MANUAL)
        fan, el, _ = self._roles()
        for n in range(1, N_RELAY + 1):
            if n not in (fan, el) and self.stage.relays[n - 1] is not False:
                self._switch(n, False, None, prio=1)
        return {"relays": list(self.state.get("relays"))}

    def _switch(self, n, on, g, prio=5):
        """릴레이 하나를 켜거나 끄고, 응답의 릴레이 상태(rs)로 확인한다. 안 맞으면 Rejected. g = 세대(끄기는 None - 비상정지 뒤에도 된다)."""
        what = "켜기" if on else "끄기"
        try:
            self.stage.relay(n, on, g, prio=prio)
        except stage_mod.Discarded:
            raise Rejected(self._cancel_text())
        except StageError as e:
            raise Rejected("R%d %s 실패 · %s" % (n, what, e))
        if self.stage.relays[n - 1] is not on:
            raise Rejected("R%d %s 확인 실패" % (n, what))

    @staticmethod
    def _relay_no(n):
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise Rejected("릴레이 번호는 1~%d" % N_RELAY)
        if not 1 <= n <= N_RELAY:
            raise Rejected("릴레이 번호는 1~%d" % N_RELAY)
        return n

    # ------------------------------------------------------------------
    # 히트건 = 송풍(바람) + 열선. 켜고 끄는 순서는 여기서만 정한다 - 수동 버튼 · 측정(RelayHeater) · 안전 감시가 모두 이 함수들을 지난다.
    #   켜기: 열선 켬 → heater_start_gap_s → 송풍 켬(각 단계 뒤 rs 로 확인 · 실패하면 둘 다 끄고 거절). 송풍이 이미 켜져 있으면 열선만 켠다.
    #   끄기: 열선 끔 → (열선을 끈 때부터) heater_fan_after_s 뒤 송풍 끔. 그 사이 다시 켜면 송풍이 켜져 있으므로 열선만 켠다.
    #   송풍이 꺼진 채 송풍만 켜는 길은 없다(히트건 인터락: 송풍을 먼저 켜고 열선을 켜면 히트건이 오류를 낸다).
    #   비상정지 · 통신 끊김 · 종료는 r all 0(전부 끔). 안전 판단(차단 온도 · 온도 못 읽음 · 열선 연속 최대 시간)은 열선만 바로 끄고 송풍은 뒤에.
    # ------------------------------------------------------------------
    # ---- 열선 출력 %(펌웨어 V13 hp) ----
    def _need_heat_fw(self):
        self._need_stage()
        if not self.stage.heat_capable:
            raise Rejected(stage_mod.FW_NEED)

    # ---- 스테이션 켠 뒤 100 % 유지(heater_boot_hold_s) ----
    # 가열 장치는 MECHANIC 957DW 핫에어 스테이션(자체 폐루프)이다. R1(송풍 릴레이)이 스테이션을 켜고 R10(SSR)이 열선 줄을 끊는다.
    # 스테이션은 켜진 직후 몇 초 동안 열선을 점검하고, 그 사이 열선이 끊기면 H-E(열선 오류)로 멈춘다(r 10 1 → 1 s → r 1 1 → 0.02 s 뒤 hp 30 이면 매번 H-E).
    # 그래서 송풍을 새로 켰으면 이 시간 동안 열선을 100 % 로 두고, 그동안 들어온 출력 % 요청은 마지막 값을 기억했다가 끝나는 순간 적용한다.
    # 끄기 · 차단 온도 · 온도 못 읽음 · 비상정지 · 통신 끊김은 유지와 상관없이 바로 끈다(열선이 꺼지면 유지도 끝 - _heater_sync).
    def boot_left(self) -> float:
        """스테이션 켠 뒤 100 % 유지가 남은 초(0 = 유지 아님)."""
        u = self._boot_until
        return 0.0 if u is None else max(0.0, u - self.clock())

    def _boot_done(self):
        """유지 시간이 지났다: 기억한 출력 % 를 적용한다(열선 · 송풍이 켜진 채일 때만)."""
        with self._heater_lock:
            if self._boot_until is None or self.clock() < self._boot_until:
                return
            pend, self._boot_until, self._boot_pending = self._boot_pending, None, None
            if pend is None or not self._element_on() or not self._fan_on():
                self._publish_heater()
                return
            try:
                self.stage.heat(float(pend), self.safety.generation, prio=1)
                self.logs.app("스테이션 켜기 유지 끝 · 열선 출력 %.1f %% 적용" % float(pend))
            except StageError as e:
                self.logs.app("스테이션 켜기 유지 뒤 출력 적용 실패 · %s" % e, "warn")
            self._heater_sync()

    def heater_pct(self) -> float:
        """지금 열선 출력 %(V18 이 알려 준 값 · 0.1 % 단위). 모르면(V11 ~ V17) 열선 켜짐 = 100 · 꺼짐 = 0."""
        p = self.stage.heat_pct if self.stage.heat_capable else None
        if p is not None:
            return round(float(p), 1)
        return 100.0 if self._element_on() else 0.0

    # ---- 열선 출력 방식(V18 hpm · hpp · hps · hpj · hpz · hpo · hpt · hpr) ----
    def _out_cfg(self):
        """설정의 출력 방식 · 몰아 켜기 주기 · 고르게 칸 · 박자 · 전원 맞춤 기준 · 위상 · 보정 · 켜는 순간 돌리기(출력 방식을 보내는 곳은 모두 이 여덟을 같이 보낸다).
        기준이 없음이 아니면 박자 설정은 쓰지 않고 전원 맞춤(0)을 보낸다(펌웨어가 기준 사용 중 박자 1 · 2 를 거절한다 · 설정 저장은 막지 않는다).
        돌리기는 기준 없음이고 박자 설정이 전원 맞춤일 때만 설정값 · 아니면 0(펌웨어도 그때만 돌린다 - 보고 · 기록이 실제와 같게)."""
        c = self.cfg
        timing = c["heater_timing"] if c["heater_sync"] == "none" else "sync"
        rotate = int(c["heater_rotate_pm"]) if c["heater_sync"] == "none" and c["heater_timing"] == "sync" else 0
        return (c["heater_out_mode"], int(c["heater_pwm_period_ms"]), int(c["heater_slot_ms"]), timing,
                c["heater_sync"], int(c["heater_phase_off"]), int(c["heater_trim_ppm"]), rotate)

    def heater_method(self, mode, ms):
        """설정은 그대로 두고 펌웨어에만 출력 방식을 보낸다([히트건 맞추기] 가 방식을 바꿔 가며 잰다). mode window → ms = 주기 · spread → ms = 칸."""
        self._need_heat_fw()
        _m, period, slot, timing, sync, phase, trim, rotate = self._out_cfg()
        if mode == "window":
            period = int(ms)
        else:
            slot = int(ms)
        try:
            self.stage.heat_out(mode, period, slot, timing, sync, phase, trim, rotate)
        except StageError as e:
            raise Rejected("출력 방식 보내기 실패 · %s" % e)
        self._publish_heater()
        return {"method": self.stage.method_text()}

    def heater_timing(self, j):
        """설정은 그대로 두고 펌웨어에만 열선 박자를 보낸다([박자 시험] 이 박자를 바꿔 가며 잰다 · 끝나면 heater_method_restore 가 설정값으로)."""
        self._need_heat_fw()
        try:
            self.stage.heat_timing(j)
        except StageError as e:
            raise Rejected("열선 박자 보내기 실패 · %s" % e)
        self._publish_heater()
        return {"method": self.stage.method_text()}

    def heater_rotate(self, pm):
        """설정은 그대로 두고 펌웨어에만 켜는 순간 돌리기(‰ · hpr)를 보낸다([박자 시험] 이 박자를 바꾸는 동안 0 · 끝나면 heater_method_restore 가 설정값으로)."""
        self._need_heat_fw()
        if self.stage.firmware not in stage_mod.R_FWS:
            return {"method": self.stage.method_text()}
        try:
            self.stage.heat_rotate(int(pm))
        except StageError as e:
            raise Rejected("켜는 순간 돌리기 보내기 실패 · %s" % e)
        self._publish_heater()
        return {"method": self.stage.method_text()}

    def heater_phase(self, off):
        """설정은 그대로 두고 펌웨어에만 전원 위상(‰ · hpo)을 보낸다([위상 찾기] 가 위상을 바꿔 가며 잰다 · 끝나면 heater_method_restore 가 설정값으로)."""
        self._need_heat_fw()
        try:
            self.stage.heat_sync_set("off", int(off))
        except StageError as e:
            raise Rejected("전원 위상 보내기 실패 · %s" % e)
        self._publish_heater()
        return {"method": self.stage.method_text()}

    def heater_trim(self, ppm):
        """설정은 그대로 두고 펌웨어에만 타이머 보정(ppm · hpt)을 보낸다([박자 보정] · 끝나면 heater_method_restore 가 설정값으로)."""
        self._need_heat_fw()
        try:
            self.stage.heat_sync_set("trim", int(ppm))
        except StageError as e:
            raise Rejected("타이머 보정 보내기 실패 · %s" % e)
        self._publish_heater()
        return {"method": self.stage.method_text()}

    def sync_problem(self, refresh=True):
        """전원 맞춤 기준(heater_sync)이 없음이 아닌데 펌웨어가 잠기지 않았으면 그 이유 · 아니면 None(온도 시험 · 자동 측정 시작 거절 · 시험 도중 메모).
        refresh = 펌웨어에 hz 를 물어 본다(아니면 쉬는 동안 2 초마다 읽은 값). 묻기 실패면 마지막으로 아는 값으로 판단한다."""
        src = self.cfg["heater_sync"]
        if src == "none" or not self.stage.heat_capable:
            return None
        if refresh:
            try:
                self.stage.read_sync()
            except StageError as e:
                self.logs.app("전원 맞춤 상태 읽기 실패 · %s" % e, "warn")
        z = self.stage.heat_sync
        if z.get("src") == stage_mod.SYNCS[src] and z.get("lock"):
            return None
        return "전원 맞춤 신호 없음 · %s 확인" % ("영점 모듈(D19)" if src == "zc" else "전선(A0)")

    def heater_method_restore(self):
        """설정의 출력 방식 · 박자 · 전원 맞춤(기준 · 위상 · 보정) · 켜는 순간 돌리기를 펌웨어에 보낸다(맞추기 · 박자 시험 · 위상 찾기 · 박자 보정 끝 · 측정 · 온도 시험 시작 · 설정 저장)."""
        self._need_heat_fw()
        try:
            self.stage.heat_out(*self._out_cfg())
        except StageError as e:
            raise Rejected("출력 방식 보내기 실패 · %s" % e)
        self._publish_heater()
        return {"method": self.stage.method_text()}

    def heater_power(self, pct, by: str = BY_MANUAL):
        """송풍이 켜진 동안 열선 출력 %(0 = 열선 끔). 측정(LineControl) · 온도 시험 · 수동 [적용] 이 같이 쓴다.
        0 보다 크게 하려면 송풍이 켜져 있어야 한다(인터락 - 송풍이 꺼져 있으면 [켜기] 로 열선 → 송풍 순서부터). 열선이 꺼져 있다 켜지면 켜기 판정(차단 온도 · 온도 읽기)을 본다.
        상한 heater_max_pct. 펌웨어도 송풍이 꺼져 있으면 거부한다."""
        if float(pct) > 0:
            self._need_heatgun()
        self._need_heat_fw()
        pct = max(0.0, min(float(self.cfg["heater_max_pct"]), round(float(pct), 1)))        # 0.1 % 단위(V18)
        fan = self._roles()[0]
        with self._heater_lock:
            if pct > 0:
                if self._heater_starting:
                    raise Rejected("히트건 켜는 중")
                if not self._relay_is_on(fan):
                    raise Rejected("송풍 꺼짐 · 히트건 [켜기] 필요")
                if not self._element_on():
                    self._check_element_on(by)
                self._heater_by = by
            if self.boot_left() > 0:                                  # 스테이션 켜는 중: 끊으면 H-E - 마지막 값(0 포함)을 기억했다가 유지가 끝나면 적용(끄기 · 차단은 다른 길로 바로)
                self._boot_pending = pct
                self._heater_by = None
                self._publish_heater()
                return self._heater_reply()
            if pct == 0:
                self._boot_until = self._boot_pending = None         # 끄기는 바로(유지보다 안전이 먼저)
            g = self.safety.generation if pct > 0 else None
            try:
                if not self.safety.gen_ok(g):
                    raise Rejected(self._cancel_text())
                self.stage.heat(pct, g, prio=1 if pct == 0 else 5)
            except stage_mod.StageRejected as e:
                raise Rejected(str(e))
            except stage_mod.Discarded:
                raise Rejected(self._cancel_text())
            except StageError as e:
                raise Rejected("스테이지 오류 · %s" % e)
            finally:
                self._heater_by = None
            if pct > 0:
                self._fan_off_at = self._fan_off_epoch = None
                self._heater_off_logged = False
            self._heater_sync()
        return self._heater_reply()

    def manual_heater_power(self, pct):
        """수동 제어 탭 열선 출력 % [적용](송풍이 켜진 동안만 · 수동 규칙)."""
        return self.heater_power(pct, BY_MANUAL)

    def manual_heater_off_now(self):
        """수동 제어 탭 [즉시 끄기]: 열선 · 송풍 바로 끔(송풍 늦게 끄기 없음 · 확인 창 없음)."""
        self._need_stage()
        fan, el = self._roles()[:2]
        with self._heater_lock:
            was = self._heater_on()
            if was:
                self._heater_off_logged = True                      # 릴레이를 끄기 전에(_heater_sync 가 "릴레이 꺼짐 감지" 를 남기지 않게)
            for n in (el, fan):                                     # 열선 먼저(끄는 쪽은 순서 제약이 없지만 켤 때와 거꾸로)
                if self.stage.relays[n - 1] is not False:
                    self._switch(n, False, None, prio=0)
            self._fan_off_at = self._fan_off_epoch = None
            if was:
                self.logs.app("히트건 즉시 끔 · 수동 · 열선 · 송풍 끔")
            self._publish_heater()
        return self._heater_reply()

    def manual_heater_on(self):
        """수동 제어 탭 히트건 [켜기]: "수동" 규칙(온도계 조건을 보지 않는다)."""
        return self.heater_on(BY_MANUAL)

    def manual_heater_off(self):
        return self.heater_off(BY_MANUAL)

    def manual_heater_element(self, on):
        """수동 제어 탭 [열선 끄기] · [열선 켜기]: 송풍이 켜진 동안만."""
        return self.heater_element(bool(on), BY_MANUAL)

    def _heater_reply(self):
        return {"heater": dict(self.state.get("heater")), "relays": list(self.state.get("relays"))}

    def _check_element_on(self, by):
        why = self.safety.reject_heater_on(by, self.k2110 is not None and self.k2110.is_open)
        if why:
            raise Rejected(why)

    def _element_switch(self, on, by, g, prio=5):
        """열선 릴레이 하나만 바꾼다(부르는 쪽이 _heater_lock 을 쥐고 송풍 조건을 본다). 켜면 기다리던 "송풍 늦게 끄기" 를 거둔다."""
        el = self._roles()[1]
        if on:
            self._heater_by = by                                    # 릴레이 응답이 읽히는 순간(_heater_sync)에 주체를 알 수 있게 먼저 적는다
        try:
            self._switch(el, on, g, prio)
        finally:
            self._heater_by = None
        if on:
            self._fan_off_at = self._fan_off_epoch = None
            self._heater_off_logged = False
            self._publish_heater()

    def heater_on(self, by: str = BY_MANUAL):
        """히트건 켜기. 송풍이 꺼져 있으면 열선 켬 → heater_start_gap_s → 송풍 켬, 이미 켜져 있으면 열선만 켠다.
        기다리는 동안은 잠금 밖이다 - 그 사이 안전 감시 · 끄기 · 비상정지가 열선을 끌 수 있고, 그러면 송풍을 켜지 않고 둘 다 끈다."""
        self._need_heatgun()
        self._need_stage()
        fan, el, _ = self._roles()
        with self._heater_lock:
            if self._heater_starting:
                raise Rejected("히트건 켜는 중")
            self._check_element_on(by)
            g = self.safety.generation
            if self._relay_is_on(fan):                              # 송풍이 켜져 있다(끄는 중 · 냉각 중 송풍 유지) → 열선만
                self._element_switch(True, by, g)
                self.logs.app("히트건 켬 · %s · 송풍 켜진 채 열선" % by)
                return self._heater_reply()
            self._heater_starting = True
            try:
                self._element_switch(True, by, g)
            except Rejected:
                self._heater_starting = False
                self._heater_abort("켜기 실패")
                raise
        try:
            self.sleep(float(self.cfg["heater_start_gap_s"]))
            with self._heater_lock:
                if not self.safety.gen_ok(g):
                    raise Rejected(self._cancel_text())
                if not self._relay_is_on(el):                       # 기다리는 동안 열선이 꺼졌다 - 송풍만 켜지 않는다
                    raise Rejected("히트건 켜기 취소됨 · 열선 꺼짐")
                why = self.safety.reject_relay_on()
                if why:
                    raise Rejected(why)
                self._switch(fan, True, g)
                hold = float(self.cfg["heater_boot_hold_s"])
                if hold > 0 and self.stage.heat_capable:             # 스테이션을 새로 켰다: 열선 100 % 유지(끊으면 H-E)
                    self._boot_until, self._boot_pending = self.clock() + hold, None
                self.logs.app("히트건 켬 · %s%s" % (by, " · 열선 100 %% %g초 유지" % hold if self._boot_until is not None else ""))
        except Rejected:
            with self._heater_lock:
                self._heater_abort("켜기 실패")
            raise
        finally:
            self._heater_starting = False
        return self._heater_reply()

    def _heater_abort(self, why):
        """켜기 순서가 중간에 실패했다: 송풍 · 열선을 둘 다 끈다(세대와 무관 - 비상정지 뒤에도)."""
        fan, el = self._roles()[:2]
        if not self.stage.connected:
            return
        self._heater_off_logged = True                              # 릴레이를 끄기 전에(아래 줄이 까닭과 함께 한 번 남긴다)
        for n in (el, fan):
            if self.stage.relays[n - 1] is not False:
                try:
                    self._switch(n, False, None, prio=0)
                except Rejected as e:
                    self.state.alarm("heater_off_fail", "히트건 끄기 실패 · 전원 직접 차단 필요", ALARM)
                    self.logs.app("히트건 %s 뒤 끄기 실패 · %s" % (why, e), "error")
        self._fan_off_at = self._fan_off_epoch = None
        self._heater_off_logged = True
        self.logs.app("히트건 끔 · %s · 송풍 · 열선 끔" % why, "warn")

    def heater_element(self, on: bool, by: str = BY_MANUAL):
        """송풍이 켜진 동안 열선만 켜고 끈다(측정의 가열 속도 제어 · 수동 [열선 끄기 · 켜기]). 송풍이 꺼져 있으면 열선을 켜지 않는다."""
        if on:
            self._need_heatgun()
        self._need_stage()
        fan = self._roles()[0]
        with self._heater_lock:
            if not on:
                self._element_switch(False, by, None, prio=1)
                return self._heater_reply()
            if self._heater_starting:
                raise Rejected("히트건 켜는 중")
            if not self._relay_is_on(fan):
                raise Rejected("송풍 꺼짐 · 히트건 [켜기] 필요")
            self._check_element_on(by)
            self._element_switch(True, by, self.safety.generation)
        return self._heater_reply()

    def heater_off(self, by: str = BY_MANUAL, why: Optional[str] = None):
        """히트건 끄기: 열선 끔 → 열선을 끈 때부터 heater_fan_after_s 뒤 송풍 끔(감시 check_heater 가 끈다).
        그 시간이 이미 지났으면(냉각 중 송풍을 켜 둔 뒤) 송풍도 바로 끈다. 이미 꺼져 있으면 아무 일도 없다."""
        self._need_stage()
        fan, el = self._roles()[:2]
        with self._heater_lock:
            was = self._heater_on()
            mark = was and not self._heater_off_logged
            if mark:
                self._heater_off_logged = True                      # 릴레이를 끄기 전에 정한다 - _heater_sync 가 "릴레이 꺼짐 감지" 를 먼저 남기지 않게(까닭은 아래 한 줄)
            if self.stage.relays[el - 1] is not False:
                self._element_switch(False, by, None, prio=1)
            note = ""
            if self.stage.relays[fan - 1] is not False:
                after = float(self.cfg["heater_fan_after_s"])
                t_el = self._element_off_t if self._element_off_t is not None else self.clock()
                due = t_el + after
                if self.clock() >= due:
                    self._switch(fan, False, None, prio=1)
                    self._fan_off_at = self._fan_off_epoch = None
                    note = "송풍 끔"
                elif self._fan_off_at is None:
                    self._set_fan_off(due)
                    note = "송풍 %.0f초 뒤 끔" % (due - self.clock())
            if mark:
                self.logs.app("히트건 끔 · %s%s" % (why or by, " · " + note if note else ""))
            self._publish_heater()
        return self._heater_reply()

    def _set_fan_off(self, due):
        self._fan_off_at = due
        self._fan_off_epoch = time.time() + max(0.0, due - self.clock())

    def heater_fan_pending(self) -> bool:
        """송풍을 늦게 끄려고 기다리는 중(열선은 꺼져 있다)."""
        return self._fan_off_at is not None

    def heater_off_state(self):
        """(켜짐, 꺼짐 예약 중, 꺼질 때까지 남은 초) - _heater_lock 안에서 한 번에 읽는다.
        감시(_fan_off_due)는 같은 잠금 안에서 예약을 지우고 송풍을 끈다 - 따로 읽으면 "켜짐" 을 읽은 직후 예약이 지워져 "켜짐 · 예약 없음"(끄기 실패)으로 잘못 본다."""
        with self._heater_lock:
            due = self._fan_off_at
            return self._heater_on(), due is not None, (0.0 if due is None else max(0.0, due - self.clock()))

    # ------------------------------------------------------------------
    # TEC(heat_source = tec): GPIB 전원 장치(TecPsu) + 극성 전환(TecPolarity - LINX 보드 · Mega 릴레이 · 고정) + 차단 릴레이(tec_cut_relay · 선택).
    # 켜고 끄는 순서 · 극성 · 안전은 여기 한 곳(히트건과 같은 _heater_lock · 같은 Safety · 같은 켠 주체 규칙). 수동 버튼 · 측정 · 온도 시험(TecHeater)이 모두 이 함수를 지난다.
    #   켜기: 극성 가열 → 차단 릴레이 켬 → 0 V → 출력 켬.  출력 % 는 부호 있음(+ 가열 · − 냉각) · 전압 = |%| ÷ 100 × tec_max_volt(전원 장치 쪽에서도 자름).
    #   극성은 언제나 0 V 에서만: 0 V → tec_flip_wait_s → 극성 → tec_flip_wait_s → 새 전압. 반대 극성은 |%| ≥ tec_flip_pct 이고 마지막 전환에서
    #   tec_flip_min_s 가 지났을 때만(그 전에는 0 V) · 단계 시작의 명시 전환(tec_set_polarity)은 최소 간격을 보지 않는다.
    #   끄기(정상 끝): tec_off_ramp_v_s 로 0 V 까지 → 출력 끔 → 차단 릴레이 끔 → 극성 가열.  차단 · 비상정지 · 오류 · 종료 · 통신 끊김은 바로(tec_off_urgent - 잠금 없이).
    #   안전 판정은 가열 출력(+)을 "열선 켜짐" 으로 본다(차단 온도 tec_max_c · 온도 못 읽음 · 연속 최대 시간). 냉각 출력은 식히는 쪽이라 막지 않는다.
    #   TEC 는 X · Y 이동을 막지 않는다(판 아래 장치 - 헤드와 상관없음).
    # ------------------------------------------------------------------
    TEC_RAMP_STEP_S = 0.5                                           # 끄기 내림 한 걸음

    def tec_mode(self) -> bool:
        return config_mod.is_tec(self.cfg)

    def tec_out(self) -> bool:
        return bool(self._tec["out"])

    def tec_pct(self) -> float:
        return float(self._tec["pct"])

    def tec_can_cool(self) -> bool:
        return bool(self.cfg["tec_cool_use"]) and self.tec_pol.can_cool()

    def _need_tec(self):
        if not self.tec_mode():
            raise Rejected("가열 장치 히트건")

    def _need_heatgun(self):
        if self.tec_mode():
            raise Rejected("가열 장치 TEC")

    def _need_psu(self):
        dev = self.tec_psu
        if dev is None or not dev.is_open:
            raise Rejected("전원 장치 연결 안 됨")
        return dev

    def _tec_relay(self, n, on):
        """극성 릴레이(TecPolarity relay 방식): 켜기는 비상정지 잠금이면 거절 · 끄기는 언제나."""
        self._need_stage()
        if on:
            why = self.safety.reject_relay_on()
            if why:
                raise Rejected(why)
        self._switch(n, on, self.safety.generation if on else None, prio=1)

    def tec_problem(self):
        """TEC 를 켤 수 없는 까닭(측정 · 온도 시험 시작 조건 · 수동 [켜기]) · 되면 None."""
        if self.tec_psu is None or not self.tec_psu.is_open:
            return "전원 장치 연결 안 됨"
        why = self.tec_pol.ready()
        if why:
            return why
        cut = int(self.cfg["tec_cut_relay"])
        if (cut or self.tec_pol.mode == "relay") and not self.stage.connected:
            return "스테이지 연결 필요 · TEC 릴레이"
        return None

    # ---- 연결 ----
    def connect_tec_psu(self, addr: Optional[str] = None):
        self._need_tec()
        addr = (addr or self.cfg["tec_psu_addr"]).strip()
        if not addr:
            raise Rejected("전원 장치 주소 선택 필요")
        if meters.visa_kind(addr) == "시리얼":
            raise Rejected("시리얼 포트는 전원 장치로 사용 불가")
        self._close_psu("다시 연결")
        self.state.set_device("psu", "연결 중", "", addr)
        dev = TecPsu(addr, self.cfg)
        try:
            dev.open()                                              # 이름 조회 → 시작 명령 → 0 V → 출력 끔 → 전류 한도
        except meters.VisaUnavailable as e:
            self.state.set_device("psu", "오류", "드라이버 없음", addr)
            raise Rejected(str(e))
        except meters.VisaError as e:
            self.state.set_device("psu", "오류", str(e), addr)
            self.logs.app("전원 장치 연결 실패 · %s" % e, "warn")
            raise Rejected(str(e))
        with self._heater_lock:
            self.tec_psu = dev
            self._tec.update(out=False, pct=0.0, volt=0.0, v=None, i=None, t=None)
            self._tec_pol_home("전원 장치 연결")
        self.state.set_device("psu", "연결", "", addr, dev.idn)
        self.state.clear_alarm("tec_io")
        self._remember(tec_psu_addr=addr)
        self.logs.app("전원 장치 연결 · %s · %s" % (addr, dev.idn))
        self._publish_heater()
        return {"addr": addr, "idn": dev.idn}

    def disconnect_tec_psu(self):
        self._close_psu("연결 끊기")
        self.state.set_device("psu", "끊김", "", "")
        self._publish_heater()
        return {}

    def _close_psu(self, why):
        dev = self.tec_psu
        if dev is None:
            return
        if self._tec["out"]:
            self.tec_off_urgent("전원 장치 " + why)
        else:
            try:
                dev.off_urgent(1.0)                                 # 꺼져 있어도 0 V · 출력 끔을 한 번 더(앞판에서 켰을 수 있다)
            except meters.VisaError:
                pass
        self.tec_psu = None
        dev.close()

    def connect_tec_pol(self, port: Optional[str] = None):
        """극성 보드(LINX · 옛 Uno) 연결. 사용 안 할 포트(blocked_ports)여도 연다 - 그 목록은 스테이지용이다(기본 COM4 = 이 보드)."""
        self._need_tec()
        if self.cfg["tec_polarity_mode"] != "linx":
            raise Rejected("극성 전환 방식 LINX 아님")
        port = (port or self.cfg["tec_linx_port"]).strip()
        if not port:
            raise Rejected("극성 보드 포트 선택 필요")
        if self.stage.connected and port.upper() == str(self.stage.port_name or "").upper():
            raise Rejected("%s 스테이지 포트 · 다른 포트 선택 필요" % port)
        self._close_pol("다시 연결")
        self.state.set_device("tecpol", "연결 중", "", port)
        board = linx_mod.LinxBoard(port, opener=self.open_linx, sleep=self.sleep, clock=self.clock, log=self.logs.serial)
        try:
            board.open()                                            # 재시작 대기 → 입력 비우기 → Sync
        except linx_mod.LinxError as e:
            self.state.set_device("tecpol", "오류", str(e), port)
            self.logs.app("극성 보드 연결 실패 · %s · %s" % (port, e), "warn")
            raise Rejected("극성 보드 %s" % e if not str(e).startswith("극성 보드") else str(e))
        except Exception as e:                                      # noqa: BLE001 - 포트 열기 실패(pyserial)
            why = stage_mod.port_open_text(port, e)
            self.state.set_device("tecpol", "오류", why, port)
            self.logs.app("극성 보드 연결 실패 · %s · %s: %s" % (port, type(e).__name__, e), "warn")
            raise Rejected(why)
        with self._heater_lock:
            self.tec_board = board
            self.tec_pol.cur = None                                 # 열면 보드가 재시작해 핀이 LOW 다(극성 모름) → 가열로 맞춘다
            self._tec_pol_home("극성 보드 연결")
        self.state.set_device("tecpol", "연결", "", port, "LINX · %d번 핀" % int(self.cfg["tec_linx_pin"]))
        self.state.clear_alarm("tec_io")
        self._remember(tec_linx_port=port)
        self.logs.app("극성 보드 연결 · %s · LINX · %d번 핀" % (port, int(self.cfg["tec_linx_pin"])))
        self._publish_heater()
        return {"port": port}

    def disconnect_tec_pol(self):
        self._close_pol("연결 끊기")
        self.state.set_device("tecpol", "끊김", "", "")
        self._publish_heater()
        return {}

    def _close_pol(self, why):
        b = self.tec_board
        if b is None:
            return
        if self._tec["out"]:
            self.tec_off_urgent("극성 보드 " + why)                  # 극성을 못 바꾸게 되기 전에 끈다
        self.tec_board = None
        if self.tec_pol.mode == "linx":
            self.tec_pol.cur = None
        b.close()

    def _tec_pol_home(self, why):
        """출력이 꺼진 때 극성을 가열로(쓸 수 있을 때만 · 실패는 로그 - 켜기가 다시 맞춘다). _heater_lock 안에서."""
        if self._tec["out"] or self.tec_pol.ready() or self.safety.locked:
            return
        try:
            self.tec_pol.set(linx_mod.HEAT)
        except (linx_mod.LinxError, Rejected) as e:
            self.logs.app("TEC 극성 가열 맞춤 실패 · %s · %s" % (why, e), "warn")

    # ---- 켜기 · 출력 · 극성 · 끄기 ----
    def _tec_fail(self, e, what):
        """전원 장치 · 극성 보드 통신 오류: 경보 · 바로 끄기 시도 → TecError(측정 · 온도 시험은 장비 오류로 멈춘다)."""
        text = "TEC 전원 장치 오류 · %s" % str(e)[:40] if isinstance(e, meters.VisaError) else "TEC %s" % str(e)[:50]
        self.state.alarm("tec_io", text, ALARM, dismiss=True)
        self.logs.app("TEC %s 실패 · %s" % (what, e), "error")
        self.tec_off_urgent("오류")
        raise TecError(text)

    def tec_on(self, by: str = BY_MANUAL):
        """출력 켜기: 극성 가열 → 차단 릴레이 켬 → 0 V → 출력 켬. 이미 켜져 있으면 그대로."""
        self._need_tec()
        with self._heater_lock:
            if self._tec["out"]:
                return self._heater_reply()
            why = self.safety.reject_relay_on() or self.tec_problem()
            if why:
                raise Rejected(why)
            dev = self.tec_psu
            g = self.safety.generation
            cut = int(self.cfg["tec_cut_relay"])
            try:
                if self.tec_pol.cur != linx_mod.HEAT:
                    self.tec_pol.set(linx_mod.HEAT)                 # 출력이 꺼져 있다 = 0 V
                if cut:
                    self._switch(cut, True, g)
                if not self.safety.gen_ok(g):
                    raise Rejected(self._cancel_text())
                dev.set_volt(0.0)
                dev.output(True)
            except meters.VisaError as e:
                self._tec_fail(e, "켜기")
            except linx_mod.LinxError as e:
                self._tec_fail(e, "켜기")
            except Rejected:
                self.tec_off_urgent("켜기 실패")
                raise
            self._tec.update(out=True, pct=0.0, volt=0.0, by=by)
            self.safety.heater_by = by
            self.state.set("heater_on_since", time.time())
            self.state.clear_alarm("tec_io")
            self.logs.app("TEC 켬 · %s · 가열 극성 0 V" % by)
            self._publish_heater()
        return self._heater_reply()

    def _tec_flip(self, dev, want, g):
        """극성 전환(_heater_lock 안 · 출력 켜짐): 0 V → 대기 → 극성 → 대기. 세대가 바뀌면(비상정지 · 정지) 거기서 멈춘다."""
        old = self.tec_pol.cur
        wait = float(self.cfg["tec_flip_wait_s"])
        dev.set_volt(0.0)
        self._tec.update(pct=0.0, volt=0.0)
        self._tec_safety(0.0)
        self.sleep(wait)
        if not self.safety.gen_ok(g) or not self._tec["out"]:
            raise Rejected(self._cancel_text())
        self.tec_pol.set(want)
        self.sleep(wait)
        if not self.safety.gen_ok(g) or not self._tec["out"]:
            raise Rejected(self._cancel_text())
        self._tec_flip_t = self.clock()
        self.logs.app("TEC 극성 · %s → %s" % (linx_mod.POL_NAME.get(old, "모름"), linx_mod.POL_NAME[want]))

    def tec_power(self, pct, by: str = BY_MANUAL):
        """출력 %(부호 있음 · + 가열 · − 냉각). 가열은 heater_max_pct · 냉각은 tec_cool_max_pct 로 자르고, 냉각을 쓰지 않으면(tec_cool_use 끔 · 극성 고정) − 는 0.
        반대 극성은 |%| ≥ tec_flip_pct 이고 마지막 전환에서 tec_flip_min_s 가 지났을 때만 바꾼다 - 아니면 0 V. 출력이 꺼져 있으면 0 만 받는다."""
        self._need_tec()
        p = round(float(pct), 1)
        if p > 0:
            p = min(p, float(self.cfg["heater_max_pct"]))
        elif p < 0:
            p = max(p, -float(self.cfg["tec_cool_max_pct"])) if self.tec_can_cool() else 0.0
        with self._heater_lock:
            if not self._tec["out"]:
                if p == 0:
                    return self._heater_reply()
                raise Rejected("TEC 출력 꺼짐 · [켜기] 필요")
            dev = self._need_psu()
            g = self.safety.generation
            want = linx_mod.HEAT if p > 0 else linx_mod.COOL if p < 0 else None
            try:
                if want is not None and want != self.tec_pol.cur:
                    ft = self._tec_flip_t
                    if abs(p) < float(self.cfg["tec_flip_pct"]) or (ft is not None and self.clock() - ft < float(self.cfg["tec_flip_min_s"])):
                        p = 0.0                                     # 문턱 · 최소 간격 전: 지금 극성에서 0 V
                    else:
                        self._tec_flip(dev, want, g)
                if p > 0 and self.safety.element_on_t is None:
                    self._check_element_on(by)
                if p != 0 and not self.safety.gen_ok(g):
                    raise Rejected(self._cancel_text())
                v = abs(p) / 100.0 * float(self.cfg["tec_max_volt"])
                if abs(v - dev.v_set) > 1e-6 or p == 0:
                    v = dev.set_volt(v)
                else:
                    v = dev.v_set
            except meters.VisaError as e:
                self._tec_fail(e, "출력")
            except linx_mod.LinxError as e:
                self._tec_fail(e, "극성 전환")
            if not self._tec["out"]:                                # 그 사이 바로 끄기(차단 · 비상정지)가 껐다
                raise Rejected("TEC 꺼짐 · %s" % (self.heater_trip or "바로 끄기"))
            self._tec.update(pct=p, volt=v, by=by)
            self._tec_safety(p, by)
            self._publish_heater()
        return self._heater_reply()

    def tec_set_polarity(self, which, by: str = BY_MANUAL):
        """단계 시작의 명시 전환(최소 간격을 보지 않는다 · 0 V 에서만). 출력이 꺼져 있으면 극성만 맞춘다."""
        self._need_tec()
        if which == linx_mod.COOL and not self.tec_can_cool():
            return self._heater_reply()
        with self._heater_lock:
            if self.tec_pol.cur == which:
                return self._heater_reply()
            try:
                if self._tec["out"]:
                    self._tec_flip(self._need_psu(), which, self.safety.generation)
                else:
                    self.tec_pol.set(which)
            except meters.VisaError as e:
                self._tec_fail(e, "극성 전환")
            except linx_mod.LinxError as e:
                self._tec_fail(e, "극성 전환")
            self._publish_heater()
        return self._heater_reply()

    def _tec_safety(self, p, by=None):
        """출력 % → 안전 감시: 가열(+)이면 "열선 켜짐"(차단 온도 · 온도 못 읽음 · 연속 최대 시간) · 0 이나 냉각이면 꺼짐."""
        s = self.safety
        if p > 0:
            if s.element_on_t is None:
                s.element_turned_on(by or self._tec.get("by") or BY_RUN)
            s.element_full(p >= int(self.cfg["heater_full_pct"]))
        elif s.element_on_t is not None:
            s.element_turned_off()

    def tec_off(self, by: str = BY_MANUAL, why: Optional[str] = None, ramp: bool = True):
        """정상 끄기: (ramp 이고 tec_off_ramp_v_s > 0 이면) 0 V 까지 내림 → 출력 끔 → 차단 릴레이 끔 → 극성 가열.
        내리는 동안 세대가 바뀌면(비상정지) 거기서 멈춘다(비상정지가 바로 끈다). 오류면 바로 끄기를 시도하고 경보."""
        self._need_tec()
        with self._heater_lock:
            dev = self.tec_psu
            if not self._tec["out"]:
                return self._heater_reply()
            g = self.safety.generation
            try:
                rate = float(self.cfg["tec_off_ramp_v_s"]) if ramp else 0.0
                if dev is not None and dev.is_open:
                    v = float(dev.v_set)
                    while rate > 0 and v > 0 and self.safety.gen_ok(g) and self._tec["out"]:
                        v = max(0.0, v - rate * self.TEC_RAMP_STEP_S)
                        dev.set_volt(v)
                        self._tec.update(volt=v, pct=(1 if self._tec["pct"] >= 0 else -1) * 100.0 * v / float(self.cfg["tec_max_volt"]))
                        self._publish_heater()
                        if v > 0:
                            self.sleep(self.TEC_RAMP_STEP_S)
                    if not self.safety.gen_ok(g) or not self._tec["out"]:
                        return self._heater_reply()                 # 비상정지 · 바로 끄기가 이미 껐다
                    dev.set_volt(0.0)
                    dev.output(False)
            except meters.VisaError as e:
                self.state.alarm("tec_io", "TEC 전원 장치 오류 · %s" % str(e)[:40], ALARM, dismiss=True)
                self.logs.app("TEC 끄기 실패 · %s · 바로 끄기 시도" % e, "error")
                self.tec_off_urgent("끄기 실패")
                return self._heater_reply()
            self._tec_after_off()
            self.logs.app("TEC 끔 · %s%s" % (why or by, " · 내림 %g V/s" % rate if rate > 0 else ""))
            self._publish_heater()
        return self._heater_reply()

    def _tec_after_off(self, relays=True):
        """출력이 꺼진 뒤: 상태 · 안전 감시를 꺼짐으로 · (relays) 차단 릴레이 끔 · 극성 가열."""
        self._tec.update(out=False, pct=0.0, volt=0.0)
        self.safety.heater_released()
        if not (self._heater_on() or self.heater_fan_pending()):
            self.state.set("heater_on_since", None)
        if not relays:
            return
        cut = int(self.cfg["tec_cut_relay"])
        if cut and self.stage.connected and self.stage.relays[cut - 1] is not False:
            try:
                self._switch(cut, False, None, prio=0)
            except Rejected as e:
                self.state.alarm("tec_off_fail", "TEC 차단 릴레이 끄기 실패 · 전원 장치에서 직접 차단 필요", ALARM)
                self.logs.app("TEC 차단 릴레이 끄기 실패 · %s" % e, "error")
        self._tec_pol_home("끈 뒤")

    def tec_off_urgent(self, why: str, cut: bool = True):
        """바로 끄기(차단 · 비상정지 · 오류 · 종료 · 통신 끊김 · [즉시 끄기]): 잠금을 기다리지 않고 0 V · 출력 끔(짧은 시간 한도).
        cut = 차단 릴레이도 끈다(비상정지 · 통신 끊김은 보드가 r all 0 · 통신 감시로 끈다 - False). 실패하면 경보(할 일 - 전원 장치에서 직접 차단)."""
        dev = self.tec_psu
        was = self._tec["out"]
        ok = True
        if dev is not None and dev.is_open:
            try:
                dev.off_urgent(1.0)
            except meters.VisaError as e:
                ok = False
                self.state.alarm("tec_off_fail", "TEC 출력 끄기 실패 · 전원 장치에서 직접 차단 필요", ALARM)
                self.logs.app("TEC 바로 끄기 실패 · %s · %s" % (why, e), "error")
        self._tec.update(out=False, pct=0.0, volt=0.0)
        self.safety.heater_released()
        if not (self._heater_on() or self.heater_fan_pending()):
            self.state.set("heater_on_since", None)
        if cut:
            got = self._heater_lock.acquire(timeout=1.0)            # 릴레이 · 극성은 다른 TEC 순서와 섞이지 않게(못 얻으면 건너뜀 - 출력은 이미 끔)
            try:
                if got:
                    self._tec_after_off(relays=True)
            finally:
                if got:
                    self._heater_lock.release()
        if was:
            self.logs.app("TEC 끔 · %s · 바로%s" % (why, "" if ok else " · 끄기 실패"), "warn" if ok else "error")
        self._publish_heater()
        return ok

    def _tec_trip(self, cause: str, text: str):
        """안전 규칙이 TEC 를 끈다(바로). 경보 "TEC 차단 · 까닭"."""
        short = text.split(" · ")[0]
        self.heater_trip = "TEC 차단 · %s" % short
        self.heater_trips += 1
        self.state.alarm("heater", self.heater_trip, ALARM, dismiss=True)
        self.safety.element_turned_off()                            # 같은 판정을 되풀이하지 않게(끄기 결과와 상관없이)
        self.tec_off_urgent("%s (켠 주체 %s)" % (cause, self.safety.heater_by or "?"))

    def manual_tec_on(self):
        return self.tec_on(BY_MANUAL)

    def manual_tec_off(self):
        return self.tec_off(BY_MANUAL)

    def manual_tec_off_now(self):
        """[즉시 끄기]: 언제나 된다(측정 · 순회 중에도). 출력이 꺼져 있어도 전원 장치에 0 V · 출력 끔을 한 번 더 보낸다."""
        self._need_tec()
        dev = self.tec_psu
        if dev is None or not dev.is_open:
            raise Rejected("전원 장치 연결 안 됨")
        self.tec_off_urgent("수동 즉시 끄기")
        return self._heater_reply()

    def manual_tec_power(self, pct):
        """수동 [적용](−100 ~ 100 % · 출력이 켜진 동안)."""
        try:
            p = float(pct)
        except (TypeError, ValueError):
            raise Rejected("출력 값 오류")
        if not -100.0 <= p <= 100.0:
            raise Rejected("출력은 −100 ~ 100 %")
        return self.tec_power(p, BY_MANUAL)

    def tec_read(self):
        """[읽기]: 전원 장치의 전압 · 전류(명령 틀이 비었거나 못 읽으면 —)."""
        self._need_tec()
        dev = self._need_psu()
        v, i = dev.read()
        self._tec.update(v=v, i=i, t=time.time())
        self._publish_heater()
        self.logs.app("수동 측정 · TEC 전압 %s · 전류 %s" % ("—" if v is None else "%.3f V" % v, "—" if i is None else "%.3f A" % i))
        return {"v": v, "i": i, "heater": dict(self.state.get("heater"))}

    def _tec_view(self):
        t = self._tec
        pol = self.tec_pol.cur
        return {"output": bool(t["out"]), "pct": round(float(t["pct"]), 1), "polarity": pol, "polarity_text": linx_mod.POL_NAME.get(pol, "모름"),
                "volt_set": round(float(t["volt"]), 3), "v_read": t["v"], "i_read": t["i"], "read_t": t["t"],
                "max_volt": float(self.cfg["tec_max_volt"]), "max_c": float(self.cfg["tec_max_c"]), "can_cool": self.tec_can_cool(),
                "mode": self.tec_pol.mode, "problem": self.tec_problem() or ""}

    # ------------------------------------------------------------------
    # 히트건 감시 · 온도
    # ------------------------------------------------------------------
    def feed_temperature(self, value: Optional[float], now: Optional[float] = None):
        """온도 한 값을 받았다(감시 스레드 · 시험). 값 없음(None)이면 시각을 갱신하지 않는다."""
        self.safety.note_temp(value, now)
        if value is not None:
            self.state.update("temp", value=round(float(value), 2), time=time.time())
        self.check_heater(now)
        self.heaterlog.feed(value)                                  # 히트건을 쓰는 동안은 어떤 일이든 파일로(app/heaterlog.py)

    def check_heater(self, now: Optional[float] = None):
        """안전 판단(열선) + 송풍 늦게 끄기. 감시 스레드(0.25 초마다) · 측정의 온도 읽기 · 시험이 부른다."""
        trip = self.safety.heater_trip(now)
        if trip:
            if self.tec_mode():
                self._tec_trip(*trip)
            else:
                self._heater_trip_off(*trip)
        if self._boot_until is not None and self.clock() >= self._boot_until:
            self._boot_done()
        due = self._fan_off_at
        if due is not None and (self.clock() if now is None else now) >= due:
            self._fan_off_due(now)

    def _fan_off_due(self, now=None):
        """열선을 끈 뒤 heater_fan_after_s 가 지났다: 송풍을 끈다(그 사이 열선이 다시 켜졌으면 송풍은 그대로)."""
        fan, el = self._roles()[:2]
        with self._heater_lock:
            due = self._fan_off_at
            if due is None or (self.clock() if now is None else now) < due:
                return
            self._fan_off_at = self._fan_off_epoch = None
            if self._relay_is_on(el) or not self.stage.connected:
                self._publish_heater()
                return
            try:
                self._switch(fan, False, None, prio=0)
                self.logs.app("송풍 끔 · 열선 끈 뒤 %g초" % float(self.cfg["heater_fan_after_s"]))
            except Rejected as e:
                self.state.alarm("heater_off_fail", "히트건 끄기 실패 · 전원 직접 차단 필요", ALARM)
                self.logs.app("송풍 끄기 실패 · %s" % e, "error")
            self._publish_heater()

    def _heater_trip_off(self, cause: str, text: str):
        """안전 규칙이 열선을 끈다(열선만 바로 · 송풍은 heater_fan_after_s 뒤). cause = 차단 온도 · 온도 못 읽음 · 최대 켜짐 시간(로그), text = 경보 문구."""
        self.heater_trip = text
        self.heater_trips += 1
        self.state.alarm("heater", text, ALARM, dismiss=True)
        why = "%s (켠 주체 %s)" % (cause, self.safety.heater_by or "?")
        with self._heater_lock:
            try:
                if self.stage.connected:
                    self._element_switch(False, None, None, prio=0)
            except Rejected as e:
                self.state.alarm("heater_off_fail", "히트건 끄기 실패 · 전원 직접 차단 필요", ALARM)
                self.logs.app("열선 끄기 실패 · %s" % e, "error")
            finally:
                self.safety.element_turned_off()                    # 못 껐어도 같은 판정을 0.25 초마다 되풀이하지 않는다(경보가 할 일을 알린다)
            note = ""
            if self.stage.connected and self.stage.relays[self._roles()[0] - 1] is not False and self._fan_off_at is None:
                t_el = self._element_off_t if self._element_off_t is not None else self.clock()
                self._set_fan_off(t_el + float(self.cfg["heater_fan_after_s"]))
                note = " · 송풍 %g초 뒤 끔" % float(self.cfg["heater_fan_after_s"])
            self._heater_off_logged = True
            self.logs.app("히트건 끔 · %s · 열선 끔%s" % (why, note), "error")
            self._publish_heater()

    def read_temp(self):
        dev = self.k2110
        if dev is None or not dev.is_open:
            raise Rejected("온도계 연결 안 됨")
        try:
            v = dev.read_temp()
        except meters.VisaError as e:
            self.state.set_device("k2110", "오류", str(e), dev.addr)
            raise Rejected(str(e))
        self.feed_temperature(v)
        self.logs.app("수동 측정 · 온도 %s" % ("값 없음" if v is None else "%.1f °C" % v))
        return {"temp": v, "note": "" if v is not None else "값 없음 · 열전대 확인 필요"}

    def read_resistance(self):
        """[1회 측정]. 다른 쪽(접촉 탐색 · 자동 측정 …)이 K2450 을 쓰고 있으면 거절한다."""
        dev = self._need_k2450()
        self._no_run("저항 측정")                                   # 측정이 K2450 을 쓰는 중이다(설정을 바꾸면 안 된다)
        with self._use_k2450(USE_ONCE):
            r = self._measure_r(dev)
        self.logs.app("수동 측정 · 저항 %s · %.2f V · %s · 전류 %s · 실제 %s%s%s · %s" % (
            contact_mod.ohm_text(r.get("ohm")), float(r.get("volt") or self.cfg["meter_volt"]), "4단자" if r.get("four_wire") else "2단자",
            _amp(r.get("current")), _volt(r.get("volt_meas")), " · 설정 전압 못 맞춤" if r.get("volt_bad") else "",
            " · 과전압 보호 걸림" if r.get("ovp") else "", self._pos_text()), "warn" if r.get("volt_bad") or r.get("ovp") else "info")
        return r

    def read_pair(self):
        """수동 [2·4단자 비교]: 지금 조건으로 4단자 → 2단자를 이어서 잰다(1회 측정과 같은 거절 규칙 · K2450 사용권 "1회 측정").
        반환 r4 · r2 · ratio · i4 · i2 · v4 · v2 · ovp · force_v(= i4 × r2 - 4단자 때 FORCE 쪽에 걸렸을 전압) · ok(contact.four_ok)."""
        dev = self._need_k2450()
        self._no_run("저항 측정")
        c = dict(self.cfg.values)
        with self._use_k2450(USE_ONCE):
            r4 = self._measure_r(dev, dict(c, meter_four_wire=True))
            r2 = self._measure_r(dev, dict(c, meter_four_wire=False))
        out = self._pair(r4, r2)
        warn = not out["ok"] or out["ovp"]
        self.logs.app("수동 측정 · 2·4단자 비교 · 4단자 %s(%s · 실제 %s) · 2단자 %s(%s) · 비율 %s · FORCE 쪽 약 %s%s%s · %s" % (
            contact_mod.ohm_text(out["r4"]), _amp(out["i4"]), _volt(out["v4"]), contact_mod.ohm_text(out["r2"]), _amp(out["i2"]),
            "—" if out["ratio"] is None else "%.1f %%" % (out["ratio"] * 100.0), _volt(out["force_v"], "%.2g"),
            "" if out["ok"] else " · 4단자 값 이상 · 감지 핀(SENSE) 접촉 확인", " · 과전압 보호 걸림" if out["ovp"] else "", self._pos_text()),
            "warn" if warn else "info")
        return out

    def _pair(self, r4, r2):
        """4단자 · 2단자 결과 둘 → 비교 dict(r4 · r2 · ratio · i4 · i2 · v4 · v2 · ovp · force_v · ok)."""
        a, b = r4.get("ohm"), r2.get("ohm")
        ratio = (a / b) if (a is not None and b) else None
        ovp = bool(r4.get("ovp"))
        force = abs(r4["current"]) * b if (r4.get("current") is not None and b is not None) else None
        return {"r4": a, "r2": b, "ratio": ratio, "i4": r4.get("current"), "i2": r2.get("current"), "v4": r4.get("volt_meas"), "v2": r2.get("volt_meas"),
                "ovp": ovp, "force_v": force, "ok": contact_mod.four_ok(a, b, ovp, float(self.cfg["contact_four_min_ratio"]))}

    def _measure_r(self, dev, meter=None):
        """저항 한 번(설정 → 출력 켜기 → 읽기 → 출력 끄기)을 재서 화면 상태에 올린다. 사용권을 가진 쪽만 부른다. meter = 측정 조건(없으면 지금 설정)."""
        c = meter or self.cfg.values                                # dict 하나로(예전 측정 조건에 없는 키는 기본값 - meter_relimit · meter_ovp · meter_volt_tol)
        try:
            r = dev.measure_once(c["meter_volt"], c["meter_ilim_a"], c["meter_four_wire"], c["meter_nplc"], c["meter_avg_count"],
                                 relimit=c.get("meter_relimit", True), ovp=c.get("meter_ovp", True))
        except meters.VisaError as e:
            self.state.set_device("k2450", "오류", str(e), dev.addr)
            raise Rejected(str(e))
        r["volt_bad"] = meters.volt_bad(r.get("volt_meas"), r["volt"], c.get("meter_volt_tol", 0.05), r.get("tripped"))
        self.state.update("resistance", ohm=r["ohm"], current=r["current"], volt=r["volt"], four_wire=r["four_wire"], time=time.time(),
                          volt_meas=r.get("volt_meas"), volt_bad=r["volt_bad"])
        return r

    # ------------------------------------------------------------------
    # K2450 사용권: 한 번에 한 기능만
    # ------------------------------------------------------------------
    def _k2450_acquire(self, who, stop_monitor=False):
        """K2450 사용권을 얻는다. 쓰는 쪽은 접촉 탐색 · 1회 측정 · 연속 측정 · 자동 측정 · 직접 명령 중 하나(USE_*)이고, 여러 번 읽는 작업 전체를 감싼다
        (장비 객체의 lock 은 명령 한 줄 · 읽기 한 번만 지킨다 - 그 사이에 다른 기능이 끼어 설정을 바꾸는 것은 못 막는다).
        다른 쪽이 쓰고 있으면 "저항계 사용 중 · <누가>" 로 거절한다. 연속 측정만은 한 회차가 짧으므로 끝나기를 기다렸다가 얻는다.
        stop_monitor = 연속 측정을 먼저 끈다(접촉 · 측정 시작)."""
        with self._k2450_cv:
            t_end = time.monotonic() + 2.0 * meters.VISA_TIMEOUT_MS / 1000.0     # 연속 측정의 한 회차(읽기 한 번)가 끝나기를 기다리는 한도
            while self._k2450_user == USE_MONITOR and time.monotonic() < t_end:
                self._k2450_cv.wait(0.05)
            if self._k2450_user is not None:
                raise Rejected("저항계 사용 중 · %s" % self._k2450_user)
            self._k2450_user = who
        if stop_monitor and self._monitor_on:                       # 사용권을 얻은 뒤에 끈다(거절됐는데 연속 측정만 꺼지는 일이 없게). 그 사이 루프는 사용권을 못 얻어 건너뛴다
            self._monitor_stop("%s 시작" % who)
            self.logs.app("연속 측정 끔 · %s 시작" % who)

    def _k2450_try(self, who) -> bool:
        """기다리지 않고 사용권을 얻어 본다(연속 측정 루프용). 다른 쪽이 쓰고 있으면 False."""
        with self._k2450_cv:
            if self._k2450_user is not None:
                return False
            self._k2450_user = who
            return True

    def _k2450_release(self, who):
        with self._k2450_cv:
            if self._k2450_user == who:
                self._k2450_user = None
            self._k2450_cv.notify_all()

    def k2450_begin_run(self):
        """측정 시작 · 재개: 연속 측정을 끄고 K2450 사용권("자동 측정")을 얻는다. 다른 기능이 쓰는 중이면 거절한다."""
        self._k2450_acquire(USE_RUN, stop_monitor=True)

    def k2450_end_run(self):
        self._k2450_release(USE_RUN)

    @contextmanager
    def _use_k2450(self, who, stop_monitor=False):
        self._k2450_acquire(who, stop_monitor)
        try:
            yield
        finally:
            self._k2450_release(who)

    # ------------------------------------------------------------------
    # 측정 중 막기 · 경보 지우기
    # ------------------------------------------------------------------
    def run_active(self) -> bool:
        r = self.runner
        return bool(r is not None and r.active)

    def contact_busy(self) -> bool:
        """접촉 탐색이 K2450 을 쓰는 중."""
        with self._k2450_cv:
            return self._k2450_user == USE_CONTACT

    def _no_run(self, what: str):
        """측정 중에는 손으로 하는 이동 · 릴레이 · 측정을 막는다(비상정지와 읽기만 된다)."""
        if self.run_active():
            raise Rejected("측정 중 실행 불가")

    def result_open_folder(self, id: str):
        from app import results
        return results.open_folder(self.cfg.data_path(), id)

    def result_nas_copy(self, id: str):
        from app import results
        return results.nas_copy(self.cfg.data_path(), id)

    def alarm_clear(self, code: str):
        """[지우기] 를 누를 수 있는 알림(dismiss)만 지운다. 비상정지 · 장비 끊김 같은 경보는 원인이 풀려야 없어진다."""
        for a in self.state.get("alarms"):
            if a["code"] == code and a.get("dismiss"):
                self.state.clear_alarm(code)
                return {}
        raise Rejected("원인 해결 후 해제됨")

    # ------------------------------------------------------------------
    # 접촉: 고정 높이(기본 · contact_fixed) / 전기 탐색(선택 · app/contact.py - v2 방식)
    # ------------------------------------------------------------------
    def _need_k2450(self):
        dev = self.k2450
        if dev is None or not dev.is_open:
            raise Rejected("저항계 연결 안 됨")
        return dev

    def _k2450_off(self, dev):
        """K2450 출력 끄기(두 번까지). 못 끄면 경보 - 장비에서 직접 꺼야 한다."""
        for _ in range(2):
            try:
                dev.output_off_urgent(1.0)
                self.state.clear_alarm("k2450_off")
                return True
            except Exception as e:                                  # noqa: BLE001
                err = e
                time.sleep(0.2)
        self.state.alarm("k2450_off", "K2450 출력 끄기 실패 · 장비에서 직접 차단 필요", ALARM)
        self.logs.app("K2450 출력 끄기 실패 · %s" % err, "error")
        return False

    def contact_descend(self, mode: str, z_ref, g, lock: bool = True):
        """전기로 접촉을 확인하며 핀을 내린다("전기 탐색"). mode "height"(z_ref = 저장한 접촉 높이) · "search"(z_ref = 지금 Z).
        반환 {first_z, final_z, r2, r4}. 실패는 ContactFail(핀을 맨 위로 올리고 출력을 끈 뒤). 비상정지면 Rejected(핀은 그대로, 출력만 끔).
        부르는 쪽이 K2450 사용권을 갖고 있어야 한다(contact_find = "접촉 탐색" · 측정 작업 = "자동 측정")."""
        dev = self._need_k2450()
        self._need_stage()
        if not self.stage.homed.get("z"):
            raise Rejected("Z 원점 필요 (초기 설정 2)")
        why = self.safety.reject_move(False, self._heater_on())
        if why:
            raise Rejected(why)
        p = contact_mod.params(self.cfg)
        one = 1.0 / PPMM
        z_start, floor = contact_mod.limits(mode, z_ref, p, self.cfg["z_max_mm"], one)
        pc = self.prep.contact

        def on_step(z, kind, ohm):
            names = {"open": "미접촉", "contact": "접촉", "short": "단락", "bad": "값 없음"}
            four = kind.startswith("4w:")
            k2 = kind.split(":")[1] if four else kind
            pc.update(z=round(z, 3), text=("4단자 " if four else "") + names.get(k2, k2) + (" %s" % _ohm(ohm) if ohm else ""))
            self.prep.publish()

        sense, st = contact_mod.make_sense(dev, p, mode, floor, one, on_step)
        pc.update(active=True, z=self._mm("z"), text="하강 중", result=None, fail="")
        self.prep.publish()
        fail = None
        try:
            with self._moving("접촉 탐색 중", {"x": self._mm("x"), "y": self._mm("y"), "z": round(floor, 3)}, lock=lock):
                try:
                    dev.configure_contact(p["volt"], p["ilim_a"], p["nplc"])
                    dev.output(True)
                except meters.VisaError as e:
                    raise contact_mod.ContactFail("저항계 설정 오류 · %s" % str(e)[:40], "inst")
                z_end = self._probe_down(g, z_start, floor, sense, st["max_down"])
            res = {"mode": mode, "first_z": round(st["first_z"], 4), "final_z": round(z_end, 4), "r2": st["r2"], "r4": st["r4"],
                   "x": self._mm("x"), "y": self._mm("y"), "t": time.time()}
            pc.update(result=res, text="샘플에 닿음")
            self.logs.app("접촉 찾기 · 첫 접촉 Z %.3f · 최종 Z %.3f · 2단자 %s · 4단자 %s" % (res["first_z"], res["final_z"], _ohm(res["r2"]), _ohm(res["r4"])))
            return res
        except contact_mod.ContactFail as e:
            fail = e
            pc.update(fail=contact_mod.FAIL_TEXT.get(e.code, str(e)), text=str(e))
            self.logs.app("접촉 찾기 실패 · %s" % e, "warn")
            raise
        finally:
            self._k2450_off(dev)                                    # 어떤 끝에서도 출력을 끈다
            if fail is not None and self.safety.gen_ok(g) and not self.safety.locked and self.stage.connected:
                try:                                                # 실패하면 핀을 맨 위로(비상정지면 움직이지 않는다)
                    with self._moving("핀 올리는 중", {"x": self._mm("x"), "y": self._mm("y"), "z": 0.0}, lock=lock):
                        self.stage.goto("z", 0, g)
                except Rejected as e2:
                    self.logs.app("접촉 찾기 실패 뒤 핀 올리기 실패 · %s" % e2, "error")
            pc["active"] = False
            self.prep.publish()

    @contextmanager
    def _approach(self, g, start_p):
        """핀을 start_p(펄스)까지 내린다: 마지막 approach_mm 는 핀 하강 속도(slow_speed_pps)로. with 블록 안은 그 느린 속도 그대로이고, 나올 때 속도를 되돌린다.
        핀이 이미 start_p 보다 낮으면 움직이지 않고 거절한다(올렸다 내리지 않는다)."""
        cur_p = self.stage.read_status(g)["pos"]["z"]
        if cur_p > start_p:
            raise Rejected("핀이 시작 높이 Z %.2f mm 보다 낮음 · 핀 상승 필요" % (start_p / PPMM))
        pre_p = max(cur_p, start_p - stage_mod.mm_to_pulse(self.cfg["approach_mm"]))
        if pre_p > cur_p:
            self.stage.goto("z", pre_p, g)
        normal = int(self.cfg["move_speed_pps"])
        try:
            self.stage.set_v(min(normal, int(self.cfg["slow_speed_pps"])), g)
            if start_p > pre_p:
                self.stage.goto("z", start_p, g)
            yield
        finally:
            if self.stage.connected:
                try:
                    self.stage.set_v(normal, None)                  # 속도를 되돌린다(비상정지 뒤에도 - 이동 명령이 아니다)
                except StageError as e:
                    self.logs.app("이동 속도 되돌리기 실패 · %s" % e, "warn")

    def _probe_down(self, g, z_start, floor, sense, max_down):
        """z_start 까지 내린 뒤(마지막 approach_mm 는 느리게) 멈출 때마다 sense(z) 가 정한 만큼 움직인다. 반환: 마지막 Z(mm).
        이동은 펄스 단위 절대 이동(gz)이라 간격이 흔들리지 않는다. 걸음마다 두 가지를 직접 확인한다(sense 가 이미 지키지만 한 번 더):
          · 아래로 가는 한 걸음이 지금 단계의 간격 max_down() 을 넘지 않는다 - 넘는 요청은 움직이지 않고 실패(ContactFail "step")
          · 한도(floor) 아래로는 절대 내리지 않는다"""
        floor_p = int(float(floor) * PPMM + 1e-6)
        start_p = stage_mod.mm_to_pulse(z_start)
        if not 0 < start_p <= floor_p:
            raise Rejected("접촉 탐색 범위 오류 · Z %.2f ~ %.2f mm" % (z_start, floor))
        with self._approach(g, start_p):
            zp = start_p
            while True:
                dz = sense(zp / PPMM)
                if not self.safety.gen_ok(g):                       # 재는 동안 비상정지 · 이동 정지가 왔으면 다음 걸음을 보내지 않는다
                    raise stage_mod.Discarded("정지로 취소됨")
                if dz is None:
                    return zp / PPMM
                dp = stage_mod.mm_to_pulse(dz)
                if dp == 0:
                    continue
                if dp > stage_mod.mm_to_pulse(max_down()):
                    raise contact_mod.ContactFail("하강 간격 초과 · %.3f mm 요청" % dz, "step")
                np_ = max(0, zp + dp)
                if np_ > floor_p:
                    raise contact_mod.ContactFail("미접촉 · Z %.2f mm" % (floor_p / PPMM), "none")
                self.stage.goto("z", np_, g)
                zp = np_

    def contact_fixed(self, z_mm, g, read: bool = True, meter=None, lock: bool = True, name: Optional[str] = None):
        """고정 높이 접촉(접촉 방식의 기본): Z 를 저장한 접촉 높이까지 정확히 내리고 끝낸다. 전기 판단으로 더 내리거나 실패시키지 않는다.
        read = 내린 뒤 K2450 으로 저항을 한 번 재서 기록만 한다(판정 없음 - 못 재도 실패로 만들지 않는다). meter = 그때 쓸 측정 조건.
        반환 {mode "fixed", z, ohm, current, tripped, four_wire, volt}. 부르는 쪽(측정 작업)이 K2450 사용권을 갖고 있어야 한다."""
        self._need_stage()
        if z_mm is None:
            raise Rejected("접촉 높이 필요 (초기 설정 6)")
        if not self.stage.homed.get("z"):
            raise Rejected("Z 원점 필요 (초기 설정 2)")
        why = self.safety.reject_move(False, self._heater_on()) or self.safety.reject_target("z", float(z_mm), True)
        if why:
            raise Rejected(why)
        target_p = stage_mod.mm_to_pulse(z_mm)
        with self._moving("접촉 높이로 하강 중", {"x": self._mm("x"), "y": self._mm("y"), "z": round(target_p / PPMM, 3)}, lock=lock):
            with self._approach(g, target_p):
                pass
        res = {"mode": "fixed", "z": round(target_p / PPMM, 4), "ohm": None, "current": None, "tripped": None, "four_wire": None, "volt": None,
               "volt_meas": None, "ovp": None}
        dev = self.k2450
        cm = meter or self.cfg.values
        pair = None
        if read and dev is not None and dev.is_open:
            try:
                r = self._measure_r(dev, meter)
                res.update(ohm=r["ohm"], current=r["current"], tripped=r["tripped"], four_wire=r["four_wire"], volt=r["volt"],
                           volt_meas=r.get("volt_meas"), ovp=r.get("ovp"))
                if r["four_wire"] and cm.get("contact_pair_read", True):     # 4단자 다음 2단자로 한 번 더(같은 조건 · four_wire 만 끔) - 감지 핀 접촉을 본다
                    try:
                        r2 = self._measure_r(dev, dict(cm, meter_four_wire=False))
                        pair = self._pair(r, r2)
                        res.update(r4=pair["r4"], r2=pair["r2"], ratio=pair["ratio"], i4=pair["i4"], i2=pair["i2"], v4=pair["v4"], v2=pair["v2"],
                                   four_ok=pair["ok"])
                    except Rejected as e:                           # 2단자 기록도 기록용 - 못 재도 접촉 단계를 실패로 만들지 않는다
                        self.logs.app("%s접촉 후 2단자 기록 실패 · %s" % ("샘플 %s · " % name if name else "", e), "warn")
            except Rejected as e:                                   # 기록용 읽기다 - 못 재도 접촉 단계를 실패로 만들지 않는다(장비가 고장이면 가열 단계가 멈춘다)
                self.logs.app("접촉 후 저항 기록 실패 · %s" % e, "warn")
        head = "%s접촉 · 고정 높이 Z %.3f" % ("샘플 %s · " % name if name else "", res["z"])
        if pair is not None:
            self.logs.app("%s · 4단자 %s(%s · 실제 %s) · 2단자 %s · 비율 %s%s" % (
                head, contact_mod.ohm_text(pair["r4"]), _amp(pair["i4"]), _volt(pair["v4"]), contact_mod.ohm_text(pair["r2"]),
                "—" if pair["ratio"] is None else "%.1f %%" % (pair["ratio"] * 100.0), " · 과전압 보호 걸림" if pair["ovp"] else ""))
            if not pair["ok"]:
                self.logs.app("%s4단자 값이 2단자의 %s · 감지 핀(SENSE) 접촉 · 배선 확인" % (
                    "샘플 %s · " % name if name else "", "—" if pair["ratio"] is None else "%.1f %%" % (pair["ratio"] * 100.0)), "warn")
        else:
            self.logs.app("%s%s" % (head, " · %s" % _ohm(res["ohm"]) if res["ohm"] else ""))
        return res

    def contact_lower(self):
        """수동 제어 탭 [접촉 높이로 내리기]: 지금 X · Y 에서 저장된 접촉 높이(contact_z_mm)까지 - 측정의 고정 높이 접촉과 같은 규칙 · 같은 한도
        (contact_fixed - 마지막 approach_mm 는 느린 속도). 저항은 재지 않는다."""
        self._no_run("접촉 높이로 내리기")
        g = self.safety.generation
        res = self.contact_fixed(self.cfg["contact_z_mm"], g, read=False)
        return {"z": res["z"], "pos": dict(self.state.get("pos"))}

    def contact_find(self):
        """초기 설정 6 · 수동 제어 탭 [접촉 탐색]: 지금 높이부터 탐색 간격씩 내리며 찾는다. 접촉 방식이 전기 탐색일 때만 쓴다.
        연속 측정을 먼저 끄고 K2450 사용권을 얻는다(탐색 도중 다른 기능이 K2450 설정을 바꾸면 "안 닿음" 으로 읽고 한도까지 내려간다)."""
        self._no_run("접촉 탐색")
        if self.cfg["contact_mode"] != "search":
            raise Rejected("접촉 방식 고정 높이 · 전기 탐색 선택 필요")
        self._need_k2450()
        g = self.safety.generation
        with self._use_k2450(USE_CONTACT, stop_monitor=True):
            try:
                res = self.contact_descend("search", self._mm("z") or 0.0, g)
            except contact_mod.ContactFail as e:
                raise Rejected("%s · 핀 상승 완료" % e)
        return {k: res[k] for k in ("first_z", "final_z", "r2", "r4")}

    def contact_save(self):
        """[높이 저장]: 마지막으로 찾은 첫 접촉 높이를 접촉 높이(contact_z_mm)로 저장한다(전기 탐색)."""
        self._no_run("접촉 높이 저장")
        res = self.prep.contact.get("result")
        if not res:
            raise Rejected("[접촉 탐색] 필요")
        self._remember(contact_z_mm=round(float(res["first_z"]), 3))
        self.calib.set_contact({"r2": res["r2"], "r4": res["r4"], "how": "접촉 탐색"})
        self.prep.publish()
        return {"contact_z_mm": self.cfg["contact_z_mm"]}

    def contact_save_here(self):
        """[현재 높이로 저장]: 지금 Z 를 접촉 높이(contact_z_mm)로 저장한다(how = "수동"). 핀을 손으로 조금씩 내려 샘플에 댄 뒤 누른다."""
        self._no_run("접촉 높이 저장")
        self._need_stage()
        if not self.stage.homed.get("z"):
            raise Rejected("Z 원점 필요 (초기 설정 2)")
        if self.stage.moving or self.state.get("move") is not None:
            raise Rejected("이동 중")
        try:
            z = self.stage.read_status(None)["pos"]["z"] / PPMM    # 화면 값이 아니라 지금 st 로 읽은 위치
        except StageError as e:
            raise Rejected("위치 읽기 실패 · %s" % e)
        if z <= 0:
            raise Rejected("핀이 맨 위 · 샘플에 닿는 높이로 내린 후 저장")
        self._remember(contact_z_mm=round(z, 3))
        self.calib.set_contact({"r2": None, "r4": None, "how": "수동"})
        self.prep.publish()
        self.logs.app("접촉 높이 저장 · 수동 · Z %.3f" % z)
        return {"contact_z_mm": self.cfg["contact_z_mm"]}

    def raw(self, target: str, line: str):
        """직접 명령. 스테이지는 허용 목록(읽기 전용 - STAGE_RAW_OK)만, 측정 장비는 조회(…?)만 보낸다. '!' 는 비상정지."""
        line = str(line).strip()
        if not line:
            raise Rejected("명령 입력 필요")
        if target == "stage":
            self._need_stage()
            tok = line.split()
            if tok[0] == "!":
                self.estop("직접 명령")
                return {"reply": "비상정지"}
            if len(tok) != 1 or tok[0].lower() not in STAGE_RAW_OK:
                raise Rejected(RAW_STAGE_NO)
            try:
                lines = self.stage.raw(tok[0].lower(), None)        # 읽기 전용이라 세대와 무관하다(비상정지 중에도 된다)
            except StageError as e:
                raise Rejected(str(e))
            return {"reply": "\n".join(lines)}
        if target in ("k2110", "k2450"):
            dev = getattr(self, target)
            if dev is None or not dev.is_open:
                raise Rejected("장비 연결 안 됨")
            if not meter_raw_ok(target, line):
                raise Rejected(RAW_METER_NO)
            try:
                if target == "k2450":                               # 접촉 탐색 · 측정이 쓰는 중에는 조회도 끼어들지 않는다
                    with self._use_k2450(USE_RAW):
                        return {"reply": dev.raw(line)}
                return {"reply": dev.raw(line)}
            except meters.VisaError as e:
                raise Rejected(str(e))
        if target == "psu":                                         # TEC 전원 장치: 조회(…?)만 - 전압 · 출력은 TEC 버튼으로
            dev = self.tec_psu
            if dev is None or not dev.is_open:
                raise Rejected("장비 연결 안 됨")
            if not meter_raw_ok(target, line):
                raise Rejected(RAW_METER_NO)
            try:
                return {"reply": dev.raw(line)}
            except meters.VisaError as e:
                raise Rejected(str(e))
        raise Rejected("대상은 stage · k2110 · k2450 · psu 중 하나")

    # ------------------------------------------------------------------
    # 카메라 · 설정 공개 · 자동 연결 · 계속 읽기
    # ------------------------------------------------------------------
    def connect_camera(self, index: Optional[int] = None):
        if self.camera.connected:
            raise Rejected("카메라 이미 연결됨")
        c = self.cfg
        idx = c["camera_index"] if index is None else int(index)
        self.state.set_device("camera", "연결 중", "", str(idx))
        try:
            with self._cam_lock:                                    # 목록용 열어 보기가 같은 번호를 잡고 있으면 끝날 때까지 기다린다
                info = self.camera.open(idx, c["camera_width"], c["camera_height"], c["camera_fourcc"], c["camera_focus_fixed"],
                                        c["camera_focus_value"], c["preview_width"],
                                        exposure=c["camera_exposure"] if c["camera_exposure_fixed"] else None,
                                        wb_k=c["camera_wb_k"] if c["camera_wb_fixed"] else None)
        except CameraError as e:
            self.state.set_device("camera", "오류", str(e)[:80], str(idx))
            self.logs.app("카메라 연결 실패 · %s" % e, "warn")
            raise Rejected(str(e))
        text = "%d×%d %s" % (info["actual"][0], info["actual"][1], info["actual_fourcc"] or "?")
        self.state.set_device("camera", "연결", "", str(idx), text)
        self._remember(camera_index=idx)
        mm = self.camera.mismatch()
        if mm:
            self.state.alarm("camera_format", mm, NOTICE)
            self.logs.app(mm, "warn")
        else:
            self.state.clear_alarm("camera_format")
        self.state.clear_alarm("camera_lost")
        self._check_focus(info)

        def log_fps():                                              # 열린 뒤 몇 초 지나 실제 초당 장수를 한 줄(이동 뒤 화면이 늦게 멈추는 까닭을 볼 수 있게)
            f = self.camera.fps
            if self.camera.connected:
                self.logs.app("카메라 초당 %s장 · %s" % ("—" if f is None else "%.1f" % f, text))
        t = threading.Timer(3.0, log_fps)
        t.daemon = True
        t.start()
        return {"index": idx, "actual": info["actual"], "fourcc": info["actual_fourcc"]}

    def _check_focus(self, info):
        """연결 때 초점: 자동 초점 끔 · 저장한 값 넣기(Camera.open) → 다시 읽은 값과 비교. 미설정(−1)이면 주의(켤 때마다 렌즈가 그 순간 자리에 굳는다)."""
        req, got = info.get("focus_req"), info.get("focus_read")
        if not self.cfg["camera_focus_fixed"]:
            self.state.clear_alarm("focus")
            return
        if req is None:
            self.state.alarm("focus", "초점 미설정 · 초기 설정 3 에서 초점 찾기", NOTICE)
            self.logs.app("카메라 초점 미설정 · 렌즈가 지금 위치에 고정됨%s" % ("" if got is None else " · 읽음 %g" % got), "warn")
        elif got is None:
            self.state.clear_alarm("focus")
            self.logs.app("카메라 초점 %d · 다시 읽기 미지원 · 확인 없이 사용" % req, "warn")
        elif abs(got - req) > 0.5:
            self.state.alarm("focus", "초점 값 불일치 · 요청 %d · 읽음 %g" % (req, got), NOTICE)
            self.logs.app("카메라 초점 불일치 · 요청 %d · 읽음 %g" % (req, got), "warn")
        else:
            self.state.clear_alarm("focus")

    def disconnect_camera(self):
        self.camera.close()
        self.state.set_device("camera", "끊김", "", "")
        self.state.clear_alarm("camera_format")

    def _camera_event(self, kind, text):
        if kind == "lost":
            self.state.set_device("camera", "오류", "프레임 수신 실패 · USB 확인 필요", str(self.cfg["camera_index"]))
            self.state.alarm("camera_lost", "카메라 연결 끊김 · USB 확인 필요", NOTICE)
            self.logs.app("카메라 끊김 · %s" % text, "warn")

    def set_folder_picker(self, fn):
        """폴더 선택 창을 띄우는 함수(시작 폴더 → 고른 경로 또는 None)를 받는다. 창으로 실행했을 때만 있다(--no-window 에는 없다)."""
        self._folder_picker = fn
        self.state.set("can_pick_folder", fn is not None)

    def pick_folder(self, start: str = ""):
        """[찾아보기]: 이 컴퓨터의 폴더 선택 창을 띄우고 고른 경로를 돌려준다. 취소하면 path = None. 설정은 바꾸지 않는다(화면이 입력 칸에 넣는다)."""
        fn = self._folder_picker
        if fn is None:
            raise Rejected("폴더 선택 창 사용 불가")
        start = str(start or "").strip()
        if start and not (ntpath.isabs(start) or os.path.isabs(start)):   # 상대 경로(데이터 폴더 기본값)는 프로그램 폴더 기준. D:\… · \\NAS\… 는 그대로
            start = str((config_mod.ROOT / start).resolve())
        try:
            path = fn(start)
        except Exception as e:                                      # noqa: BLE001
            self.logs.app("폴더 선택 창 오류 · %s: %s" % (type(e).__name__, e), "error")
            self.logs.exc("폴더 선택 창")
            raise Rejected("폴더 선택 창 열기 실패")
        return {"path": str(path) if path else None}

    def update_settings(self, patch: dict):
        """설정 바꾸기(전체 설정 · 조건 창 - PUT /api/settings). 측정 중에는 거절한다(측정이 쓰는 값이 도중에 바뀌지 않게).
        값 하나하나의 검증(ConfigError) + 조합 검사(config.problems)를 통과해야 저장한다. 조합 검사는 "이번 변경으로 새로 생기는 문제" 만 거절한다 -
        예전 파일에 이미 있던 문제 때문에 다른 값을 못 고치는 일이 없게(그 문제는 측정 시작이 막는다)."""
        if "heat_source" in (patch or {}) and patch["heat_source"] != self.cfg["heat_source"] and self._heat_busy():
            raise Rejected("가열 장치 사용 중 · 끈 뒤 변경")
        if self.run_active():
            raise Rejected("측정 중 실행 불가")
        if self.temptest.active:
            raise Rejected("온도 시험 중 실행 불가")                  # 시험이 쓰는 값 · 릴레이 역할이 도중에 바뀌지 않게
        if self.tour.active:
            raise Rejected("순회 중 실행 불가")                        # 접촉 높이 · 머무는 시간이 도중에 바뀌지 않게
        old = dict(self.cfg.values)
        new = self.cfg.checked(patch)
        roles_changed = [k for k in config_mod.ROLE_KEYS if k in new and new[k] != old[k]]
        if roles_changed and (any(r for r in self.state.get("relays")) or self._heater_starting):
            raise Rejected("릴레이 모두 끈 뒤 변경")                 # 켜진 릴레이의 뜻(송풍 · 열선 ↔ 쿨러)이 도중에 바뀌면 안전 감시가 엉뚱한 릴레이를 본다
        allp = lambda v: config_mod.problems(v) + config_mod.temptest_problems(v)     # noqa: E731
        before = set(allp(old))
        bad = [t for t in allp(dict(old, **new)) if t not in before]
        if bad:
            raise Rejected(bad[0])
        self.cfg.values.update(new)
        self.cfg.save()
        self._log_changes(old, new)
        self.publish_cfg()
        self.prep.on_settings()
        if roles_changed:
            self.logs.app("릴레이 역할 변경 · %s" % " · ".join("%s %s → %s" % (config_mod.BY_KEY[k].label, old[k], new[k]) for k in roles_changed))
            if self.stage.connected:
                try:
                    if self.stage.heat_capable:                     # 펌웨어 V18 의 송풍 · 열선 번호(hp 의 송풍 검사 · 열선 출력 핀)도 새 번호로
                        fan, el = self._roles()[:2]
                        self.stage.heat_config(fan, el, *self._out_cfg())
                    self.stage.read_relays()                        # rs 를 다시 읽어 안전 감시가 새 번호의 릴레이를 기준으로 보게 한다
                except StageError as e:
                    self.logs.app("릴레이 상태 읽기 실패 · %s" % e, "warn")
            self._heater_sync()
        out_keys = ("heater_out_mode", "heater_pwm_period_ms", "heater_slot_ms", "heater_timing", "heater_sync", "heater_phase_off", "heater_trim_ppm",
                    "heater_rotate_pm")
        if any(k in new and new[k] != old[k] for k in out_keys) and self.stage.heat_capable:
            try:                                                    # 측정 · 온도 시험 중에는 여기 오지 않는다(위에서 거절 - 끝날 때 되돌리기가 적용)
                self.heater_method_restore()
                self.logs.app("열선 출력 방식 · %s" % self.stage.method_text())
            except Rejected as e:
                self.logs.app("열선 출력 방식 보내기 실패 · %s" % e, "warn")
        if "heat_source" in new and new["heat_source"] != old["heat_source"]:
            self.logs.app("가열 장치 · %s → %s" % (config_mod.SOURCE_NAME.get(old["heat_source"], old["heat_source"]),
                                                config_mod.SOURCE_NAME.get(new["heat_source"], new["heat_source"])))
            if new["heat_source"] != "tec":                          # 히트건으로: TEC 장치는 닫는다(출력은 이미 꺼져 있다 - 위에서 거절)
                self.disconnect_tec_psu()
                self.disconnect_tec_pol()
            else:
                self.state.clear_alarm("fw_heat")
            self.safety.heater_released()
        if any(k in new and new[k] != old[k] for k in ("heat_source", "tec_polarity_mode", "tec_max_volt", "tec_max_c", "tec_cool_use")):
            self._publish_heater()
        self.temptest.publish()                                     # 온도 시험 창의 열 모델 · 예상 줄도 새 설정으로(시험을 시작해야 바뀌던 일)
        return {}

    def _heat_busy(self) -> bool:
        """가열 장치를 바꾸면 안 되는 때: 측정 · 온도 시험 · 순회 중 · 히트건(송풍 · 열선 · 송풍 끄기 대기) · TEC 출력 켜짐."""
        return bool(self.run_active() or self.temptest.active or self.tour.active or self._heater_on() or self.heater_fan_pending()
                    or self._tec["out"] or self._heater_starting)

    CHANGE_MAX = 12                                                # 설정 변경 로그: 한 줄에 이만큼(넘으면 "외 n개")
    CHANGE_CLIP = 60                                               # 긴 값은 이 글자 수에서 자른다

    def _log_changes(self, old, new):
        """app.log "설정 변경 · 측정 전압 0.1 → 0.2 V · …"(바뀐 항목만 · 가져오기 적용도 이 길)."""
        ch = [k for k in new if new[k] != old.get(k)]
        if not ch:
            return
        def val(item, v):
            t = config_mod._show(item, v)
            return t if len(t) <= self.CHANGE_CLIP else t[:self.CHANGE_CLIP] + "…"
        parts = []
        for k in ch[:self.CHANGE_MAX]:
            it = config_mod.BY_KEY[k]
            parts.append("%s %s → %s%s" % (it.label, val(it, old.get(k)), val(it, new[k]), " " + it.unit if it.unit else ""))
        more = " · 외 %d개" % (len(ch) - self.CHANGE_MAX) if len(ch) > self.CHANGE_MAX else ""
        self.logs.app("설정 변경 · %s%s" % (" · ".join(parts), more))

    def _log_health(self, ok, why):
        """로그 쓰기 실패가 시작됐다 · 다시 써졌다(Logs.on_health) - 경보 하나(측정 · 제어는 멈추지 않는다)."""
        if ok:
            self.state.clear_alarm("log_fail")
        else:
            self.state.alarm("log_fail", "로그 저장 실패 · %s" % why, NOTICE)

    def _remember(self, **kw):
        """연결에 성공한 포트 · 주소 · 번호를 settings 에 저장한다(자동 연결이 쓴다). 저장 실패는 연결에 영향 없다."""
        try:
            self.cfg.update(kw)
            self.cfg.save()
        except (config_mod.ConfigError, OSError) as e:
            self.logs.app("설정 저장 실패 · %s" % e, "warn")
        self.publish_cfg()

    def gate_inputs_changed(self):
        """측정 시작 조건의 입력이 바뀌었다: 화면용 gate 를 그 순간 다시 계산한다(1초 주기를 기다리지 않는다).
        바꾼 쪽 스레드(스테이지 일꾼 포함)에서 불리므로 가볍게 - gate 만 계산한다. 화면용 값 계산의 오류가 장비 스레드를 멈추지 않게 로그에 남기고 계속한다."""
        try:
            self.runner.refresh_gate()
        except Exception as e:                                      # noqa: BLE001 - 다음 1초 주기 publish 가 다시 계산한다
            self.logs.app("측정 시작 조건 계산 오류 · %s: %s" % (type(e).__name__, e), "error")
            self.logs.exc("측정 시작 조건 계산")

    def publish_cfg(self):
        """설정 값을 state 로 내보낸다(설정이 바뀔 때마다). 화면은 이것만 본다."""
        self.state.set("cfg", dict(self.cfg.values))

    def auto_connect(self):
        """저장된 포트 · 주소 하나씩만 연다(찾아다니지 않는다). 실패해도 그 장비만 오류로 보이고 계속 간다."""
        if not self.cfg["auto_connect"]:
            return
        steps = (("스테이지", self.connect_stage), ("온도계", lambda: self.connect_meter("k2110")),
                 ("저항계", lambda: self.connect_meter("k2450")), ("카메라", self.connect_camera))
        if self.tec_mode():                                         # 가열 장치 TEC 일 때만: 전원 장치 · (LINX 면) 극성 보드
            steps += (("전원 장치", self.connect_tec_psu),)
            if self.cfg["tec_polarity_mode"] == "linx":
                steps += (("극성 보드", self.connect_tec_pol),)
        for name, fn in steps:
            try:
                fn()
            except Rejected as e:
                self.logs.app("자동 연결 실패 · %s · %s" % (name, e), "warn")
            except Exception as e:                                  # noqa: BLE001 - 한 장비의 예상 밖 오류가 다른 장비 연결을 막지 않는다
                self.logs.app("자동 연결 오류 · %s · %s: %s" % (name, type(e).__name__, e), "error")
                self.logs.exc("자동 연결 · %s" % name)
                self.state.set_device({"스테이지": "stage", "온도계": "k2110", "저항계": "k2450", "카메라": "camera",
                                       "전원 장치": "psu", "극성 보드": "tecpol"}[name], "오류", str(e)[:60])

    def monitor(self, on: bool):
        """1 초마다 계속 읽기: 온도 · 저항을 state 로 보낸다. 비상정지면 멈춘다."""
        on = bool(on)
        if on:
            if self.safety.locked:
                raise Rejected("비상정지 상태")
            if self.k2450 is None or not self.k2450.is_open:         # 연속 측정은 저항을 1 초마다 잰다(온도는 따로 늘 읽는다)
                raise Rejected("저항계 연결 필요")
            self._no_run("연속 측정")                               # 측정 작업 중에는 켜지 않는다(측정 시작이 꺼 둔다)
        if on and not self._monitor_on:
            self._mon_stats = {"n": 0, "lo": None, "hi": None}
            self.logs.app("연속 측정 시작 · 저항 · %s" % self._pos_text())
        if not on:
            self._monitor_stop()
        self._monitor_on = on
        self.state.set("monitor", on)
        return {"monitor": on}

    def _monitor_stop(self, why: str = ""):
        """연속 측정 끄기(버튼 · 비상정지 · 다른 기능 시작 · 오류 - 한 곳): 켜져 있었으면 로그 "연속 측정 끝 · 23회 · 최소 … · 최대 …"."""
        was = self._monitor_on
        self._monitor_on = False
        self.state.set("monitor", False)
        if was:
            st = getattr(self, "_mon_stats", None) or {"n": 0, "lo": None, "hi": None}
            self.logs.app("연속 측정 끝 · %d회 · 최소 %s · 최대 %s%s" % (st["n"], contact_mod.ohm_text(st["lo"]), contact_mod.ohm_text(st["hi"]),
                                                                    " · " + why if why else ""))

    def _pos_text(self):
        """로그용 지금 핀 위치 "X 44.650 · Y 37.600 · Z 21.000"."""
        return " · ".join("%s %s" % (a.upper(), "—" if self._mm(a) is None else "%.3f" % self._mm(a)) for a in AXES)

    def _monitor_loop(self):
        while self._alive:
            t0 = time.monotonic()
            try:
                self.prep.publish()                                 # 장비 연결 · 원점이 바뀌면 초기 설정 단계 한 줄도 바뀐다(같으면 아무 일도 없다)
                self.runner.publish()
            except Exception as e:                                  # noqa: BLE001 - 화면용 요약이 감시 루프를 죽이지 않는다
                self.logs.app("초기 설정 요약 오류 · %s: %s" % (type(e).__name__, e), "error")
                self.logs.exc("감시 · 화면 요약")
            if self._monitor_on:
                if self.safety.locked:
                    self._monitor_stop("비상정지")
                elif self.k2450 is not None and self.k2450.is_open and self._k2450_try(USE_MONITOR):
                    try:                                            # 사용권을 못 얻으면(다른 기능이 K2450 을 쓰는 중) 이 회차는 건너뛴다 - 오류로 끄지 않는다
                        r = self._measure_r(self.k2450)
                        st = getattr(self, "_mon_stats", None)
                        if st is not None and r.get("ohm") is not None:     # 끝날 때 한 줄(점마다는 남기지 않는다)
                            st["n"] += 1
                            st["lo"] = r["ohm"] if st["lo"] is None else min(st["lo"], r["ohm"])
                            st["hi"] = r["ohm"] if st["hi"] is None else max(st["hi"], r["ohm"])
                    except Rejected as e:
                        self._monitor_stop("오류")
                        self.state.alarm("monitor", "연속 측정 중지 · %s" % e, NOTICE)
                    finally:
                        self._k2450_release(USE_MONITOR)
            time.sleep(max(0.05, 1.0 - (time.monotonic() - t0)))

    # ------------------------------------------------------------------
    # 감시 스레드 · 종료
    # ------------------------------------------------------------------
    def _start_threads(self):
        for fn, name in ((self._watch_loop, "heater-watch"), (self._temp_loop, "temp-poll"), (self._monitor_loop, "monitor")):
            t = threading.Thread(target=fn, daemon=True, name=name)
            t.start()
            self._threads.append(t)

    def _watch_loop(self):
        while self._alive:
            try:
                self.check_heater()
                self.safety.update_hold()                           # 비상정지 직후의 해제 대기가 끝났는지
            except Exception as e:                                  # noqa: BLE001 - 감시는 죽지 않는다. 기록하고 계속
                self.logs.app("히트건 감시 오류 · %s" % e, "error")
                self.logs.exc("히트건 감시")
            time.sleep(0.25)

    def _temp_loop(self):
        while self._alive:
            dev = self.k2110
            if dev is not None and dev.is_open and not self.runner.feeding and not self.temptest.feeding:      # 측정 · 온도 시험이 읽는 동안에는 따로 읽지 않는다(그 값을 넘겨 준다)
                try:
                    self.feed_temperature(dev.read_temp())
                    if self.state.get("devices", "k2110", "state") == "오류":
                        self.state.set_device("k2110", "연결", "", dev.addr)
                except meters.VisaError as e:
                    self.state.set_device("k2110", "오류", str(e), dev.addr)
            busy = self._heater_on() or self.heater_fan_pending() or self._tec["out"] or self.heaterlog.tail_open()     # 히트건 · TEC 기록 중이면 촘촘히
            time.sleep(float(self.cfg["temp_test_interval_s"]) if busy else 1.0)

    def run_command(self, name: str, args: Optional[dict] = None):
        """명령 하나(서버 · 시험이 같은 입구). command.log 에 한 줄: 이름 · 인자 · 결과(완료 / 거절 · 문구 / 오류 · 종류) · 걸린 ms."""
        t0 = time.monotonic()
        try:
            res = self._run_command(name, args)
        except Rejected as e:
            self.logs.command(name, args, "거절 · %s" % e, (time.monotonic() - t0) * 1000.0)
            raise
        except Exception as e:
            self.logs.command(name, args, "오류 · %s" % type(e).__name__, (time.monotonic() - t0) * 1000.0)
            raise
        self.logs.command(name, args, "완료", (time.monotonic() - t0) * 1000.0)
        return res

    def _run_command(self, name: str, args: Optional[dict] = None):
        fn = COMMANDS.get(name)
        if fn is None:
            raise Rejected("알 수 없는 명령: %s" % name)
        raw_read = name == "raw" and (args or {}).get("target") == "stage" and str((args or {}).get("line", "")).strip().split(" ")[0].lower() in ("st", "rs", "p")
        if self.run_active() and name not in RUN_ALLOWED and not raw_read:     # 측정 중에는 손으로 하는 이동 · 릴레이 · 측정을 막는다(측정은 명령이 아니라 메서드를 직접 부른다)
            raise Rejected("측정 중 실행 불가")
        if self.tour.active and name not in TOUR_ALLOWED and not raw_read:     # 자동 순회 중: 측정 중과 같은 방식(읽기 · 순회 정지 · 정지 · 비상정지만)
            raise Rejected("순회 중 실행 불가")
        if self.temptest.active and name in TEMPTEST_BLOCKED:        # 온도 시험이 히트건 · 쿨러 · 안전 감시를 쓰는 중
            raise Rejected("온도 시험 중 실행 불가")
        obj = self
        if "." in fn:                                               # "prep.photo_take" → self.prep.photo_take
            owner, fn = fn.split(".", 1)
            obj = getattr(self, owner)
            if obj is None:
                raise Rejected("사용할 수 없는 명령: %s" % name)
        method = getattr(obj, fn)
        try:
            import inspect
            inspect.signature(method).bind(**(args or {}))         # 값이 안 맞으면 명령을 실행하기 전에 거절한다
        except TypeError as e:
            raise Rejected("명령 값 오류 · %s" % str(e)[:60])
        return method(**(args or {}))

    # ------------------------------------------------------------------
    # 자동 이동 전 확인(move_plan) · 프로그램 종료 확인(quit_plan · app_quit)
    # 버튼의 주목적이 이동이 아닌데 모터가 움직이는 명령 · 여러 단계를 자동으로 움직이는 명령은 화면이 실행 전에 move_plan 을 묻는다.
    # 내용은 서버가 지금 설정 · 상태의 실제 숫자로 만든다(실제로 할 일과 어긋나지 않게). 확인이 필요 없으면 None.
    # 버튼 자체가 이동인 것(조그 · 정지 · 좌표 이동 · 촬영 위치로 이동 · 클릭 이동 · 핀 상승 · D 예상 위치로 이동)은 묻지 않는다.
    # ------------------------------------------------------------------
    MOVE_WARN = "판 위 물건 · 손 치우기"

    def _head_steps(self):
        """촬영 위치로 가는 단계. 갈 일이 없으면(촬영 위치 없음 · 원점 없음 · 이미 그 자리) None."""
        head = self.cfg["photo_head_xy"]
        if head is None or not self.stage.connected or not all(self.stage.homed.get(a) for a in "xyz"):
            return None
        if self.prep._at(head) and self._mm("z") == 0:
            return None
        return ["핀 맨 위(Z 0) → X %.2f · Y %.2f 이동(촬영 위치)" % (head[0], head[1])]

    def _marker_steps(self):
        """헤드 마커 등록(prep.marker_learn)이 움직이는 순서 - marker_learn 과 같은 규칙(+ 쪽이 범위 밖이면 − 쪽)."""
        head = self.cfg["photo_head_xy"]
        if head is None:
            return None
        step = float(self.cfg["marker_probe_mm"])
        out = ["핀 맨 위(Z 0) → X %.2f · Y %.2f 이동(촬영 위치)" % (head[0], head[1])]
        for axis in (0, 1):
            sign = 1.0 if head[axis] + step <= float(self.cfg["%s_max_mm" % "xy"[axis]]) else -1.0
            p = [head[0], head[1]]
            p[axis] += sign * step
            out.append("%s %+g mm → X %.2f · Y %.2f" % ("XY"[axis], sign * step, p[0], p[1]))
        out.append("촬영 위치로 되돌아옴 · 각 위치에서 두 장 촬영")
        return out

    def move_plan(self, name: str, args: Optional[dict] = None):
        """실행 전 확인 창 내용 {"title", "purpose", "steps", "note", "warn", "warn_top"} 또는 None(확인 필요 없음 · 설정 "자동 이동 전 확인" 끔).
        "sample_lower" 는 명령이 아니라 수동 제어 탭 "이동 후 내리기" 를 켤 때 한 번 묻는 내용이다(모터를 바로 움직이지 않는 켜기라 설정과 상관없이 묻는다)."""
        a = dict(args or {})
        c = self.cfg
        if name == "sample_lower":
            if c["contact_z_mm"] is None:
                return None
            plan = {"title": "이동 후 내리기", "purpose": "샘플로 이동한 뒤 핀을 접촉 높이 Z %.2f mm 까지 내림 · 마지막 %.1f mm 는 느리게"
                                                          % (float(c["contact_z_mm"]), float(c["approach_mm"])),
                    "steps": ["핀 맨 위(Z 0) → 샘플 위 X · Y 이동", "위치 확인(0.05 mm 안) 후 Z %.2f mm 까지 내림" % float(c["contact_z_mm"])],
                    "note": "샘플 선택 · 판 사진의 샘플 클릭 때 · 저항은 재지 않음", "warn": self.MOVE_WARN, "warn_top": ""}
            return plan
        if name in ("run_start", "run_resume", "run_one"):          # 측정 시작 · 나머지 · 이 샘플 창은 "자동 이동 전 확인" 설정과 상관없이 늘 띄운다(사진 시각 · 샘플 수를 보게)
            plan = None
            run = self.runner
            rec = run.state in ("stopped", "done") and run.folder is not None      # 이어서 잴 측정 기록이 있다
            now = {s["id"]: s for s in self.prep.samples}
            if name == "run_start":
                ids = [s["id"] for s in self.prep.samples if s["use"] and s["xy"] is not None]
                title, same = ("새로 측정" if rec else "측정 시작"), False
            elif name == "run_resume":
                ids, title, same = run.rest_ids(), "나머지 측정", True
            else:
                sid = int(a.get("id", -1))
                ids = [sid] if sid in now or sid in run.items else []
                done = rec and sid in run.items and run.items[sid]["status"] in (RUN_DONE, RUN_FAIL, RUN_SKIPPED, RUN_STOPPED)
                title, same = ("이 샘플 다시 측정" if done else "이 샘플만 측정"), rec
            todo = [i for i in ids if (now.get(i) or {}).get("xy") is not None or i in run.items]
            xy = [(now[i]["xy"] if i in now and now[i]["xy"] is not None else run.items[i]["xy"]) for i in todo]       # 이어서 재면 지금 좌표(재개 때 갱신)
            nm = [(run.items[i]["name"] if i in run.items else now[i]["name"]) for i in todo]
            if todo:
                cool = {"zone": "샘플 아래 구역 쿨러", "all": "쿨러 전부", "none": "쿨러 안 씀"}.get(c["run_cooler_mode"], c["run_cooler_mode"])
                down = ("Z %.2f mm 까지 내림(접촉 높이)" % c["contact_z_mm"] if c["contact_mode"] == "fixed" or c["contact_z_mm"] is None
                        else "접촉 높이 %.2f − %.2f mm 에서 전기 탐색" % (c["contact_z_mm"], c["contact_start_above_mm"])) if c["contact_z_mm"] is not None else "접촉 높이까지 내림"
                plan = {"title": title,
                        "purpose": "샘플 %d개 차례로 측정 · 첫 샘플 X %.2f · Y %.2f" % (len(todo), xy[0][0], xy[0][1]),
                        "steps": ["샘플마다: 핀 맨 위(Z 0) → 샘플 위 X · Y 이동", down,
                                  "냉각(%g °C) → 가열(%g °C) → 냉각(%g °C) · 반복 %d회" % (c["run_start_c"], c["run_heater_off_c"], c["run_cool_end_c"], c["run_repeat"]),
                                  "핀 맨 위(Z 0) → 다음 샘플"],
                        "note": "히트건 · %s 사용" % cool}
                cv = dict(c.values, **(self.runner.cond if same and self.runner.cond else {}))
                if not cv.get("run_heater_use", True):                # 기록 모드: 냉각 → 가열 → 냉각 줄 대신
                    plan["steps"][2] = "히트건 사용 안 함 · 샘플마다 %g s 기록 · 쿨러 안 씀" % float(cv["run_hold_s"])
                    plan["note"] = ("히트건 · 쿨러 안 씀 · 동시 읽기 · 점 주기 약 %.2f s" % config_mod.period_s(cv) if cv.get("run_read_mode", "seq") == "sync"
                                    else "히트건 · 쿨러 안 씀 · 측정 간격 %g s" % float(cv["run_interval_s"]))
                plan.update(self._photo_line(len(todo)))
                plan["samples"] = "잴 샘플 %d개 · %s" % (len(nm), " → ".join(nm[:8]) + (" 외 %d개" % (len(nm) - 8) if len(nm) > 8 else ""))
                plan["where"] = ("같은 폴더 · %s/%s" % (run.folder.parent.name, run.folder.name)) if same else "새 폴더"
                if same and run.redo_ids(todo):
                    plan["redo"] = "다시 재는 샘플의 이전 데이터 → '이전_시각' 폴더로 옮김"
                if same:
                    plan["changes"] = run.resume_text(todo)         # "위치 갱신 2개 · 접촉 높이 21.000 → 21.300 mm"(없으면 "")
                v = dict(c.values, **(self.runner.cond if same and self.runner.cond else {}))
                rt, iv = config_mod.read_time_s(v), float(v["run_interval_s"])
                if v.get("run_read_mode", "seq") != "sync" and rt > iv + 1e-9:     # 순차: 읽기가 측정 간격보다 길면 점 간격이 설정보다 넓어진다(주의만 · 동시는 측정 간격을 안 씀)
                    plan["read_warn"] = "읽기 시간 예상 %.2f초 · 측정 간격 %g초 초과 · 점 간격 넓어짐" % (rt, iv)
                plan["warn"] = self.MOVE_WARN
                plan["warn_top"] = ""
            return plan
        if not self.cfg["confirm_auto_move"]:
            return None
        plan = None
        if name == "tour_start":
            todo = self.tour.targets()
            if todo and c["contact_z_mm"] is not None:
                names = [s["name"] for s in todo]
                order = " → ".join(names[:8]) + (" 외 %d개" % (len(names) - 8) if len(names) > 8 else "")
                read = bool(c["contact_fixed_read"]) and self.k2450 is not None and self.k2450.is_open
                plan = {"title": "자동 순회", "purpose": "샘플 %d개 차례로 접촉 · 첫 샘플 X %.2f · Y %.2f" % (len(todo), todo[0]["xy"][0], todo[0]["xy"][1]),
                        "steps": ["순서 · %s" % order, "샘플마다: 핀 맨 위(Z 0) → 샘플 위 X · Y 이동",
                                  "Z %.2f mm 까지 내림(접촉 높이) · 마지막 %.1f mm 는 느리게" % (float(c["contact_z_mm"]), float(c["approach_mm"])),
                                  "%g 초 머묾 · %s" % (float(c["tour_dwell_s"]), "저항 한 번 기록" if read else "저항 안 잼"), "끝나면 핀 맨 위(Z 0)"],
                        "note": "히트건 · 쿨러 안 씀 · [순회 정지] · [정지] 로 멈춤"}
        elif name == "set_origin" and a.get("mode") == "end":
            ax = str(a.get("axis", "")).lower()
            push, gap = stage_mod.FIND_PULSE / PPMM, stage_mod.FIND_GAP_PULSE / PPMM
            steps = ([] if ax == "z" else ["핀 맨 위(Z 0) 확인"]) + [
                "%s %s 끝으로 최대 %.1f mm 밀기 · 끝단 접촉 소음" % (ax.upper(), "위쪽(0 쪽)" if ax == "z" else "모터 쪽(0 쪽)", push),
                "닿은 뒤 %.1f mm 물러난 위치 = %s 원점 · 위치 저장" % (gap, ax.upper())]
            plan = {"title": "끝단 접촉 원점 · %s" % ax.upper(), "purpose": "%s 축을 끝에 대어 원점 잡기" % ax.upper(), "steps": steps}
        elif name in ("photo_take", "empty_take", "samples_find"):
            steps = self._head_steps()
            if steps:
                what = {"photo_take": ("촬영", "촬영 위치에서 판 사진 촬영"), "empty_take": ("빈 판 촬영", "촬영 위치에서 빈 판 사진 저장"),
                        "samples_find": ("촬영 · 샘플 검출", "촬영 위치에서 촬영 후 샘플 검출")}[name]
                plan = {"title": what[0], "purpose": what[1], "steps": steps + ["촬영 · 헤드 마커로 위치 확인"]}
        elif name == "focus_find":
            head = c["photo_head_xy"]
            if head is not None:
                lo, hi, big, small = int(c["focus_scan_min"]), int(c["focus_scan_max"]), int(c["focus_coarse_step"]), int(c["focus_fine_step"])
                n = (hi - lo) // max(1, big) + 2 + (2 * big) // max(1, small)
                steps = (self._head_steps() or ["촬영 위치에 있음 · 이동 없음"]) + [
                    "초점 %d~%d · %d 간격 → 가장 선명한 곳 둘레 %d 간격" % (lo, hi, big, small),
                    "약 %d점 · 점마다 %.1f초 대기 · 약 %.0f초" % (n, float(c["focus_settle_s"]), n * (float(c["focus_settle_s"]) + 0.5))]
                plan = {"title": "초점 찾기", "purpose": "판 영역이 가장 선명한 초점 값 찾기", "steps": steps,
                        "note": "[정지] · 비상정지로 멈춤 · 멈추면 원래 초점 값"}
        elif name == "coord_set":
            n = str(a.get("name", "")).upper()
            sn = self.prep.sname(n) if (a.get("view") and n and n in "ABCD") else n     # 화면 이름(문 기준) → 저장 이름
            have = set(self.calib.d["coords"]["stage"]) | {sn}
            if n in "ABCD" and n and have >= set("ABCD"):
                steps = self._marker_steps()
                if steps:
                    plan = {"title": "%s 등록 · 헤드 마커 등록" % n, "purpose": "꼭짓점 4개 등록 뒤 헤드 마커 자동 등록", "steps": steps}
        elif name == "marker_learn":
            steps = self._marker_steps()
            if steps:
                plan = {"title": "마커 재등록", "purpose": "헤드 마커 위치 · 이동량 다시 재기", "steps": steps}
        elif name == "contact_lower":
            if c["contact_z_mm"] is not None:
                z = self._mm("z") or 0.0
                ap = float(c["approach_mm"])
                plan = {"title": "접촉 높이로 내리기", "purpose": "현재 X · Y 에서 핀을 접촉 높이까지 내림", "steps": [
                    "X %.2f · Y %.2f 그대로" % (self._mm("x") or 0.0, self._mm("y") or 0.0),
                    "Z %.2f → %.2f mm 내림 · 마지막 %.1f mm 는 느리게" % (z, float(c["contact_z_mm"]), ap)],
                        "note": "측정의 고정 높이 접촉과 같은 규칙 · 저항은 재지 않음"}
        elif name == "contact_find":
            if c["contact_mode"] == "search":
                z = self._mm("z") or 0.0
                dist, step, back = float(c["contact_search_mm"]), float(c["contact_search_step_mm"]), float(c["contact_search_back_mm"])
                plan = {"title": "접촉 탐색", "purpose": "핀을 내리며 전기로 접촉 높이 찾기", "steps": [
                    "K2450 출력 켬 · 2단자", "Z %.2f mm 에서 %.2f mm 씩 내림 · 최대 %.2f mm(Z %.2f 까지)" % (z, step, dist, z + dist),
                    "닿으면 %.2f mm 올렸다가 다시 내려 확인" % back, "끝나면 출력 끔 · 실패하면 핀 맨 위(Z 0)"]}
        if plan is None:
            return None
        plan.setdefault("note", "")
        plan["warn"] = self.MOVE_WARN
        plan["warn_top"] = ""
        return plan

    PHOTO_OLD_S = 3600.0                                           # 측정 시작 창: 사진을 찍은 뒤 이보다 오래면 그 줄을 주의 색으로(막지 않는다)

    def _photo_line(self, n_run):
        """측정 시작 · 재개 창의 한 줄: "사진 14:41 · 23분 전 · 샘플 9개 중 9개 측정" / "사진 없음". photo_old = 1시간 넘음(주의 색)."""
        ph = self.prep.photo
        n_all = len(self.prep.samples)
        if not ph or not ph.get("t"):
            return {"photo": "사진 없음", "photo_old": True}
        age = max(0.0, time.time() - float(ph["t"]))
        mins = int(age // 60)
        ago = "방금" if mins < 1 else "%d분 전" % mins if mins < 60 else "%d시간 %d분 전" % (mins // 60, mins % 60)
        return {"photo": "사진 %s · %s · 샘플 %d개 중 %d개 측정" % (time.strftime("%H:%M", time.localtime(float(ph["t"]))), ago, n_all, n_run),
                "photo_old": age > self.PHOTO_OLD_S}

    def quit_plan(self):
        """창 닫기(X) 확인 창 내용: 닫을 때 하는 일(shutdown 순서) + 측정 · 온도 시험 중이면 맨 위 경고 한 줄."""
        top = "측정 중 · 종료하면 측정 중지" if self.runner.active else "온도 시험 중 · 종료하면 시험 중지" if self.temptest.active else ""
        if self.safety.locked:
            park = "비상정지 잠금 · 핀 이동 · 위치 저장 안 함"
        elif not self.stage.connected:
            park = "스테이지 연결 없음 · 핀 이동 · 위치 저장 없음"
        else:
            park = "핀 맨 위(Z 0) → 위치 저장" if self.stage.homed.get("z") else "Z 원점 없음 · 핀 이동 없음 → 위치 저장"
        return {"title": "프로그램 종료", "warn_top": top,
                "steps": ["측정 · 온도 시험 중지", "릴레이 끔(히트건 · 쿨러)", park, "장비 연결 닫기"]}

    # ------------------------------------------------------------------
    # 설정 내보내기 · 가져오기(전체 설정): 바꾼 값만(Config.changed) · 가져오기는 바뀔 항목을 보여 주고 확인 · 검사 통과해야 적용
    # ------------------------------------------------------------------
    def set_file_saver(self, fn):
        """창으로 실행했을 때 run.py 가 넘기는 "파일 저장 위치 고르기" 함수(fn(기본 이름) → 경로 또는 None)."""
        self._file_saver = fn

    def settings_export(self):
        """바꾼 값만 json 으로 저장. 창 실행이면 저장 위치를 고르고(취소하면 아무것도 안 함), 아니면 <데이터 폴더>/settings_export/."""
        name = time.strftime("settings_%Y%m%d_%H%M%S.json")
        if self._file_saver is not None:
            path = self._file_saver(name)
            if not path:
                return {"cancelled": True}
            path = Path(path)
        else:
            path = self.cfg.data_path() / "settings_export" / name
        data = {"program": "VO2 v3", "saved": time.strftime("%Y-%m-%d %H:%M:%S"), "values": self.cfg.changed()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            raise Rejected("설정 내보내기 실패 · %s" % str(e)[:50])
        self.logs.app("설정 내보내기 · %d개 · %s" % (len(data["values"]), path))
        return {"path": str(path), "n": len(data["values"])}

    def _import_plan(self, text, skip_pc=True):
        """가져올 파일 → 바뀔 항목 목록 · 무시한 키 · 건너뛴 PC 값 · 값 오류 · 조합 검사 문제."""
        try:
            obj = json.loads(str(text))
        except ValueError as e:
            raise Rejected("설정 파일 형식 오류 · %s" % str(e)[:40])
        vals = obj.get("values", obj) if isinstance(obj, dict) else None
        if not isinstance(vals, dict):
            raise Rejected("설정 파일 형식 오류 · 값 목록 없음")
        out = {"changes": [], "ignored": [], "skipped": [], "errors": [], "problems": []}
        patch = {}
        for k, v in vals.items():
            item = config_mod.BY_KEY.get(k)
            if item is None:
                out["ignored"].append(k)
                continue
            if skip_pc and k in config_mod.PC_KEYS:
                out["skipped"].append(item.label)
                continue
            try:
                v = config_mod.check(item, v)
            except config_mod.ConfigError as e:
                out["errors"].append(str(e))
                continue
            if v != self.cfg[k]:
                patch[k] = v
                out["changes"].append({"key": k, "label": item.label, "old": self.cfg[k], "new": v, "pc": k in config_mod.PC_KEYS})
        allp = lambda d: config_mod.problems(d) + config_mod.temptest_problems(d)     # noqa: E731 - update_settings 와 같은 검사
        before = set(allp(dict(self.cfg.values)))
        out["problems"] = [t for t in allp(dict(self.cfg.values, **patch)) if t not in before]
        return out, patch

    def settings_import_preview(self, text, skip_pc=True):
        out, _patch = self._import_plan(text, bool(skip_pc))
        return out

    def settings_import_apply(self, text, skip_pc=True):
        """확인 창 [적용]: 같은 내용을 다시 검사하고 update_settings(값 검증 + 조합 검사 + 저장) 한 번으로 적용한다."""
        out, patch = self._import_plan(text, bool(skip_pc))
        if out["errors"]:
            raise Rejected(out["errors"][0])
        if out["problems"]:
            raise Rejected(out["problems"][0])
        if not patch:
            raise Rejected("바뀔 항목 없음")
        try:
            self.update_settings(patch)
        except config_mod.ConfigError as e:
            raise Rejected(str(e))
        self.logs.app("설정 가져오기 · %d개 · %s" % (len(patch), " · ".join(sorted(patch))))
        return {"n": len(patch)}

    BUNDLE_SKIP = (".jpg", ".jpeg", ".png")                       # 로그 묶음에서 빼는 이미지

    def log_bundle(self):
        """[로그 묶음 저장]: <데이터 폴더>/log_bundle/logs_YYYYMMDD_HHMMSS.zip. 최근 log_bundle_days 개 날짜마다 logs/<날짜> ·
        측정 폴더 <날짜>/ · heater_log/<YYYYMMDD>_*.csv · temp_test/<YYYYMMDD>_*/(이미지 제외) + temp_test/index.csv · settings.json · calib/calib.json · version.txt.
        측정 중에도 된다(쓰는 중인 파일은 그 순간까지 읽어 넣는다). zip 안 경로는 데이터 폴더 기준."""
        import platform
        import zipfile
        from app import logs as logs_mod
        root = self.cfg.data_path()
        days = int(self.cfg["log_bundle_days"])
        logdir = root / "logs"
        dates = sorted([p.name for p in logdir.iterdir() if p.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", p.name)] if logdir.is_dir() else [])[-days:]
        out = root / "log_bundle" / time.strftime("logs_%Y%m%d_%H%M%S.zip")
        files = []

        def add_tree(base):
            if base.is_dir():
                for p in sorted(base.rglob("*")):
                    if p.is_file() and p.suffix.lower() not in self.BUNDLE_SKIP:
                        files.append(p)

        for d in dates:
            ymd = d.replace("-", "")
            add_tree(logdir / d)
            add_tree(root / d)
            hl = root / "heater_log"
            if hl.is_dir():
                files.extend(sorted(p for p in hl.glob("%s_*.csv" % ymd) if p.is_file()))
            tt = root / "temp_test"
            if tt.is_dir():
                for sub in sorted(tt.glob("%s_*" % ymd)):
                    add_tree(sub)
        for p in (root / "temp_test" / "index.csv", self.cfg.path, root / "calib" / "calib.json"):
            if p is not None and Path(p).is_file():
                files.append(Path(p))
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                seen = set()
                for p in files:
                    try:
                        arc = p.resolve().relative_to(root.resolve()).as_posix()
                    except ValueError:
                        arc = "_outside/" + p.name                  # 데이터 폴더 밖(settings.json 은 프로그램 폴더)
                    if arc in seen:
                        continue
                    seen.add(arc)
                    try:
                        z.writestr(arc, p.read_bytes())             # 쓰는 중인 파일은 그 순간까지 읽은 것
                    except OSError as e:
                        self.logs.app("로그 묶음 · %s 읽기 실패 · %s" % (arc, e), "warn")
                z.writestr("version.txt", "버전 %s\n만든 시각 %s\nPC %s\n" % (logs_mod.version_text(), time.strftime("%Y-%m-%d %H:%M:%S"), platform.node()))
        except OSError as e:
            raise Rejected("로그 묶음 저장 실패 · %s" % str(e)[:50])
        n = out.stat().st_size
        self.logs.app("로그 묶음 저장 · %s · %.1f MB · %d일" % (out, n / 1e6, len(dates)))
        if self._folder_picker is not None and os.name == "nt":       # 창 실행: 탐색기에서 그 파일을 고른 채로(실패해도 무시)
            try:
                import subprocess
                subprocess.Popen(["explorer", "/select,", str(out)])
            except OSError:
                pass
        return {"path": str(out), "bytes": n, "days": len(dates)}

    def set_quit(self, fn):
        """창으로 실행했을 때 run.py 가 넘기는 "창 닫기" 함수(확인 창 [종료] 가 부른다). --no-window 에는 없다."""
        self._quit_fn = fn

    def ask_quit(self) -> bool:
        """창 X 를 눌렀다: 화면에 종료 확인 창을 띄우게 한다(state.quit_ask 번호를 올린다). 화면이 연결돼 있지 않으면 False(바로 닫는다)."""
        if self.ui_clients <= 0:
            return False
        self.state.set("quit_ask", (self.state.get("quit_ask") or 0) + 1)
        return True

    def app_quit(self):
        """확인 창 [종료]: 창을 닫는다 → run.py 가 shutdown 을 부른다."""
        if self._quit_fn is None:
            raise Rejected("창 실행 아님 · 창 없이 실행 중")
        self.logs.app("종료 확인 · 창 닫기")
        threading.Thread(target=self._quit_fn, daemon=True, name="quit").start()
        return {}

    def shutdown(self):
        """닫을 때(창 닫기 · Ctrl+C · 서버 종료): 측정 · 온도 시험 정지 → 대기 조그 · 줄 선 이동 취소 · 이동 중이면 멈추고 st 로 확인 →
        릴레이 끄기 → 핀 맨 위(비상정지 잠금이 아니고 Z 원점이 있을 때) → 위치 저장(save · DIRTY=0 확인 - 비상정지 잠금 중이면 하지 않음) → K2450 · 온도계 · 카메라 닫기 → 스테이지 닫기. 여러 번 불러도 한 번만 한다."""
        with self._shut_lock:
            if self._shut:
                return
            self._shut = True
        self._stop_jobs("종료")                                     # 측정 중에 닫으면 측정부터 멈춘다(정리: 히트건 · 출력 · 쿨러 끔 → 핀 맨 위 · 파일 닫기)
        self._alive = False
        if self._tec["out"] or self.tec_psu is not None:            # TEC 바로 끄기(차단 · 극성 릴레이는 아래 릴레이 끄기가)
            self.tec_off_urgent("종료", cut=False)
        self._heater_why = "종료"
        try:
            if self.stage.connected:
                self._halt_motion("종료")
                self.stage.relays_off(None, prio=0)
        except Exception as e:                                      # noqa: BLE001
            self.logs.app("종료 중 릴레이 끄기 실패 · %s" % e, "error")
            self.logs.exc("종료 · 릴레이 끄기")
        finally:
            self._heater_why = None
        self._park_pin("종료")
        try:
            self.save_position("종료")
        except Exception as e:                                      # noqa: BLE001 - 저장 실패도 닫기는 계속한다(로그에 남긴다)
            self.logs.app("위치 저장 실패 · 종료 · %s: %s" % (type(e).__name__, e), "error")
            self.logs.exc("종료 · 위치 저장")
        for kind in ("k2450", "k2110"):
            self._close_meter(kind)
        for close in (self._close_psu, self._close_pol):
            try:
                close("종료")
            except Exception as e:                                  # noqa: BLE001 - 닫기는 계속한다
                self.logs.app("종료 · TEC 장치 닫기 실패 · %s" % e, "error")
        self.camera.close()
        self.stage.disconnect()
        self.heaterlog.close()
        self.logs.app("종료")


COMMANDS = {
    "connect_stage": "connect_stage", "disconnect_stage": "disconnect_stage",
    "connect_meter": "connect_meter", "disconnect_meter": "disconnect_meter", "devices_refresh": "refresh_devices", "pick_folder": "pick_folder",
    "connect_camera": "connect_camera", "disconnect_camera": "disconnect_camera", "monitor": "monitor",
    "jog": "jog", "goto": "manual_goto", "z_top": "manual_z_top", "set_origin": "set_origin", "motion_stop": "motion_stop",
    "relay_on": "relay_on", "relay_off": "relay_off", "relays_off": "relays_off",
    "heater_on": "manual_heater_on", "heater_off": "manual_heater_off", "heater_element": "manual_heater_element",
    "heater_power": "manual_heater_power", "heater_off_now": "manual_heater_off_now",
    "connect_tec_psu": "connect_tec_psu", "disconnect_tec_psu": "disconnect_tec_psu", "connect_tec_pol": "connect_tec_pol", "disconnect_tec_pol": "disconnect_tec_pol",
    "tec_on": "manual_tec_on", "tec_off": "manual_tec_off", "tec_off_now": "manual_tec_off_now", "tec_power": "manual_tec_power", "tec_read": "tec_read",
    "read_temp": "read_temp", "read_resistance": "read_resistance", "read_pair": "read_pair", "raw": "raw",
    "estop_release": "estop_release", "alarm_clear": "alarm_clear",
    "contact_find": "contact_find", "contact_save": "contact_save", "contact_save_here": "contact_save_here", "contact_lower": "contact_lower",
    # 초기 설정 단계 · 사진 · 좌표 · 샘플(app/prep.py)
    "photo_head_set": "prep.photo_head_set", "marker_check": "prep.marker_check", "photo_take": "prep.photo_take", "plate_set": "prep.plate_set",
    "empty_take": "prep.empty_take", "coord_set": "prep.coord_set", "coord_goto_d": "prep.coord_goto_d", "coord_clear": "prep.coord_clear", "coord_extra_clear": "prep.coord_extra_clear",
    "marker_learn": "prep.marker_learn", "plate_goto": "prep.plate_goto", "coord_add_at": "prep.coord_add_at", "coord_remove": "prep.coord_remove",
    "samples_find": "prep.samples_find", "sample_use": "prep.sample_use", "sample_use_all": "prep.sample_use_all", "sample_goto": "prep.sample_goto",
    "tour_start": "tour.start", "tour_stop": "tour.stop",
    "settings_export": "settings_export", "settings_import_preview": "settings_import_preview", "settings_import_apply": "settings_import_apply",
    "log_bundle": "log_bundle",
    "move_plan": "move_plan", "quit_plan": "quit_plan", "app_quit": "app_quit",
    "focus_find": "prep.focus_find", "focus_nudge": "prep.focus_nudge", "focus_apply": "prep.focus_apply",
    "cooler_only": "prep.cooler_only", "cooler_save": "prep.cooler_save", "cooler_cell": "prep.cooler_cell",
    "sample_rename": "prep.sample_rename", "batch_set": "prep.batch_set",
    # 웨이퍼 측정 점(app/prep.py - 점 하나 = 샘플 하나)
    "wafer_fill": "prep.wafer_fill", "spot_add": "prep.spot_add", "spot_move": "prep.spot_move", "spot_remove": "prep.spot_remove", "spots_clear": "prep.spots_clear",
    # 측정(app/jobs/run.py)
    "run_start": "runner.start", "run_resume": "runner.resume", "run_one": "runner.run_one", "run_stop": "runner.stop", "run_skip": "runner.skip",
    "run_pause_after": "runner.set_pause_after", "run_requeue": "runner.requeue",
    "result_open_folder": "result_open_folder", "result_nas_copy": "result_nas_copy",
    # 온도 시험(app/jobs/temptest.py)
    "temptest_start": "temptest.start", "temptest_stop": "temptest.stop", "temptest_open_folder": "temptest.open_folder",
}

# 온도 시험 중에 거절하는 명령: 자동 측정 · 접촉 탐색 · 쿨러 [켜 보기] · 히트건 수동 버튼 · 개별 릴레이 버튼(시험이 히트건 · 쿨러를 쓴다).
# [전체 끄기] 는 시험을 [정지] 한 뒤 끈다(끄기는 언제나 된다). 비상정지는 명령 줄을 거치지 않는다.
TEMPTEST_BLOCKED = {"run_start", "run_resume", "run_one", "contact_find", "cooler_only", "heater_on", "heater_off", "heater_element", "heater_power",
                    "relay_on", "relay_off", "tec_on", "tec_off", "tec_power", "connect_tec_psu", "disconnect_tec_psu", "connect_tec_pol", "disconnect_tec_pol"}


# 측정 중에도 되는 명령(읽기 · 측정 조작 · 경보 지우기). 그 밖의 명령은 측정 중에 거절한다. 비상정지는 명령 줄을 거치지 않는다.
RUN_ALLOWED = {"heater_off_now", "tec_off_now", "move_plan", "quit_plan", "app_quit", "estop_release", "alarm_clear", "motion_stop", "run_start", "run_stop", "run_skip", "run_pause_after", "run_resume", "run_one", "run_requeue",
               "sample_rename", "batch_set", "result_open_folder", "result_nas_copy", "log_bundle"}

# 자동 순회 중에도 되는 명령(읽기 · 순회 정지 · 이동 정지 · 경보 지우기 · 확인 창). 손으로 하는 이동 · 릴레이 · 측정 · 설정은 막는다(측정 중과 같은 방식).
# 이동 패드 [정지](motion_stop)도 순회를 끝낸다(세대가 바뀌면 남은 단계를 버리고 핀 맨 위). 비상정지는 명령 줄을 거치지 않는다.
TOUR_ALLOWED = {"tour_stop", "motion_stop", "heater_off_now", "tec_off_now", "move_plan", "quit_plan", "app_quit", "estop_release", "alarm_clear",
                "result_open_folder", "result_nas_copy", "temptest_open_folder", "log_bundle"}


def _amp(v):
    """로그용 전류 "15.9 µA"(없으면 —)."""
    if v is None:
        return "—"
    a = abs(float(v))
    for k, u in ((1.0, "A"), (1e-3, "mA"), (1e-6, "µA"), (1e-9, "nA")):
        if a >= k:
            return "%.3g %s" % (v / k, u)
    return "%.3g pA" % (v / 1e-12)


def _volt(v, fmt="%.4f"):
    """로그용 실제 전압 "0.1000 V"(못 읽었으면 —)."""
    return "—" if v is None else (fmt % float(v)) + " V"


def _ohm(v):
    if v is None:
        return "—"
    a = abs(float(v))
    return "%.3g MΩ" % (v / 1e6) if a >= 1e6 else "%.3g kΩ" % (v / 1e3) if a >= 1e3 else "%.3g Ω" % v

__all__ = ["Controller", "COMMANDS", "Rejected", "config_mod"]
