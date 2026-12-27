"""Crafter: the high camera reads lanes too narrow, and the driver's offset reaches 0.5 m."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from opendbc.car.hyundai.values import CAR as HYUNDAI
from opendbc.car.volkswagen.values import CAR as VOLKSWAGEN
from openpilot.starpilot.lateral.lane_centering import (LaneCenteringController, LaneCenteringSettings, MAX_OFFSET, lateral_scale,
                                                       raw_correction)
from openpilot.starpilot.lateral.lane_clearance import BodyDimensions
from openpilot.starpilot.lateral.lane_tracking import SingleLineTracker
from openpilot.starpilot.lateral.tests.test_lane_centering import model, observation, settled

SCALE = lateral_scale(SimpleNamespace(carFingerprint=VOLKSWAGEN.VOLKSWAGEN_CRAFTER_MK2))


def seen_by_crafter(left, right, path=0.):
  """What the model reports for these real distances."""
  return model(left=left / SCALE, right=right / SCALE, path=path / SCALE)


def test_only_the_crafter_is_scaled():
  assert SCALE == 1.52
  for car in (VOLKSWAGEN.VOLKSWAGEN_GOLF_MK7, HYUNDAI.HYUNDAI_IONIQ_6):
    assert lateral_scale(SimpleNamespace(carFingerprint=car)) == 1.


def test_real_lane_is_accepted_only_with_the_scale():
  source = observation(seen_by_crafter(-1.4, 2.0))
  assert settled(LaneCenteringController(), source).reason != 'qualified'
  assert settled(LaneCenteringController(scale=SCALE), source).reason == 'qualified'


def test_scaled_result_equals_a_car_height_camera():
  settings = LaneCenteringSettings(True, 0.36, 0.1, True, 1.0)
  scaled = settled(LaneCenteringController(scale=SCALE), observation(seen_by_crafter(-1.4, 2.0), settings=settings))
  plain = settled(LaneCenteringController(), observation(model(left=-1.4, right=2.0), settings=settings))
  assert scaled.correction == pytest.approx(plain.correction, rel=1e-4) and scaled.correction > 0.


def test_scaled_model_is_reused_within_one_sample():
  controller = LaneCenteringController(scale=SCALE)
  source = observation(seen_by_crafter(-1.7, 1.7))
  controller.update(source)
  first = controller._scaled
  controller.update(source)
  assert controller._scaled is first
  controller.update(replace(source, model_sample_id=2))
  assert controller._scaled is not first


def test_unreadable_model_gives_no_correction():
  controller = LaneCenteringController(scale=SCALE)
  settled(controller, observation(seen_by_crafter(-1.4, 2.0)))
  assert controller.update(observation(SimpleNamespace())).correction == 0.


def test_body_guard_cannot_be_combined_with_an_uncorrected_camera():
  with pytest.raises(ValueError):
    LaneCenteringController(body=BodyDimensions(2.04, 6.0), scale=SCALE)


def test_offset_reaches_half_a_metre_but_keeps_line_clearance():
  def target(half_width, offset):
    return raw_correction(model(left=-half_width, right=half_width), 20., offset, 0.) * 20. ** 2 / 2. + .08
  assert MAX_OFFSET == .5
  assert target(1.8, .36) == pytest.approx(.36, abs=1e-4)
  assert target(1.8, .9) == pytest.approx(.5, abs=1e-4)
  assert target(1.4, .5) == pytest.approx(.3, abs=1e-4)


@pytest.mark.parametrize('spacing,bound', ((1.8, .5), (1.4, .3), (1.0, 0.), (None, 0.)))
def test_single_line_offset_keeps_line_clearance(spacing, bound):
  tracker = SingleLineTracker()
  tracker.spacing = spacing
  assert tracker._bounded(.5) == pytest.approx(bound)
  assert tracker._bounded(-.5) == pytest.approx(-bound)
