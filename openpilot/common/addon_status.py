# op0.11.2-zss: live ZSS / sDSU status for the home screen icons. Display only, nothing here is used for control.
#
# card (100 Hz) judges the status and writes it to shared memory, the UI reads it. A plain file is used because
# this branch ships prebuilt: a new cereal message or Params key would need a rebuild.
#
#   off     not in use
#   ok      in use, data is arriving
#   fault   ZSS:  no valid 0x23 for 0.5 s (unplugged, no power, or a severe fault, which zss_car_v01 reports by
#                 sending a bad checksum), locked out by zss.py, or toggle ON but not found at car start
#           sDSU: no 0x2FF for 0.5 s. An sDSU that is missing at car start is "off": it can't be told apart
#                 from a car without one

import os
import time

from openpilot.common.hardware.hw import Paths

OFF, OK, FAULT = "off", "ok", "fault"

LOST_NANOS = int(0.5e9)
WRITE_INTERVAL = 1.0   # s, also written at once on every change
MAX_AGE = 3.0          # s, older than this = card is not running


def _path() -> str:
  return os.path.join(Paths.shm_path(), "zss_sdsu_status")


def write(zss: str, sdsu: str) -> None:
  tmp = _path() + ".tmp"
  with open(tmp, "w") as f:
    f.write(f"{time.monotonic()} {zss} {sdsu}")
  os.replace(tmp, _path())  # atomic: the UI never sees a half-written file


def read() -> tuple[str, str]:
  try:
    with open(_path()) as f:
      t, zss, sdsu = f.read().split()
    if 0 <= time.monotonic() - float(t) < MAX_AGE:
      return zss, sdsu
  except (OSError, ValueError):
    pass
  return OFF, OFF


class AddonMonitor:
  def __init__(self, CI, zss_enabled: bool):
    from opendbc.car import Bus
    from opendbc.car.toyota.values import CAR, ToyotaFlags

    toyota = CI.CP.brand == "toyota"
    self._CI = CI
    self._pt = CI.can_parsers.get(Bus.pt)
    self._zss = CI.can_parsers.get(Bus.zss) if toyota and CI.CP.flags & ToyotaFlags.ZSS else None
    self._sdsu = CI.can_parsers.get(Bus.sdsu) if toyota and CI.CP.flags & ToyotaFlags.SDSU else None
    self._zss_missing = zss_enabled and self._zss is None and CI.CP.carFingerprint == CAR.TOYOTA_PRIUS
    self._zss_locked_out = False
    self._start_nanos = 0
    self._last: tuple[str, str] | None = None
    self._last_write = 0.0

  def _lost(self, parser, msg: str, sig: str) -> bool:
    # CAN time, not wall time: if the whole bus is silent (car off) the status just stays as it was
    return self._pt.last_nonempty_nanos - max(parser.ts_nanos[msg][sig], self._start_nanos) > LOST_NANOS

  def status(self) -> tuple[str, str]:
    if self._start_nanos == 0 and self._pt is not None:
      self._start_nanos = self._pt.last_nonempty_nanos

    zss = FAULT if self._zss_missing else OFF
    if self._zss is not None:
      # keep showing a lockout after disengaging, until zss.py uses ZSS again
      zss_status = self._CI.CS.zss.status
      if zss_status == "lockout":
        self._zss_locked_out = True
      elif zss_status in ("calibrating", "active"):
        self._zss_locked_out = False
      zss = FAULT if self._zss_locked_out or self._lost(self._zss, "SECONDARY_STEER_ANGLE", "ZORRO_STEER") else OK

    sdsu = OFF
    if self._sdsu is not None:
      sdsu = FAULT if self._lost(self._sdsu, "SDSU", "FD_BUTTON") else OK
    return zss, sdsu

  def update(self) -> tuple[str, str] | None:
    """call after CI.update(). Returns the new status when it changed"""
    status, now = self.status(), time.monotonic()
    changed = status != self._last
    if changed or now - self._last_write >= WRITE_INTERVAL:
      self._last, self._last_write = status, now
      write(*status)
    return status if changed else None
