from types import SimpleNamespace as NS

import pytest

from openpilot.starpilot.ui.feature_settings_state import FeatureRow
from openpilot.starpilot.ui.onroad_lane_panel import (ENABLE, IDLE_CLOSE_S, NO_DATA, OFF, STANDBY, STRENGTH, TRIM, LanePosition,
                                                      OnroadLanePanel, lane_status, side_text)
from openpilot.starpilot.ui.onroad_state import AlertSize, OnroadAlert, OnroadState, SpeedLimitObservation
from openpilot.starpilot.ui.presentation import Profile

S = 1_000_000_000
NOW = 100 * S


class SM:
  def __init__(self):
    self.data, self.logMonoTime, self.alive, self.valid, self.recv_frame = {}, {}, {}, {}, {}

  def __getitem__(self, name):
    return self.data[name]

  def put(self, name, value, now=NOW, valid=True):
    self.data[name] = value
    self.logMonoTime[name], self.alive[name], self.valid[name], self.recv_frame[name] = now, True, valid, 10


def messages(reason='qualified', applied=0.0, active=True, left=-1.2, right=1.2, prob=0.9, now=NOW):
  sm = SM()
  sm.put('carState', NS(vEgo=25.0), now)
  sm.put('starpilotLateralState', NS(laneCentering=NS(reason=reason, appliedCorrection=applied, lateralActive=active)), now)

  def line(y):
    return NS(y=[y, y])
  sm.put('modelV2', NS(laneLines=[line(-3), line(left), line(right), line(3)], laneLineProbs=[0.1, prob, prob, 0.1]), now)
  return sm


def onroad(**changes):
  values = {'engaged': True, 'camera_available': True, 'speed_mps': 25.0, 'cruise_kph': 90.0, 'speed_limit': SpeedLimitObservation()} | changes
  return OnroadState(**values)


class Fonts:
  profile = Profile.LARGE

  def measure(self, text, role, size):
    return NS(width=len(text) * size * 0.5, height=size)


CP = NS(carFingerprint='VOLKSWAGEN_CRAFTER_MK2')


class Host:
  def __init__(self, accept=True, available=True):
    self.values = {ENABLE: 'On', TRIM: '0.3', STRENGTH: '67'}
    self.accept, self.available, self.requests = accept, available, []
    self.panel = OnroadLanePanel(Fonts(), self.rows, self.request)
    self.now = NOW
    self.update()

  def rows(self):
    a = self.available
    return (FeatureRow(ENABLE, '', self.values[ENABLE], b'', choices=('Off', 'On'), available=a),
            FeatureRow('LaneCenteringPauseOnSignal', '', 'On', b'', choices=('Off', 'On'), available=a),
            FeatureRow(TRIM, '', self.values[TRIM], b'', step=0.01, minimum=-0.5, maximum=0.5, unit='m', available=a),
            FeatureRow(STRENGTH, '', self.values[STRENGTH], b'', step=1, minimum=33, maximum=200, unit='%', available=a))

  def request(self, change):
    self.requests.append((change.key, change.value))
    if self.accept:
      self.values[change.key] = change.value
    return self.accept

  def update(self, state=None, cp=CP, seconds=0.0, frame=1, **message):
    self.now += int(seconds * S)
    self.panel.update(state or onroad(), messages(now=self.now, **message), cp, frame, self.now)

  def tap(self, name):
    x, y, w, h = self.panel.targets()[name]
    assert self.panel.press(x + w / 2, y + h / 2, self.now / 1e9)
    self.panel.release(x + w / 2, y + h / 2, self.now / 1e9)


@pytest.mark.parametrize('reason, active, applied, expected', [
  ('host_disabled', False, 0, 'Off'), ('inactive', False, 0, 'Standby'), ('qualified', False, 0, 'Standby'),
  ('host_carState_stale', True, 0, 'No data'), ('unqualified_model', True, 0, 'No lane lines'),
  ('signal_release', True, 0, 'Paused: blinker'), ('driver_override', True, 0, 'You are steering'),
  ('qualified', True, 0.00001, 'Centered'), ('qualified', True, 0.0002, 'Nudging right'), ('qualified', True, -0.0002, 'Nudging left'),
  ('qualified', True, float('nan'), 'No data'),
])
def test_status_says_what_is_applied(reason, active, applied, expected):
  status = lane_status(messages(reason, applied, active), NOW, 1)
  assert status.text == expected
  assert status.direction == {'Nudging right': 1, 'Nudging left': -1}.get(expected, 0)


