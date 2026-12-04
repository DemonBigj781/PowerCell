from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from py_modules import fan_calibration as cal


class BacklightCalibrationTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dev = self.root / 'amdgpu_bl1'
        self.dev.mkdir()
        for name, value in {'brightness': '87', 'max_brightness': '255'}.items():
            (self.dev / name).write_text(value)
        (self.dev / 'actual_brightness').symlink_to('brightness')
        self.fan = self.root / 'fan'
        self.fan.mkdir()
        for name in ('fan1_input', 'fan1_target'):
            (self.fan / name).write_text('3650')
        for key, value in {
            'backlight_device': lambda: self.dev,
            'BRIGHTNESS_STATE': self.root / 'backlight-restore.json',
            'SCREEN_FAN_STATE': self.root / 'fan-restore.json',
            'check_screen_fan_safety': lambda *_: None,
            'stock_fan_max': lambda: 7300,
            'on_battery': lambda: True,
        }.items():
            self.enterContext(patch.object(cal, key, value))
        self.commands = []
        self.enterContext(patch.object(cal, 'ctl', side_effect=lambda action, _: self.commands.append(action)))
        self.enterContext(patch.object(cal, 'active', return_value=True))

    def test_screen_sweep_and_proportional_readout(self):
        observed = []

        def phase(read, *_args, seconds):
            level = read()
            observed.append((level, seconds))
            return [{'rpm': 3650, 'apuWatts': 5.0, 'storage': 0.0, 'brightness': [(self.dev.name, str(level))],
                     'residualWatts': 3.0 if level == 128 else 3.6}] * seconds

        with patch.object(cal, 'observe', side_effect=phase):
            result = cal.screen_power_check((self.fan, self.root),
                     lambda: cal.number(self.dev / 'actual_brightness'), sleep=lambda _: None)
        self.assertEqual(observed, [(128, 5), (255, 5)])
        self.assertEqual(result['screenDeltaWatts'], 0.6)
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)
        self.assertFalse(cal.BRIGHTNESS_STATE.exists())
        with patch.object(cal, 'matching_record', return_value={'status': 'error', 'screenPower': result}):
            self.assertEqual(cal.estimate_backlight_watts(), 0.41)
            (self.dev / 'brightness').write_text('255')
            self.assertEqual(cal.estimate_backlight_watts(), 1.20)
        with patch.object(cal, 'matching_record', return_value={}):
            self.assertIsNone(cal.estimate_backlight_watts())

    def test_interrupted_max_brightness_preserves_new_user_selection(self):
        def interrupted(read, *_args, seconds):
            read()
            (self.dev / 'brightness').write_text('64')
            return read()
        with patch.object(cal, 'observe', side_effect=interrupted):
            with self.assertRaisesRegex(cal.CalibrationError, 'brightness changed'):
                cal.observe_at_brightness(lambda: None, 100, sleep=lambda _: None)
        self.assertEqual(cal.number(self.dev / 'brightness'), 64)
        self.assertFalse(cal.BRIGHTNESS_STATE.exists())

    def test_stop_cleanup_can_restore_max_brightness(self):
        (self.dev / 'brightness').write_text('255')
        cal.write_state(cal.BRIGHTNESS_STATE, {'device': str(self.dev.resolve()), 'original': 87,
                         'target': 255, 'percent': 100})
        cal.restore_brightness()
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)

    def test_old_brightness_failure_rearms_once_for_next_boot(self):
        result_path = self.root / 'calibration.json'
        prior = {'token': 'a' * 32, 'armedBoot': 'old'}
        cal.write_state(result_path, {'status': 'error', 'generation': prior['token'],
                         'message': 'Screen brightness changed during the ramp.'})
        with patch.object(cal, 'curve_path', return_value=result_path), \
             patch.object(cal, 'boot_marker', return_value=self.root / 'last-boot.json'), \
             patch.object(cal, 'current_boot', return_value='current') as boot, \
             patch.object(cal, 'GENERATION', None), patch.object(cal, 'ARMED_FOR_REBOOT', False):
            state, allowed = cal.prepare_startup(prior)
            self.assertFalse(allowed)
            self.assertNotEqual(prior['token'], state['token'])
            self.assertEqual(cal.matching_record(), {})
            boot.return_value = 'next'
            cal.write_state(result_path, {'status': 'error', 'generation': state['token'],
                             'message': 'Screen brightness changed during the ramp.'})
            self.assertEqual(cal.prepare_startup(state), (state, True))

    def test_visible_phase_requires_a_live_current_boot_observation(self):
        running = {'status': 'running', 'bootId': 'test-boot', 'startedMonotonic': 30}
        with patch.object(cal, 'current_boot', return_value='test-boot'), \
             patch.object(cal.time, 'monotonic', return_value=35):
            self.assertEqual(cal.active_calibration_phase({**running, 'phase': 'fan'}), 'fan')
            self.assertEqual(cal.active_calibration_phase({**running, 'phase': 'backlight'}), 'backlight')
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'fan', 'status': 'waiting'}))
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'fan', 'bootId': 'old-boot'}))
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'unknown'}))
        with patch.object(cal.time, 'monotonic', return_value=100):
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'fan'}))
