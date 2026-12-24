# Creality CFS 2 on the Fenix fork: dryer and RS485 command map

Branch `fenix` of jbrown1137/kalico drives Creality CFS (v1) and CFS 2 boxes on
K2 and K2 Pro printers through `klippy/extras/box.py` (feeding) and
`klippy/extras/fenix_dry.py` (CFS 2 dryer). This page records what was proven
on real hardware so nobody has to reverse it again.

Sources: CFS 2 box firmware `cfs6_100_G31-cfs6_236_000.bin` (STM32, base
0x08010000) decompiled with Ghidra 12.2; stock Creality `box_wrapper` strings;
live tests on a K2 (K2-1, CFS 2 at address 2) and K2 Pros, 2026-12-23.

## Frame

`f7 <addr> <len> <status/hdr> <func> <data...> <crc>` (see `box_protocol.py`
`build_485_body`). Host requests use header byte 0xFF. A reply with status 0x00
and the same func is an ACK.

## Dryer commands (proven)

### 0x18 SET_DRY_MODE

| Byte | Meaning |
| --- | --- |
| 0 | Chamber BITMASK: 1 = left (slots A/B), 2 = right (C/D), 3 = both |
| 1 | Mode: 0 off, 1 timed dry (counts down), 2 counts up, 3 continue with the stored total |
| 2 | Temperature C, clamped 30-85 |
| 3 | Target humidity %, 20-60 (anything else -> 35 %) |
| 4-5 | Minutes, big-endian, max 5760 (96 h) |

Box handler `FUN_0801773c`: `if (data[0] & 1) set(bin 0 ...); if (data[0] & 2) set(bin 1 ...)`,
then ACK `f7 <addr> 03 00 18 <crc>`. Both chambers can dry at the same time.

IMPORTANT: before 2026-12-23 this fork sent `[mode][chamber]...`. Because left
and "timed dry" are both 1, the left chamber looked fine, but every command
reached the left chamber only, the right never heated, and "stop" (mode 0 in
byte 0) addressed no chamber and was ignored. Fixed in a8049f09
(FENIX_DRY_BINFIX_20261223).

### 0x19 GET_DRY_MODE

Request `[mask]` (1 or 2). Reply data `[chamber][mode][temp][hum][min_hi][min_lo]`;
minutes = remaining for mode 1, elapsed for mode 2. Example, left drying 85 C,
120 min left: `01 01 55 23 00 78`. `fenix_dry` uses this for self-heal: a chamber
the routine wants on but the box reports mode 0 is re-sent after 3 checks.

### 0x0A GET_BOX_STATE (CFS 2: 13 data bytes)

`[6]` flags (bit0 AC power, bit2 left fan, bit3 right fan), `[7]` temp left,
`[8]` humidity left, `[9]` fault left, `[10]` temp right, `[11]` humidity right,
`[12]` fault right. The fan bits read True on idle chambers; do not use them to
decide whether a chamber is heating - use 0x19.

## Other commands the CFS 2 firmware accepts

From the box's handler table (every handler starts with the same lock check
called with its func code). Status: P = proven on hardware, D = read from the
decompile only, ? = purpose not yet confirmed. Send unknown ones only on an idle
box with someone watching.

