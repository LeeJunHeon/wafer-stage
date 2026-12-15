"""state.py - 화면에 보낼 모든 것을 한 덩어리로 둔다. 바뀔 때마다 구독자(WebSocket)에게 알린다.

경보(alarms)는 여기 한 곳에만 쌓는다(등급: 주의 · 경보). 같은 경보를 다른 곳에 따로 두지 않는다.
watch(keys, fn): 맨 위 이름(devices · homed · …) 중 하나가 실제로 바뀌면 fn() 을 부른다 - 다른 값에서 나오는 화면 값(측정 시작 조건 gate)을
그 순간 다시 계산하는 자리다. 바꾼 쪽 스레드에서, 상태 잠금을 놓은 뒤에 부른다(잠금 순서가 엉켜 멈추지 않게). 값이 같으면 부르지 않는다.
"""

import threading
import time

NOTICE, ALARM = "주의", "경보"
DEVICES = ("stage", "k2110", "k2450", "camera", "psu", "tecpol")      # psu · tecpol = 가열 장치 TEC 일 때만 쓰는 전원 장치 · 극성 보드
DEV_NAMES = {"stage": "스테이지", "k2110": "온도계 K2110", "k2450": "저항계 K2450", "camera": "카메라", "psu": "TEC 전원 장치", "tecpol": "TEC 극성 보드"}


