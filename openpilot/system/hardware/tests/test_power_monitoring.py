
from openpilot.common.test import OpenpilotTestCase
from openpilot.common.params import Params
from openpilot.system.hardware.power_monitoring import PowerMonitoring, CAR_BATTERY_CAPACITY_uWh, \
                                                CAR_CHARGING_RATE_W, VBATT_PAUSE_CHARGING, DELAY_SHUTDOWN_TIME_S, \
                                                PARKED_VOLTAGE_CUTOFF_MV, VOLTAGE_SHUTDOWN_MIN_OFFROAD_TIME_S, \
                                                VOLTAGE_SHUTDOWN_SUSTAINED_TIME_S
from openpilot.starpilot.power.offroad_preferences import KEY

# Create fake time
ssb = 0.
def mock_time_monotonic():
  global ssb
  ssb += 1.
  return ssb

def set_mock_time(value):
  global ssb
  ssb = value

TEST_DURATION_S = 50
GOOD_VOLTAGE = 12 * 1e3
VOLTAGE_BELOW_PAUSE_CHARGING = (VBATT_PAUSE_CHARGING - 1) * 1e3

def pm_patch(mocker, name, value, constant=False):
  if constant:
    mocker.patch(f"openpilot.system.hardware.power_monitoring.{name}", value)
  else:
    mocker.patch(f"openpilot.system.hardware.power_monitoring.{name}", return_value=value)


