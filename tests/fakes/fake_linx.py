"""시험용 LINX 보드(옛 Uno · 극성 보드). 시험만 쓴다.

- 직렬 객체처럼 write(bytes) · read(n) · reset_input_buffer() · close() 를 낸다(app.devices.linx.LinxBoard 가 쓰는 것만).
- 패킷: [0xFF, 길이, 번호 상위, 번호 하위, 명령 상위, 명령 하위, 데이터…, 체크섬] → 응답 [0xFF, 6 + n, 번호 상위, 번호 하위, 상태, 데이터…, 체크섬].
  Sync(0x0000) · DigitalWrite(0x0041)만 안다. 체크섬 · 길이가 틀리면 응답하지 않는다(실보드처럼 버린다) · 모르는 명령은 상태 1.
- 포트를 열 때마다 보드가 재시작한다: 핀은 모두 LOW · 재시작 BOOT_S(시험 시계 = 시간 배율) 동안 받은 패킷은 버린다.
- pins = 핀 → 값(0 · 1) · log = (시계, 받은 패킷 hex, 보낸 응답 hex | None) · opened = 연 횟수.
"""

import threading

BOOT_S = 2.0


def _sum(b):
    return sum(b) & 0xFF


class FakeLinxBoard:
    """보드 하나(열 때마다 port() 가 새 직렬 객체를 돌려준다 - 재시작)."""

    def __init__(self, clock, port_name="COM4"):
        self.clock = clock
        self.port_name = port_name
        self.pins = {}
        self.log = []
        self.opened = 0
        self.boot_t = None
        self.fail = {"silent": False, "bad_sum": False}       # silent = 응답 안 함 · bad_sum = 응답 체크섬 틀림
        self.lock = threading.Lock()
        self.cur = None

    def opener(self, name):
        if str(name).upper() != self.port_name.upper():
            raise FileNotFoundError("could not open port %s" % name)
        with self.lock:
            self.opened += 1
            self.pins = {}                                    # 재시작 → 핀 LOW
            self.boot_t = self.clock()
            self.cur = _FakeLinxSerial(self)
        return self.cur

    def handle(self, pkt):
        """받은 패킷 하나 → 응답 bytes | None(버림)."""
        b = bytes(pkt)
        if self.boot_t is not None and self.clock() - self.boot_t < BOOT_S:
            self.log.append((self.clock(), b.hex(" "), None))
            return None
        if len(b) < 7 or b[0] != 0xFF or b[1] != len(b) or _sum(b[:-1]) != b[-1] or self.fail["silent"]:
            self.log.append((self.clock(), b.hex(" "), None))
            return None
        cmd = (b[4] << 8) | b[5]
        data = b[6:-1]
        status = 0
        if cmd == 0x0000:
            pass
        elif cmd == 0x0041:
            n = data[0]
            pins = list(data[1:1 + n])
            vals = data[1 + n:]
            for i, p in enumerate(pins):
                self.pins[p] = (vals[i // 8] >> (i % 8)) & 1
        else:
            status = 1
        rep = [0xFF, 6, b[2], b[3], status]
        s = _sum(rep)
        rep.append((s + 1) & 0xFF if self.fail["bad_sum"] else s)
        out = bytes(rep)
        self.log.append((self.clock(), b.hex(" "), out.hex(" ")))
        return out


class _FakeLinxSerial:
    def __init__(self, board):
        self.board = board
        self.inbuf = bytearray()
        self.rx = bytearray()
        self.open_ = True

    def write(self, data):
        if not self.open_:
            raise OSError("port closed")
        self.inbuf.extend(bytes(data))
        while len(self.inbuf) >= 2:
            if self.inbuf[0] != 0xFF:
                del self.inbuf[0]
                continue
            n = self.inbuf[1]
            if n < 2 or len(self.inbuf) < n:
                break
            pkt = bytes(self.inbuf[:n])
            del self.inbuf[:n]
            rep = self.board.handle(pkt)
            if rep:
                self.rx.extend(rep)
        return len(data)

    def read(self, n=1):
        if not self.open_:
            raise OSError("port closed")
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def reset_input_buffer(self):
        self.rx.clear()

    def close(self):
        self.open_ = False
