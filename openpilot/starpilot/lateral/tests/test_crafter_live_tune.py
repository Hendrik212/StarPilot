import json
import math
from types import SimpleNamespace

import numpy as np
import pytest

from opendbc.car.car_helpers import interfaces
from opendbc.car.honda.values import CAR as HONDA
from opendbc.car.volkswagen.values import CAR
from openpilot.common.params import Params
from openpilot.common.prefix import OpenpilotPrefix
from openpilot.common.realtime import DT_CTRL, DT_MDL
from openpilot.selfdrive.controls.lib.latcontrol_torque import LatControlTorque
from openpilot.starpilot.lateral import crafter_live_tune as tune, crafter_probe as probe


def controller(car=CAR.VOLKSWAGEN_CRAFTER_MK2):
  interface = interfaces[car]
  cp = interface.get_non_essential_params(car)
  return cp, LatControlTorque(cp.as_reader(), interface(cp), DT_CTRL)


def live(**values):
  return SimpleNamespace(current=tune.CrafterTune(**values), applied=None)


@pytest.mark.parametrize('raw', [
  b'', b'nope', b'[]', b'null', b'{"kp": "0.7", "model_lookahead": "0.1"}', b'{"kp": NaN, "model_lookahead": Infinity}',
  b'{"kp": 5, "model_lookahead": 3}', b'{"kp": true, "model_lookahead": true}', b'{"kp": 0.1, "model_lookahead": -0.1}',
  b'{"push": 0.7}', b'{"push": "0.3"}', b'{"push": -0.1}', b'{"push": NaN}', b'\xff\xfe', b'[' * 900,
])
def test_anything_unexpected_is_stock(raw, tmp_path):
  assert tune.parse(raw) == tune.STOCK
  path = tmp_path / 'tune.json'
  path.write_bytes(raw)
  assert tune.read(str(path)) == tune.STOCK


def test_missing_and_oversized_file_are_stock(tmp_path):
  assert tune.read(str(tmp_path / 'none')) == tune.STOCK
  (tmp_path / 'big').write_text(json.dumps({'kp': .7, 'x': 'a' * 2000}))
  assert tune.read(str(tmp_path / 'big')) == tune.STOCK


def test_only_the_crafter_gets_live_values(monkeypatch):
  monkeypatch.delenv('REPLAY', raising=False)
  cp, lac = controller()
  assert tune.create_live_kp(cp, lac, DT_CTRL) is not None
  other = interfaces[HONDA.HONDA_CIVIC].get_non_essential_params(HONDA.HONDA_CIVIC)
  assert tune.create_live_kp(other, lac, DT_CTRL) is None and tune.create_live_push(other, lac, DT_CTRL) is None
  assert tune.create_model_lookahead(other, DT_MDL) is None
  monkeypatch.setenv('REPLAY', '1')
  assert tune.create_live_kp(cp, lac, DT_CTRL) is None and tune.create_live_push(cp, lac, DT_CTRL) is None and tune.create_model_lookahead(cp, DT_MDL) is None


def test_gain_is_untouched_until_set_then_moves_slowly_and_returns():
  _, lac = controller()
  before = lac.pid._k_p
  source = live()
  gain = tune.LiveKp(source, lac, DT_CTRL)
  assert gain.stock == 0.6
  for _ in range(500):
    gain.update()
  assert lac.pid._k_p is before

  source.current = tune.CrafterTune(kp=.75)
  previous, steps = .6, 0
  while lac.pid._k_p[1][0] != .75:
    gain.update()
    now = lac.pid._k_p[1][0]
    assert 0 < now - previous <= tune.KP_RATE * DT_CTRL + 1e-12
    previous, steps = now, steps + 1
  assert steps * DT_CTRL == pytest.approx(3, abs=.05)
  lac.pid.speed = 25.
  assert float(lac.pid.k_p) == .75 and source.applied == .75

  source.current = tune.STOCK
  for _ in range(400):
    gain.update()
  assert lac.pid._k_p == [[0.0], [0.6]]


def test_lookahead_is_highway_only_and_moves_slowly():
  source = live()
  ahead = tune.ModelLookahead(source, DT_MDL)
  assert ahead.update(30.) == 0.
  source.current = tune.CrafterTune(model_lookahead=.2)
  values = [ahead.update(30.) for _ in range(100)]
  assert np.diff([0., *values]).max() <= tune.LOOKAHEAD_RATE * DT_MDL + 1e-12
  assert values[-1] == .2
  assert ahead.update(10.) == 0. and ahead.update(16.7) == 0. and ahead.update(20.) == .2
  assert 0 < ahead.update(18.) < .2
  source.current = tune.STOCK
  assert [ahead.update(30.) for _ in range(100)][-1] == 0.