| Func | Name (stock / community) | Data | Status |
| --- | --- | --- | --- |
| 0x02 | READ_MATERIAL (RFID records) | [slot_mask] | P (box.py) |
| 0x03 | READ_REMAIN (RFID remaining) | [slot_mask] | P (box.py) |
| 0x04 | SET_BOX_MODE / tracking | 2 bytes | P (box.py) |
| 0x05 | GET_BUFFER_STATE | none | P (box.py) |
| 0x08 | GET_HARDWARE_STATUS / slot mask | [channel] | P (box.py) |
| 0x0A | GET_BOX_STATE | none | P |
| 0x0B | loader / reset when data[0] == 0 | [0] | D (do not send) |
| 0x0D | SET_PRE_LOADING / RFID control | [mask][phase 0-3] | P (box.py) |
| 0x0E | MEASURING_WHEEL (encoder mm, float) | [1] | P (box.py) |
| 0x0F | CTRL_CONNECTION_MOTOR_ACTION | [1 engage / 0 release] | D |
| 0x10 | EXTRUDE_PROCESS (load) | [slot][stage] | P (box.py) |
| 0x11 | RETRUDE_PROCESS (unload) | [slot][phase] | P (box.py) |
| 0x14 | GET_VERSION_SN | none | P (FENIX_CFS_VERSION) |
| 0x16 | on/off switch, data[0] 0/1 (sets 0 or 100 on an output) | [0/1] | D ? (light/fan/idle mode) |
| 0x17 | per-slot on/off: data[0] slot mask (4 bits), data[1] 0 = on | [mask][0/1] | D ? (stock tighten_up_enable candidate) |
| 0x18 | SET_DRY_MODE | see above | P |
| 0x19 | GET_DRY_MODE | [mask] | P |
| 0x50 | store a config byte, then restart | [value] | D (do not send) |
| 0x55 | echo test, replies data[0] + 1 | [n] | D (communication_test) |
| 0x56 | ACK then restart | none | D (do not send) |
| 0x57 | config write with validation | ? | D |
| 0x5B | 8-byte info reply | ? | D |
| 0x5C | 16-byte info reply (id/serial) | ? | D |
| 0x5E | factory test: sub 0/1 LED, 2 read input, 3 set output, 10 read 4 analog channels, 11 print diagnostics | [sub][..] | D (do not send in production) |
| 0xA0-0xA3 | addressing (SET_SLAVE_ADDR, GET_SLAVE_INFO, ONLINE_CHECK, GET_ADDR_TABLE) | see box_protocol | P |

Stock host features not yet in this fork (map to the funcs above before use):
auto dry during print (`BOX_SET_AUTO_DRY_MODE`, keep_dry_bin_choice,
TARGET_DRY_AND_HUMIDITY), humidity storage mode (`BOX_SET_AUTO_HUMIDITY_MODE`),
pause/continue dry (`BOX_PAUSE_DRY`, `CONTINUE_PAUSE_DRY` - likely 0x18 mode 0
and mode 3), idle mode (`BOX_SET_CURRENT_BOX_IDLE_MODE`), `tighten_up_enable`,
`get_remain_len`.

## G-code on this fork

| Command | What it does |
| --- | --- |
| `FENIX_DRY ADDR=<box> NUM=<1 left,2 right> MODE=<0/1> TEMP=<30-85> TIME=<min>` | One raw dryer command |
| `FENIX_DRYER ACTION=START/HOLD/STOP/STATUS [SIDE=1/2]` | The dryer routine (dry_temp until hold_humidity or dry_hours, then hold_temp; boost when humidity climbs) |
| `FENIX_DRYER ACTION=SET ...` | Change routine thresholds at runtime |
| `FENIX_DRY_STATUS ADDR=<box>` | Decoded 0x0A dryer state |
| `FENIX_DRY_RAW ADDR=<box> CMD=0x18-0x1e DATA=01,02,..` | Diagnostic: send one raw frame, print the reply |
| `FENIX_CFS_VERSION ADDR=<box>` | Box firmware/serial |
| `BOX_DEBUG` | Full box diagnostics (slots, hub, buffer, encoder, RFID) |

Config (`[fenix_dry]`, shared values in the kit's `fenix_farm.cfg`):
`box_address`, `dry_temp` 85, `hold_temp` 55, `dry_hours` 48, `hold_humidity` 6,
`boost_humidity` 10, `refresh_minutes` 60 (each command asks for
refresh + margin minutes so the box stops by itself if Klipper dies),
`check_seconds` 60.

## Known limits

- The routine state does not yet survive a Klipper restart; run
  `FENIX_DRYER ACTION=START SIDE=1` (and SIDE=2) after every restart.
- Creality's guide says to retract filament before active drying; on the box
  firmware a chamber already drying keeps heating while its spool feeds. Whether
  a chamber can START with its spool loaded is still to be tested with the fixed
  frame.
