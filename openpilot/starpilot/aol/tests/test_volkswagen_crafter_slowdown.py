"""Crafter: braking below 50 km/h pauses steering, and it resumes by itself above 50.

Real Card, SelfdriveD, Controls and Panda safety code; the CAN input follows the road logs of 31 Dec 2026.
"""
from dataclasses import dataclass, field

import pytest

from opendbc.car.volkswagen.values import CAR
from openpilot.cereal import log
from openpilot.starpilot.aol.tests.test_mqb_actual_callers import test_mqb_full_engagement_brake_reverse_drive_actual_callers as run_rig

run_rig.__test__ = False


@dataclass
class Slowdown:
  brake_until: int = 130
  eps_status: int = 4
  eps_ticks: int = 40
  steering_until: int = 55
  gas_until: int = 260
  eps_delay: int = 0
  brake_again: tuple = (0, 0)
  cruise_before: bool = False
  cruise_until: int = 41
  cruise_after: int | None = None
  buttons: tuple = ()
  main_off: int | None = None
  main_on: int = 260
  speed: tuple = ((40, 70, 150, 180), (72, 40, 40, 80))
  eps_below: float = 50 / 3.6
  resumes: bool = True
  first_low: int | None = None
  history: list = field(default_factory=list)

  def check(self, tick, state, command, permission, owner, sd, cp):
    self.history.append((tick, round(state.vEgo * 3.6, 1), state.brakePressed, state.steerFaultTemporary, owner.allowed_latch,
                         command.latActive, permission, owner.latch_clear_reason))
    context = self.history[-6:]
    if command.latActive:
      assert permission & 1 and state.vEgo > cp.minSteerSpeed and not state.steerFaultTemporary, context
    if tick < 30:
      return
    assert log.OnroadEvent.EventName.controlsMismatch not in sd.events.names, context
    if tick == 39:
      assert command.latActive and permission & 1, context
    if state.vEgo <= cp.minSteerSpeed and self.first_low is None:
      self.first_low = tick
    if self.first_low is not None and state.vEgo <= cp.minSteerSpeed:
      assert not command.latActive, context
    if self.resumes and (self.main_off is None or tick < self.main_off):
      assert owner.allowed_latch, context
    if tick == 259:
      assert self.first_low is not None
      assert state.vEgo > cp.minSteerSpeed + 3
      assert command.latActive == self.resumes, context
      assert bool(permission & 1) == self.resumes, context
      if not self.resumes:
        assert not owner.allowed_latch


def run(phase=0, **kwargs):
  slowdown = Slowdown(**kwargs)
  run_rig('automatic', False, 0, False, False, candidate=CAR.VOLKSWAGEN_CRAFTER_MK2, forward_camera=True,
          native_phase=phase, slowdown=slowdown)
  assert slowdown.history[-1][0] == 259
  return slowdown


@pytest.mark.parametrize('phase', range(10))
@pytest.mark.parametrize('case', (
  {},                                               # fault ends while still braking (road log)
  {'eps_status': 0, 'eps_ticks': 0},                # no fault
  {'brake_until': 62},                              # brake released during the fault
  {'eps_ticks': 90, 'brake_until': 90},             # fault outlasts the brake
  {'cruise_before': True},
  {'steering_until': 200},                          # driver steers through it
  {'gas_until': 175},
  {'speed': ((40, 62, 75, 95), (72, 47, 47, 80)), 'brake_until': 66, 'eps_ticks': 60},  # short dip, fault outlasts it
  {'speed': ((40, 62, 75, 95), (72, 47, 47, 80)), 'brake_until': 110, 'eps_ticks': 60, 'gas_until': 0},
  {'eps_below': 60 / 3.6, 'eps_ticks': 25},         # rejected above the minimum while braking
  {'buttons': (('GRA_Abbrechen', 70), ('GRA_Tip_Wiederaufnahme', 85))},
), ids=('road_log', 'no_fault', 'release_in_fault', 'long_fault', 'cruise_before', 'driver_steers', 'gas_release',
        'short_dip', 'short_dip_braked', 'early_fault', 'buttons'))
def test_steering_resumes_after_slowing_below_the_minimum(phase, case):
  run(phase, **case)


@pytest.mark.parametrize('phase', range(10))
@pytest.mark.parametrize('eps_delay', (0, 1, 2, 3, 5, 8))
@pytest.mark.parametrize('case', (
  {'cruise_before': True, 'cruise_until': 260},                               # cruise stays on (road log, 14:02)
  {'cruise_before': True, 'cruise_until': 110, 'brake_again': (100, 130)},     # then braked, cruise ends below the minimum
  {'cruise_before': True, 'cruise_until': 110, 'brake_again': (100, 130), 'cruise_after': 145},  # and set again there
  {},                                                                         # rolling, steering only
), ids=('cruise_on', 'cruise_braked', 'cruise_set_again', 'steering_only'))
def test_steering_resumes_after_slowing_without_the_brake(phase, eps_delay, case):
  run(phase, brake_until=0, eps_delay=eps_delay, **case)


@pytest.mark.parametrize('phase', range(10))
@pytest.mark.parametrize('eps_delay', (1, 3, 5, 8))
@pytest.mark.parametrize('case', ({}, {'brake_until': 62}, {'cruise_before': True}, {'eps_ticks': 90, 'brake_until': 90}, {'steering_until': 200}),
                         ids=('road_log', 'release_in_fault', 'cruise_before', 'long_fault', 'driver_steers'))
def test_steering_resumes_when_the_fault_comes_after_the_pause(phase, eps_delay, case):
  run(phase, eps_delay=eps_delay, **case)


@pytest.mark.parametrize('phase', (0, 3, 7))
@pytest.mark.parametrize('eps_delay', (0, 5))
@pytest.mark.parametrize('case', (
  {'brake_until': 0, 'brake_again': (70, 140), 'cruise_before': True, 'cruise_until': 75},
  {'brake_until': 140},
  {'brake_until': 0},
), ids=('cruise_then_brake', 'braked', 'rolling'))
def test_steering_resumes_after_a_full_stop(phase, eps_delay, case):
  run(phase, eps_delay=eps_delay, speed=((40, 85, 145, 190), (72, 0, 0, 80)), **case)


@pytest.mark.parametrize('phase', (0, 5))
def test_cruise_set_after_a_slowdown_steers(phase):
  run(phase, cruise_after=190)


@pytest.mark.parametrize('phase', (0, 5))
@pytest.mark.parametrize('case', ({'eps_status': 2}, {'main_off': 100}, {'eps_status': 2, 'eps_delay': 5}, {'eps_status': 2, 'eps_delay': 5, 'brake_until': 0}),
                         ids=('permanent_fault', 'main_off', 'late_permanent_fault', 'late_permanent_fault_no_brake'))
def test_slowdown_never_hides_a_real_disengagement(phase, case):
  run(phase, resumes=False, **case)


@pytest.mark.parametrize('phase', range(10))
@pytest.mark.parametrize('cruise', (None, 125), ids=('steering_only', 'cruise_set_below_minimum'))
def test_main_cycled_below_the_minimum_steers_above_it(phase, cruise):
  run(phase, main_off=100, main_on=120, brake_until=90, cruise_after=cruise)


@pytest.mark.parametrize('phase', (0, 5))
def test_main_cycled_while_braking_below_the_minimum(phase):
  run(phase, main_off=70, main_on=90, cruise_after=140)


@pytest.mark.parametrize('phase', (0, 5))
def test_main_left_off_below_the_minimum_never_steers(phase):
  run(phase, main_off=100, resumes=False, cruise_after=None)
