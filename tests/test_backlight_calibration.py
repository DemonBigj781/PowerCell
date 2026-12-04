import asyncio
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
        self.manual = False
        def command(action, _):
            self.commands.append(action)
            self.manual = action == 'stop'
        self.enterContext(patch.object(cal, 'ctl', side_effect=command))
        number = cal.number
        def simulated_number(path):
            if self.manual and path == self.fan / 'fan1_input':
                return number(self.fan / 'fan1_target')
            return number(path)
        self.enterContext(patch.object(cal, 'number', side_effect=simulated_number))
        self.enterContext(patch.object(cal, 'active', return_value=True))

    def clock(self):
        elapsed = [0.0]
        def sleep(seconds):
            elapsed[0] += seconds
        return elapsed, sleep, lambda: elapsed[0]

    def test_screen_sweep_and_proportional_readout(self):
        observed = []

        elapsed, sleep, clock = self.clock()
        def read():
            level = cal.number(self.dev / 'actual_brightness')
            return (cal.number(self.fan / 'fan1_input'), 3.0 + level * .004, 5.0,
                    ((self.dev.name, str(level)),), 0.0)
        result = cal.screen_power_check((self.fan, self.root), read, sleep=sleep, monotonic=clock,
                on_window=lambda: observed.append((cal.number(self.dev / 'brightness'), read()[0])))
        self.assertEqual(observed, [(x, 7300) for x in (51, 102, 153, 204, 255)] * 3)
        self.assertAlmostEqual(elapsed[0], 30)
        self.assertEqual(result['screenDeltaWatts'], 0.82)
        self.assertEqual(result['usableBrightnessLevels'], 5)
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)
        self.assertFalse(cal.BRIGHTNESS_STATE.exists())
        with patch.object(cal, 'matching_record', return_value={'status': 'error', 'screenPower': result}):
            self.assertEqual(cal.estimate_backlight_watts(), 0.35)
            (self.dev / 'brightness').write_text('255')
            self.assertEqual(cal.estimate_backlight_watts(), 1.02)
        with patch.object(cal, 'matching_record', return_value={}):
            self.assertIsNone(cal.estimate_backlight_watts())

    def test_interrupted_max_brightness_preserves_new_user_selection(self):
        def interrupted(read, *_args, seconds, on_window=None, on_drift=None):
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

    def test_old_brightness_failure_migration_is_eligible_on_next_unplug(self):
        result_path = self.root / 'calibration.json'
        prior = {'token': 'a' * 32, 'armedBoot': 'current', 'brightnessAbortRetryArmed': True}
        cal.write_state(result_path, {'status': 'error', 'generation': 'b' * 32,
                         'message': 'Screen brightness changed during the ramp.'})
        with patch.object(cal, 'curve_path', return_value=result_path), \
             patch.object(cal, 'boot_marker', return_value=self.root / 'last-boot.json'), \
             patch.object(cal, 'current_boot', return_value='current'), \
             patch.object(cal, 'GENERATION', None), patch.object(cal, 'ARMED_FOR_REBOOT', False):
            state, allowed = cal.prepare_startup(prior)
            self.assertFalse(allowed)
            self.assertEqual(prior, state)
            self.assertTrue(cal.needs_retry(cal.matching_record()))

    def test_failed_run_retries_once_per_unplug_without_reboot(self):
        sources = iter(['battery', 'battery', 'ac', 'unknown', 'battery', 'battery',
                        'battery', 'ac', 'battery', 'battery', 'battery'])
        attempts = []

        def power_source():
            source = next(sources, None)
            if source is None:
                cal.GENERATION = None
                return 'unknown'
            return source

        async def no_wait(_):
            pass

        with patch.object(cal, 'GENERATION', 'a' * 32), patch.object(cal, 'ARMED_FOR_REBOOT', True), \
             patch.object(cal, 'matching_record', return_value={'status': 'error'}), \
             patch.object(cal, 'retry_marker', return_value=self.root / 'retry.json'), \
             patch.object(cal, 'power_source', side_effect=power_source), \
             patch.object(cal, 'start', side_effect=lambda retry=False: attempts.append(retry)), \
             patch.object(cal.asyncio, 'sleep', side_effect=no_wait):
            asyncio.run(cal.observe_at_startup())
        self.assertEqual(attempts, [True, True])
        self.assertFalse((self.root / 'retry.json').exists())

    def test_completed_results_do_not_retry_and_partial_results_do(self):
        self.assertEqual(cal.retry_transition({'status': 'complete', 'screenPower': {'screenDeltaWatts': .5}},
                                              True, 'battery'), (False, False))
        partial = {'status': 'complete', 'screenPowerMessage': 'Fan is too warm.'}
        self.assertEqual(cal.retry_transition(partial, False, 'ac'), (True, False))
        self.assertEqual(cal.retry_transition(partial, True, 'battery'), (False, True))
        self.assertEqual(cal.retry_transition({'status': 'running'}, True, 'battery'), (False, False))

    def test_visible_phase_requires_a_live_current_boot_observation(self):
        running = {'status': 'running', 'bootId': 'test-boot', 'startedMonotonic': 30}
        with patch.object(cal, 'current_boot', return_value='test-boot'), \
             patch.object(cal.time, 'monotonic', return_value=35):
            self.assertEqual(cal.active_calibration_phase({**running, 'phase': 'fan'}), 'fan')
            self.assertEqual(cal.active_calibration_phase({**running, 'phase': 'backlight'}), 'backlight')
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'fan', 'status': 'waiting'}))
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'fan', 'bootId': 'old-boot'}))
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'unknown'}))
        with patch.object(cal.time, 'monotonic', return_value=200):
            self.assertIsNone(cal.active_calibration_phase({**running, 'phase': 'fan'}))

    def test_fixed_test_reasserts_brightness_and_replaces_interrupted_window(self):
        calls = []
        progress = []
        def snapshot(read, *_):
            calls.append(read())
            if len(calls) == 1:
                (self.dev / 'brightness').write_text('70')
                read()  # Drop this window, then retry after reasserting 50%.
            return [(3650, 3.0, 5.0, [(self.dev.name, str(read()))], 0)] * 5
        with patch.object(cal, 'timed_snapshot', side_effect=snapshot):
            rows = cal.observe_at_brightness(lambda: cal.number(self.dev / 'brightness'),
                    seconds=3, sleep=lambda _: None, on_window=lambda: progress.append(1))
        self.assertEqual(calls, [128, 128, 128, 128])
        self.assertEqual(len(progress), 3)
        self.assertEqual(len(rows), 2)  # First step conditions the battery cache.
        self.assertEqual(cal.number(self.dev / 'brightness'), 70)
        self.assertFalse(cal.BRIGHTNESS_STATE.exists())

    def test_progress_uses_collected_windows_and_never_mislists_a_failure(self):
        result = self.root / 'calibration.json'
        state = {'status': 'running', 'bootId': 'this-boot', 'startedMonotonic': 30}
        with patch.object(cal, 'curve_path', return_value=result), \
             patch.object(cal, 'current_boot', return_value='this-boot'), \
             patch.object(cal.time, 'monotonic', return_value=40):
            advance = cal.track_calibration_phase(state, 'backlight', 10)
            self.assertEqual(cal.calibration_readout(cal.read_state(result))['calibrationPercent'], 0)
            for _ in range(4):
                advance()
            self.assertEqual(cal.calibration_readout(cal.read_state(result))['calibrationPercent'], 40)
            for _ in range(6):
                advance()
            self.assertEqual(cal.calibration_readout(cal.read_state(result))['calibrationPercent'], 99)
        self.assertEqual(cal.calibration_readout({'status': 'error'}), {
            'calibrationPhase': None, 'calibrationPercent': None, 'fanCalibrationFailed': True,
            'backlightCalibrationFailed': False})
        self.assertTrue(cal.calibration_readout({'status': 'complete',
                       'screenPowerMessage': 'Brightness drift'})['backlightCalibrationFailed'])

    def test_half_brightness_rounding_is_not_dimming(self):
        (self.dev / 'brightness').write_text('32767')
        (self.dev / 'max_brightness').write_text('65535')
        with patch.object(cal, 'observe', side_effect=lambda read, *_args, **_kwargs: read()):
            actual = cal.observe_at_brightness(lambda: cal.number(self.dev / 'brightness'),
                                               sleep=lambda _: None)
        self.assertEqual(actual, 32767)
        self.assertFalse(cal.BRIGHTNESS_STATE.exists())
        self.assertFalse(cal.brightness_matches(32700, 32768, 65535))
        self.assertFalse(cal.brightness_matches(127, 128, 255))

    def test_passive_fan_failure_explains_limited_rpm_span(self):
        rows = [{'rpm': value} for value in (1466, 1500, 1500, 1505, 1526)]
        with self.assertRaisesRegex(cal.CalibrationError, '1466 to 1526 RPM'):
            cal.estimate(rows)

    def test_fan_sweep_uses_five_speeds_at_full_brightness_and_restores_auto(self):
        observed = []
        (self.fan / 'fan1_target').write_text('1460')
        (self.fan / 'fan1_input').write_text('1490')
        elapsed, sleep, clock = self.clock()
        def read():
            level = cal.number(self.dev / 'actual_brightness')
            rpm = cal.number(self.fan / 'fan1_input')
            return (rpm, 3.0 + 1.3 * (rpm / 7300) ** 3, 5.0, ((self.dev.name, str(level)),), 0.0)
        result = cal.fan_power_check((self.fan, self.root), read, sleep=sleep, monotonic=clock,
                    on_window=lambda: observed.append((cal.number(self.dev / 'brightness'), read()[0])))
        self.assertEqual(observed, [(255, x) for x in (1460, 2920, 4380, 5840, 7300)])
        self.assertAlmostEqual(elapsed[0], 10)
        self.assertAlmostEqual(result['cubicModelAtFullWatts'], 1.3)
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)

    def test_fan_sweep_does_not_reduce_cooling_auto_is_requesting(self):
        (self.fan / 'fan1_target').write_text('2271')
        before = cal.number(self.dev / 'brightness')
        with self.assertRaisesRegex(cal.CalibrationError, 'Automatic cooling'):
            cal.fan_power_check((self.fan, self.root), lambda: None, sleep=lambda _: None)
        self.assertEqual(self.commands, [])
        self.assertEqual(cal.number(self.dev / 'brightness'), before)
        self.assertFalse(cal.SCREEN_FAN_STATE.exists())

    def test_high_temperature_during_fan_sweep_restores_auto_without_a_result(self):
        (self.fan / 'fan1_target').write_text('1460')
        (self.fan / 'fan1_input').write_text('1490')
        def safety(*_):
            if self.manual:
                raise cal.CalibrationError('Temperature limit')
        with patch.object(cal, 'check_screen_fan_safety', side_effect=safety):
            with self.assertRaisesRegex(cal.CalibrationError, 'Temperature limit'):
                cal.fan_power_check((self.fan, self.root), lambda: None, sleep=lambda _: None)
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)
        self.assertFalse(cal.SCREEN_FAN_STATE.exists())

    def test_zero_backlight_fallback_restores_previous_setting(self):
        def sample(read, *_args, **_kwargs):
            self.assertEqual(cal.number(self.dev / 'brightness'), 0)
            return read()
        with patch.object(cal, 'observe', side_effect=sample):
            result = cal.observe_at_brightness(lambda: 42, percent=0, sleep=lambda _: None)
        self.assertEqual(result, 42)
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)
        self.assertFalse(cal.BRIGHTNESS_STATE.exists())

    def test_fan_off_fallback_observes_auto_and_never_commands_zero(self):
        for name in ('fan1_input', 'fan1_target'):
            (self.fan / name).write_text('0')

        _, sleep, clock = self.clock()
        def read():
            level = cal.number(self.dev / 'actual_brightness')
            return (0, 3 + level / 100, 4.0, ((self.dev.name, str(level)),), None)
        result = cal.screen_power_check((self.fan, self.root), read, sleep=sleep, monotonic=clock, fan_off=True)
        self.assertEqual(result['fixedFanPercent'], 0)
        self.assertEqual(self.commands, [])
        (self.fan / 'fan1_input').write_text('1500')
        with self.assertRaisesRegex(cal.CalibrationError, 'Auto needs cooling'):
            cal.screen_power_check((self.fan, self.root), lambda: None, fan_off=True)
        self.assertEqual(self.commands, [])

    def test_worker_attempts_fallbacks_only_after_both_primary_sweeps(self):
        calls = []
        result_path = self.root / 'calibration.json'
        def fan(*_args, brightness=100, **_kwargs):
            calls.append(('fan', brightness))
            if brightness == 100:
                raise cal.PowerFitError('Insufficient matched fan samples.')
            return {'baselineRpm': 1460, 'fixedBrightnessPercent': 0}
        def screen(*_args, fan_off=False, **_kwargs):
            calls.append(('screen', fan_off))
            if not fan_off:
                raise cal.PowerFitError('Insufficient matched brightness samples.')
            return {'fixedFanPercent': 0}
        with patch.object(cal, 'GENERATION', 'a'*32), patch.object(cal, 'curve_path', return_value=result_path), \
             patch.object(cal, 'sensors', return_value=(self.fan, self.root)), \
             patch.object(cal.signal, 'signal'), patch.object(cal, 'fan_power_check', side_effect=fan), \
             patch.object(cal, 'screen_power_check', side_effect=screen):
            cal.main()
        self.assertEqual(calls, [('fan', 100), ('screen', False), ('fan', 0), ('screen', True)])
        self.assertEqual(cal.read_state(result_path)['status'], 'complete')

    def test_uncertain_level_waits_to_settle_and_measurement_has_its_own_second(self):
        elapsed, sleep, clock = self.clock()
        applied, observations = [], []
        def configure(index):
            sleep(.015)
            applied.append((index, elapsed[0]))
        def ready(index):
            age = elapsed[0] - applied[-1][1]
            if index == 2 and age < 1.5:
                return ((self.dev.name, str(int(age * 10))), 1500 + int(age * 500))
            return ((self.dev.name, str(index)), 1500)
        def read():
            index, start = applied[-1]
            observations.append((index, elapsed[0] - start))
            return (1500, 2.0, 5.0, ((self.dev.name, str(index)),), None)
        rows = cal.sample_calibration_pass(configure, ready, read, sleep, clock)
        self.assertEqual([i for i, _ in applied], list(range(5)))
        self.assertTrue(all(row and row['samples'] == 10 for row in rows))
        self.assertTrue(all(age >= .999 for _, age in observations))
        delayed = [age for index, age in observations if index == 2]
        self.assertGreaterEqual(min(delayed), 1.69)
        self.assertAlmostEqual(max(delayed) - min(delayed), .9)

    def test_only_bad_windows_are_retried_and_persistent_failure_is_bounded(self):
        _, sleep, clock = self.clock()
        applied, observed = [], []
        retried = set()
        def configure(index):
            applied.append(index)
        def ready(index):
            if index == 3:
                return None
            return ((self.dev.name, str(index)), 1500)
        def read():
            index = applied[-1]
            rpm = 1700 if index == 1 and applied.count(1) == 1 else 1500
            return (rpm, 2.0, 5.0, ((self.dev.name, str(index)),), None)
        args = configure, ready, read, sleep, clock, lambda: observed.append(applied[-1]), retried
        rows = cal.sample_calibration_pass(*args)
        self.assertEqual(applied, [0, 1, 1, 2, 3, 3, 4])
        self.assertEqual(observed, [0, 1, 2, 4])
        self.assertIsNone(rows[3])
        cal.sample_calibration_pass(*args)
        self.assertEqual(applied[-5:], list(range(5)))

    def test_retry_only_runs_the_failed_component(self):
        result_path = self.root / 'calibration.json'
        for previous, expected in [
            ({'status': 'complete', 'baselineRpm': 1460, 'screenPowerMessage': 'Failed'}, 'screen'),
            ({'status': 'error', 'screenPower': {'screenDeltaWatts': .5}}, 'fan'),
        ]:
            with self.subTest(expected=expected), \
                 patch.dict(cal.os.environ, {'POWERCELL_FAN_RETRY': '1'}), \
                 patch.object(cal, 'GENERATION', 'a'*32), patch.object(cal, 'curve_path', return_value=result_path), \
                 patch.object(cal, 'active', side_effect=lambda unit: unit == cal.STOCK), \
                 patch.object(cal, 'sensors', return_value=(self.fan, self.root)), \
                 patch.object(cal.signal, 'signal'), patch.object(cal, 'write_status'), \
                 patch.object(cal, 'fan_power_check', return_value={'baselineRpm': 1460}) as fan, \
                 patch.object(cal, 'screen_power_check', return_value={'screenDeltaWatts': .5}) as screen:
                cal.write_state(result_path, {**previous, 'generation': 'a'*32})
                cal.main()
                self.assertEqual(fan.call_count, int(expected == 'fan'))
                self.assertEqual(screen.call_count, int(expected == 'screen'))
                result = cal.read_state(result_path)
                self.assertEqual(result['status'], 'complete')
                self.assertEqual(result['baselineRpm'], 1460)
                self.assertEqual(result['screenPower']['screenDeltaWatts'], .5)

    def test_brightness_restores_on_interrupted_transition(self):
        with cal.backlight_sequence() as (set_level, _):
            set_level(20)
            state = cal.read_state(cal.BRIGHTNESS_STATE)
            cal.write_state(cal.BRIGHTNESS_STATE, {**state, 'percent': 40, 'target': 102, 'priorPercent': 20})
        self.assertEqual(cal.number(self.dev / 'brightness'), 87)
