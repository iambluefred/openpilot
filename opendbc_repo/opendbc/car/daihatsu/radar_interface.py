#!/usr/bin/env python3
"""nanoradar MR76 on the Town Ace (Fred 2026-12-10).

The MR76 sits on its own CAN bus (panda bus 1, 500 kbit/s) and is decoded with opendbc/dbc/mr76.dbc.
Every 60 ms it sends one 0x60A Obj_Status header (NofObjects) followed by NofObjects 0x60B Obj_General
frames, all with the same CAN ID. CANParser keeps only the last frame per ID, so the frames are decoded
here directly, with the signal layout read from mr76.dbc (the DBC stays the single source of truth).

Only the objects of the latest complete cycle are reported: an object the radar stops reporting is gone
in the next cycle. liveTracks is published at 20 Hz (every 5th call at 100 Hz) like other radars. No
0x60A for RADAR_TIMEOUT_S sets radarFault (radar unplugged or not powered).

This only reads bus 1; nothing is sent to the radar.
"""
import math
import os
import re

from opendbc import DBC_PATH
from opendbc.car.structs import RadarData
from opendbc.car.interfaces import RadarInterfaceBase

RADAR_BUS = 1
OBJ_STATUS = 0x60A
OBJ_GENERAL = 0x60B

RADAR_TIMEOUT_S = 0.5      # MR76 cycle is 60 ms
# radard assumes the radar sits RADAR_TO_CAMERA = 1.52 m ahead of the device. On the Town Ace the MR76 is
# 0.55 m ahead of the C3X, both on the centre line (Fred, 2026-12-14), so shift DistLong by
# 1.52 - 0.55 = 0.97 m to put the points in the frame radard expects. MR76 centre is 0.63 m above ground.
RADAR_TO_DEVICE = 0.55
RADAR_OFFSET = 1.52 - RADAR_TO_DEVICE      # 0.97 m, subtracted from DistLong
# MR76 DistLat sign vs openpilot yRel (left positive). -1 follows the radar add-on that runs the MR76 on
# other cars; mr76.dbc's comment (from the manual) says y = left. NOT verified on the Town Ace: check with
# an object on a known side before trusting it.
LAT_SIGN = -1.0
MAX_POINTS = 32            # MR76 sorts by range (add-on config); keep the nearest ones


def _load_signals(dbc_name: str) -> dict[int, dict[str, tuple[int, int, bool, float, float]]]:
  """{msg id: {signal: (start, size, signed, factor, offset)}} for the big-endian (@0) signals of a DBC."""
  msgs: dict[int, dict[str, tuple[int, int, bool, float, float]]] = {}
  cur = None
  with open(os.path.join(DBC_PATH, dbc_name + ".dbc")) as f:
    for line in f:
      m = re.match(r"BO_ (\d+) ", line)
      if m:
        cur = msgs.setdefault(int(m.group(1)), {})
        continue
      m = re.match(r"\s+SG_ (\w+) : (\d+)\|(\d+)@0([+-]) \(([^,]+),([^)]+)\)", line)
      if m and cur is not None:
        cur[m.group(1)] = (int(m.group(2)), int(m.group(3)), m.group(4) == "-", float(m.group(5)), float(m.group(6)))
      elif not line.startswith(" "):
        cur = None
  return msgs


def _get(dat: bytes, start: int, size: int, signed: bool, factor: float, offset: float) -> float:
  """Big-endian (Motorola) DBC signal: start = MSB bit, walking down to the LSB."""
  bit, raw = start, 0
  for _ in range(size):
    raw = (raw << 1) | ((dat[bit // 8] >> (bit % 8)) & 1)
    bit = bit - 1 if bit % 8 else bit + 15
  if signed and raw & (1 << (size - 1)):
    raw -= 1 << size
  return raw * factor + offset


class RadarInterface(RadarInterfaceBase):
  def __init__(self, CP):
    super().__init__(CP)
    self.sigs = _load_signals("mr76") if not CP.radarUnavailable else None
    self.cycle: list[dict[str, float]] = []    # objects of the cycle being received
    self.expected = 0                           # NofObjects of that cycle
    self.last_cycle: list[dict[str, float]] = []
    self.last_cycle_ns = 0
    self.last_header_ns = 0
    self.now_ns = 0

  def _decode(self, addr: int, dat: bytes) -> dict[str, float]:
    return {n: _get(dat, *s) for n, s in self.sigs[addr].items()}

  def _finish_cycle(self):
    self.last_cycle = self.cycle
    self.last_cycle_ns = self.now_ns
    self.cycle = []
    self.expected = 0

  def update(self, can_packets):
    if self.sigs is None:
      return super().update(None)

    for nanos, frames in can_packets:
      self.now_ns = nanos
      for address, dat, src in frames:   # card passes plain (address, dat, src) tuples
        if src != RADAR_BUS or len(dat) < 8:
          continue
        if address == OBJ_STATUS:
          if self.cycle:            # header of the next cycle came before all objects: keep what arrived
            self._finish_cycle()
          self.expected = int(self._decode(OBJ_STATUS, dat)["NofObjects"])
          self.last_header_ns = nanos
          if self.expected == 0:
            self._finish_cycle()
        elif address == OBJ_GENERAL and self.last_header_ns:
          self.cycle.append(self._decode(OBJ_GENERAL, dat))
          if len(self.cycle) >= self.expected:
            self._finish_cycle()

    self.frame += 1
    if self.frame % 5:
      return None

    ret = RadarData()
    if self.last_header_ns == 0 or (self.now_ns - self.last_header_ns) > RADAR_TIMEOUT_S * 1e9:
      ret.errors.radarFault = True
      self.pts = {}
      ret.points = []
      return ret

    pts = {}
    for o in sorted(self.last_cycle, key=lambda o: o["DistLong"])[:MAX_POINTS]:
      tid = int(o["ObjID"])
      pt = RadarData.RadarPoint()
      pt.trackId = tid
      pt.dRel = o["DistLong"] - RADAR_OFFSET
      pt.yRel = LAT_SIGN * o["DistLat"]
      pt.vRel = o["VrelLong"]
      pt.yvRel = LAT_SIGN * o["VrelLat"]
      pt.aRel = math.nan
      pt.measured = True
      pts[tid] = pt
    self.pts = pts
    ret.points = list(pts.values())
    return ret