def test_push_is_highway_only_moves_slowly_and_returns():
  _, lac = controller()
  source = live()
  push, policy = tune.LivePush(source, lac, DT_CTRL), lac.starpilot_extension.policy
  push.update(30.)
  assert policy.friction_push == 0.
  source.current = tune.CrafterTune(push=.3)
  values = []
  for _ in range(400):
    push.update(30.)
    values.append(policy.friction_push)
  assert np.diff([0., *values]).max() <= tune.PUSH_RATE * DT_CTRL + 1e-12 and values[-1] == source.applied == .3
  push.update(16.)
  assert policy.friction_push == 0.
  source.current = tune.STOCK
  for _ in range(400):
    push.update(30.)
  assert policy.friction_push == 0.


@pytest.mark.parametrize('direction', [1, -1])
def test_push_helps_a_small_plan_change_and_never_exceeds_the_friction(direction):
  from opendbc.car import structs
  from opendbc.car.vehicle_model import VehicleModel
  from openpilot.cereal import log
  def steer(push, change):
    cp, lac = controller()
    lac.starpilot_extension.policy.friction_push = push
    cs, vm = structs.CarState(vEgo=25.), VehicleModel(cp)
    params = log.VehicleParameters.new_message() if hasattr(log, 'VehicleParameters') else log.LiveParametersData.new_message()
    plan = direction * change * np.clip((np.arange(200) - 100) / 50, 0, 1) / 25.**2
    out = [lac.update(True, cs, vm, params, False, curvature, False, .6)[0] for curvature in plan]
    return -direction * np.array(out), lac.torque_params.friction
  stock, friction = steer(0., .08)
  pushed, _ = steer(.4, .08)
  assert np.array_equal(stock[:100], pushed[:100])
  assert (pushed - stock)[110:].min() > 0 and (pushed - stock).max() > .02
  hard, _ = steer(.6, 1.5)
  assert np.abs(hard - steer(0., 1.5)[0]).max() <= friction + 1e-6


def test_reader_picks_up_changes_and_reports(tmp_path, monkeypatch):
  monkeypatch.setattr(tune, 'READ_INTERVAL', .01)
  path, status = tmp_path / 'tune.json', tmp_path / 'applied'
  source = tune.LiveCrafterTune('kp', str(path), str(status)).start()
  try:
    assert source.current == tune.STOCK
    source.applied = .6
    path.write_text('{"kp": 0.8}')
    for _ in range(300):
      if source.current.kp == .8 and status.exists() and json.loads(status.read_text())['value'] == .6:
        break
      source._stop.wait(.01)
    assert source.current.kp == .8 and json.loads(status.read_text())['value'] == .6
  finally:
    source.close()


@pytest.fixture
def store(tmp_path):
  with OpenpilotPrefix():
    params = Params()
    params.put('LaneCenterOffset', .3, block=True)
    params.put('LaneCenteringStrength', 1., block=True)
    yield probe.Store(params, str(tmp_path / 'tune.json'), tmp_path / 'changes.jsonl')


def test_set_undo_reset(store):
  names = {n: store.shown(s) for n, s in probe.SETTINGS.items()}
  assert names == pytest.approx({'lookahead': 0, 'kp': .6, 'push': 0, 'strength': 66.667, 'trim': 30, 'smoothing': 0}, abs=.01)
  assert store.set('lookahead', '0.1') == 'lookahead: 0 -> 0.1 s'
  assert store.set('kp', '0.75') == 'kp: 0.6 -> 0.75'
  assert tune.read(store.tune_path) == tune.CrafterTune(.1, .75)
  assert store.undo() == 'kp: 0.75 -> 0.6  (undone)'
  assert tune.read(store.tune_path) == tune.CrafterTune(.1, None)
  assert store.set('push', '0.3') == 'push: 0 -> 0.3' and tune.read(store.tune_path) == tune.CrafterTune(.1, None, .3)
  store.set('trim', '32')
  store.set('strength', '50')
  store.set('smoothing', '30')
  assert store.params.get('LaneCenterOffset') == pytest.approx(.32)
  assert store.params.get('LaneCenteringStrength') == pytest.approx(.75)
  assert store.params.get('HighwaySmoothingLevel') == pytest.approx(7.3)
  store.reset()
  assert {n: store.shown(s) for n, s in probe.SETTINGS.items()} == pytest.approx(names)
  assert store.params.get('HighwaySmoothingLevel') is None and tune.read(store.tune_path) == tune.STOCK
  assert store.undo() == 'nothing to undo' and store.reset() == 'nothing to reset'


@pytest.mark.parametrize('name,value', [('lookahead', '0.31'), ('kp', '0.95'), ('kp', 'nan'), ('push', '0.61'), ('push', '-0.1'), ('trim', 'x'),
                                        ('delay', '0.7'),
                                        ('LaneCenterOffset', '0.3'), ('strength', '-1'), ('smoothing', 'inf')])
def test_refused_values_change_nothing(store, name, value):
  assert store.set(name, value).startswith('refused')
  assert not store.log_path.exists() and tune.read(store.tune_path) == tune.STOCK


