import importlib.util
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch


def load_telemetry():
    spec = importlib.util.spec_from_file_location('test_telemetry_module',
            Path(__file__).resolve().parents[1] / 'py_modules' / 'telemetry.py')
    telemetry = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: ModuleType(name)
                   for name in ('cpu_utils', 'decky_plugin', 'fan_calibration')}):
        spec.loader.exec_module(telemetry)
    return telemetry


class BatteryChargeTest(unittest.TestCase):
    def setUp(self):
        self.telemetry = load_telemetry()

    def test_charge_units_capacity_and_missing_fields(self):
        values = self.telemetry._battery_charge_values({
            'CHARGE_NOW': '2360000', 'CHARGE_FULL': '2624000', 'CHARGE_FULL_DESIGN': '5200000'})
        self.assertEqual(values, {'batteryRemainingMah': 2360, 'batteryFullMah': 2624, 'batteryDesignMah': 5200})
        for sample in ({'ENERGY_NOW': '5367400'}, {'PRESENT': '0', 'CHARGE_NOW': '1000'}):
            self.assertTrue(all(v is None for v in self.telemetry._battery_charge_values(sample).values()))
        self.assertEqual(self.telemetry._battery_charge_values({'CHARGE_NOW': 0})['batteryRemainingMah'], 0)

    def test_sample_every_second_convert_delta_to_watts_and_reset_on_unplug(self):
        for sec in range(22):
            record = {'STATUS': 'Charging', 'CHARGE_NOW': 2310000 + sec * 250, 'VOLTAGE_NOW': 8000000}
            watts = self.telemetry._battery_delta_watts(record, True, now=sec)
            if sec < 15:
                self.assertIsNone(watts)
            else:
                self.assertAlmostEqual(watts, 7.2)
        for sec in range(22, 44):
            record = {'STATUS': 'Discharging', 'CHARGE_NOW': 2315500 - (sec - 22) * 250, 'VOLTAGE_NOW': 8000000}
            watts = self.telemetry._battery_delta_watts(record, False, now=sec)
            if sec - 22 < 15:
                self.assertIsNone(watts)
            else:
                self.assertAlmostEqual(watts, -7.2)

    def test_flat_counter_is_not_a_zero_watt_sample(self):
        record = {'STATUS': 'Charging', 'CHARGE_NOW': 2310000, 'VOLTAGE_NOW': 8000000, 'CURRENT_NOW': 500000}
        for sec in range(35):
            self.assertIsNone(self.telemetry._battery_delta_watts(record, True, now=sec))
        self.assertEqual(self.telemetry._battery_sample_watts(record), 4)
        self.assertLessEqual(len(self.telemetry._BATTERY_DELTA_SAMPLES), 31)

    def test_grouped_charge_without_operational_power(self):
        base = '/sys/class/power_supply/BAT1/'
        probe = {'uevent': 'POWER_SUPPLY_PRESENT=1\nPOWER_SUPPLY_CHARGE_NOW=2360000\n'
                           'POWER_SUPPLY_CHARGE_FULL=2624000\nPOWER_SUPPLY_STATUS=Unknown\n',
                 'status': 'Unknown'}
        with patch.object(self.telemetry, '_read_text', side_effect=lambda file: probe.get(file.removeprefix(base))):
            self.assertEqual(self.telemetry.get_battery_capacity()['batteryRemainingMah'], 2360)
