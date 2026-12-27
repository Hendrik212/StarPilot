"""Crafter: driver monitoring's terminal alert ends AOL until cruise MAIN is cycled."""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

import pytest

from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.volkswagen.interface import CarInterface
from opendbc.car.volkswagen.values import CAR
from openpilot.cereal import log, messaging
from openpilot.common.params import Params
from openpilot.common.prefix import OpenpilotPrefix
from openpilot.selfdrive.car import card as card_module
from openpilot.selfdrive.selfdrived.events import EventName
from openpilot.starpilot.aol import dm as dm_module
from openpilot.starpilot.aol.intent import AolSettings
from openpilot.starpilot.aol.tests.stock_lateral_test_helpers import authority_case
from openpilot.starpilot.aol.tests.test_ioniq_availability import car_state
from openpilot.starpilot.car.volkswagen.aol import DmLatchedCardIntent, create_intent

AlertLevel = log.DriverMonitoringState.AlertLevel


def params(candidate=CAR.VOLKSWAGEN_CRAFTER_MK2):
  fp = gen_empty_fingerprint()
  fp[0][0xAD] = 8
  return CarInterface.get_params(candidate, fp, [], False, False, False)


def monitoring(level='none', lockout=False, always=False):
  msg = messaging.new_message('driverMonitoringState')
  msg.driverMonitoringState.alertLevel = level
  msg.driverMonitoringState.lockout = lockout
  msg.driverMonitoringState.alwaysOnLockout = always
  return msg.driverMonitoringState


class Drive:
  def __init__(self, main_action=0):
    self.owner = create_intent(params(), AolSettings(True, 0., 0, main_action, (0, 0, 0), (0, 0, 0)))
    self.now = 1_000_000_000

  def step(self, main=True, dm=None, ticks=3, valid=True):
    for _ in range(ticks):
      self.now += 10_000_000
      state = structs.CarState(canValid=valid, vEgo=20., gearShifter=structs.CarState.GearShifter.drive)
      state.cruiseState.available = main
      if dm is not None:
        self.owner.observe_driver_monitoring(dm)
      self.owner.update(state, now_ns=self.now)
    return self.owner.allowed_latch


def test_only_the_crafter_gets_the_latch():
  assert isinstance(Drive().owner, DmLatchedCardIntent)
  golf = create_intent(params(CAR.VOLKSWAGEN_GOLF_MK7), AolSettings(True, 0., 0, 0, (0, 0, 0), (0, 0, 0)))
  assert not isinstance(golf, DmLatchedCardIntent)


def test_aol_follows_main():
  drive = Drive()
  assert drive.step()
  assert not drive.step(main=False)
  assert drive.step()


@pytest.mark.parametrize('main_action', (0, 9))
@pytest.mark.parametrize('demand', (monitoring('three'), monitoring(lockout=True), monitoring(always=True)))
def test_terminal_alert_disengages_until_main_cycle(main_action, demand):
  drive = Drive(main_action)
  drive.step(main=False)
  assert drive.step()
  assert drive.step(dm=monitoring('two'))
  assert not drive.step(dm=demand)
  assert not drive.step(dm=monitoring(), ticks=100)
  assert not drive.step(main=False)
  assert drive.step()


def test_main_cycle_during_lockout_does_not_rearm():
  drive = Drive()
  assert drive.step()
  assert not drive.step(dm=monitoring(lockout=True))
  assert not drive.step(main=False)
  assert not drive.step()
  assert not drive.step(dm=monitoring())
  assert not drive.step(main=False)
  assert drive.step()


def test_invalid_can_is_not_a_main_cycle():
  drive = Drive()
  assert drive.step()
  drive.step(dm=monitoring('three'))
  drive.step(dm=monitoring(), main=False, valid=False)
  assert not drive.step()