def test_stale_invalid_or_previous_drive_data_is_not_shown():
  sm = messages()
  assert lane_status(sm, NOW + S, 1) == NO_DATA
  assert lane_status(sm, NOW, 10) == NO_DATA
  sm.valid['starpilotLateralState'] = False
  assert lane_status(sm, NOW, 1) == NO_DATA


def test_position_is_scaled_smoothed_and_dropped_without_lines():
  position = LanePosition()
  # Lane middle 0.1 model metres to the left: the van is 0.152 m to the right.
  assert position.update(messages(left=-1.3, right=1.1), 1.52, NOW) == pytest.approx(0.152)
  later = NOW + S // 20
  assert 0.13 < position.update(messages(left=-1.1, right=1.3, now=later), 1.52, later) < 0.152
  held = position.update(messages(prob=0.2, now=later + S // 2), 1.52, later + S // 2)
  assert held is not None
  assert position.update(messages(prob=0.2, now=later + 2 * S), 1.52, later + 2 * S) is None


def test_side_text():
  assert [side_text(v) for v in (0.3, -0.124, 0.004, 0.0)] == ['30 cm right', '12 cm left', '0 cm', '0 cm']


@pytest.mark.parametrize('state, cp', [
  (onroad(camera_available=False), CP), (onroad(alert=OnroadAlert(size=AlertSize.MID)), CP),
  (onroad(), None), (onroad(), NS(carFingerprint='VOLKSWAGEN_GOLF_MK7')),
])
def test_hidden_panel_takes_no_touch(state, cp):
  host = Host()
  host.update(state=state, cp=cp)
  x, y, w, h = host.panel.pill()
  assert not host.panel.visible
  assert not host.panel.press(x + w / 2, y + h / 2, 0)


def test_open_change_and_close():
  host = Host()
  host.tap('open')
  assert host.panel.expanded
  host.tap(TRIM + '-')
  host.tap(TRIM + '+')
  host.tap(TRIM + '+')
  assert host.requests == [(TRIM, '0.28'), (TRIM, '0.3'), (TRIM, '0.32')]
  host.requests.clear()
  host.tap(STRENGTH + '+')
  assert host.requests == [(STRENGTH, '84')]
  host.tap(ENABLE)
  assert host.requests[-1] == (ENABLE, 'Off')
  host.tap(ENABLE)
  assert host.requests[-1] == (ENABLE, 'On')
  host.tap('close')
  assert not host.panel.expanded


def test_limits_unavailable_rows_and_refused_saves():
  host = Host()
  host.values[TRIM] = '0.5'
  host.tap('open')
  host.tap(TRIM + '+')
  assert not host.requests
  refused = Host(accept=False)
  refused.tap('open')
  refused.tap(TRIM + '-')
  assert refused.values[TRIM] == '0.3' and refused.panel._failed_at == refused.now / 1e9
  locked = Host(available=False)
  locked.tap('open')
  for name in (ENABLE, TRIM + '-', STRENGTH + '+'):
    locked.tap(name)
  assert not locked.requests


def test_drag_off_a_button_cancels_and_gaps_are_swallowed():
  host = Host()
  assert not host.panel.press(400, 500, 0)
  host.tap('open')
  x, y, w, h = host.panel.targets()[TRIM + '+']
  assert host.panel.press(x + 10, y + 10, 0)
  host.panel.move(x + 10, y - 300)
  host.panel.release(x + 10, y + 10, 0)
  assert not host.requests
  px, py, _, _ = host.panel.panel()
  assert host.panel.press(px + 5, py + 5, 0)
  host.panel.release(px + 5, py + 5, 0)
  assert host.panel.expanded and not host.requests


def test_alert_during_a_press_cancels_it_and_keeps_the_panel_open():
  host = Host()
  host.tap('open')
  x, y, w, h = host.panel.targets()[ENABLE]
  host.panel.press(x + 5, y + 5, host.now / 1e9)
  host.update(state=onroad(alert=OnroadAlert(size=AlertSize.MID)))
  host.panel.release(x + 5, y + 5, host.now / 1e9)
  assert not host.requests
  host.update()
  assert host.panel.visible and host.panel.expanded


def test_closes_when_idle_and_on_a_new_drive():
  host = Host()
  host.tap('open')
  host.update(seconds=IDLE_CLOSE_S - 1)
  assert host.panel.expanded
  host.update(seconds=2)
  assert not host.panel.expanded
  host.tap('open')
  host.update(frame=20)
  assert not host.panel.expanded


def test_quick_direction_changes_do_not_flicker():
  host = Host()
  host.update(seconds=1, applied=0.0002)
  assert host.panel.status.direction == 1
  host.update(seconds=0.1, applied=-0.0002)
  assert host.panel.status.direction == 1
  host.update(seconds=0.6, applied=-0.0002)
  assert host.panel.status.direction == -1
  host.update(seconds=0.1, reason='unqualified_model')
  assert host.panel.status.text == 'No lane lines'
  host.update(seconds=1, reason='host_disabled', active=False)
  assert host.panel.status == OFF
  host.update(seconds=1, active=False)
  assert host.panel.status == STANDBY


@pytest.mark.parametrize('width', [1860, 2160])
def test_everything_fits_and_targets_are_large(width):
  host = Host()
  host.update(state=onroad(viewport_width=width))
  host.tap('open')
  px, py, pw, ph = host.panel.panel()
  assert px >= 30 and py >= 310 and px + pw <= width - 30 and py + ph <= 860  # speed sign above, wheel icon below
  areas = list(host.panel.targets().values())
  for i, (x, y, w, h) in enumerate(areas):
    assert min(w, h) >= 100 and px <= x and py <= y and x + w <= px + pw and y + h <= py + ph
    assert all(x + w <= a or a + c <= x or y + h <= b or b + d <= y for a, b, c, d in areas[i + 1:])


def test_real_messages_and_settings_owner_on_the_crafter(tmp_path):
  from opendbc.car.car_helpers import interfaces
  from opendbc.car.volkswagen.values import CAR
  from openpilot.cereal import messaging
  from openpilot.common.params import Params
  from openpilot.starpilot.lateral.lane_feedback import feedback_message
  from openpilot.starpilot.ui.feature_settings_owner import FeatureSettingsOwner

  cp = interfaces[CAR.VOLKSWAGEN_CRAFTER_MK2].get_non_essential_params(CAR.VOLKSWAGEN_CRAFTER_MK2)
  params = Params(str(tmp_path))
  params.put_bool(ENABLE, True, block=True)
  params.put(TRIM, 0.36, block=True)
  params.put(STRENGTH, 1.0, block=True)
  owner = FeatureSettingsOwner(params, lambda group: group in ('lane', 'lane_live'), vehicle_fingerprint=lambda: cp.carFingerprint)
  owner.vehicle_params = lambda: cp

  def rows():
    return owner.snapshot('lane', parked=False, system_long=False, lateral_context=True, metric=True, configure_while_driving=True).rows
  panel = OnroadLanePanel(Fonts(), rows, owner.apply)

  sm = messages()
  for service in ('modelV2', 'carState'):
    sm.put(service, getattr(messaging.new_message(service), service))
  event = feedback_message(NS(correction=0.0, reason='qualified'), 0.0, True, model_mono_time=NOW, car_control_mono_time=NOW, valid=True)
  sm.put('starpilotLateralState', event.starpilotLateralState)
  panel.update(onroad(), sm, cp, 1, NOW)
  assert panel.visible and panel.status.text == 'Centered' and panel.position is None

  def tap(name):
    x, y, w, h = panel.targets()[name]
    assert panel.press(x + 5, y + 5, 100)
    panel.release(x + 5, y + 5, 100)

  tap('open')
  assert panel.rows[TRIM].value == '0.36' and panel.rows[STRENGTH].value == '67'
  tap(TRIM + '-')
  assert float(params.get(TRIM)) == pytest.approx(0.34)
  tap(STRENGTH + '+')
  assert 1.0 < float(params.get(STRENGTH)) < 1.5
  tap(ENABLE)
  assert not params.get_bool(ENABLE) and panel.rows[ENABLE].value == 'Off'
