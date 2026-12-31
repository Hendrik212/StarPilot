"""Three Crafter steering values that can be changed while driving: model lookahead, proportional gain and friction push.

All default to "off", which is exactly the stock behaviour. They live in one small JSON file instead of
Params, so no params library rebuild is needed; crafter_probe.py writes it (whitelist, change log, undo).

model_lookahead: seconds added to the delay modeld gives the driving model, NOT to controlsd's lateralDelay
(SteeringDelayPreferences moves both, and in the Ioniq replay sim the two halves cancelled). Highway only.
kp: proportional gain of the torque controller; None keeps the gain the controller started with.
push: how strongly the friction compensation follows changes of the planned path. The Crafter's steering sticks, and the
stock center-chatter deadzone hides nearly every plan change on straights. Never exceeds the learned friction. Highway only.
"""

from dataclasses import dataclass
import json
import math
import os
import threading
import time

from opendbc.car.volkswagen.values import CAR

TUNE_PATH = "/data/crafter_tune.json"
APPLIED_PATH = "/dev/shm/crafter_tune_{}"  # what modeld / controlsd really use, for crafter_probe.py
MAX_BYTES = 1024
READ_INTERVAL = 1.0  # s

# The van plans with 0.6 s but answers after 0.9-1.0 s (measured 31 Dec 2026), so 0.3 brings the model close to that.
LOOKAHEAD_RANGE = (0.0, 0.3)
LOOKAHEAD_RATE = 0.05  # s per s
HIGHWAY_SPEED_BP = (16.7, 20.0)  # m/s, off below 60 km/h, full above 72 km/h
KP_RANGE = (0.45, 0.9)
KP_RATE = 0.05  # per s
PUSH_RANGE = (0.0, 0.6)  # stock follows plan changes with 0.22, but only outside its deadzone
PUSH_RATE = 0.1  # per s


@dataclass(frozen=True)
class CrafterTune:
  model_lookahead: float = 0.0
  kp: float | None = None
  push: float = 0.0


STOCK = CrafterTune()


def supported(cp) -> bool:
  return str(cp.carFingerprint) == str(CAR.VOLKSWAGEN_CRAFTER_MK2)


def in_range(value, bounds: tuple[float, float]) -> bool:
  return type(value) in (int, float) and math.isfinite(value) and bounds[0] <= value <= bounds[1]


def parse(raw: bytes) -> CrafterTune:
  """Anything unexpected in the file means stock for that value, never a clipped guess."""
  try:
    data = json.loads(raw)
  except (ValueError, UnicodeError, RecursionError):
    return STOCK
  if type(data) is not dict:
    return STOCK
  lookahead, kp, push = data.get("model_lookahead"), data.get("kp"), data.get("push")
  return CrafterTune(float(lookahead) if in_range(lookahead, LOOKAHEAD_RANGE) else 0.0,
                     float(kp) if in_range(kp, KP_RANGE) else None,
                     float(push) if in_range(push, PUSH_RANGE) else 0.0)


def read(path: str | None = None) -> CrafterTune:
  try:
    with open(path or TUNE_PATH, "rb") as f:
      raw = f.read(MAX_BYTES + 1)
  except OSError:
    return STOCK
  return parse(raw) if len(raw) <= MAX_BYTES else STOCK


def _toward(old: float, new: float, step: float) -> float:
  return min(max(new, old - step), old + step)


def _highway(v_ego: float) -> float:
  low, high = HIGHWAY_SPEED_BP
  return min(max((v_ego - low) / (high - low), 0.0), 1.0)


class LiveCrafterTune:
  """Newest file content, read on its own thread so the control and model loops never wait for the disk."""

  def __init__(self, name: str, path: str | None = None, applied_path: str | None = None):
    self.name, self.path = name, path
    self.applied_path = applied_path or APPLIED_PATH.format(name)
    self.current = read(path)
    self.applied: float | None = None  # set by the loop that uses the value
    self._stop = threading.Event()
    self._thread: threading.Thread | None = None

  def start(self):
    if self._thread is None:
      self._thread = threading.Thread(target=self._run, name=f"crafter-{self.name}", daemon=True)
      self._thread.start()
    return self

  def _run(self):
    while not self._stop.wait(READ_INTERVAL):
      self.current = read(self.path)
      self._report()

  def _report(self):
    try:
      with open(self.applied_path + ".tmp", "w") as f:
        json.dump({"value": self.applied, "t": time.monotonic()}, f)
      os.replace(self.applied_path + ".tmp", self.applied_path)
    except OSError:
      pass

  def close(self):
    self._stop.set()


class ModelLookahead:
  """Seconds to add to the model's delay on this frame."""

  def __init__(self, live: LiveCrafterTune, dt: float):
    self.live, self.dt, self.applied = live, dt, 0.0

  def update(self, v_ego: float) -> float:
    self.applied = _toward(self.applied, self.live.current.model_lookahead, LOOKAHEAD_RATE * self.dt)
    self.live.applied = self.applied
    return self.applied * _highway(v_ego)


class LiveKp:
  """Moves the running controller's constant gain; does nothing until a value is set."""

  def __init__(self, live: LiveCrafterTune, controller, dt: float):
    self.live, self.pid, self.dt = live, controller.pid, dt
    speeds, gains = controller.pid._k_p
    if len(speeds) != 1 or len(gains) != 1:
      raise ValueError("Live gain needs a constant proportional gain")
    self.stock = self.applied = live.applied = float(gains[0])

  def update(self) -> None:
    wanted = self.live.current.kp
    target = self.stock if wanted is None else wanted
    if target != self.applied:
      self.applied = self.live.applied = _toward(self.applied, target, KP_RATE * self.dt)
      self.pid._k_p = [[0.0], [self.applied]]


class LivePush:
  """Lets the friction compensation react to the planned path; does nothing until a value is set."""

  def __init__(self, live: LiveCrafterTune, controller, dt: float):
    self.live, self.policy, self.dt = live, controller.starpilot_extension.policy, dt
    self.applied = live.applied = 0.0

  def update(self, v_ego: float) -> None:
    self.applied = self.live.applied = _toward(self.applied, self.live.current.push, PUSH_RATE * self.dt)
    self.policy.friction_push = self.applied * _highway(v_ego)


def create_model_lookahead(cp, dt: float) -> ModelLookahead | None:
  if not supported(cp) or os.getenv("REPLAY") == "1":
    return None
  return ModelLookahead(LiveCrafterTune("lookahead").start(), dt)


def create_live_kp(cp, controller, dt: float) -> LiveKp | None:
  """The reader thread is started by controlsd's main, after its realtime settings."""
  if not supported(cp) or os.getenv("REPLAY") == "1" or getattr(controller, "starpilot_extension", None) is None:
    return None
  return LiveKp(LiveCrafterTune("kp"), controller, dt)


def create_live_push(cp, controller, dt: float) -> LivePush | None:
  """Started like the gain's reader."""
  if not supported(cp) or os.getenv("REPLAY") == "1" or getattr(controller, "starpilot_extension", None) is None:
    return None
  return LivePush(LiveCrafterTune("push"), controller, dt)
