# FENIX CFS 2 dryer control for the K2 open (Kalico) firmware.
#
# Frames decoded from stock Creality logs on our own printers:
#   SET_DRY_MODE 0x18 payload [mode 1/0][side 1-2][temp C][0x00][minutes hi][minutes lo]
#   -> reply status 0x00.
#   GET_BOX_STATE 0x0A on a CFS 2 returns 13 bytes: the original 6, then
#   [6] flags (bit0 AC, bit2 left fan, bit3 right fan), [7] temp_left,
#   [8] hum_left, [9] fault_left, [10] temp_right, [11] hum_right, [12] fault_right.
#
# Two layers:
#   1. Raw commands (unchanged behaviour): FENIX_DRY, FENIX_DRY_STATUS.
#   2. FENIX_DRYER: an automatic dry-then-hold routine per side.
#        DRY   - dry_temp (85 C) until dry_hours, or earlier once humidity has
#                been at or below hold_humidity for dry_settle_minutes after
#                min_dry_hours.
#        HOLD  - hold_temp (55 C) to keep the spool dry.
#        BOOST - humidity above boost_humidity while holding: back to dry_temp
#                for at least boost_min_minutes, until humidity is back at or
#                below hold_humidity. Then HOLD again.
#        OFF / FAULT.
#
# Impact notes (FENIX_DRYHOLD_20261218, full analysis in PG
# open_firmware_dryer_thermostat_design_2026-12-18):
#   - Readings come from box.box_replies, which box.py refreshes on its own poll.
#     This module never sends GET_BOX_STATE: a state query can return queued
#     slot events, and reading one here would hide it from box.py.
#   - Only SET_DRY_MODE is sent, on a phase change and every refresh_minutes.
#     The serial_485 queue serialises it with box.py traffic; we also wait
#     while a box operation (load, unload, cut) is running.
#   - Fail-safe: each command asks the CFS 2 for refresh_minutes +
#     failsafe_margin_minutes only. If Klipper stops, the dryer switches itself
#     off within that time instead of running for 24 h.
#   - The timer never raises; every error is logged and reported in status.
#   - State persists in printer_data/fenix_dryer_state.json so a restart
#     resumes the same phase.
import json
import logging
import os
import time

CMD_DRY = 0x18
CMD_GET_DRY = 0x19  # reply [bin][mode][temp][hum][min_hi][min_lo]
STATE_LEN = 13
PHASES = ("off", "dry", "hold", "boost", "fault")


def _decode_dryer(payload):
    p = bytes(payload or b"")
    if len(p) < STATE_LEN:
        return None
    return {
        "temp": p[0] if p[0] < 128 else p[0] - 256,
        "hum": p[1],
        "ac": bool(p[6] & 1),
        "fan_left": bool(p[6] & 4),
        "fan_right": bool(p[6] & 8),
        "temp_left": p[7], "hum_left": p[8], "fault_left": p[9],
        "temp_right": p[10], "hum_right": p[11], "fault_right": p[12],
    }


def _side_key(side):
    return "left" if side == 1 else "right"


