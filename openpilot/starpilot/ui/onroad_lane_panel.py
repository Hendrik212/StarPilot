"""Onroad lane centering status and tuning for the VW Crafter (large screens).

Closed it is an "LC" button with one line saying what lane centering does. Open
it adds the measured position in the lane, the centre trim, the strength and
on/off. Changes go through the settings owner like any other saved setting;
controlsd picks them up within a second. The readouts come from published
messages, so they show what is applied and not what was asked for.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
import math

from openpilot.starpilot.ui.raylib import rl

from openpilot.starpilot.lateral.lane_centering import MIN_LANE_PROB, lateral_scale
from openpilot.starpilot.lateral.lane_feedback import MAX_AGE_NS, SERVICE
from openpilot.starpilot.ui.feature_settings_state import FeatureRow, FeatureSettingsRequest, row_change
from openpilot.starpilot.ui.onroad_favorites import SHELF_COLORS
from openpilot.starpilot.ui.onroad_favorites_geometry import contains
from openpilot.starpilot.ui.onroad_state import AlertSize, manual_slc_confirmation
from openpilot.starpilot.ui.onroad_widget_style import roundness_for
from openpilot.starpilot.ui.presentation import FontRole, Profile

SUPPORTED_CARS = ('VOLKSWAGEN_CRAFTER_MK2',)
ENABLE, TRIM, STRENGTH = KEYS = ('LaneCentering', 'LaneCenterOffset', 'LaneCenteringStrength')
TRIM_STEP_M = 0.02

EDGE = 48  # from the right screen edge, inside the 30 px border
BOTTOM = 840  # above the steering wheel and GPU icons, which stay visible
PILL = (176, 104)
GAP = 12
PAD = 28
PANEL_WIDTH = 700
ROW = 120
BUTTON = (128, 100)
READOUT = 116
RADIUS = 28

IDLE_CLOSE_S = 20.0
ROWS_REFRESH_S = 1.0
MAX_TRAVEL = 40.0
FAILED_S = 2.5
STATUS_HOLD_S = 0.6  # corrections cross zero often: keep each text readable
NUDGE_ACCEL = 0.02  # m/s^2, smaller corrections read as centered
POSITION_TAU = 1.5
POSITION_LOST_S = 1.0


@dataclass(frozen=True)
class LaneStatus:
  text: str
  color: str = 'secondary'
  direction: int = 0


OFF = LaneStatus('Off')
STANDBY = LaneStatus('Standby')
NO_DATA = LaneStatus('No data', 'caution')
REASONS = {
  'host_disabled': OFF,
  'inactive': STANDBY,
  'driver_override': LaneStatus('You are steering'),
  'lane_change': LaneStatus('Lane change'),
  'signal_release': LaneStatus('Paused: blinker'),
  'unqualified_model': LaneStatus('No lane lines', 'caution'),
}


def lane_status(sm, now_ns: int, after_frame: int) -> LaneStatus:
  if (not sm.alive[SERVICE] or not sm.valid[SERVICE] or sm.recv_frame[SERVICE] <= after_frame or
      not 0 <= now_ns - int(sm.logMonoTime[SERVICE]) <= MAX_AGE_NS):
    return NO_DATA
  state = sm[SERVICE].laneCentering
  reason = str(state.reason)
  if reason in REASONS and (reason == 'host_disabled' or state.lateralActive):
    return REASONS[reason]
  if not state.lateralActive:
    return STANDBY
  if reason != 'qualified':
    return NO_DATA
  accel = float(state.appliedCorrection) * float(sm['carState'].vEgo) ** 2
  if not math.isfinite(accel):
    return NO_DATA
  if abs(accel) < NUDGE_ACCEL:
    return LaneStatus('Centered', 'positive')
  return LaneStatus('Nudging right', 'positive', 1) if accel > 0 else LaneStatus('Nudging left', 'positive', -1)


def side_text(metres: float) -> str:
  cm = round(metres * 100)
  return '0 cm' if cm == 0 else f"{abs(cm)} cm {'right' if cm > 0 else 'left'}"


class LanePosition:
  """Smoothed distance of the camera from the middle of the lane, + is right."""

  def __init__(self):
    self.reset()

  def reset(self):
    self.value: float | None = None
    self._stamp = 0

  def update(self, sm, scale: float, now_ns: int) -> float | None:
    stamp = int(sm.logMonoTime['modelV2'])
    if self.value is not None and not 0 <= now_ns - self._stamp <= POSITION_LOST_S * 1e9:
      self.reset()
    if stamp <= self._stamp or not sm.valid['modelV2'] or not 0 <= now_ns - stamp <= MAX_AGE_NS:
      return self.value
    model = sm['modelV2']
    if len(model.laneLines) < 3 or len(model.laneLineProbs) < 3 or min(model.laneLineProbs[1], model.laneLineProbs[2]) < MIN_LANE_PROB:
      return self.value
    left, right = model.laneLines[1].y, model.laneLines[2].y
    if not len(left) or not len(right):
      return self.value
    # The model's y axis points right, so a lane middle on the left is an offset to the right.
    raw = -0.5 * (left[0] + right[0]) * scale
    if not math.isfinite(raw):
      return self.value
    if self.value is None:
      self.value = raw
    else:
      self.value += (raw - self.value) * (1.0 - math.exp(-(stamp - self._stamp) / 1e9 / POSITION_TAU))
    self._stamp = stamp
    return self.value


class OnroadLanePanel:
  def __init__(self, fonts, read_rows: Callable[[], tuple[FeatureRow, ...]], request: Callable[[FeatureSettingsRequest], bool]):
    self.fonts = fonts
    self._read_rows = read_rows
    self._request = request
    self.visible = False
    self.expanded = False
    self.status = NO_DATA
    self.position: float | None = None
    self.rows: dict[str, FeatureRow] = {}
    self._tracker = LanePosition()
    self._drive = None
    self._width = 1860.0
    self._status_at = -STATUS_HOLD_S
    self._rows_at: float | None = None
    self._last_interaction = 0.0
    self._failed_at = -FAILED_S
    self._press: tuple[str, float, float] | None = None

  def update(self, state, sm, cp, started_frame: int, now_ns: int) -> None:
    now = now_ns / 1e9
    supported = self.fonts.profile == Profile.LARGE and cp is not None and str(cp.carFingerprint) in SUPPORTED_CARS
    self.visible = bool(supported and state.camera_available and state.alert.size == AlertSize.NONE and
                        not manual_slc_confirmation(self.fonts.profile, state))
    if self._drive != started_frame:
      self._drive = started_frame
      self.expanded = False
      self._tracker.reset()
      self.rows = {}
    if not self.visible:
      self._press = None
    if not supported:
      return
    self._width = state.viewport_width
    status = lane_status(sm, now_ns, started_frame)
    if status != self.status and (now - self._status_at >= STATUS_HOLD_S or status.color == 'caution'):
      self.status, self._status_at = status, now
    self.position = self._tracker.update(sm, lateral_scale(cp), now_ns)
    if self.expanded and self._press is None and now - self._last_interaction >= IDLE_CLOSE_S:
      self.expanded = False
    if self.visible and self.expanded and (self._rows_at is None or not 0 <= now - self._rows_at < ROWS_REFRESH_S):
      self._refresh(now)

  def _refresh(self, now: float) -> None:
    self.rows = {row.key: row for row in self._read_rows() if row.key in KEYS}
    self._rows_at = now

  # Geometry, shared by touch and painting.
  def pill(self) -> tuple[float, float, float, float]:
    return self._width - EDGE - PILL[0], BOTTOM - PILL[1], *PILL

  def panel(self) -> tuple[float, float, float, float]:
    height = PAD + 2 * ROW + READOUT + PILL[1] + PAD
    return self._width - EDGE - PANEL_WIDTH, BOTTOM - height, PANEL_WIDTH, height

  def strip(self) -> tuple[float, float, float, float]:
    x, y, _, height = self.pill()
    width = self.fonts.measure(self.status.text, FontRole.SEMI_BOLD, 34).width + 2 * PAD
    return x - GAP - width, y, width, height

  def targets(self) -> dict[str, tuple[float, float, float, float]]:
    if not self.expanded:
      x, y, width, height = self.pill()
      left = self.strip()[0]
      return {'open': (left, y, x + width - left, height)}
    x, y, width, height = self.panel()
    right = x + width - PAD
    result = {}
    for index, key in enumerate((TRIM, STRENGTH)):
      top = y + PAD + index * ROW
      result[key + '-'] = (right - 2 * BUTTON[0] - 168, top, *BUTTON)
      result[key + '+'] = (right - BUTTON[0], top, *BUTTON)
    bottom = y + height - PAD - PILL[1]
    result[ENABLE] = (x + PAD, bottom, 296, PILL[1])
    result['close'] = (right - PILL[0], bottom, *PILL)
    return result

  def press(self, x: float, y: float, now: float) -> bool:
    self._press = None
    if not self.visible:
      return False
    if self.expanded and contains(self.panel(), x, y):
      self._last_interaction = now
    for name, area in self.targets().items():
      if contains(area, x, y):
        self._press = name, x, y
        return True
    # The gaps of the open panel belong to it: a near miss must not reach the road view.
    return self.expanded and contains(self.panel(), x, y)

  def move(self, x: float, y: float) -> None:
    if self._press is not None and math.hypot(x - self._press[1], y - self._press[2]) > MAX_TRAVEL:
      self._press = None

  def release(self, x: float, y: float, now: float) -> None:
    self.move(x, y)
    pressed, self._press = self._press, None
    if pressed is None or not self.visible:
      return
    name = pressed[0]
    area = self.targets().get(name)
    if area is None or not contains(area, x, y):
      return
    self._last_interaction = now
    if name in ('open', 'close'):
      self.expanded = name == 'open'
      self._failed_at = -FAILED_S
      if self.expanded:
        self._refresh(now)
      return
    change = self._change(name)
    if change is None:
      return
    self._failed_at = -FAILED_S if self._request(change) else now
    self._refresh(now)

  def cancel(self) -> None:
    self._press = None

  def _change(self, name: str) -> FeatureSettingsRequest | None:
    key = name.rstrip('+-')
    row = self.rows.get(key)
    if row is None:
      return None
    if key == TRIM:
      row = replace(row, step=TRIM_STEP_M)
    change = row_change(row, -1 if name.endswith('-') else 1)
    return None if change is None or change.confirmation else change

  # Painting.
  @staticmethod
  def _box(area, color, radius=RADIUS) -> None:
    rect = rl.Rectangle(*area)
    rl.draw_rectangle_rounded(rect, roundness_for(rect, radius), 10, color)

  def _text(self, text: str, size: int, x: float, center_y: float, color: str, *, align: float = 0.0, role=FontRole.SEMI_BOLD) -> None:
    left, right = self.fonts.horizontal_ink(text, role, size)
    top, bottom = self.fonts.vertical_ink('H', role, size)
    self.fonts.draw(text, role, size, x - left - (right - left) * align, center_y - (top + bottom) / 2, SHELF_COLORS[color])

  @staticmethod
  def _arrow(center_x: float, center_y: float, direction: int, color) -> None:
    tip, back = center_x + 13 * direction, center_x - 11 * direction
    points = [rl.Vector2(tip, center_y), rl.Vector2(back, center_y - 21), rl.Vector2(back, center_y + 21)]
    if direction < 0:
      points[1], points[2] = points[2], points[1]
    rl.draw_triangle(points[0], points[1], points[2], color)

  def _pill(self, area) -> None:
    x, y, width, height = area
    pressed = self._press is not None and self._press[0] in ('open', 'close')
    self._box(area, SHELF_COLORS['pressed' if pressed else 'surface'])
    rl.draw_rectangle_rounded_lines_ex(rl.Rectangle(*area), roundness_for(rl.Rectangle(*area), RADIUS), 10, 3,
                                       SHELF_COLORS['positive' if self.status not in (OFF, NO_DATA) else 'outline'])
    middle = y + height / 2
    self._text('LC', 48, x + width / 2, middle, 'muted' if self.status == OFF else 'ink', align=0.5)
    if self.status.direction:
      self._arrow(x + width / 2 + 60 * self.status.direction, middle, self.status.direction, SHELF_COLORS['positive'])

  def render(self, now: float) -> None:
    if not self.visible:
      return
    if not self.expanded:
      strip = self.strip()
      self._box(strip, SHELF_COLORS['surface'])
      self._text(self.status.text, 34, strip[0] + PAD, strip[1] + strip[3] / 2, self.status.color)
      self._pill(self.pill())
      return
    x, y, width, _ = area = self.panel()
    self._box(area, SHELF_COLORS['surface'])
    targets = self.targets()
    for key, label in ((TRIM, 'Centre trim'), (STRENGTH, 'Strength')):
      row = self.rows.get(key)
      minus, plus = targets[key + '-'], targets[key + '+']
      middle = minus[1] + minus[3] / 2
      self._text(label, 34, x + PAD, middle, 'ink')
      for name, button, direction in ((key + '-', minus, -1), (key + '+', plus, 1)):
        self._box(button, SHELF_COLORS['pressed' if self._press is not None and self._press[0] == name else 'divider'], 20)
        color = SHELF_COLORS['ink' if self._change(name) is not None else 'muted']
        cx = button[0] + button[2] / 2
        if key == TRIM:
          self._arrow(cx, middle, direction, color)
        else:
          rl.draw_rectangle_rec(rl.Rectangle(cx - 17, middle - 3, 34, 6), color)
          if direction > 0:
            rl.draw_rectangle_rec(rl.Rectangle(cx - 3, middle - 17, 6, 34), color)
      cx = (minus[0] + minus[2] + plus[0]) / 2
      value = self._value(row)
      if key == TRIM and ' cm ' in value:
        number, side = value.rsplit(' ', 1)
        self._text(number, 40, cx, middle - 18, 'ink', align=0.5)
        self._text(side, 28, cx, middle + 26, 'secondary', align=0.5, role=FontRole.MEDIUM)
      else:
        self._text(value, 40, cx, middle, 'ink', align=0.5)
    top = y + PAD + 2 * ROW
    failed = 0 <= now - self._failed_at < FAILED_S
    text, color = ('Not saved, try again', 'caution') if failed else (self.status.text, self.status.color)
    self._text(text, 34, x + PAD, top + 24, color)
    where = 'no lane lines' if self.position is None else side_text(self.position) + ' of centre' if round(self.position * 100) else 'centre'
    self._text('Camera: ' + where, 28, x + PAD, top + 70, 'secondary', role=FontRole.MEDIUM)
    toggle = targets[ENABLE]
    row = self.rows.get(ENABLE)
    self._box(toggle, SHELF_COLORS['pressed' if self._press is not None and self._press[0] == ENABLE else 'divider'], 20)
    label = 'Unavailable' if row is None or not row.available else 'Turn off' if row.value == 'On' else 'Turn on'
    self._text(label, 34, toggle[0] + toggle[2] / 2, toggle[1] + toggle[3] / 2, 'muted' if label == 'Unavailable' else 'ink', align=0.5)
    self._pill(targets['close'])

  @staticmethod
  def _value(row: FeatureRow | None) -> str:
    if row is None:
      return '-'
    try:
      number = float(row.value)
    except ValueError:
      return '-'
    return side_text(number) if row.key == TRIM else f'{number:.0f}%'
