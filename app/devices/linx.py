"""linx.py - TEC 극성 전환. 가열 장치 TEC(heat_source = tec)일 때만 쓴다.

기존 LabVIEW 프로그램은 Uno(COM4)에 LINX 펌웨어(LabVIEW MakerHub)를 올려 12번 핀으로 극성 릴레이를 바꿨다(LOW = 냉각 · HIGH = 가열).
여기서는 그 보드를 그대로 쓴다(펌웨어를 바꾸지 않는다). 명령은 Sync · DigitalWrite 둘뿐이다.

LINX 직렬 패킷(LVMakerHub LINX 펌웨어 LinxListener 의 형식):
  보냄 [0xFF, 길이, 번호 상위, 번호 하위, 명령 상위, 명령 하위, 데이터…, 체크섬]   길이 = 패킷 전체 바이트 수
  받음 [0xFF, 길이, 번호 상위, 번호 하위, 상태, 데이터…, 체크섬]                 길이 = 6 + 데이터 수 · 상태 0 = 성공
  체크섬 = 앞 바이트 전부의 합 & 0xFF · 번호는 보낼 때마다 1 씩(0~65535 에서 돈다)
  Sync = 0x0000 · DigitalWrite = 0x0041 데이터 [핀 수, 핀…, 값(핀 i 는 바이트 i // 8 의 비트 i % 8)]
  예) 12번 HIGH 번호 1: FF 0A 00 01 00 41 01 0C 01 59 → 응답(데이터 없음) FF 06 00 01 00 06 = [FF, 크기 6, 번호 상위, 번호 하위, 상태 0, 체크섬]
      Sync 번호 1 보냄 = FF 07 00 01 00 00 07(이것은 명령 패킷 - 응답이 아니다) · 상태가 0 이 아닌 응답(FF 06 00 01 01 07)은 LinxError
포트를 열면 Uno 가 재시작하므로 OPEN_WAIT_S 기다린 뒤 입력을 비우고 Sync 로 확인한다.
응답이 RESP_S 안에 없거나 체크섬 · 번호 · 상태가 틀리면 입력을 비우고 한 번 다시 보낸다 - 그래도 안 되면 LinxError.
"""

import time

BAUD = 9600
OPEN_WAIT_S = 2.0                   # 포트를 연 뒤 Uno 재시작을 기다리는 시간
RESP_S = 0.5                        # 응답 한도
CMD_SYNC = 0x0000
CMD_DWRITE = 0x0041
HEAT, COOL = "heat", "cool"
POL_NAME = {HEAT: "가열", COOL: "냉각", None: "모름"}


class LinxError(Exception):
    pass


def open_linx(name):
    import serial
    return serial.Serial(name, BAUD, bytesize=8, parity="N", stopbits=1, timeout=0.05, write_timeout=1.0)


def checksum(data):
    return sum(data) & 0xFF


def packet(num, cmd, data=()):
    """보낼 패킷(bytes). num = 패킷 번호(0~65535)."""
    data = list(data)
    body = [0xFF, 7 + len(data), (num >> 8) & 0xFF, num & 0xFF, (cmd >> 8) & 0xFF, cmd & 0xFF] + data
    return bytes(body + [checksum(body)])


