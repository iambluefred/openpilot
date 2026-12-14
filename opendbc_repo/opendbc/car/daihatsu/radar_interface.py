#!/usr/bin/env python3
"""mr76Gateway on the Town Ace (Fred 2026-12-14).

The gateway board (github.com/iambluefred/mr76Gateway) reads the nanoradar MR76 and the Town Ace body CAN, picks
up to 16 targets like a Toyota radar (in-path first, fixed slots, coasting, NEW_TRACK) and sends them on panda
bus 1, decoded with toyota_mr76_gateway.dbc:

  0x240..0x24F  GW_TRACK_0..15  one slot each, every MR76 cycle (60 ms); 0x24F is always sent last
  0x250         GW_STATUS       10 Hz in every state

All frames carry a Toyota checksum and a 4-bit counter, so CANParser checks them. The gateway already did the
radar geometry: LONG_DIST is from the point radard expects (1.52 m ahead of the C3X) and LAT_DIST is in the
openpilot frame (left positive), so both go to dRel / yRel unchanged.

radarFault while the gateway is starting, reports a fault (FAULT bit / STATE), or stops sending.
This only reads bus 1; nothing is sent.
"""
import math

from opendbc.can.parser import CANParser
from opendbc.car.structs import RadarData
from opendbc.car.interfaces import RadarInterfaceBase

RADAR_BUS = 1
DBC_NAME = "toyota_mr76_gateway"
TRACK_MSGS = list(range(0x240, 0x250))
STATUS_MSG = 0x250
TRIGGER_MSG = TRACK_MSGS[-1]
STATE_OK = 1
EMPTY_DIST = 327.0          # LONG_DIST 8191 * 0.04 = 327.64 m: slot is empty
RADAR_TIMEOUT_S = 0.5       # no 0x24F for this long: report a fault anyway (gateway sends every 60 ms)


class RadarInterface(RadarInterfaceBase):
  def __init__(self, CP):
    super().__init__(CP)
    self.rcp = None
    if not CP.radarUnavailable:
      # frequencies: tracks every 60 ms (~16 Hz), status 10 Hz
      self.rcp = CANParser(DBC_NAME, [(a, 16) for a in TRACK_MSGS] + [(STATUS_MSG, 10)], RADAR_BUS)
    self.updated_messages: set[int] = set()
    self.track_id = 0
    self.now_ns = 0
    self.last_trigger_ns = 0

  def update(self, can_strings):
    if self.rcp is None:
      return super().update(None)

    for packet in can_strings:   # card passes [(nanos, [(address, dat, src), ...]), ...]
      self.now_ns = max(self.now_ns, packet[0])
    self.updated_messages.update(self.rcp.update_strings(can_strings))

    if TRIGGER_MSG in self.updated_messages:
      self.last_trigger_ns = self.now_ns
      ret = self._update()
      self.updated_messages.clear()
      return ret

    # gateway silent: keep radard informed at ~20 Hz instead of publishing nothing
    self.frame += 1
    if self.frame % 5 == 0 and (self.now_ns - self.last_trigger_ns) > RADAR_TIMEOUT_S * 1e9:
      ret = RadarData()
      ret.errors.radarFault = True
      if not self.rcp.can_valid:
        ret.errors.canError = True
      self.pts = {}
      ret.points = []
      return ret
    return None

  def _update(self):
    ret = RadarData()
    if not self.rcp.can_valid:
      ret.errors.canError = True

    status = self.rcp.vl[STATUS_MSG]
    fault = int(status['STATE']) != STATE_OK or any(self.rcp.vl[a]['FAULT'] for a in TRACK_MSGS)
    if fault:
      ret.errors.radarFault = True
      self.pts = {}
      ret.points = []
      return ret

    for addr in TRACK_MSGS:
      if addr not in self.updated_messages:
        continue
      cpt = self.rcp.vl[addr]
      if cpt['LONG_DIST'] >= EMPTY_DIST:
        self.pts.pop(addr, None)
        continue
      if addr not in self.pts or cpt['NEW_TRACK']:
        self.pts[addr] = RadarData.RadarPoint()
        self.pts[addr].trackId = self.track_id
        self.track_id += 1
      pt = self.pts[addr]
      pt.dRel = cpt['LONG_DIST']
      pt.yRel = cpt['LAT_DIST']
      pt.vRel = cpt['REL_SPEED']
      pt.aRel = math.nan
      pt.yvRel = math.nan
      pt.measured = bool(cpt['VALID'])   # 0 while the gateway coasts a target the MR76 missed

    ret.points = list(self.pts.values())
    return ret