def test_every_allowed_value_is_accepted_by_its_reader(store):
  from openpilot.selfdrive.controls.lib.highway_correction_gain import read_gain
  from openpilot.starpilot.lateral.lane_runtime import read_settings
  for name, setting in probe.SETTINGS.items():
    for value in (setting.low, setting.high):
      assert '->' in store.set(name, str(value))
      assert store.shown(setting) == pytest.approx(value, abs=1e-3)
      if name == 'smoothing':
        assert read_gain(store.params) == pytest.approx(1 - .9 * value / 100, abs=1e-3)
      elif name in ('trim', 'strength'):
        used = read_settings(store.params)
        assert (used.offset_m if name == 'trim' else used.strength) == pytest.approx(setting.store(value), abs=1e-3)


def test_lane_scale_matches_the_controller():
  from openpilot.starpilot.lateral.lane_centering import lateral_scale
  assert probe.LANE_SCALE == lateral_scale(controller()[0])


def drive(seconds, *, weave=.1, gain=.75, lag=.8, lookahead=0.):
  t = np.arange(int(seconds * probe.HZ)) / probe.HZ
  rows = np.zeros((len(t), len(probe.FIELDS)))
  column = {name: i for i, name in enumerate(probe.FIELDS)}
  def put(**values):
    for name, value in values.items():
      rows[:, column[name]] = value
  w = 2 * np.pi * .13
  put(t=t, v=27., lat=1, offset=.2 + weave * math.sqrt(2) * np.sin(w * t), width=3.6, p_left=.9, p_right=.9,
      want=1e-4 * np.sin(w * t), got=gain * 1e-4 * np.sin(w * (t - lag)), lookahead=lookahead, kp=.6, strength=66.7, trim=30)
  return rows


def test_measures_a_known_weave():
  m = probe.measure(drive(200))
  assert m['weave'] == pytest.approx(.1, rel=.03) and m['position'] == pytest.approx(.2, abs=.01)
  assert m['delivered'] == pytest.approx(.75, abs=.03) and m['lag'] == pytest.approx(.8, abs=.05)


def test_summary_splits_by_setting_and_needs_enough_data():
  second = drive(120, weave=.05, lookahead=.1)
  second[:, 0] += 120
  text = probe.summary(np.concatenate((drive(120), second)))
  assert 'lookahead 0,' in text and 'lookahead 0.1,' in text and 'weave 9.9 cm' in text and 'weave 5.0 cm' in text
  assert 'needs 60 s' in probe.summary(drive(30))
  assert probe.summary(np.empty((0, len(probe.FIELDS)))) == 'no data yet'


def test_interrupted_steering_is_not_counted():
  rows = drive(100)
  rows[1000, probe.FIELDS.index('pressed')] = 1
  assert probe.measure(rows)['weave'] is None
  rows[1200:1220, probe.FIELDS.index('fault')] = 1
  assert probe.measure(rows)['faults'] == 1


def test_ring_keeps_the_newest_rows_in_order():
  ring = probe.Ring(10)
  for i in range(25):
    ring.add([i] * len(probe.FIELDS))
  assert ring.rows()[:, 0].tolist() == list(range(15, 25))


def test_controlsd_steers_the_same_until_a_gain_is_set(tmp_path, monkeypatch):
  import time
  from unittest import mock
  from openpilot.selfdrive.controls.controlsd import Controls
  from openpilot.starpilot.lateral.tests.test_lane_runtime import feed
  for key, value in {'SIMULATION': '1', 'REPLAY': '0', 'AOL_REPLAY_RUNTIME': '0'}.items():
    monkeypatch.setenv(key, value)
  monkeypatch.setattr(tune, 'TUNE_PATH', str(tmp_path / 'tune.json'))
  with OpenpilotPrefix(), mock.patch('openpilot.selfdrive.controls.controlsd.messaging.PubMaster'):
    cp = interfaces[CAR.VOLKSWAGEN_CRAFTER_MK2].get_non_essential_params(CAR.VOLKSWAGEN_CRAFTER_MK2)
    Params().put('CarParams', cp.to_bytes(), block=True)
    stock, idle, raised = Controls(), Controls(), Controls()
    assert stock.crafter_live_push is not None
    assert stock.crafter_live_kp is not None
    stock.crafter_live_kp = stock.crafter_live_push = None
    raised.crafter_live_kp.live.current = tune.CrafterTune(kp=.9)
    origin, proportional = time.monotonic_ns(), []
    for tick in range(700):
      now, outputs = origin + tick * 10_000_000, []
      with mock.patch('openpilot.selfdrive.controls.controlsd.time.monotonic_ns', return_value=now):
        for controls in (stock, idle, raised):
          feed(controls, now, tick)
          outputs.append(controls.state_control())
      assert outputs[0][0].to_dict() == outputs[1][0].to_dict()
      logs = [output[1] for output in outputs]
      if logs[0].active and abs(logs[0].error) > 1e-3:
        proportional.append((logs[2].p / logs[2].error, logs[0].p / logs[0].error))
    assert proportional, 'steering never became active'
    assert proportional[-1] == pytest.approx((.9, .6), rel=1e-3)
