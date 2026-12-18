# FENIX_DRY_OPENFW_20261217 (VIKI for Jeff): CFS 2 dryer control on the open (Kalico) firmware.
# Frames decoded from stock Creality logs (PRO-4 2026-12-15):
#   SET_DRY_MODE 0x18 payload [mode 1/0][num 1-2][temp C][0x00][minutes hi][minutes lo]  -> reply status 0x00
#   GET_BOX_STATE 0x0A on a CFS 2 returns 13 bytes; [6] flags (bit0 AC, bit2 left fan, bit3 right fan),
#   [7] temp_left [8] hum_left [9] fault_left [10] temp_right [11] hum_right [12] fault_right
# Commands: FENIX_DRY [ADDR=1] [NUM=1] [TEMP=85] [TIME=1440] [MODE=1]   (MODE=0 stops)
#           FENIX_DRY_STATUS [ADDR=1]
# Revert: remove [fenix_dry] from overrides.cfg and delete this file, restart klipper.
import logging
CMD_DRY = 0x18
CMD_STATE = 0x0A

class FenixDry:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.gcode = self.printer.lookup_object('gcode')
        self.gcode.register_command('FENIX_DRY', self.cmd_dry, desc="CFS 2 dryer on/off (FENIX)")
        self.gcode.register_command('FENIX_DRY_STATUS', self.cmd_status, desc="CFS 2 dryer status (FENIX)")
        self.last = {}

    def _driver(self, gcmd):
        box = self.printer.lookup_object('box')
        addr = gcmd.get_int('ADDR', 1, minval=1, maxval=4)
        drv = getattr(box, 'drivers', {}).get(addr)
        if drv is None:
            raise gcmd.error("FENIX_DRY: box %d is not online" % addr)
        return addr, drv

    def cmd_dry(self, gcmd):
        addr, drv = self._driver(gcmd)
        num = gcmd.get_int('NUM', 1, minval=1, maxval=2)
        mode = gcmd.get_int('MODE', 1, minval=0, maxval=1)
        temp = gcmd.get_int('TEMP', 85, minval=0, maxval=85)
        minutes = gcmd.get_int('TIME', 1440, minval=0, maxval=1440)
        if mode == 0:
            temp, minutes = 0, 0
        payload = (mode, num, temp, 0, (minutes >> 8) & 0xFF, minutes & 0xFF)
        frame = drv._exchange(CMD_DRY, payload, 2.0)
        ok = bool(frame) and len(frame) >= 5 and frame[3] == 0x00 and frame[4] == CMD_DRY
        msg = "FENIX_DRY addr=%d num=%d mode=%d temp=%d time=%d -> %s (%s)" % (
            addr, num, mode, temp, minutes, "OK" if ok else "FAILED", bytes(frame or b"").hex())
        logging.info(msg)
        if not ok:
            raise gcmd.error(msg)
        gcmd.respond_info(msg)

    def get_state(self, drv):
        frame = drv._exchange(CMD_STATE, (), 2.0)
        if not frame or len(frame) < 6 + 13:
            return None
        p = bytes(frame[5:5 + 13])
        return dict(temp=p[0], hum=p[1], ac=bool(p[6] & 1), fan_left=bool(p[6] & 4), fan_right=bool(p[6] & 8),
                    temp_left=p[7], hum_left=p[8], fault_left=p[9],
                    temp_right=p[10], hum_right=p[11], fault_right=p[12])

    def cmd_status(self, gcmd):
        addr, drv = self._driver(gcmd)
        st = self.get_state(drv)
        if st is None:
            raise gcmd.error("FENIX_DRY_STATUS: no 13-byte CFS 2 state reply")
        self.last[addr] = st
        gcmd.respond_info("FENIX_DRY_STATUS addr=%d %s" % (addr, st))

    def get_status(self, eventtime):
        return {'last': self.last}

def load_config(config):
    return FenixDry(config)