class TestPowerMonitoring(OpenpilotTestCase):
  def setup_method(self):
    self._fixture("mocker").patch("time.monotonic", mock_time_monotonic)
    self.params = Params()

  # Test to see that it doesn't do anything when pandaState is None
  def test_panda_state_present(self):
    pm = PowerMonitoring()
    for _ in range(10):
      pm.calculate(None, False)
    assert pm.get_power_used() == 0
    assert pm.get_car_battery_capacity() == (CAR_BATTERY_CAPACITY_uWh / 10)

  # Test to see that it doesn't integrate offroad when ignition is True
  def test_offroad_ignition(self):
    pm = PowerMonitoring()
    for _ in range(10):
      pm.calculate(GOOD_VOLTAGE, True)
    assert pm.get_power_used() == 0

  # Test to see that it integrates with discharging battery
  def test_offroad_integration_discharging(self, mocker):
    POWER_DRAW = 4
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    for _ in range(TEST_DURATION_S + 1):
      pm.calculate(GOOD_VOLTAGE, False)
    expected_power_usage = ((TEST_DURATION_S/3600) * POWER_DRAW * 1e6)
    assert abs(pm.get_power_used() - expected_power_usage) < 10

  # Test to check positive integration of car_battery_capacity
  def test_car_battery_integration_onroad(self, mocker):
    POWER_DRAW = 4
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = 0
    for _ in range(TEST_DURATION_S + 1):
      pm.calculate(GOOD_VOLTAGE, True)
    expected_capacity = ((TEST_DURATION_S/3600) * CAR_CHARGING_RATE_W * 1e6)
    assert abs(pm.get_car_battery_capacity() - expected_capacity) < 10

  # Test to check positive integration upper limit
  def test_car_battery_integration_upper_limit(self, mocker):
    POWER_DRAW = 4
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = CAR_BATTERY_CAPACITY_uWh - 1000
    for _ in range(TEST_DURATION_S + 1):
      pm.calculate(GOOD_VOLTAGE, True)
    estimated_capacity = CAR_BATTERY_CAPACITY_uWh + (CAR_CHARGING_RATE_W / 3600 * 1e6)
    assert abs(pm.get_car_battery_capacity() - estimated_capacity) < 10

  # Test to check negative integration of car_battery_capacity
  def test_car_battery_integration_offroad(self, mocker):
    POWER_DRAW = 4
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = CAR_BATTERY_CAPACITY_uWh
    for _ in range(TEST_DURATION_S + 1):
      pm.calculate(GOOD_VOLTAGE, False)
    expected_capacity = CAR_BATTERY_CAPACITY_uWh - ((TEST_DURATION_S/3600) * POWER_DRAW * 1e6)
    assert abs(pm.get_car_battery_capacity() - expected_capacity) < 10

  # Test to check negative integration lower limit
  def test_car_battery_integration_lower_limit(self, mocker):
    POWER_DRAW = 4
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = 1000
    for _ in range(TEST_DURATION_S + 1):
      pm.calculate(GOOD_VOLTAGE, False)
    estimated_capacity = 0 - ((1/3600) * POWER_DRAW * 1e6)
    assert abs(pm.get_car_battery_capacity() - estimated_capacity) < 10

  # The van stays on while parked: neither time nor the capacity estimate stops it
  def test_stays_on_while_parked(self, mocker):
    pm_patch(mocker, "HARDWARE.get_current_power_draw", 4)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = 0
    start_time = ssb
    pm.calculate(GOOD_VOLTAGE, False)
    set_mock_time(start_time + 14 * 24 * 3600)
    assert not pm.should_shutdown(False, True, start_time, True)

  # The opt-in parked-power settings still apply their timeout
  def test_saved_policy_timeout(self):
    self.params.put(KEY, {"version": 1, "enabled": True, "delayHours": 1, "cutoffTenths": 118}, block=True)
    pm = PowerMonitoring()
    start_time = ssb
    set_mock_time(start_time + 3590)
    assert not pm.should_shutdown(False, True, start_time, True)
    set_mock_time(start_time + 3601)
    assert pm.should_shutdown(False, True, start_time, True)

  def _low_voltage(self, start_time, millivolts):
    pm = PowerMonitoring()
    pm.car_voltage_mV = millivolts
    set_mock_time(start_time + DELAY_SHUTDOWN_TIME_S + 1)
    return pm

  def test_low_voltage_must_be_sustained(self):
    start_time = ssb
    pm = self._low_voltage(start_time, PARKED_VOLTAGE_CUTOFF_MV - 1)
    assert not pm.should_shutdown(False, True, start_time, True)
    set_mock_time(ssb + VOLTAGE_SHUTDOWN_SUSTAINED_TIME_S - 5)
    assert not pm.should_shutdown(False, True, start_time, True)
    pm.car_voltage_mV = GOOD_VOLTAGE
    assert not pm.should_shutdown(False, True, start_time, True)
    pm.car_voltage_mV = PARKED_VOLTAGE_CUTOFF_MV - 1
    assert not pm.should_shutdown(False, True, start_time, True)
    set_mock_time(ssb + VOLTAGE_SHUTDOWN_SUSTAINED_TIME_S)
    assert pm.should_shutdown(False, True, start_time, True)

  def test_voltage_above_cutoff_stays_on(self):
    start_time = ssb
    pm = self._low_voltage(start_time, PARKED_VOLTAGE_CUTOFF_MV)
    assert not pm.should_shutdown(False, True, start_time, True)
    set_mock_time(ssb + 3600)
    assert not pm.should_shutdown(False, True, start_time, True)

  # Test to check policy of not stopping charging when DisablePowerDown is set
  def test_disable_power_down(self, mocker):
    POWER_DRAW = 0 # To stop shutting down for other reasons
    TEST_TIME = 100
    self.params.put_bool("DisablePowerDown", True, block=True)
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = CAR_BATTERY_CAPACITY_uWh
    ignition = False
    for i in range(TEST_TIME):
      pm.calculate(VOLTAGE_BELOW_PAUSE_CHARGING, ignition)
      if i % 10 == 0:
        assert not pm.should_shutdown(ignition, True, ssb, False)
    assert not pm.should_shutdown(ignition, True, ssb, False)

  # Test to check policy of not stopping charging when ignition
  def test_ignition(self, mocker):
    POWER_DRAW = 0 # To stop shutting down for other reasons
    TEST_TIME = 100
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = CAR_BATTERY_CAPACITY_uWh
    ignition = True
    for i in range(TEST_TIME):
      pm.calculate(VOLTAGE_BELOW_PAUSE_CHARGING, ignition)
      if i % 10 == 0:
        assert not pm.should_shutdown(ignition, True, ssb, False)
    assert not pm.should_shutdown(ignition, True, ssb, False)

  # Test to check policy of not stopping charging when harness is not connected
  def test_harness_connection(self, mocker):
    POWER_DRAW = 0 # To stop shutting down for other reasons
    TEST_TIME = 100
    pm_patch(mocker, "HARDWARE.get_current_power_draw", POWER_DRAW)
    pm = PowerMonitoring()
    pm.car_battery_capacity_uWh = CAR_BATTERY_CAPACITY_uWh

    ignition = False
    for i in range(TEST_TIME):
      pm.calculate(VOLTAGE_BELOW_PAUSE_CHARGING, ignition)
      if i % 10 == 0:
        assert not pm.should_shutdown(ignition, False, ssb, False)
    assert not pm.should_shutdown(ignition, False, ssb, False)

  def test_delay_shutdown_time(self):
    offroad_timestamp = ssb
    pm = PowerMonitoring()
    pm.car_voltage_mV = VOLTAGE_BELOW_PAUSE_CHARGING
    set_mock_time(offroad_timestamp + VOLTAGE_SHUTDOWN_MIN_OFFROAD_TIME_S)
    assert not pm.should_shutdown(False, True, offroad_timestamp, True)
    set_mock_time(offroad_timestamp + DELAY_SHUTDOWN_TIME_S - 1)
    assert not pm.should_shutdown(False, True, offroad_timestamp, True), \
                     f"Should not shutdown before {DELAY_SHUTDOWN_TIME_S} seconds offroad time"
    set_mock_time(offroad_timestamp + DELAY_SHUTDOWN_TIME_S)
    assert pm.should_shutdown(False, True, offroad_timestamp, True), \
                    f"Should shutdown after {DELAY_SHUTDOWN_TIME_S} seconds offroad time"
