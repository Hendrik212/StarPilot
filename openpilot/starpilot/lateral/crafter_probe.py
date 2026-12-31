#!/usr/bin/env python3
"""Watch the Crafter's steering and change a few settings while driving (used over ssh).

  crafter_probe.py start              start the recorder (stops by itself 10 min after the drive)
  crafter_probe.py summary [seconds]  weave, position, tracking and faults, split by the settings in use
  crafter_probe.py mark [note...]     save the buffer to /data/crafter_probe/marks
  crafter_probe.py settings           values, ranges and what modeld / controlsd really apply
  crafter_probe.py set NAME VALUE | undo | reset

Only the names in SETTINGS can be changed, only inside their range; every change is logged with the old
value. undo takes back the last change, reset takes back all of them. One recorder holds the only extra
message readers: reader slots are never given back, so queries talk to it over a socket instead.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import numpy as np

from openpilot.starpilot.lateral import crafter_live_tune as tune

DATA_DIR = Path("/data/crafter_probe")
SOCKET_PATH = "/tmp/crafter_probe.sock"
HZ = 20
BUFFER_ROWS = 60 * 60 * HZ
IDLE_EXIT_S = 600
LANE_SCALE = 1.52  # lane_centering.lateral_scale of the Crafter
HALF_BODY = 1.02  # m


@dataclass(frozen=True)
class Setting:
  key: str  # Params key, or field of the tune file
  low: float
  high: float
  unit: str
  scale: float = 1.0  # shown = offset + scale * stored
  offset: float = 0.0
  param: bool = True

  def show(self, stored: float) -> float:
    return self.offset + self.scale * stored

  def store(self, shown: float) -> float:
    return round((shown - self.offset) / self.scale, 6)


# Ranges are in the shown unit.
SETTINGS = {
  "lookahead": Setting("model_lookahead", *tune.LOOKAHEAD_RANGE, "s", param=False),
  "kp": Setting("kp", *tune.KP_RANGE, "", param=False),
  "push": Setting("push", *tune.PUSH_RANGE, "", param=False),
  "strength": Setting("LaneCenteringStrength", 40, 100, "%", 100 / 1.5),
  "trim": Setting("LaneCenterOffset", 20, 40, "cm", 100),
  "smoothing": Setting("HighwaySmoothingLevel", 0, 50, "%", -100 / 9, 1000 / 9),
}
STOCK = {"model_lookahead": 0.0, "kp": 0.6, "push": 0.0, "HighwaySmoothingLevel": 10.0}

FIELDS = ("t", "v", "lat", "pressed", "blink", "offset", "width", "p_left", "p_right", "want", "got", "torque", "fault",
          "lookahead", "kp", "strength", "trim", "smoothing", "push")


# --- settings ---------------------------------------------------------------------------------------

class Store:
  def __init__(self, params, tune_path: str = tune.TUNE_PATH, log_path: Path = DATA_DIR / "changes.jsonl"):
    self.params, self.tune_path, self.log_path = params, tune_path, Path(log_path)

  def read(self, setting: Setting) -> float | None:
    """The stored value; None means never set, which is stock."""
    if setting.param:
      value = self.params.get(setting.key)
      return None if value is None else float(value)
    value = getattr(tune.read(self.tune_path), setting.key)
    return None if value == 0.0 and setting.key in ("model_lookahead", "push") else value

  def shown(self, setting: Setting) -> float:
    value = self.read(setting)
    return setting.show(STOCK.get(setting.key, math.nan) if value is None else value)

  def _write(self, setting: Setting, value: float | None) -> None:
    if setting.param:
      if value is None:
        self.params.remove(setting.key)
      else:
        self.params.put(setting.key, float(value), block=True)
      return
    current = tune.read(self.tune_path)
    data = {"model_lookahead": current.model_lookahead, "kp": current.kp, "push": current.push, setting.key: value}
    temporary = f"{self.tune_path}.tmp"
    with open(temporary, "w") as f:
      json.dump({k: v for k, v in data.items() if v is not None}, f)
      f.flush()
      os.fsync(f.fileno())
    os.replace(temporary, self.tune_path)

  def _log(self, **entry) -> None:
    self.log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(self.log_path, "a") as f:
      f.write(json.dumps({"utc": datetime.now(UTC).timestamp(), "t": time.monotonic(), **entry}) + "\n")

  def open_changes(self) -> list[dict]:
    """Changes that were not taken back yet, oldest first."""
    stack: list[dict] = []
    try:
      lines = self.log_path.read_text().splitlines()
    except FileNotFoundError:
      return stack
    for line in lines:
      try:
        entry = json.loads(line)
      except ValueError:
        continue  # a line cut off by a power loss
      if entry.get("undo"):
        if stack:
          stack.pop()
      else:
        stack.append(entry)
    return stack

  def set(self, name: str, text: str) -> str:
    setting = SETTINGS.get(name)
    if setting is None:
      return f"refused: {name} is not one of {', '.join(SETTINGS)}"
    try:
      shown = float(text)
    except ValueError:
      return f"refused: {text!r} is not a number"
    if not setting.low <= shown <= setting.high:  # also refuses nan
      return f"refused: {name} must be {setting.low:g} to {setting.high:g} {setting.unit}".rstrip()
    old, before, new = self.read(setting), self.shown(setting), setting.store(shown)
    # Logged first: a change can then always be taken back, even if the connection drops in between.
    self._log(name=name, old=old, new=new)
    self._write(setting, new)
    return f"{name}: {before:g} -> {self.shown(setting):g} {setting.unit}".rstrip()

  def undo(self) -> str:
    changes = self.open_changes()
    if not changes:
      return "nothing to undo"
    entry = changes[-1]
    setting = SETTINGS[entry["name"]]
    before = self.shown(setting)
    self._write(setting, entry["old"])
    self._log(name=entry["name"], old=entry["new"], new=entry["old"], undo=True)
    return f"{entry['name']}: {before:g} -> {self.shown(setting):g} {setting.unit} (undone)"

  def reset(self) -> str:
    done = []
    while self.open_changes():
      done.append(self.undo())
    return "\n".join(done) or "nothing to reset"


def applied(name: str) -> float | None:
  """What the running process uses; None if it does not run (or reads no file, e.g. after a crash)."""
  try:
    data = json.loads(Path(tune.APPLIED_PATH.format(name)).read_text())
    return data["value"] if 0 <= time.monotonic() - data["t"] < 5 else None
  except (OSError, ValueError, KeyError, TypeError):
    return None


def settings_text(store: Store) -> str:
  out = []
  for name, setting in SETTINGS.items():
    line = f"{name:10} {store.shown(setting):g} {setting.unit}".rstrip() + f"   range {setting.low:g} to {setting.high:g}"
    if not setting.param:
      now = applied(name)
      line += "   in use: " + ("not running" if now is None else f"{now:.3g}")
    out.append(line)
  return "\n".join(out)


# --- measuring --------------------------------------------------------------------------------------

def bandpass(x: np.ndarray, low: float = .05, high: float = .4) -> np.ndarray:
  n = np.arange(len(x))
  x = x - np.polyval(np.polyfit(n, x, 1), n)
  spectrum = np.fft.rfft(np.concatenate((x, x[::-1])))  # mirrored: no step at the ends
  f = np.fft.rfftfreq(2 * len(x), 1 / HZ)
  spectrum[(f < low) | (f > high)] = 0
  return np.fft.irfft(spectrum, 2 * len(x))[:len(x)]


def stretches(d: dict[str, np.ndarray], seconds: float) -> list[slice]:
  """Hands-off steering between two clear lines above 54 km/h, uninterrupted."""
  ok = ((d["lat"] > 0) & (d["pressed"] == 0) & (d["blink"] == 0) & (d["v"] > 15) & (d["p_left"] > .7) & (d["p_right"] > .7) &
        np.isfinite(d["offset"]))
  breaks = ~ok | (np.diff(d["t"], prepend=d["t"][0]) > .2)
  edges = np.flatnonzero(breaks)
  starts, ends = np.concatenate(([0], edges + ok[edges])), np.concatenate((edges, [len(ok)]))
  return [slice(a, b) for a, b in zip(starts, ends, strict=True) if b - a >= seconds * HZ]


def measure(rows: np.ndarray) -> dict:
  d = {name: rows[:, i] for i, name in enumerate(FIELDS)}
  result = {"seconds": len(rows) / HZ, "faults": int(np.sum(np.diff(d["fault"], prepend=d["fault"][0]) > 0)), "weave": None}
  # 60 s windows every 30 s, the same measure as the Dec 27 baseline
  weave, used, want, got = [], 0, [], []
  for part in stretches(d, 60):
    offset = bandpass(d["offset"][part])
    used += len(offset)
    weave += [offset[i:i + 60 * HZ].std() for i in range(0, len(offset) - 60 * HZ + 1, 30 * HZ)]
    if np.isfinite(d["want"][part]).all() and np.isfinite(d["got"][part]).all():
      want.append(bandpass(d["want"][part], .08, .25))
      got.append(bandpass(d["got"][part], .08, .25))
  clean = stretches(d, 2)
  if clean:
    offset, width = (np.concatenate([d[k][part] for part in clean]) for k in ("offset", "width"))
    result.update(position=float(offset.mean()), left=float(np.percentile(width / 2 + offset - HALF_BODY, 5)),
                  right=float(np.percentile(width / 2 - offset - HALF_BODY, 5)), kph=float(np.median(d["v"]) * 3.6))
  if weave:
    result.update(weave=float(np.median(weave)), windows=len(weave), used=used / HZ)
  if want:
    w, g = np.concatenate(want), np.concatenate(got)
    lags = range(int(2.5 * HZ))
    corr = [float(np.dot(w[:len(w) - lag], g[lag:])) for lag in lags]
    best = int(np.argmax(corr))
    if np.dot(w, w) > 0:
      result.update(delivered=corr[best] / float(np.dot(w[:len(w) - best], w[:len(w) - best])), lag=best / HZ)
  return result


def describe(m: dict) -> str:
  out = [f"{m['seconds'] / 60:.1f} min"]
  if "kph" in m:
    out.append(f"{m['kph']:.0f} km/h")
  if m["weave"] is None:
    out.append("weave: needs 60 s hands-off between two clear lines")
  else:
    out.append(f"weave {m['weave'] * 100:.1f} cm ({m['windows']} windows)")
  if "delivered" in m:
    out.append(f"steering delivers {m['delivered']:.0%} after {m['lag']:.2f} s")
  if "position" in m:
    out.append(f"{abs(m['position']) * 100:.0f} cm {'right' if m['position'] > 0 else 'left'} of centre")
    out.append(f"closest to line (5%) L {m['left']:.2f} R {m['right']:.2f} m")
  out.append(f"steering faults {m['faults']}")
  return ", ".join(out)


def summary(rows: np.ndarray, seconds: float | None = None) -> str:
  if not len(rows):
    return "no data yet"
  if seconds:
    rows = rows[rows[:, 0] > rows[-1, 0] - seconds]
  first = FIELDS.index("lookahead")
  state = np.nan_to_num(rows[:, first:].round(4), nan=-999)
  edges = np.flatnonzero(np.any(np.diff(state, axis=0) != 0, axis=1)) + 1
  out = []
  for part in np.split(rows, edges):
    if len(part) < 20 * HZ:  # values on their way to the new setting
      continue
    names = ", ".join(f"{name} {value:.3g}" for name, value in zip(FIELDS[first:], part[-1, first:], strict=True) if math.isfinite(value))
    ago = (rows[-1, 0] - part[-1, 0]) / 60
    out.append(f"[{names}]" + (f" until {ago:.1f} min ago" if ago > .1 else " now") + f"\n  {describe(measure(part))}")
  return "\n".join(out) or "less than 20 s of data with one setting"


# --- recorder ---------------------------------------------------------------------------------------

class Ring:
  def __init__(self, size: int = BUFFER_ROWS):
    self.data = np.full((size, len(FIELDS)), np.nan, dtype=np.float64)
    self.count = 0
    self.lock = threading.Lock()

  def add(self, row) -> None:
    with self.lock:
      self.data[self.count % len(self.data)] = row
      self.count += 1

  def rows(self) -> np.ndarray:
    with self.lock:
      if self.count <= len(self.data):
        return self.data[:self.count].copy()
      return np.roll(self.data, -(self.count % len(self.data)), axis=0)


def lane(model) -> tuple[float, float, float, float]:
  if len(model.laneLines) < 3 or len(model.laneLineProbs) < 3:
    return math.nan, math.nan, 0.0, 0.0
  left, right = model.laneLines[1].y, model.laneLines[2].y
  if not len(left) or not len(right):
    return math.nan, math.nan, 0.0, 0.0
  # The model's y axis points right: a lane middle on the left means the van is right of it.
  return -.5 * (left[0] + right[0]) * LANE_SCALE, (right[0] - left[0]) * LANE_SCALE, model.laneLineProbs[1], model.laneLineProbs[2]


def serve(ring: Ring, server: socket.socket) -> None:
  while True:
    connection, _ = server.accept()
    try:
      with connection:
        connection.settimeout(5)
        connection.sendall(ring.rows().tobytes())
    except OSError:
      pass


def record() -> None:
  import openpilot.cereal.messaging as messaging
  from openpilot.common.params import Params

  os.nice(10)
  try:
    os.sched_setaffinity(0, {0, 1, 2, 3})  # stay off the cores that drive
  except OSError:
    pass
  server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  Path(SOCKET_PATH).unlink(missing_ok=True)
  server.bind(SOCKET_PATH)
  server.listen(2)
  ring, store = Ring(), Store(Params())
  threading.Thread(target=serve, args=(ring, server), daemon=True).start()
  sm = messaging.SubMaster(["modelV2", "carState", "carControl", "controlsState", "carOutput", "deviceMotion"], poll="modelV2")
  state, state_at, seen, fault = [math.nan] * 6, -10.0, time.monotonic(), False
  while time.monotonic() - seen < IDLE_EXIT_S:
    sm.update(1000)
    now = time.monotonic()
    cs = sm["carState"]
    if now - state_at > 1:
      state_at = now
      shown = {name: store.shown(setting) for name, setting in SETTINGS.items()}
      for name in ("lookahead", "kp", "push"):
        value = applied(name)
        shown[name] = math.nan if value is None else value
      state = [shown[name] for name in FIELDS[FIELDS.index("lookahead"):]]
    if not sm.updated["modelV2"]:
      continue
    seen = now
    fault = bool(cs.steerFaultTemporary or cs.steerFaultPermanent)
    ring.add((sm.logMonoTime["modelV2"] / 1e9, cs.vEgo, sm["carControl"].latActive, cs.steeringPressed, cs.leftBlinker or cs.rightBlinker,
              *lane(sm["modelV2"]), sm["controlsState"].desiredCurvature,
              sm["deviceMotion"].angularVelocityDevice.z / max(cs.vEgo, 1.),
              sm["carOutput"].actuatorsOutput.torque, fault, *state))
  Path(SOCKET_PATH).unlink(missing_ok=True)


def fetch() -> np.ndarray | None:
  data = bytearray()
  try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
      s.settimeout(5)
      s.connect(SOCKET_PATH)
      while chunk := s.recv(1 << 20):
        data += chunk
  except OSError:
    return None
  return np.frombuffer(bytes(data), dtype=np.float64).reshape(-1, len(FIELDS))


def start() -> str:
  if fetch() is not None:
    return "recorder already running"
  DATA_DIR.mkdir(parents=True, exist_ok=True)
  with open(DATA_DIR / "recorder.log", "w") as log:
    subprocess.Popen([sys.executable, "-m", "openpilot.starpilot.lateral.crafter_probe", "record"],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
  for _ in range(40):
    time.sleep(.5)
    if fetch() is not None:
      return "recorder started"
  return "recorder did not start, see " + str(DATA_DIR / "recorder.log")


def mark(rows: np.ndarray, note: str) -> str:
  folder = DATA_DIR / "marks"
  folder.mkdir(parents=True, exist_ok=True)
  path = folder / (time.strftime("%Y%m%d-%H%M%S") + ".npz")
  np.savez_compressed(path, rows=rows, fields=np.array(FIELDS), note=np.array(note))
  return f"saved {len(rows) / HZ / 60:.1f} min to {path}"


def main(argv: list[str]) -> str:
  command, rest = (argv[0], argv[1:]) if argv else ("summary", [])
  if command == "record":
    record()
    return "recorder finished"
  if command == "start":
    return start()
  if command in ("summary", "mark"):
    rows = fetch()
    if rows is None:
      return "recorder is not running (use start)"
    return mark(rows, " ".join(rest)) if command == "mark" else summary(rows, float(rest[0]) if rest else None)
  if command in ("settings", "set", "undo", "reset"):
    from openpilot.common.params import Params
    store = Store(Params())
    if command == "settings":
      return settings_text(store)
    if command == "set" and len(rest) == 2:
      return store.set(*rest)
    if command == "undo":
      return store.undo()
    if command == "reset":
      return store.reset()
  return str(__doc__)


if __name__ == "__main__":
  print(main(sys.argv[1:]))
