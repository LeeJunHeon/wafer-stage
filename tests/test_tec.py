"""가열 장치 TEC(heat_source = tec): GPIB 전원 장치 + 극성(LINX 보드 · Mega 릴레이 · 고정).

시험용 전원 장치(fake_visa.FakePsu - SCPI) · 시험용 LINX 보드(fake_linx) · 열 모델의 TEC 항(lab.tec)을 쓴다.
히트건 시험은 고치지 않는다 - 기본(heatgun)은 lab.tec 이 꺼져 있어 열 모델이 예전과 같다.
"""

import time

import pytest

from app import config as config_mod
from app.devices import linx as linx_mod
from app.devices.psu import first_number
from app.jobs.run import DONE
from app.safety import Rejected
from tests.conftest import SEARCH, alarm_lines, wait_for
from tests.fakes.fake_linx import FakeLinxBoard

PIN = 12


def tec_ctrl(make_ctrl, connect_tec=True, time_scale=20.0, **kw):
    """TEC 세계의 Controller(LINX 시험이 많아 극성 방식을 주지 않으면 linx - 설정 기본은 relay): 전원 장치 주소를 VISA 목록에 넣고 · LINX 보드를 꽂고 ·
    극성은 12번 핀(HIGH = 가열) · relay 면 보드 릴레이에서 읽는다."""
    opts = dict(heat_source="tec", time_scale=time_scale, tec_polarity_mode="linx")
    opts.update(kw)
    return tec_setup(make_ctrl(**opts), connect_tec)


def tec_setup(ctrl, connect_tec=True):
    lab = ctrl.lab
    lab.tec = True
    lab.addrs.append(lab.psu_addr)
    board = FakeLinxBoard(lab.clock, "COM4")
    ctrl.open_linx = board.opener                                   # 극성 보드 여는 자리
    mode = ctrl.cfg["tec_polarity_mode"]
    if mode == "linx":
        lab.tec_pol_fn = lambda: (1 if board.pins.get(PIN) == 1 else -1) if board.opened else 0
    elif mode == "relay":
        n = int(ctrl.cfg["tec_polarity_relay"])
        lab.tec_pol_fn = lambda: 1 if (ctrl.fake_fw and ctrl.fake_fw.relay[n - 1]) else -1
    else:
        lab.tec_pol_fn = lambda: 1
    with lab.lock:
        lab.cell0["T"] = lab.Ts = lab.air = lab.tec_amb
        for c in lab.cells:
            c["T"] = lab.tec_amb
    ctrl.tec_linx = board
    if connect_tec:
        ctrl.connect_tec_psu()
        if mode == "linx":
            ctrl.connect_tec_pol()
    return ctrl


def psu_cmds(ctrl):
    return [c for _t, c in ctrl.lab.psu_log]


# ---------------------------------------------------------------- 순수 함수
def test_linx_packet_bytes():
    """12번 HIGH 번호 1 → FF 0A 00 01 00 41 01 0C 01 59 · Sync 번호 1 = FF 07 00 01 00 00 07(명령) · 데이터 없는 응답 = FF 06 00 01 00 06."""
    assert linx_mod.packet(1, linx_mod.CMD_DWRITE, linx_mod.dwrite_data([12], [1])) == bytes.fromhex("FF0A00010041010C0159")
    assert linx_mod.packet(1, linx_mod.CMD_SYNC) == bytes.fromhex("FF070001000007")
    assert linx_mod.parse_reply(bytes.fromhex("FF0600010006"), 1) == b""
    with pytest.raises(linx_mod.LinxError):
        linx_mod.parse_reply(bytes.fromhex("FF0600010107"), 1)      # 상태 1(실패)
    with pytest.raises(linx_mod.LinxError):
        linx_mod.parse_reply(bytes.fromhex("FF0600010007"), 1)      # 체크섬
    with pytest.raises(linx_mod.LinxError):
        linx_mod.parse_reply(bytes.fromhex("FF0600020007"), 1)      # 번호
    assert linx_mod.dwrite_data([2, 3, 12], [1, 0, 1]) == [3, 2, 3, 12, 0b101]