class FenixDry:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        # Routine settings (printer.cfg / overrides.cfg [fenix_dry]).
        self.addr = config.getint('box_address', 1, minval=1, maxval=4)
        self.dry_temp = config.getint('dry_temp', 85, minval=40, maxval=85)
        self.hold_temp = config.getint('hold_temp', 55, minval=40, maxval=85)
        self.dry_hours = config.getfloat('dry_hours', 10., minval=0.5, maxval=96.)
        self.min_dry_hours = config.getfloat('min_dry_hours', 4., minval=0., maxval=48.)
        self.dry_settle_minutes = config.getint('dry_settle_minutes', 60, minval=0)
        self.hold_humidity = config.getint('hold_humidity', 15, minval=1, maxval=99)
        self.boost_humidity = config.getint('boost_humidity', 20, minval=1, maxval=99)
        self.boost_min_minutes = config.getint('boost_min_minutes', 120, minval=0)
        self.refresh_minutes = config.getint('refresh_minutes', 60, minval=5, maxval=600)
        self.failsafe_margin = config.getint('failsafe_margin_minutes', 60, minval=5, maxval=600)
        self.check_seconds = config.getfloat('check_seconds', 60., minval=10.)
        self.sides = [int(s) for s in config.get('sides', '1,2').split(',') if s.strip()]
        # FENIX_DRY_AUTOSIDE_20261222 (VIKI): a side dries only while one of its
        # slots holds a spool (side 1 = slots A+B, side 2 = C+D). A spool put
        # in an idle side starts DRY then HOLD; an emptied side switches off.
        # FENIX_DRYER ACTION=STOP keeps that side off until it is emptied.
        self.auto_sides = config.getboolean('auto_sides', True)
        if self.boost_humidity <= self.hold_humidity:
            raise config.error("fenix_dry: boost_humidity must be above hold_humidity")
        data_dir = os.path.expanduser('~/printer_data')
        if not os.path.isdir(data_dir):
            data_dir = os.path.dirname(config.get_printer().get_start_args().get(
                'config_file', '/tmp/x'))
        self.state_path = config.get(
            'state_file', os.path.join(data_dir, 'fenix_dryer_state.json'))
        self.last = {}          # addr -> decoded raw dryer state
        self.sides_state = {}   # side -> dict(phase, since, settle_since, sent_at, sent, error)
        self.last_error = None
        self._load_state()
        self.gcode.register_command('FENIX_DRY', self.cmd_dry,
                                    desc="CFS 2 dryer raw on/off")
        self.gcode.register_command('FENIX_DRY_STATUS', self.cmd_status,
                                    desc="CFS 2 dryer status")
        self.gcode.register_command('FENIX_DRYER', self.cmd_dryer,
                                    desc="CFS 2 dry-then-hold routine: "
                                         "ACTION=START|HOLD|STOP|STATUS [SIDE=1|2]")
        # FENIX_CFS_VERSION_20261221 (VIKI): read-only firmware/serial query.
        # FENIX_DRY_RAW_20261223 (VIKI): diagnostics - send one raw CFS 2 frame
        # (func + data bytes) and print the reply, to map the right chamber.
        self.gcode.register_command('FENIX_DRY_RAW', self.cmd_dry_raw,
                                    desc="FENIX_DRY_RAW ADDR=n CMD=0x18 DATA=01,00,55,00,00,3c")
        self.gcode.register_command('FENIX_CFS_VERSION', self.cmd_version,
                                    desc="Read CFS firmware version (0x14, 0xF0)")
        self.printer.register_event_handler('klippy:ready', self._on_ready)
        self.timer = None

    # ------------------------------------------------------------------ state
    def _load_state(self):
        try:
            with open(self.state_path) as f:
                data = json.load(f)
            for side, st in data.get('sides', {}).items():
                if st.get('phase') in PHASES:
                    self.sides_state[int(side)] = st
        except (OSError, ValueError, TypeError, AttributeError):
            self.sides_state = {}

    def _save_state(self):
        try:
            tmp = self.state_path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump({'sides': {str(k): v for k, v in self.sides_state.items()}}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            logging.exception("fenix_dry: could not save state")

    def _side(self, side):
        return self.sides_state.setdefault(side, {
            'phase': 'off', 'since': time.time(), 'settle_since': None,
            'sent_at': 0., 'sent': None, 'error': None})

    def _set_phase(self, side, phase, why):
        st = self._side(side)
        if st['phase'] != phase:
            logging.info("fenix_dry: side %d %s -> %s (%s)", side, st['phase'], phase, why)
            self.gcode.respond_info("FENIX_DRYER side %d: %s -> %s (%s)" % (
                side, st['phase'], phase, why))
            st['phase'] = phase
            st['since'] = time.time()
            st['settle_since'] = None
            st['sent_at'] = 0.  # send now
            self._save_state()

    # -------------------------------------------------------------- hardware
    def _box(self):
        return self.printer.lookup_object('box', None)

    def _driver(self, addr):
        box = self._box()
        return None if box is None else getattr(box, 'drivers', {}).get(addr)

    def _cached(self, addr):
        """Dryer bytes from box.py's own poll; no bus traffic."""
        box = self._box()
        reply = (getattr(box, 'box_replies', None) or {}).get(addr) if box else None
        if reply is None or getattr(reply, 'slot_events', None) is not None:
            return None
        st = _decode_dryer(getattr(reply, 'payload', None))
        if st is not None:
            self.last[addr] = st
        return st

    def _send(self, addr, side, mode, temp, minutes):
        drv = self._driver(addr)
        if drv is None:
            raise RuntimeError("box %d is not online" % addr)
        if mode == 0:
            temp, minutes = 0, 0
        # FENIX_DRY_BINFIX_20261223 (VIKI): the CFS 2 frame is [bin][mode], not
        # [mode][bin]. Proven on K2-1 with GET_DRY_MODE 0x19: our old order sent
        # every command to bin 1 (left) - NUM=2 became "mode 2 on the left" and
        # STOP (mode 0) became bin 0, which the box ignores. bin 1 = left (A/B),
        # 2 = right (C/D); mode 0 off, 1 timed dry (counts down). Byte 3 = target
        # humidity 20-60 % (0 -> box default 35 %).
        payload = (side, mode, temp, 0, (minutes >> 8) & 0xFF, minutes & 0xFF)
        frame = drv._exchange(CMD_DRY, payload, 2.0)
        ok = bool(frame) and len(frame) >= 5 and frame[3] == 0x00 and frame[4] == CMD_DRY
        msg = "FENIX_DRY addr=%d num=%d mode=%d temp=%d time=%d -> %s (%s)" % (
            addr, side, mode, temp, minutes, "OK" if ok else "FAILED",
            bytes(frame or b"").hex())
        logging.info(msg)
        return ok, msg

    # ------------------------------------------------------------- routine
    def _on_ready(self):
        self.timer = self.reactor.register_timer(
            self._tick, self.reactor.monotonic() + 15.)

    def _tick(self, eventtime):
        try:
            self._run_routine()
            self.last_error = None
        except Exception as exc:  # never let the timer take Klipper down
            self.last_error = str(exc)
            logging.exception("fenix_dry: routine error")
        return eventtime + self.check_seconds

    def _side_spooled(self, side):
        """True/False from the box's slot presence; None when unknown."""
        box = self._box()
        snap = getattr(box, 'snapshot', None) if box else None
        mask = getattr(snap, 'slot_mask', None) if snap else None
        if mask is None or not getattr(snap, 'data_ready', False):
            return None
        local = (mask >> ((self.addr - 1) * 4)) & 0x0F
        bits = 0x03 if side == 1 else 0x0C
        return bool(local & bits)

    def _auto_sides(self):
        for side in self.sides:
            spooled = self._side_spooled(side)
            if spooled is None:
                continue
            st = self._side(side)
            phase = st.get('phase')
            if not spooled:
                st['manual_off'] = False
                if phase in ('dry', 'hold', 'boost'):
                    self._set_phase(side, 'off', "no spool in this side")
                    self._safe_off(side)
            elif phase in (None, 'off') and not st.get('manual_off'):
                self._set_phase(side, 'dry', "spool present")
                self._apply(side)

    def _run_routine(self):
        if self.auto_sides:
            box = self._box()
            if box is None or not getattr(box, 'operation_depth', 0):
                self._auto_sides()
        active = [s for s, st in self.sides_state.items()
                  if st.get('phase') in ('dry', 'hold', 'boost')]
        if not active:
            return
        box = self._box()
        if box is not None and getattr(box, 'operation_depth', 0):
            return  # a load/unload/cut is running; try next tick
        st_raw = self._cached(self.addr)
        now = time.time()
        for side in active:
            st = self._side(side)
            if st_raw is None:
                st['error'] = "no CFS 2 dryer state yet"
                continue
            key = _side_key(side)
            hum = st_raw['hum_' + key]
            if st_raw['fault_' + key]:
                st['error'] = "dryer fault code %d" % st_raw['fault_' + key]
                self._set_phase(side, 'fault', st['error'])
                self._safe_off(side)
                continue
            phase = st['phase']
            age_h = (now - st['since']) / 3600.
            if phase == 'dry':
                if hum <= self.hold_humidity:
                    st['settle_since'] = st.get('settle_since') or now
                else:
                    st['settle_since'] = None
                settled = (st['settle_since'] is not None and
                           now - st['settle_since'] >= self.dry_settle_minutes * 60)
                if age_h >= self.dry_hours:
                    self._set_phase(side, 'hold', "dried %.1f h" % age_h)
                elif age_h >= self.min_dry_hours and settled:
                    self._set_phase(side, 'hold', "humidity %d%% held %d min" % (
                        hum, self.dry_settle_minutes))
            elif phase == 'hold':
                if hum > self.boost_humidity:
                    self._set_phase(side, 'boost', "humidity %d%% > %d%%" % (
                        hum, self.boost_humidity))
            elif phase == 'boost':
                if (now - st['since'] >= self.boost_min_minutes * 60
                        and hum <= self.hold_humidity):
                    self._set_phase(side, 'hold', "humidity back to %d%%" % hum)
            # FENIX_DRY_SELFHEAL_20261222 (VIKI): a CFS 2 load/unload can switch
            # its dryer off while ours still says on (PRO-3 12/22: fans off,
            # 43 C during HOLD 55). Fan off and 10 C under target on three
            # checks in a row -> send the command again now.
            # FENIX_DRY_BINFIX_20261223: ask the box whether this bin is really
            # drying (GET_DRY_MODE 0x19 -> [bin][mode]...). The fan flag reads
            # True on cold bins, so the old fan test never fired on them.
            target = self._target(st['phase'])
            box_mode = self._box_mode(side)
            off_in_box = (box_mode == 0)
            cold = st_raw['temp_' + key] < target - 10
            if off_in_box or (cold and box_mode is None):
                st['cold_checks'] = st.get('cold_checks', 0) + 1
            else:
                st['cold_checks'] = 0
            if st['cold_checks'] >= 3:
                logging.info("fenix_dry: side %d dryer found off (%d C, target %d); resending",
                             side, st_raw['temp_' + key], target)
                st['cold_checks'] = 0
                st['sent_at'] = 0.
                st['sent'] = None
            self._apply(side)

    def _box_mode(self, side):
        """The bin's dry mode as the CFS 2 reports it (0 = off), or None."""
        try:
            drv = self._driver(self.addr)
            if drv is None:
                return None
            frame = drv._exchange(CMD_GET_DRY, (side,), 2.0)
            if frame and len(frame) >= 7 and frame[4] == CMD_GET_DRY and frame[5] == side:
                return frame[6]
        except Exception:
            logging.exception("fenix_dry: GET_DRY_MODE failed")
        return None

    def _target(self, phase):
        return self.dry_temp if phase in ('dry', 'boost') else self.hold_temp

    def _apply(self, side):
        st = self._side(side)
        if st['phase'] not in ('dry', 'hold', 'boost'):
            return
        temp = self._target(st['phase'])
        due = time.time() - st.get('sent_at', 0.) >= self.refresh_minutes * 60
        if not due and st.get('sent') == temp:
            return
        minutes = self.refresh_minutes + self.failsafe_margin
        ok, msg = self._send(self.addr, side, 1, temp, minutes)
        if ok:
            st['sent_at'] = time.time()
            st['sent'] = temp
            st['error'] = None
        else:
            st['error'] = msg
        self._save_state()

    def _safe_off(self, side):
        try:
            self._send(self.addr, side, 0, 0, 0)
        except Exception:
            logging.exception("fenix_dry: off failed")

    # -------------------------------------------------------------- gcode
    def _addr_driver(self, gcmd):
        addr = gcmd.get_int('ADDR', 1, minval=1, maxval=4)
        if self._driver(addr) is None:
            raise gcmd.error("FENIX_DRY: box %d is not online" % addr)
        return addr

    def cmd_dry(self, gcmd):
        addr = self._addr_driver(gcmd)
        num = gcmd.get_int('NUM', 1, minval=1, maxval=2)
        mode = gcmd.get_int('MODE', 1, minval=0, maxval=1)
        temp = gcmd.get_int('TEMP', 85, minval=0, maxval=85)
        minutes = gcmd.get_int('TIME', 1440, minval=0, maxval=1440)
        try:
            ok, msg = self._send(addr, num, mode, temp, minutes)
        except Exception as exc:
            raise gcmd.error("FENIX_DRY: %s" % exc)
        if not ok:
            raise gcmd.error(msg)
        gcmd.respond_info(msg)

    def cmd_dry_raw(self, gcmd):
        addr = self._addr_driver(gcmd)
        cmd = int(gcmd.get('CMD', '0x19'), 0)
        if cmd not in (0x18, 0x19, 0x1a, 0x1b, 0x1c, 0x1d, 0x1e):
            raise gcmd.error("FENIX_DRY_RAW: CMD must be 0x18-0x1e")
        data = gcmd.get('DATA', '')
        payload = tuple(int(x, 16) & 0xFF for x in data.split(',') if x.strip())
        frame = self._driver(addr)._exchange(cmd, payload, 2.0)
        msg = "FENIX_DRY_RAW addr=%d cmd=0x%02x data=%s -> %s" % (
            addr, cmd, ",".join("%02x" % b for b in payload),
            bytes(frame or b"").hex() or "no reply")
        logging.info(msg)
        gcmd.respond_info(msg)

    def cmd_version(self, gcmd):
        """FENIX_CFS_VERSION [ADDR=n]: stock sends 0x14 at every connect;
        0xF0 is read-only. Neither changes box state."""
        box = self.printer.lookup_object('box', None)
        drivers = getattr(box, 'drivers', {}) if box else {}
        want = gcmd.get_int('ADDR', 0, minval=0, maxval=4)
        addrs = [want] if want else sorted(drivers)
        if self.printer.lookup_object('print_stats').state == 'printing':
            raise gcmd.error("FENIX_CFS_VERSION: not while printing")
        for addr in addrs:
            drv = drivers.get(addr)
            if drv is None:
                gcmd.respond_info("box %d: not online" % addr)
                continue
            out = []
            for cmd, payload in ((0x14, ()), (0xF0, (0,))):
                try:
                    frame = drv._exchange(cmd, payload, 2.0)
                except Exception as exc:
                    out.append("0x%02x error %s" % (cmd, exc))
                    continue
                frame = bytes(frame or b"")
                body = frame[5:-1] if len(frame) > 6 else b""
                text = ''.join(chr(c) if 32 <= c < 127 else '.' for c in body)
                out.append("0x%02x %r raw=%s" % (cmd, text, frame.hex()))
                logging.info("FENIX_CFS_VERSION addr=%d %s", addr, out[-1])
            gcmd.respond_info("box %d: %s" % (addr, " | ".join(out)))

    def cmd_status(self, gcmd):
        addr = gcmd.get_int('ADDR', 1, minval=1, maxval=4)
        st = self._cached(addr)
        if st is None:
            raise gcmd.error("FENIX_DRY_STATUS: no CFS 2 dryer state cached for box %d yet"
                             % addr)
        gcmd.respond_info("FENIX_DRY_STATUS addr=%d %s" % (addr, st))

    def cmd_dryer(self, gcmd):
        action = gcmd.get('ACTION', 'STATUS').upper()
        side_arg = gcmd.get_int('SIDE', 0, minval=0, maxval=2)
        if action == 'SET':
            # FENIX_DRY_SET_20261222: change thresholds without a restart
            # (until the next restart; overrides.cfg holds the lasting values).
            self.hold_humidity = gcmd.get_int('HOLD_HUMIDITY', self.hold_humidity, minval=1, maxval=99)
            self.boost_humidity = gcmd.get_int('BOOST_HUMIDITY', self.boost_humidity, minval=1, maxval=99)
            self.dry_hours = gcmd.get_float('DRY_HOURS', self.dry_hours, minval=0.5, maxval=96.)
            self.min_dry_hours = gcmd.get_float('MIN_DRY_HOURS', self.min_dry_hours, minval=0., maxval=96.)
            self.dry_temp = gcmd.get_int('DRY_TEMP', self.dry_temp, minval=40, maxval=85)
            self.hold_temp = gcmd.get_int('HOLD_TEMP', self.hold_temp, minval=40, maxval=85)
        sides = [side_arg] if side_arg else list(self.sides)
        try:
            self._dryer_action(action, sides)
        except self.printer.command_error:
            raise
        except Exception as exc:  # anything else would shut Klipper down
            raise gcmd.error("FENIX_DRYER: %s" % exc)
        self._report(gcmd, sides)

    def _dryer_action(self, action, sides):
        if action in ('START', 'HOLD', 'STOP'):
            for s in sides:
                self._side(s)['error'] = None
        # FENIX_DRY_BINFIX_20261223: a START/HOLD always reaches the box (the old
        # code skipped it when it believed the same temperature was already sent).
        if action == 'START':
            for s in sides:
                self._side(s)['manual_off'] = False
                self._side(s)['sent'] = None
                self._set_phase(s, 'dry', "START")
                self._apply(s)
        elif action == 'HOLD':
            for s in sides:
                self._side(s)['sent'] = None
                self._set_phase(s, 'hold', "HOLD")
                self._apply(s)
        elif action == 'STOP':
            for s in sides:
                self._side(s)['manual_off'] = True
                self._side(s)['sent'] = None
                self._set_phase(s, 'off', "STOP")
                self._save_state()
                ok, msg = self._send(self.addr, s, 0, 0, 0)
                if not ok:
                    raise self.printer.command_error(msg)
        elif action == 'SET':
            pass  # handled in cmd_dryer
        elif action != 'STATUS':
            raise self.printer.command_error(
                "FENIX_DRYER: ACTION must be START, HOLD, STOP, SET or STATUS")

    def _report(self, gcmd, sides):
        raw = self._cached(self.addr)
        lines = []
        for s in sorted(set(sides) | set(self.sides_state)):
            st = self._side(s)
            k = _side_key(s)
            lines.append("side %d %s target %s temp %s hum %s%s" % (
                s, st['phase'],
                self._target(st['phase']) if st['phase'] in ('dry', 'hold', 'boost') else '-',
                raw and raw['temp_' + k], raw and raw['hum_' + k],
                (" ERROR " + st['error']) if st.get('error') else ""))
        gcmd.respond_info("FENIX_DRYER\n" + "\n".join(lines))

    def get_status(self, eventtime):
        sides = {}
        for s, st in self.sides_state.items():
            sides[str(s)] = {
                'phase': st.get('phase'),
                'target': self._target(st['phase'])
                if st.get('phase') in ('dry', 'hold', 'boost') else 0,
                'since': st.get('since'),
                'error': st.get('error'),
            }
        return {'last': self.last, 'sides': sides, 'error': self.last_error,
                'settings': {'dry_temp': self.dry_temp, 'hold_temp': self.hold_temp,
                             'dry_hours': self.dry_hours,
                             'hold_humidity': self.hold_humidity,
                             'boost_humidity': self.boost_humidity}}


def load_config(config):
    return FenixDry(config)