class State:
    def __init__(self):
        self._lock = threading.RLock()
        self._subs = []
        self._watch = []                                             # (맨 위 이름들, fn)
        self.version = 0
        self.d = {
            "devices": {k: {"name": DEV_NAMES[k], "state": "끊김", "why": "", "target": "", "info": ""} for k in DEVICES},
            "pos": {"x": None, "y": None, "z": None},               # mm. 모르면 None
            "homed": {"x": False, "y": False, "z": False},
            "dirty": None,
            "relays": [None] * 10,                                   # True 켜짐 · False 꺼짐 · None 모름
            "temp": {"value": None, "time": None},                   # °C · 읽은 시각(epoch)
            "resistance": {"ohm": None, "current": None, "volt": None, "four_wire": None, "time": None, "volt_meas": None, "volt_bad": False},
            "estop_locked": False,
            "estop_hold": False,                                     # 비상정지 직후(2초): 이 동안은 해제를 받지 않는다 - 화면은 해제 버튼을 꺼 둔다
            "heater_on_since": None,                                 # 히트건(송풍 또는 열선)을 켠 시각(epoch) · 꺼져 있으면 None
            "heater": {"fan": None, "element": None, "fan_off_at": None},   # 송풍 · 열선(True · False · None 모름) · 송풍을 끌 시각(epoch)
            "quit_ask": 0,                                           # 창 X 를 누를 때마다 올라간다 → 화면이 종료 확인 창(quit_plan)을 띄운다
            "stage_mem": {"code": None, "text": ""},                 # 연결 때 배너의 EEPROM 상태(restored · unsaved · none) · 초기 설정 2 의 한 줄
            "alarms": [],
            "busy": "",                                              # 지금 하는 일(이동 중 등)
            "move": None,                                            # 이동 중 정보 {what, target{x,y,z mm}, pending{axis,mm}} - 끝나면 None
            "monitor": False,                                        # 1 초마다 계속 읽기
            "cfg": {},                                               # 화면이 쓰는 설정 일부
            "hw": {},                                                # 화면 설명에 쓰는 고정 값(끝단 접촉 원점의 미는 거리 · 물러나는 거리 mm)
            "devlist": {"busy": False, "t": None, "ports": [], "visa": [], "cameras": [], "note": ""},   # 장비 연결의 선택 목록([새로고침] 이 채운다)
            "can_pick_folder": False,                                # 폴더 선택 창을 쓸 수 있는가(창으로 실행했을 때만)
            "prep": None,                                            # 초기 설정 단계 상태(app/prep.py view)
            "samples": [],                                           # 찾은 샘플 목록
            "wafer": None,                                           # 인식한 웨이퍼(판 mm · 화면 vcenter · voutline · 가장자리 여유 원 반지름 edge_r) · 없으면 None
            "run": None,                                             # 측정 진행(app/jobs/run.py view). 점 데이터는 넣지 않는다
            "temptest": None,                                        # 온도 시험 진행 · 결과(app/jobs/temptest.py view). 점 데이터는 넣지 않는다
            "tour": None,                                            # 자동 순회 진행 · 결과(app/jobs/tour.py view)
        }

    # ---- 읽기 ----
    def snapshot(self) -> dict:
        import copy
        with self._lock:
            out = copy.deepcopy(self.d)
            out["version"] = self.version
            out["time"] = time.time()
            return out

    def get(self, *path):
        with self._lock:
            v = self.d
            for p in path:
                v = v[p]
            return v

    # ---- 쓰기 ----
    def set(self, *path_and_value):
        """set("pos", "x", 1.0) - 마지막 인자가 값."""
        *path, value = path_and_value
        with self._lock:
            node = self.d
            for p in path[:-1]:
                node = node[p]
            if node[path[-1]] == value:
                return
            node[path[-1]] = value
            self._bump()
        self._changed(path[0])

    def update(self, section: str, **kw):
        with self._lock:
            node = self.d[section]
            changed = False
            for k, v in kw.items():
                if node.get(k) != v:
                    node[k] = v
                    changed = True
            if changed:
                self._bump()
        if changed:
            self._changed(section)

    def set_device(self, key: str, state: str, why: str = "", target: str = "", info: str = ""):
        with self._lock:
            dev = self.d["devices"][key]
            changed = (dev["state"], dev["why"], dev["target"], dev["info"]) != (state, why, target, info)
            if changed:
                dev.update(state=state, why=why, target=target, info=info)
                self._bump()
        if changed:
            self._changed("devices")

    # ---- 바뀌면 다시 계산하는 값 ----
    def watch(self, keys, fn):
        """keys(맨 위 이름들) 중 하나가 바뀌면 fn() 을 부른다(바꾼 쪽 스레드 · 상태 잠금 밖)."""
        self._watch.append((frozenset(keys), fn))

    def _changed(self, key):
        for keys, fn in list(self._watch):
            if key in keys:
                fn()

    # ---- 경보 ----
    def alarm(self, code: str, text: str, level: str = ALARM, dismiss: bool = False):
        """같은 code 는 하나만 둔다(문구 · 등급만 갱신). dismiss = 사람이 [지우기] 로 지울 수 있는 알림(한 번 알려 주면 되는 주의)."""
        with self._lock:
            for a in self.d["alarms"]:
                if a["code"] == code:
                    if (a["text"], a["level"]) != (text, level):
                        a.update(text=text, level=level, time=time.time(), dismiss=bool(dismiss))
                        self._bump()
                    return
            self.d["alarms"].append({"code": code, "text": text, "level": level, "time": time.time(), "dismiss": bool(dismiss)})
            self._bump()

    def clear_alarm(self, *codes: str):
        with self._lock:
            n = len(self.d["alarms"])
            self.d["alarms"] = [a for a in self.d["alarms"] if a["code"] not in codes]
            if len(self.d["alarms"]) != n:
                self._bump()

    def has_alarm(self, code: str) -> bool:
        with self._lock:
            return any(a["code"] == code for a in self.d["alarms"])

    # ---- 구독 ----
    def subscribe(self, fn):
        self._subs.append(fn)

    def unsubscribe(self, fn):
        if fn in self._subs:
            self._subs.remove(fn)

    def _bump(self):
        self.version += 1
        for fn in list(self._subs):
            try:
                fn()
            except Exception:                       # noqa: BLE001 - 구독자 오류가 제어를 막지 않는다
                pass