def test_first_number():
    assert first_number("4.180") == pytest.approx(4.18)
    assert first_number("V1 4.18") == pytest.approx(4.18)
    assert first_number("+4.18E+00") == pytest.approx(4.18)
    assert first_number("I1 0.512") == pytest.approx(0.512)
    assert first_number("4.180V") == pytest.approx(4.18)
    assert first_number("VOLT 4.18") == pytest.approx(4.18)
    assert first_number("없음") is None


def test_defaults_and_problems():
    d = {it.key: it.default for it in config_mod.ITEMS}
    assert d["heat_source"] == "heatgun"
    assert d["tec_polarity_mode"] == "relay" and d["tec_polarity_relay"] == 0       # 실제 장비 = 모터용 Mega 릴레이 · 번호는 현장에서
    assert config_mod.DEFAULT_HISTORY["tec_polarity_mode"] == ["linx"]
    assert d["tec_psu_addr"] == "GPIB0::6::INSTR" and d["tec_max_volt"] == 14.0
    assert d["tec_linx_port"] == "COM4" and d["tec_linx_pin"] == 12 and d["tec_linx_heat_high"] is True
    assert d["tec_precool_pct"] == 15
    assert not config_mod.is_tec(d) and config_mod.is_tec(dict(d, heat_source="tec"))
    v = dict(d, heat_source="tec", tec_polarity_mode="linx", stage_port="COM4")
    assert any("극성 보드 포트" in p for p in config_mod.tec_problems(v))
    v = dict(d, heat_source="tec", tec_cut_relay=int(d["heater_fan_relay"]))
    assert any("겹침" in p for p in config_mod.tec_problems(v))
    assert config_mod.max_c(dict(d, heat_source="tec")) == d["tec_max_c"]
    assert config_mod.max_c(d) == d["heater_max_c"]