def dwrite_data(pins, values):
    """DigitalWrite 데이터: [핀 수, 핀…, 묶은 값]."""
    pins = [int(p) & 0xFF for p in pins]
    packed = [0] * ((len(pins) + 7) // 8)
    for i, v in enumerate(values):
        if v:
            packed[i // 8] |= 1 << (i % 8)
    return [len(pins)] + pins + packed


def parse_reply(buf, num):
    """응답 패킷(bytes) 검사 → 데이터(bytes). 틀리면 LinxError(까닭)."""
    b = bytes(buf)
    if len(b) < 6 or b[0] != 0xFF:
        raise LinxError("응답 형식 틀림")
    if b[1] != len(b):
        raise LinxError("응답 길이 틀림")
    if checksum(b[:-1]) != b[-1]:
        raise LinxError("응답 체크섬 틀림")
    if ((b[2] << 8) | b[3]) != (num & 0xFFFF):
        raise LinxError("응답 번호 틀림")
    if b[4] != 0:
        raise LinxError("응답 상태 %d" % b[4])
    return b[5:-1]


class LinxBoard:
    """LINX 보드 하나(극성 보드). 명령은 한 번에 하나(잠금은 부르는 쪽 - Controller 의 TEC 잠금)."""

    def __init__(self, port, opener=None, sleep=None, clock=None, log=None):
        self.port = port
        self.opener = opener or open_linx
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self.log = log                                  # (글) - serial.log 한 줄
        self.ser = None
        self.num = 0
        self.pins = {}                                  # 핀 → 마지막으로 쓴 값(0 · 1)

    @property
    def is_open(self):
        return self.ser is not None

    def _log(self, text):
        if self.log is not None:
            try:
                self.log("LINX %s · %s" % (self.port, text))
            except Exception:                                       # noqa: BLE001
                pass

    def open(self):
        self.ser = self.opener(self.port)
        self.sleep(OPEN_WAIT_S)
        self._flush()
        try:
            self.sync()
        except LinxError:
            self.close()
            raise
        return self

    def close(self):
        s, self.ser = self.ser, None
        if s is not None:
            try:
                s.close()
            except Exception:                                       # noqa: BLE001
                pass

    def _flush(self):
        s = self.ser
        if s is None:
            return
        try:
            s.reset_input_buffer()
        except Exception:                                           # noqa: BLE001
            pass

    def _read_reply(self):
        """0xFF 로 시작하는 패킷 하나를 RESP_S 안에. 없으면 LinxError."""
        end = self.clock() + RESP_S
        buf = bytearray()
        need = 2
        while self.clock() < end:
            try:
                chunk = self.ser.read(max(1, need - len(buf)))
            except Exception as e:                                  # noqa: BLE001
                raise LinxError("극성 보드 통신 끊김 · %s" % str(e)[:40])
            if not chunk:
                continue
            buf.extend(chunk)
            while buf and buf[0] != 0xFF:
                del buf[0]
            if len(buf) >= 2:
                need = max(2, buf[1])
                if len(buf) >= need:
                    return bytes(buf[:need])
        raise LinxError("응답 없음 · %.1f s" % RESP_S)

    def _send(self, cmd, data=()):
        if self.ser is None:
            raise LinxError("극성 보드 연결 안 됨")
        last = None
        for attempt in (1, 2):
            self.num = (self.num + 1) & 0xFFFF
            pkt = packet(self.num, cmd, data)
            try:
                self.ser.write(pkt)
            except Exception as e:                                  # noqa: BLE001
                raise LinxError("극성 보드 통신 끊김 · %s" % str(e)[:40])
            try:
                rep = self._read_reply()
                out = parse_reply(rep, self.num)
                self._log("%s → %s" % (pkt.hex(" "), rep.hex(" ")))
                return out
            except LinxError as e:
                last = e
                self._log("%s → %s (%d번째)" % (pkt.hex(" "), e, attempt))
                self._flush()
        raise LinxError("극성 보드 %s" % last)

    def sync(self):
        return self._send(CMD_SYNC)

    def digital_write(self, pin, high):
        self._send(CMD_DWRITE, dwrite_data([pin], [1 if high else 0]))
        self.pins[int(pin)] = 1 if high else 0


class TecPolarity:
    """극성 전환 한 곳: set("heat" | "cool"). 방식(tec_polarity_mode)
      linx  = LINX 보드 핀(tec_linx_pin · tec_linx_heat_high)
      relay = Mega 릴레이(tec_polarity_relay · tec_relay_heat_on - relay_fn(번호, 켬) 은 Controller 의 릴레이 함수)
      none  = 극성 고정(가열만 · 냉각 요청은 거절)
    극성은 마지막으로 바꾼 값을 기억한다(모르면 None). 0 V 에서만 부르는 것은 부르는 쪽(Controller)이 지킨다."""

    def __init__(self, cfg, board_fn=None, relay_fn=None):
        self.cfg = cfg
        self.board_fn = board_fn                        # () → LinxBoard | None
        self.relay_fn = relay_fn                        # (번호, 켬) → None
        self.cur = None

    @property
    def mode(self):
        return str(self.cfg["tec_polarity_mode"])

    def can_cool(self):
        return self.mode != "none"

    def ready(self):
        """쓸 수 없으면 까닭(글) · 되면 ""."""
        m = self.mode
        if m == "linx":
            b = self.board_fn() if self.board_fn else None
            return "" if b is not None and b.is_open else "극성 보드 연결 안 됨"
        if m == "relay":
            return "" if int(self.cfg["tec_polarity_relay"]) > 0 else "극성 릴레이 번호 필요"
        return ""

    def set(self, which):
        if which not in (HEAT, COOL):
            raise ValueError(which)
        m = self.mode
        if m == "none":
            if which == COOL:
                raise LinxError("극성 고정 · 냉각 불가")
            self.cur = HEAT
            return
        why = self.ready()
        if why:
            raise LinxError(why)
        if m == "linx":
            high = (which == HEAT) == bool(self.cfg["tec_linx_heat_high"])
            self.cur = None
            self.board_fn().digital_write(int(self.cfg["tec_linx_pin"]), high)
        else:
            on = (which == HEAT) == bool(self.cfg["tec_relay_heat_on"])
            self.cur = None
            self.relay_fn(int(self.cfg["tec_polarity_relay"]), on)
        self.cur = which


__all__ = ["LinxBoard", "LinxError", "TecPolarity", "packet", "parse_reply", "dwrite_data", "checksum", "HEAT", "COOL", "POL_NAME"]