def test_cruise_engagement_does_not_rearm():
  drive = Drive()
  assert drive.step()
  drive.step(dm=monitoring('three'))
  drive.step(dm=monitoring())
  state = structs.CarState(canValid=True, vEgo=20., gearShifter=structs.CarState.GearShifter.drive)
  state.cruiseState.available = True
  for enabled in (False, True, True):
    drive.now += 10_000_000
    drive.owner.observe_full_engagement(state, enabled=enabled, active=enabled, source_ns=drive.now,
                                        observation_valid=True, now_ns=drive.now, fault_active=False)
    drive.owner.update(state, now_ns=drive.now, standard_enabled=enabled)
  assert not drive.owner.allowed_latch


class FakeSM(dict):
  def all_checks(self, _):
    return True


@pytest.mark.parametrize('candidate,retained', ((CAR.VOLKSWAGEN_CRAFTER_MK2, False), (CAR.VOLKSWAGEN_GOLF_MK7, True)))
def test_selfdrived_does_not_retain_lateral_through_the_alert(monkeypatch, candidate, retained):
  monkeypatch.setattr(dm_module, 'armed_lateral_current', lambda *_, **__: True)
  intent = SimpleNamespace(producerSessionId='card', allowedLatch=True)
  sd = SimpleNamespace(CP=params(candidate), sm=FakeSM(driverMonitoringState=monitoring('three')), aol_session_id='axis',
                       events=SimpleNamespace(names=[]), aol_car_state_log_ns=1, aol_dm_lateral_inhibit=False,
                       aol_axis_decision=SimpleNamespace(lateral_active=True))
  dm_module.observe_owner(sd, intent, intent)
  assert dm_module.lateral_event_context(sd, None, intent, None, 1, False)[0] == retained
  assert sd.aol_dm_lateral_inhibit != retained
  # The alert clearing alone keeps lateral withdrawn; card's withdrawn latch releases it.
  sd.sm['driverMonitoringState'] = monitoring()
  dm_module.observe_owner(sd, intent, intent)
  assert sd.aol_dm_lateral_inhibit != retained
  dm_module.observe_owner(sd, SimpleNamespace(producerSessionId='card', allowedLatch=False), intent)
  assert not sd.aol_dm_lateral_inhibit


def test_real_selfdrived_controls_and_card_end_lateral_until_main_cycle():
  with ExitStack() as cleanup:
    cleanup.enter_context(OpenpilotPrefix())
    cleanup.enter_context(mock.patch.dict('os.environ', {'SIMULATION': '0', 'AOL_REPLAY_RUNTIME': '1'}))
    Params().put_bool('AlwaysOnLateral', True, block=True)
    cp = params()
    card_cp = structs.CarParams(**cp.to_dict())
    case = authority_case()
    cleanup.callback(case.doCleanups)
    sd, _, drive = case._authority_callers(False, cp=cp, genuine_events=True)
    card = card_module.Car(CI=CarInterface(card_cp), RI=CarInterface.RadarInterface(card_cp))
    assert card.CP.to_dict() == sd.CP.to_dict()
    assert isinstance(card.aol_card_intent, DmLatchedCardIntent) and card.dm_latch_sm is not None
    dm = {'now': monitoring()}
    original = sd.update_events

    def dm_events(state):
      sd.sm.data['driverMonitoringState'] = dm['now'].as_reader()
      return original(state)

    cleanup.enter_context(mock.patch.object(sd, 'update_events', side_effect=dm_events))
    owner, tick = card.aol_card_intent, 0

    def step(level='none', main=True):
      nonlocal tick
      dm['now'] = monitoring(level)
      latched = owner.allowed_latch
      state = car_state()
      axis, _, command = drive(tick, observed_state=state, latched=latched, allowed=latched, native_request_long=False)
      assert EventName.controlsMismatch not in sd.events.names and not sd.aol_authority_lost
      state.cruiseState.available = main  # the harness always drives with MAIN on
      owner.observe_driver_monitoring(dm['now'])
      owner.update(state, now_ns=10_000_000_000 + tick * 10_000_000)
      tick += 1
      return axis.lateralActive, command.latActive

    step()
    step()
    assert step('two') == (True, True)
    assert step('three') == (False, False)  # withdrawn in the same cycle, before card reports it
    assert not owner.allowed_latch
    for _ in range(5):
      assert step() == (False, False)
    step(main=False)
    step()
    assert owner.allowed_latch
    assert step() == (True, True)