# ---------------------------------------------------------------- 연결 · 켜기 · 출력
def test_connect_safe_state_and_home(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    cmds = psu_cmds(ctrl)
    assert cmds[0] == "*IDN?"
    assert "VOLT 0.000" in cmds and "OUTP OFF" in cmds                  # 연결 때 안전 상태
    assert cmds.index("VOLT 0.000") < cmds.index("OUTP OFF")
    assert ctrl.tec_linx.opened == 1 and ctrl.tec_linx.pins.get(PIN) == 1   # 극성 가열(HIGH)
    assert ctrl.tec_pol.cur == linx_mod.HEAT
    st = ctrl.state.snapshot()
    assert st["devices"]["psu"]["state"] == "연결" and st["devices"]["tecpol"]["state"] == "연결"


def test_linx_boot_wait(make_ctrl):
    """보드는 열면 재시작한다: 재시작 2초(시험 시계) 안의 패킷은 버린다 - 앱은 기다린 뒤 Sync 한다(응답 없으면 한 번 다시)."""
    ctrl = tec_ctrl(make_ctrl)
    log = ctrl.tec_linx.log
    assert log and log[0][1].startswith("ff 07") and any(r is not None for _t, _p, r in log)   # Sync → 응답
    assert sum(1 for _t, _p, r in log if r is None) <= 1             # 재시작 대기를 지켰다(시계 해상도로 한 번 버려져도 다시 보내 받는다)
    ctrl.disconnect_tec_pol()
    ctrl.connect_tec_pol()                                           # 다시 열면 핀 LOW 로 재시작 → 가열로 다시 맞춘다
    assert ctrl.tec_linx.opened == 2 and ctrl.tec_linx.pins.get(PIN) == 1


def test_on_power_clamp_and_off_ramp(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    ctrl.run_command("tec_on")
    assert ctrl.lab.psu_out and ctrl.tec_out()
    ctrl.run_command("tec_power", {"pct": 30})
    assert ctrl.lab.psu_v == pytest.approx(4.2)
    ctrl.run_command("tec_power", {"pct": 100})
    assert ctrl.lab.psu_v == pytest.approx(14.0)                    # 최대 전압
    assert max(float(c.split()[1]) for c in psu_cmds(ctrl) if c.startswith("VOLT")) <= 14.0
    r = ctrl.run_command("tec_read")
    assert ctrl.state.snapshot()["heater"]["tec"]["i_read"] == pytest.approx(7.0, abs=0.01)    # 14 V ÷ 2 Ω
    n0 = len(psu_cmds(ctrl))
    ctrl.run_command("tec_off")
    after = psu_cmds(ctrl)[n0:]
    volts = [float(c.split()[1]) for c in after if c.startswith("VOLT")]
    assert len(volts) > 3 and volts == sorted(volts, reverse=True) and volts[-1] == 0.0    # 천천히 내림
    assert after[-1] == "OUTP OFF" and not ctrl.lab.psu_out and not ctrl.tec_out()
    assert r is not None


def test_power_needs_output_on(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    with pytest.raises(Rejected):
        ctrl.run_command("tec_power", {"pct": 20})
    with pytest.raises(Rejected):
        ctrl.run_command("tec_power", {"pct": 150})


def test_flip_only_at_zero_volt_threshold_and_interval(make_ctrl):
    ctrl = tec_ctrl(make_ctrl, tec_flip_min_s=20.0, tec_flip_pct=3.0)
    lab, board = ctrl.lab, ctrl.tec_linx
    seen = []
    orig = board.handle

    def spy(pkt):
        out = orig(pkt)
        if pkt[5] == 0x41:
            seen.append((board.pins.get(PIN), lab.psu_v, lab.psu_out))
        return out
    board.handle = spy
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": 40})
    ctrl.run_command("tec_power", {"pct": -2})                      # 문턱 아래: 극성 그대로 0 V
    assert board.pins.get(PIN) == 1 and lab.psu_v == 0.0
    ctrl.run_command("tec_power", {"pct": -20})                     # 냉각으로 전환
    assert board.pins.get(PIN) == 0 and lab.psu_v == pytest.approx(2.8)
    assert all(v == 0.0 for _p, v, _o in seen)                       # 극성은 언제나 0 V 에서
    ctrl.run_command("tec_power", {"pct": 20})                      # 최소 간격 전: 0 V(냉각 극성 그대로)
    assert board.pins.get(PIN) == 0 and lab.psu_v == 0.0
    t_end = ctrl.clock() + 21.0
    assert wait_for(lambda: ctrl.clock() >= t_end, timeout=10)
    ctrl.run_command("tec_power", {"pct": 20})
    assert board.pins.get(PIN) == 1 and lab.psu_v == pytest.approx(2.8)
    assert all(v == 0.0 for _p, v, _o in seen)
    ctrl.run_command("tec_off_now")


def test_heat_moves_temperature(make_ctrl):
    """열 모델: 가열 극성이면 오르고 냉각 극성이면 주위 아래로 내려간다."""
    ctrl = tec_ctrl(make_ctrl, time_scale=50.0, tec_flip_min_s=0.0)
    lab = ctrl.lab
    t0 = lab.temp()
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": 50})
    assert wait_for(lambda: lab.temp() > t0 + 5.0, timeout=10)
    ctrl.run_command("tec_power", {"pct": -100})
    assert wait_for(lambda: lab.temp() < lab.tec_amb - 1.0, timeout=20)
    ctrl.run_command("tec_off_now")


# ---------------------------------------------------------------- 안전
def test_estop_turns_tec_off(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": 50})
    ctrl.estop("시험")
    assert not ctrl.lab.psu_out and ctrl.lab.psu_v == 0.0 and not ctrl.tec_out()
    assert "estop_tec" not in [a["code"] for a in ctrl.state.snapshot()["alarms"]]
    with pytest.raises(Rejected):
        ctrl.run_command("tec_on")                                   # 비상정지 잠금


def test_cutoff_temperature_trips(make_ctrl):
    ctrl = tec_ctrl(make_ctrl, time_scale=50.0, tec_max_c=30.0, run_heater_off_c=28.0, run_cool_end_c=26.0, run_start_c=25.0)
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": 100})
    assert wait_for(lambda: not ctrl.tec_out(), timeout=20)
    assert not ctrl.lab.psu_out
    assert ctrl.heater_trip and ctrl.heater_trip.startswith("TEC 차단")


def test_cooling_not_cut_by_cutoff(make_ctrl):
    """냉각 출력은 식히는 쪽이라 차단 온도 판정이 끄지 않는다."""
    ctrl = tec_ctrl(make_ctrl, tec_flip_min_s=0.0)
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": -30})
    assert ctrl.safety.element_on_t is None
    ctrl.check_heater()
    assert ctrl.tec_out()
    ctrl.run_command("tec_off_now")


def test_polarity_none_refuses_cool(make_ctrl):
    ctrl = tec_ctrl(make_ctrl, tec_polarity_mode="none")
    assert not ctrl.tec_can_cool()
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": -40})                     # 냉각 불가 → 0
    assert ctrl.lab.psu_v == 0.0 and ctrl.tec_pct() == 0.0
    ctrl.run_command("tec_off_now")


def test_polarity_relay(make_ctrl):
    ctrl = tec_ctrl(make_ctrl, tec_polarity_mode="relay", tec_polarity_relay=6, tec_flip_min_s=0.0)
    fw = ctrl.fake_fw
    ctrl.run_command("tec_on")
    assert fw.relay[5]                                               # 릴레이 켬 = 가열
    ctrl.run_command("tec_power", {"pct": -20})
    assert not fw.relay[5] and ctrl.lab.psu_v == pytest.approx(2.8)
    with pytest.raises(Rejected):
        ctrl.run_command("relay_on", {"n": 6})                       # TEC 릴레이는 개별 버튼 거절
    ctrl.run_command("tec_off_now")


def test_cut_relay(make_ctrl):
    ctrl = tec_ctrl(make_ctrl, tec_cut_relay=7)
    fw = ctrl.fake_fw
    ctrl.run_command("tec_on")
    assert fw.relay[6]
    ctrl.run_command("tec_off")
    assert not fw.relay[6]


# ---------------------------------------------------------------- 명령 막기
def test_heatgun_buttons_refused_in_tec(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    with pytest.raises(Rejected, match="가열 장치 TEC"):
        ctrl.run_command("heater_on")
    with pytest.raises(Rejected, match="히트건 전용"):
        ctrl.run_command("temptest_start", {"mode": "tune"})
    for mode in ("beat", "phase", "trim"):
        with pytest.raises(Rejected, match="히트건 전용"):
            ctrl.run_command("temptest_start", {"mode": mode})


def test_tec_buttons_refused_in_heatgun(make_ctrl):
    ctrl = make_ctrl()
    with pytest.raises(Rejected, match="가열 장치 히트건"):
        ctrl.run_command("tec_on")


def test_heat_source_change_refused_while_on(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    ctrl.run_command("tec_on")
    with pytest.raises(Rejected, match="가열 장치 사용 중"):
        ctrl.update_settings({"heat_source": "heatgun"})
    ctrl.run_command("tec_off_now")
    ctrl.update_settings({"heat_source": "heatgun"})
    assert ctrl.cfg["heat_source"] == "heatgun"


def test_raw_psu_query_only(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    r = ctrl.run_command("raw", {"target": "psu", "line": "*IDN?"})
    assert "PSU" in r["reply"]
    with pytest.raises(Rejected):
        ctrl.run_command("raw", {"target": "psu", "line": "VOLT 5"})
    assert ctrl.lab.psu_v == 0.0


def test_psu_lost_alarms_and_stops(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    ctrl.run_command("tec_on")
    ctrl.lab.psu_fault["dead"] = True
    with pytest.raises(Rejected):
        ctrl.run_command("tec_power", {"pct": 30})
    codes = [a["code"] for a in ctrl.state.snapshot()["alarms"]]
    assert "tec_io" in codes and "tec_off_fail" in codes
    assert not ctrl.tec_out()
    ctrl.lab.psu_fault["dead"] = False


def test_unknown_template_reports_error(make_ctrl):
    """전원 장치가 모르는 명령은 오류 큐에 남는다(시험용 전원 장치는 SCPI 만)."""
    ctrl = tec_ctrl(make_ctrl, tec_cmd_init="SYST:REM")
    assert ctrl.lab.dev["psu"].err                                   # -113 Undefined header
    assert ctrl.state.snapshot()["devices"]["psu"]["state"] == "연결"


def test_heater_state_view(make_ctrl):
    ctrl = tec_ctrl(make_ctrl)
    ctrl.run_command("tec_on")
    ctrl.run_command("tec_power", {"pct": 30})
    ht = ctrl.state.snapshot()["heater"]
    assert ht["source"] == "tec" and ht["tec"]["output"] and ht["tec"]["pct"] == 30.0 and ht["tec"]["polarity"] == "heat"
    ctrl.run_command("tec_off_now")


def test_relay_default_needs_number(make_ctrl):
    """기본 극성 방식(relay)에 번호가 0 이면 켜기 거절 "극성 릴레이 번호 필요"."""
    ctrl = make_ctrl(heat_source="tec", time_scale=20.0)
    assert ctrl.cfg["tec_polarity_mode"] == "relay"
    tec_setup(ctrl)
    with pytest.raises(Rejected, match="극성 릴레이 번호 필요"):
        ctrl.run_command("tec_on")


# ---------------------------------------------------------------- 끝까지 측정 · 온도 시험
FAST = 200.0
POL_RELAY = 6
TEC_RUN = dict(heat_source="tec", tec_polarity_mode="relay", tec_polarity_relay=POL_RELAY, run_cooler_mode="none")


def _one_sample(ready_ctrl, **cfg):
    ctrl = ready_ctrl(time_scale=FAST, **dict(SEARCH, **cfg))           # 접촉은 test_station_first 와 같은 전기 탐색
    if config_mod.is_tec(ctrl.cfg):
        tec_setup(ctrl)
    ctrl.run_command("samples_find")
    use = [s for s in ctrl.prep.samples if s["use"]]
    for s in use[1:]:
        ctrl.run_command("sample_use", {"id": s["id"], "use": False})
    saved = []
    orig = ctrl.save_position

    def spy(why, *a, **k):
        saved.append(why)
        return orig(why, *a, **k)
    ctrl.save_position = spy
    return ctrl, use[0]["id"], saved


def _run_to_end(ctrl, timeout=120):
    ctrl.run_command("run_start")
    assert wait_for(lambda: not ctrl.runner.active, timeout), "측정이 끝나지 않았다"


def _summary(ctrl):
    lines = (ctrl.runner.folder / "summary.csv").read_text(encoding="utf-8-sig").splitlines()
    return [ln.split(",") for ln in lines]


@pytest.mark.parametrize("source", ["heatgun", "tec"])
def test_one_sample_to_end_writes_summary(ready_ctrl, source):
    cfg = dict(TEC_RUN) if source == "tec" else {}
    ctrl, sid, saved = _one_sample(ready_ctrl, **cfg)
    _run_to_end(ctrl)
    it = ctrl.runner.items[sid]
    assert it["status"] == DONE, (it["status"], it["reason"], alarm_lines(ctrl))
    rows = _summary(ctrl)
    assert len(rows) == 2, rows                                      # 머리글 + 1행
    assert ("가열 장치" in rows[0]) == (source == "tec")
    if source == "tec":
        assert rows[1][rows[0].index("가열 장치")] == "TEC"
    assert "측정 끝" in saved, saved


def test_tec_relay_full_run_polarity_at_zero_volt(ready_ctrl):
    ctrl, sid, _saved = _one_sample(ready_ctrl, run_start_c=30.0, run_heater_off_c=85.0, run_cool_end_c=30.0, **TEC_RUN)
    lab, fw = ctrl.lab, ctrl.fake_fw
    flips = []
    orig = fw.on_relay
    prev = {"v": bool(fw.relay[POL_RELAY - 1])}

    def watch(relay, pct):
        on = bool(relay[POL_RELAY - 1])
        if on != prev["v"]:
            prev["v"] = on
            volts = [c for _t, c in lab.psu_log if c.startswith("VOLT")]
            flips.append((on, volts[-1] if volts else None, lab.psu_v))
        if orig is not None:
            orig(relay, pct)
    fw.on_relay = watch
    with lab.lock:
        for c in [lab.cell0] + lab.cells:
            c["T"] = 30.0
    _run_to_end(ctrl, 180)
    it = ctrl.runner.items[sid]
    assert it["status"] == DONE, (it["status"], it["reason"], alarm_lines(ctrl))
    assert flips, "극성 릴레이가 한 번도 바뀌지 않았다(냉각 극성 안 씀)"
    assert all(v == "VOLT 0.000" and pv == 0.0 for _on, v, pv in flips), flips     # 전압이 걸린 채 극성을 바꾸지 않는다
    head = (ctrl.runner.folder / (it["name"] + "_0.10V_control.csv")).read_text(encoding="utf-8-sig").splitlines()[0].split(",")
    assert head[-2:] == ["극성", "TEC 전압(V)"], head
    cmds = [c for _t, c in lab.psu_log if c.startswith(("VOLT", "OUTP"))]
    assert cmds[-2:] == ["VOLT 0.000", "OUTP OFF"], cmds[-6:]
    assert not lab.psu_out


def test_tec_precool_steps_up_when_stalled(ready_ctrl):
    """주위 24 °C · 시작 20 °C: 예비 냉각 15 % 는 약 20.9 °C 에서 정체 → 출력을 한 단 올려 시작 온도에 닿고 측정이 이어진다."""
    ctrl, sid, _saved = _one_sample(ready_ctrl, run_start_c=20.0, run_heater_off_c=40.0, run_cool_end_c=30.0, **TEC_RUN)
    _run_to_end(ctrl, 180)
    it = ctrl.runner.items[sid]
    assert it["status"] == DONE, (it["status"], it["reason"], alarm_lines(ctrl))
    assert any("TEC 예비 냉각 출력 15 → 30 %" in ln for ln in ctrl.logs.recent) or \
        "TEC 예비 냉각 출력 15 → 30 %" in _app_log(ctrl), "출력 단계 상승 로그 없음"


def _app_log(ctrl):
    p = ctrl.logs.root / time.strftime("%Y-%m-%d") / "app.log"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def test_tec_env_fit_saves_tec_table_only(make_ctrl):
    ctrl = tec_ctrl(make_ctrl, time_scale=FAST, tec_polarity_mode="relay", tec_polarity_relay=POL_RELAY, temp_test_coolers=[],
                    run_heater_off_c=60.0, run_cool_end_c=35.0, run_start_c=30.0)
    ctrl.lab.world = None
    hg = {k: ctrl.cfg[k] for k in ("heat_curve", "heat_model_k", "heat_model_tau_s", "heat_model_theta_s")}
    assert not ctrl.cfg["tec_curve"]
    ctrl.run_command("temptest_start", {"mode": "env"})
    assert ctrl.temptest.active
    assert wait_for(lambda: not ctrl.temptest.active, 180), "환경 맞추기가 끝나지 않았다"
    t = ctrl.temptest
    assert t.result == "완료" or str(t.result).startswith("완료"), (t.result, t.notes, alarm_lines(ctrl))
    assert ctrl.cfg["tec_curve"], "TEC 표 저장 안 됨"
    assert {k: ctrl.cfg[k] for k in hg} == hg                        # 히트건 표 · 모델은 그대로
