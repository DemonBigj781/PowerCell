"""Bounded fan and backlight power calibration on the Jupiter Steam Deck."""
import asyncio
from contextlib import contextmanager
import glob
import json
import math
import os
import re
import uuid
from pathlib import Path
import signal
import stat
import statistics
import sys
import subprocess
import time

STOCK = 'jupiter-fan-control.service'
UNIT = 'powercell-fan-calibration.service'
STATE = Path('/run/powercell-fan-calibration/state.json')
BRIGHTNESS_STATE = STATE.with_name('brightness-restore.json')
SCREEN_FAN_STATE = STATE.with_name('screen-fan-restore.json')
STOCK_FAN_CONFIG = Path('/usr/share/jupiter-fan-control/jupiter-config.yaml')
GENERATION = os.environ.get('POWERCELL_FAN_GENERATION')
ARMED_FOR_REBOOT = False
SYSTEMCTL = '/usr/bin/systemctl'
APU_MATCH_TOLERANCE_W = .5
MIN_STEP_SAMPLES = 4
MIN_FIT_STEPS = 5
RAMP_STEPS = 10
NVME_ACTIVITY_MATCH = .05
STEP_SECONDS = 1
SAMPLE_INTERVAL = .1
CALIBRATION_LEVELS = (20, 40, 60, 80, 100)
NORMALIZATION_SECONDS = 1
MAX_SETTLE_SECONDS = 3
READY_READINGS = 3
STABLE_RPM_SPREAD = 100
FAN_PASSES = 3
BACKLIGHT_PASSES = 4
OBSERVATION_RUNTIME_SECONDS = 155

class CalibrationError(Exception):
    pass


class CalibrationInterrupted(CalibrationError):
    pass


class BrightnessDrift(CalibrationError):
    pass


class BrightnessHoldError(CalibrationError):
    pass


class PowerFitError(CalibrationError):
    pass

def ctl(*args, timeout=5, check=True):
    return subprocess.run([SYSTEMCTL, *args], timeout=timeout, check=check,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def active(unit):
    return ctl('is-active', '--quiet', unit, check=False, timeout=2).returncode == 0

def text(p):
    return Path(p).read_text().strip()

def number(p):
    return int(text(p))

def sensors():
    if text('/sys/class/dmi/id/board_name') != 'Jupiter':
        raise CalibrationError('Fan observation is only enabled on the LCD Steam Deck.')
    devices = {}
    for path in glob.glob('/sys/class/hwmon/hwmon*'):
        d = Path(path)
        try:
            devices[text(d / 'name')] = d
        except OSError:
            continue
    try:
        fan, gpu = (devices[n] for n in ('steamdeck_hwmon','amdgpu'))
        if text(fan/'fan1_label') != 'System Fan' or text(gpu/'power1_label') != 'slowPPT':
            raise ValueError()
        return fan, gpu
    except (KeyError, ValueError, OSError) as e:
        raise CalibrationError('Required fan and APU sensors are unavailable.') from e

def on_battery():
    return (number('/sys/class/power_supply/ACAD/online') == 0
            and text('/sys/class/power_supply/BAT1/status') == 'Discharging')

def read_sample(dev):
    fan, gpu = dev
    b = Path('/sys/class/power_supply/BAT1')
    if not on_battery():
        raise CalibrationError('Waiting for battery discharge to measure whole-Deck draw.')
    if number(fan/'fan1_fault'):
        raise CalibrationError('Fan fault detected.')
    try:
        apu = number(gpu / 'power1_input') / 1e6
    except (OSError, ValueError):
        apu = number(gpu / 'power1_average') / 1e6
    voltage, current = number(b/'voltage_now'), abs(number(b/'current_now'))
    if not on_battery():
        raise CalibrationError('Power source changed during the observation.')
    battery = voltage * current / 1e12
    if not 0 <= apu or not 0 < battery:
        raise CalibrationError('The APU or battery did not report usable wattage.')
    levels = tuple((p.name, text(p/'actual_brightness'))
                   for p in sorted(Path('/sys/class/backlight').glob('*')))
    return number(fan/'fan1_input'), battery-apu, apu, levels

def nvme_busy_ticks():
    # Block I/O counters do not send a command to the drive or wake it.
    counts = {}
    for path in sorted(Path('/sys/block').glob('nvme*n*')):
        try:
            counts[path.name] = int(text(path / 'stat').split()[9])
        except (OSError, ValueError, IndexError):
            return None
    return counts or None

def storage_load(previous, current, elapsed):
    if previous is None or current is None or elapsed < .075 or elapsed > 3:
        return None
    if previous.keys() != current.keys() or any(current[k] < previous[k] for k in current):
        return None
    return sum(current[k] - previous[k] for k in current) / (1000 * elapsed)

def comparable_storage(*samples):
    activity = [sample[4] for sample in samples]
    if all(load is None for load in activity):
        return True  # No usable disk activity counters in this window.
    return all(load is not None for load in activity) and max(activity) - min(activity) <= NVME_ACTIVITY_MATCH


def med(xs, i):
    return statistics.median(x[i] for x in xs)

def timed_snapshot(read, sleep, monotonic, start):
    deadline = start + STEP_SECONDS
    samples = []
    for slot in range(round(STEP_SECONDS / SAMPLE_INTERVAL)):
        scheduled = start + slot * SAMPLE_INTERVAL
        now = monotonic()
        if now >= deadline:
            break
        if now - scheduled >= SAMPLE_INTERVAL:
            continue  # Skip missed slots rather than issuing burst reads.
        if scheduled > now:
            sleep(scheduled - now)
        if monotonic() >= deadline:
            break
        sample = read()
        if monotonic() >= deadline:
            break
        samples.append(sample)
    remaining = deadline - monotonic()
    if remaining > 0:
        sleep(remaining)
    return samples

def cubic_fraction(rpm, low, high):
    return ((rpm / high) ** 3 - (low / high) ** 3) / (1 - (low / high) ** 3)

def average_step(samples):
    if len(samples) < MIN_STEP_SAMPLES:
        return None
    if any(x[3] != samples[0][3] for x in samples):
        return None  # Mixed-brightness windows cannot anchor a power estimate.
    storage = [x[4] for x in samples if x[4] is not None]
    return {
        'samples': len(samples),
        'rpm': statistics.mean(x[0] for x in samples),
        'apuWatts': statistics.mean(x[2] for x in samples),
        'batteryWatts': statistics.mean(x[1] + x[2] for x in samples),
        'residualWatts': statistics.mean(x[1] for x in samples),
        'brightness': samples[0][3],
        'storage': statistics.mean(storage) if storage else None,
    }

def comparable_steps(a, b):
    a_storage, b_storage = a['storage'], b['storage']
    return (
        abs(a['apuWatts'] - b['apuWatts']) <= APU_MATCH_TOLERANCE_W
        and ((a_storage is None and b_storage is None) or
             (a_storage is not None and b_storage is not None and
              abs(a_storage - b_storage) <= NVME_ACTIVITY_MATCH))
    )

def brightness_groups(steps):
    groups = {}
    for row in steps:
        groups.setdefault(row['brightness'], []).append(row)
    # Two substantially different speeds within one brightness level are
    # required to separate fan draw from the unknown screen-power offset.
    return [group for group in groups.values()
            if max(x['rpm'] for x in group) - min(x['rpm'] for x in group) >= 300]


def estimate(steps):
    if len(steps) < MIN_FIT_STEPS:
        raise PowerFitError('Not enough valid one-second averages. No estimate saved.')
    low, high = (round(fn(row['rpm'] for row in steps)) for fn in (min, max))
    if high - low < 1000:
        raise PowerFitError(f'Automatic fan speed only ranged from {low} to {high} RPM; not enough to estimate power.')
    candidates = []
    for seed in sorted(steps, key=lambda x: x['apuWatts']):
        group = [seed]
        for row in steps:
            if row is not seed and all(comparable_steps(row, prev) for prev in group):
                group.append(row)
        strata = brightness_groups(group)
        usable = sorted((row for level in strata for row in level), key=lambda x: x['rpm'])
        if len(usable) >= MIN_FIT_STEPS:
            candidates.append((usable, strata))
    if not candidates:
        raise PowerFitError('Not enough matching APU, storage, and screen-brightness readings. No estimate saved.')
    points, strata = max(candidates, key=lambda item: (item[0][-1]['rpm'] - item[0][0]['rpm'], len(item[0])))
    lo, hi = points[0]['rpm'], points[-1]['rpm']
    if hi-lo < 1000 or len({round(x['rpm'] / 150) for x in points}) < 4:
        raise PowerFitError('Fan RPM did not span enough distinct speeds. No estimate saved.')
    # A separate intercept per brightness level absorbs the screen's fixed
    # draw at that level. Only within-level differences determine the slope.
    centered = []
    for group in strata:
        x = [(p['rpm'] / hi)**3 for p in group]
        y = [p['residualWatts'] for p in group]
        xbar, ybar = statistics.mean(x), statistics.mean(y)
        centered.extend((u-xbar, v-ybar) for u,v in zip(x,y))
    spread = sum(x*x for x,_ in centered)
    if spread < .025:
        raise PowerFitError('Fan speeds changed too little at a steady brightness. No estimate saved.')
    slope = sum(x*y for x,y in centered) / spread
    delta = slope * (1 - (lo / hi)**3)
    if not .10 <= delta <= 4 or max(abs(y-slope*x) for x,y in centered) > .35:
        raise PowerFitError('The fan power difference was below the noise or did not fit the curve. No estimate saved.')
    def reported(row):
        return {name: (round(value) if name == 'rpm' else round(value, 2))
                for name, value in row.items()
                if name in ('samples', 'rpm', 'apuWatts', 'batteryWatts')}
    return {
        'baselineRpm': round(lo), 'higherRpm': round(hi), 'extraWatts': round(delta, 2),
        'cubicModelAtFullWatts': round(slope, 2), 'fitSteps': len(points), 'brightnessLevels': len(strata),
        'snapshots': [reported(row) for row in steps],
        'fitEndpoints': [reported(points[0]), reported(points[-1])],
    }

def observe(read, sleep=time.sleep, monotonic=time.monotonic, seconds=RAMP_STEPS, on_window=None, on_drift=None):
    start = monotonic()
    steps = []
    previous_level = None
    for index in range(seconds):
        while True:
            try:
                samples = timed_snapshot(read, sleep, monotonic, start + index * STEP_SECONDS)
                break
            except BrightnessDrift:
                if on_drift is None:
                    raise
                on_drift()
                previous_level = None  # Drop the interrupted window and settle again.
                start = monotonic() - index * STEP_SECONDS
        if samples and on_window is not None:
            on_window()
        row = average_step(samples)
        if row is None:
            previous_level = None
            continue
        level = row['brightness']
        # On this Deck the battery driver's readings can be cached for one
        # second, so leave a full step for the reported draw to catch up.
        if level == previous_level:
            steps.append(row)
        previous_level = level
    return steps

def write_state(path, info):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(info))
    tmp.replace(path)

def write_status(**info):
    write_state(STATE, info)

def read_state(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def current_boot():
    return text('/proc/sys/kernel/random/boot_id')


def boot_marker():
    return Path(os.environ['DECKY_PLUGIN_RUNTIME_DIR']) / 'fan-last-boot.json'


def curve_path():
    return Path(os.environ['DECKY_PLUGIN_SETTINGS_DIR']) / 'fan-calibration.json'


def lifecycle(prior, previous_boot, boot):
    if (isinstance(prior, dict) and isinstance(prior.get('token'), str)
            and re.fullmatch('[0-9a-f]{32}', prior['token'])
            and isinstance(prior.get('armedBoot'), str)):
        return prior
    return {'token': uuid.uuid4().hex, 'armedBoot': previous_boot or boot}


def prepare_startup(prior):
    global GENERATION, ARMED_FOR_REBOOT
    boot = current_boot()
    marker = boot_marker()
    state = lifecycle(prior, read_state(marker).get('bootId'), boot)
    previous = read_state(curve_path())
    if (state.get('brightnessAbortRetryArmed') and previous.get('status') == 'error'
            and previous.get('message') == 'Screen brightness changed during the ramp.'
            and previous.get('generation') != state['token']):
        # Older builds armed a new token for this same failed attempt.
        write_state(curve_path(), {**previous, 'generation': state['token']})
    marker.parent.mkdir(parents=True, exist_ok=True)
    write_state(marker, {'bootId': boot})
    GENERATION = state['token']
    ARMED_FOR_REBOOT = state['armedBoot'] == boot
    return state, not ARMED_FOR_REBOOT


def forget_calibration():
    global GENERATION, ARMED_FOR_REBOOT
    GENERATION = None
    ARMED_FOR_REBOOT = True
    marker = boot_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    write_state(marker, {'bootId': current_boot()})
    curve_path().unlink(missing_ok=True)
    retry_marker().unlink(missing_ok=True)
    STATE.unlink(missing_ok=True)


def matching_record():
    if not GENERATION:
        return {}
    data = read_state(curve_path())
    return data if data.get('generation') == GENERATION else {}


def retry_marker():
    return boot_marker().with_name('fan-retry-on-unplug.json')


def needs_retry(record):
    return (record.get('status') == 'error'
            or (record.get('status') == 'complete' and not record.get('screenPower')
                and bool(record.get('screenPowerMessage'))))


def retry_transition(record, armed, source):
    if not needs_retry(record):
        return False, False
    if source == 'ac':
        return True, False
    if source == 'battery' and armed:
        return False, True
    return armed, False


def power_source():
    try:
        if number('/sys/class/power_supply/ACAD/online') == 1:
            return 'ac'
        if on_battery():
            return 'battery'
    except (OSError, ValueError):
        pass
    return 'unknown'


def status():
    record = matching_record()
    if record:
        if needs_retry(record):
            return {**record, 'retryOnUnplug': True}
        return record
    if ARMED_FOR_REBOOT:
        return {'status': 'waiting', 'message': 'Reboot the device to arm the one-time observation.'}
    if GENERATION:
        try:
            if not on_battery():
                return {'status': 'waiting', 'message': 'Waiting for the Deck to run on battery.'}
        except (OSError, ValueError):
            return {'status': 'waiting', 'message': 'Waiting for battery readings.'}
    return {'status': 'idle'}


def active_calibration_phase(record=None):
    record = matching_record() if record is None else record
    phase = record.get('phase')
    started = record.get('startedMonotonic')
    if (record.get('status') != 'running' or phase not in ('fan', 'backlight')
            or type(started) not in (int, float)
            or not 0 <= time.monotonic() - started < OBSERVATION_RUNTIME_SECONDS):
        return None
    try:
        return phase if record.get('bootId') == current_boot() else None
    except OSError:
        return None


def calibration_readout(record=None):
    record = matching_record() if record is None else record
    phase = active_calibration_phase(record)
    percent = record.get('progressPercent', 0)
    return {
        'calibrationPhase': phase,
        'calibrationPercent': (percent if type(percent) is int and 0 <= percent < 100 else 0)
                              if phase else None,
        'fanCalibrationFailed': record.get('status') == 'error',
        'backlightCalibrationFailed': record.get('status') in ('complete', 'error')
                                      and not record.get('screenPower')
                                      and bool(record.get('screenPowerMessage')),
    }


def track_calibration_phase(run_state, phase, total_windows):
    windows = 0
    write_state(curve_path(), {**run_state, 'phase': phase, 'progressPercent': 0})

    def completed_window():
        nonlocal windows
        windows += 1
        # A saved result, not the last sample, signifies completion.
        progress = min(99, 100 * windows // total_windows)
        write_state(curve_path(), {**run_state, 'phase': phase, 'progressPercent': progress})

    return completed_window


def saved_curve():
    data = matching_record()
    if data.get('status') != 'complete':
        return None
    try:
        lo, hi, extra = (data[k] for k in ('baselineRpm', 'higherRpm', 'extraWatts'))
        if 0 <= lo < hi and hi-lo >= 650 and .1 <= extra <= 4:
            return data
    except (KeyError, TypeError, ValueError):
        pass
    return None

def calibrated_range():
    data = saved_curve()
    return (data['baselineRpm'], data['higherRpm'], data['extraWatts']) if data else None


def estimate_extra_at_rpm(rpm):
    bounds = calibrated_range()
    if bounds and isinstance(rpm, (int, float)):
        lo, hi, extra = bounds
        if lo <= rpm <= hi:
            return round(extra * cubic_fraction(rpm, lo, hi), 2)
    return None

def estimate_model_at_rpm(rpm):
    bounds = calibrated_range()
    if bounds and isinstance(rpm, (int, float)):
        lo, hi, extra = bounds
        if lo <= rpm <= hi:
            return round(extra * (rpm / hi)**3 / (1 - (lo / hi)**3), 2)
    return None

def backlight_device():
    paths = [p for p in Path('/sys/class/backlight').glob('amdgpu_bl*')
             if (p / 'actual_brightness').is_file() and (p / 'brightness').is_file()]
    if len(paths) != 1:
        raise CalibrationError('Could not identify a single built-in backlight.')
    return paths[0]


def estimate_backlight_watts():
    screen = matching_record().get('screenPower')
    if not isinstance(screen, dict) or screen.get('backlightPercentRange') not in ([50, 100], list(CALIBRATION_LEVELS)):
        return None
    dim, bright, delta = (screen.get(k) for k in ('dimLevel', 'brightLevel', 'screenDeltaWatts'))
    if (type(dim) is not int or type(bright) is not int or not 0 < dim < bright
            or type(delta) not in (int, float) or not math.isfinite(delta) or delta < 0):
        return None
    try:
        backlight = backlight_device()
        if backlight.name != screen.get('backlightDevice'):
            return None
        level = number(backlight / 'actual_brightness')
    except (CalibrationError, OSError, ValueError):
        return None
    if not 0 <= level <= bright:
        return None
    # Linear model of brightness-dependent draw, assuming zero at zero level.
    # The difference test cannot measure the panel electronics' fixed draw.
    return round(delta * level / (bright - dim), 2)


def brightness_matches(level, target, maximum):
    # Gamescope/sysfs can disagree on rounding 50% of an odd 16-bit range.
    # Tolerate only a single raw count on high-resolution backlights, never
    # real dimming or a step on a low-resolution backlight.
    return abs(level - target) <= (1 if maximum >= 1000 and target > 0 else 0)


def restore_brightness():
    record = read_state(BRIGHTNESS_STATE)
    if not record:
        return
    dev = backlight_device()
    original, target = record.get('original'), record.get('target')
    maximum = number(dev / 'max_brightness')
    percent = record.get('percent', 50)
    if (str(dev.resolve()) != record.get('device') or type(original) is not int
            or not 0 <= original <= maximum or percent not in (0, 35, 50, *CALIBRATION_LEVELS)
            or target != (maximum * percent + 50) // 100):
        raise CalibrationError('The original screen brightness could not be verified.')
    requested = dev / 'brightness'
    # A user or desktop change wins; never overwrite a new request.
    current = number(requested)
    prior = record.get('priorPercent')
    prior_target = ((maximum * prior + 50) // 100
                    if prior in (0, 35, 50, *CALIBRATION_LEVELS) else None)
    ours = brightness_matches(current, target, maximum) or (
        prior_target is not None and brightness_matches(current, prior_target, maximum))
    if ours and not brightness_matches(original, current, maximum):
        requested.write_text(str(original))
        if not brightness_matches(number(requested), original, maximum):
            raise CalibrationError('The original screen brightness did not restore.')
    BRIGHTNESS_STATE.unlink()


def estimate_screen_delta(before, after, fan_rpm):
    # Compare brightness levels only at the same real fan speed, not the
    # commanded speed. A one-second average also includes APU/storage data.
    def brightness(row):
        levels = row['brightness']
        try:
            return int(levels[0][1]) if len(levels) == 1 else None
        except (ValueError, TypeError, IndexError):
            return None
    pairs = {}
    for i, first in enumerate(before):
        a = brightness(first)
        if a is None or abs(first['rpm'] - fan_rpm) > 250:
            continue
        for j, second in enumerate(after):
            b = brightness(second)
            rpm_difference = abs(first['rpm'] - second['rpm'])
            if (b is None or a == b or rpm_difference > 100 or
                    abs(second['rpm'] - fan_rpm) > 250 or not comparable_steps(first, second)):
                continue
            delta = second['residualWatts'] - first['residualWatts']
            pairs.setdefault((min(a,b), max(a,b), a < b), []).append((rpm_difference, i, j, delta if b > a else -delta))
    results = []
    for (dim, bright, _), entries in pairs.items():
        seen_before, seen_after = set(), set()
        deltas, rpms = [], []
        for _, i, j, delta in sorted(entries):
            if i in seen_before or j in seen_after:
                continue
            seen_before.add(i)
            seen_after.add(j)
            deltas.append(delta)
            rpms.extend((before[i]['rpm'], after[j]['rpm']))
        if len(deltas) >= 3 and max(deltas) - min(deltas) <= .30:
            watts = statistics.mean(deltas)
            if watts >= 0:
                results.append((len(deltas), bright-dim, {'screenDeltaWatts': round(watts, 2),
                                'dimLevel': dim, 'brightLevel': bright,
                                'fanRpm': round(statistics.mean(rpms)), 'matchedSamples': len(deltas)}))
    if not results:
        raise CalibrationError('No comparable samples at two brightness levels with the fan at a fixed speed.')
    return max(results, key=lambda x: (x[0], x[1]))[2]


@contextmanager
def hold_brightness(read, percent, sleep=time.sleep, safety_check=None):
    if percent not in (0, 50, *CALIBRATION_LEVELS):
        raise CalibrationError('Unsupported brightness test level.')
    if not on_battery():
        raise CalibrationError('The fixed-brightness screen check requires battery power.')
    if BRIGHTNESS_STATE.exists():
        restore_brightness()
    dev = backlight_device()
    requested = dev / 'brightness'
    maximum = number(dev / 'max_brightness')
    if maximum < 2:
        raise CalibrationError('The backlight did not report a usable brightness range.')
    target = (maximum * percent + 50) // 100
    writes, interrupted_windows, actual = 0, 0, None

    def check():
        if not on_battery():
            raise CalibrationError('Power was reconnected during the backlight check.')
        if safety_check is not None:
            safety_check()

    def settle():
        nonlocal writes, actual
        previous, steady_since = None, 0
        for step in range(17):
            check()
            level = number(requested)
            if not brightness_matches(level, target, maximum):
                if not 0 <= level <= maximum or writes >= 3:
                    raise BrightnessHoldError(f'Could not hold {percent}% brightness: requested {target}, got {level} (raw levels).')
                # Preserve the latest external request if the desktop/user
                # changes brightness while PowerCell is measuring.
                write_state(BRIGHTNESS_STATE, {'device': str(dev.resolve()), 'original': level,
                                              'target': target, 'percent': percent})
                if number(requested) != level:
                    raise CalibrationError('The screen brightness changed before it could be held.')
                requested.write_text(str(target))
                writes += 1
                previous = None
            else:
                observed = number(dev / 'actual_brightness')
                valid = observed == 0 if percent == 0 else observed > 0
                if not valid or observed != previous:
                    previous, steady_since = observed, step
                elif step - steady_since >= 6:
                    actual = observed
                    return
            sleep(.2)
        raise BrightnessHoldError('The built-in backlight did not settle at the test setting.')

    def recover_drift():
        nonlocal interrupted_windows
        interrupted_windows += 1
        if interrupted_windows > 2:
            raise BrightnessHoldError('The screen would not hold a steady test brightness.')
        settle()

    def guarded_sample():
        check()
        if (not brightness_matches(number(requested), target, maximum)
                or number(dev / 'actual_brightness') != actual):
            raise BrightnessDrift('Screen brightness changed during the fixed-brightness check.')
        return read()

    try:
        settle()
        yield guarded_sample, recover_drift
    finally:
        restore_brightness()


def observe_at_brightness(read, percent=50, seconds=RAMP_STEPS, sleep=time.sleep, monotonic=time.monotonic,
                          on_window=None, safety_check=None):
    with hold_brightness(read, percent, sleep, safety_check) as (sample, recover):
        return observe(sample, sleep, monotonic, seconds=seconds, on_window=on_window, on_drift=recover)


def stock_fan_max():
    try:
        info = STOCK_FAN_CONFIG.lstat()
        if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise ValueError()
        matches = re.findall(r'^fan_max_speed:[ \t]*(\d+)[ \t]*(?:#.*)?$', text(STOCK_FAN_CONFIG), re.M)
        if len(matches) != 1 or not 2000 <= int(matches[0]) <= 8000:
            raise ValueError()
        return int(matches[0])
    except (OSError, ValueError) as e:
        raise CalibrationError('The stock fan maximum could not be verified.') from e


def check_screen_fan_safety(fan, gpu, ceiling=66000):
    cpu, other = [], []
    for name in glob.glob('/sys/class/hwmon/hwmon*'):
        path = Path(name)
        try:
            name = text(path / 'name')
            if name == 'k10temp':
                cpu.append(number(path / 'temp1_input'))
            elif name in ('acpitz', 'nvme'):
                other.append(number(path / 'temp1_input'))
        except OSError:
            continue
    if (not cpu or max(*cpu, *other, number(gpu / 'temp1_input')) >= ceiling
            or number(fan / 'fan1_fault') or not on_battery()):
        raise CalibrationError('Calibration needs safe temperatures, a working fan, and battery power.')


def restore_screen_fan():
    if SCREEN_FAN_STATE.exists():
        ctl('start', STOCK)
        if not active(STOCK):
            raise CalibrationError('Automatic fan control did not resume.')
        SCREEN_FAN_STATE.unlink()


def restore_screen_test():
    try:
        restore_brightness()
    finally:
        restore_screen_fan()


@contextmanager
def calibration_fan_control(fan, gpu, first_target, first_ceiling):
    if not active(STOCK):
        raise CalibrationError('Stock automatic fan control must be running to calibrate.')
    check_screen_fan_safety(fan, gpu, first_ceiling)
    if (number(fan / 'fan1_target') > first_target
            or number(fan / 'fan1_input') > first_target + 250):
        raise CalibrationError('Automatic cooling currently needs more than the lowest test speed.')
    try:
        # Restore via this scope and the independent systemd stop hook.
        SCREEN_FAN_STATE.touch()
        ctl('stop', STOCK)
        yield
    finally:
        restore_screen_test()


@contextmanager
def backlight_sequence():
    if BRIGHTNESS_STATE.exists():
        restore_brightness()
    dev = backlight_device()
    requested = dev / 'brightness'
    maximum, original = number(dev / 'max_brightness'), number(requested)
    if maximum < 2 or not 0 <= original <= maximum:
        raise CalibrationError('Invalid backlight range.')
    previous = None

    def set_level(percent):
        nonlocal previous, original
        target = (maximum * percent + 50) // 100
        now = number(requested)
        if not 0 <= now <= maximum:
            raise CalibrationError('Invalid backlight setting.')
        was_ours = previous is not None and brightness_matches(now, (maximum * previous + 50) // 100, maximum)
        if not was_ours:
            original = now
        if not brightness_matches(now, target, maximum):
            journal = {'device': str(dev.resolve()), 'original': original, 'target': target, 'percent': percent}
            if was_ours:
                journal['priorPercent'] = previous
            write_state(BRIGHTNESS_STATE, journal)
            if number(requested) != now:
                raise BrightnessHoldError('The screen brightness changed before it could be held.')
            requested.write_text(str(target))
        previous = percent

    def state(percent):
        if not brightness_matches(number(requested), (maximum * percent + 50) // 100, maximum):
            return None
        actual = number(dev / 'actual_brightness')
        if (actual == 0 if percent == 0 else actual > 0):
            return (dev.name, str(actual))
        return None

    try:
        yield set_level, state
    finally:
        restore_brightness()


class UnsettledWindow(CalibrationError):
    pass


def sample_calibration_pass(configure, sensors_ready, read, sleep=time.sleep,
                            monotonic=time.monotonic, on_window=None, retried=None):
    # Each reading of readiness enforces thermal and power-source safety.
    # Don't start the measurement until the actual RPM/backlight stabilize.
    if retried is None:
        retried = set()

    def settle(index):
        start = monotonic()
        deadline = start + MAX_SETTLE_SECONDS
        recent = []
        for tick in range(round(MAX_SETTLE_SECONDS / SAMPLE_INTERVAL) + 1):
            remaining = min(deadline, start + tick * SAMPLE_INTERVAL) - monotonic()
            if remaining > 0:
                sleep(remaining)
            if monotonic() > deadline:
                break
            ready = sensors_ready(index)
            now = monotonic()
            if now > deadline:
                break
            if ready is None:
                recent.clear()
                continue
            recent = (recent + [(now, ready)])[-READY_READINGS:]
            if (now >= start + NORMALIZATION_SECONDS and len(recent) == READY_READINGS
                    and now - recent[0][0] >= (READY_READINGS - 1) * SAMPLE_INTERVAL - .001
                    and all(light == ready[0] for _, (light, _) in recent)
                    and max(rpm for _, (_, rpm) in recent) - min(rpm for _, (_, rpm) in recent)
                        <= STABLE_RPM_SPREAD):
                return ready
        return None

    def measure(index):
        configure(index)
        anchor = settle(index)
        if anchor is None:
            return None
        light, rpm = anchor
        speeds = [rpm]
        def sample():
            ready = sensors_ready(index)
            if ready is None or ready[0] != light:
                raise UnsettledWindow()
            row = read()
            speeds.extend((ready[1], row[0]))
            if row[3] != (light,) or max(speeds) - min(speeds) > STABLE_RPM_SPREAD:
                raise UnsettledWindow()
            return row
        try:
            result = average_step(timed_snapshot(sample, sleep, monotonic, monotonic()))
            final = sensors_ready(index)
            if (final is not None and final[0] == light
                    and max(*speeds, final[1]) - min(*speeds, final[1]) <= STABLE_RPM_SPREAD):
                return result
        except UnsettledWindow:
            pass
        return None

    rows = []
    for index in range(len(CALIBRATION_LEVELS)):
        row = measure(index)
        if row is None and index not in retried:
            retried.add(index)
            row = measure(index)
        rows.append(row)
        if row is not None and on_window is not None:
            on_window()
    return rows


def fan_power_check(dev, read, sleep=time.sleep, monotonic=time.monotonic, on_window=None, brightness=100):
    fan, gpu = dev
    maximum = stock_fan_max()
    targets = [round(maximum * percent / 100) for percent in CALIBRATION_LEVELS]
    targets[0] = max(targets[0], min(targets[0] + 100, number(fan / 'fan1_target')))
    ceilings = (54000, 60000, 66000, 66000, 66000)
    windows = []
    with calibration_fan_control(fan, gpu, targets[0], ceilings[0]), backlight_sequence() as (set_light, light_state):
        def configure(index):
            check_screen_fan_safety(fan, gpu, ceilings[index])
            set_light(brightness)
            (fan / 'fan1_target').write_text(str(targets[index]))

        def ready(index):
            check_screen_fan_safety(fan, gpu, ceilings[index])
            rpm = number(fan / 'fan1_input')
            light = light_state(brightness)
            return (light, rpm) if light is not None and abs(rpm - targets[index]) <= 250 else None

        last_error = None
        retried = set()
        for _ in range(FAN_PASSES):
            windows.extend(row for row in sample_calibration_pass(configure, ready, read, sleep,
                                                                  monotonic, on_window, retried) if row is not None)
            if not windows:
                raise PowerFitError('No fan levels settled long enough to measure.')
            try:
                result = estimate(windows)
                return {**result, 'fanPercentLevels': list(CALIBRATION_LEVELS), 'fixedBrightnessPercent': brightness}
            except PowerFitError as e:
                last_error = e
        raise last_error


def fit_backlight_sweep(windows, fan_rpm):
    def level(rows):
        levels = {int(row['brightness'][0][1]) for row in rows if len(row['brightness']) == 1}
        return next(iter(levels)) if len(levels) == 1 else None

    levels = [level(rows) for rows in windows]
    if any(x is None for x in levels) or any(a >= b for a, b in zip(levels, levels[1:])):
        raise PowerFitError('The actual backlight did not rise at each of the five test settings.')
    pairs = []
    for index, rows in enumerate(windows[1:], start=1):
        try:
            pairs.append(estimate_screen_delta(windows[0], rows, fan_rpm))
        except CalibrationError:
            if index == len(windows) - 1:
                raise PowerFitError('Could not match the 20% and 100% brightness readings.')
    if len(pairs) < 2:
        raise PowerFitError('Not enough comparable backlight levels to fit a power estimate.')
    points = [(p['brightLevel'] - p['dimLevel'], p['screenDeltaWatts']) for p in pairs]
    slope = sum(x*y for x, y in points) / sum(x*x for x, _ in points)
    if max(abs(slope*x-y) for x, y in points) > .30:
        raise PowerFitError('Backlight readings varied too much to model proportional power.')
    return {**pairs[-1], 'screenDeltaWatts': round(slope * (levels[-1] - levels[0]), 2),
            'sampledBrightnessLevels': levels, 'usableBrightnessLevels': 1 + len(pairs)}


def screen_power_check(dev, read, sleep=time.sleep, monotonic=time.monotonic, on_window=None, fan_off=False):
    fan, gpu = dev
    target = 0 if fan_off else stock_fan_max()
    ceiling = 54000 if fan_off else 66000
    backlight = backlight_device()

    def sweep():
        windows = [[] for _ in CALIBRATION_LEVELS]
        with backlight_sequence() as (set_light, light_state):
            def configure(index):
                check_screen_fan_safety(fan, gpu, ceiling)
                if not fan_off and number(fan / 'fan1_target') != target:
                    (fan / 'fan1_target').write_text(str(target))
                set_light(CALIBRATION_LEVELS[index])

            def ready(index):
                check_screen_fan_safety(fan, gpu, ceiling)
                actual = number(fan / 'fan1_input')
                if fan_off:
                    if actual != 0 or number(fan / 'fan1_target') > 10:
                        raise CalibrationError('Fan-off fallback skipped because Auto needs cooling.')
                elif abs(actual - target) > 250:
                    return None
                light = light_state(CALIBRATION_LEVELS[index])
                return (light, actual) if light is not None else None

            if fan_off:
                ready(0)
            last_error = None
            retried = set()
            for _ in range(BACKLIGHT_PASSES):
                rows = sample_calibration_pass(configure, ready, read, sleep, monotonic, on_window, retried)
                for bucket, row in zip(windows, rows):
                    if row is not None:
                        bucket.append(row)
                if not any(windows):
                    raise PowerFitError('No brightness levels settled long enough to measure.')
                try:
                    result = fit_backlight_sweep(windows, target)
                    return {**result, 'backlightPercentRange': list(CALIBRATION_LEVELS),
                            'backlightDevice': backlight.name, 'fixedFanPercent': 0 if fan_off else 100}
                except PowerFitError as e:
                    last_error = e
            raise last_error

    if fan_off:
        if not active(STOCK):
            raise CalibrationError('The fan-off fallback requires stock automatic cooling.')
        result = sweep()
        if not active(STOCK):
            raise CalibrationError('Automatic cooling stopped during the fan-off observation.')
        return result
    with calibration_fan_control(fan, gpu, target, ceiling):
        return sweep()


def start(retry=False):
    try:
        if active(UNIT):
            return {'status': 'running'}
        previous = matching_record()
        if not GENERATION or (not needs_retry(previous) if retry else bool(previous)):
            return status()
        if not on_battery() or not active(STOCK):
            return {'status': 'waiting'}
        sensors()
        subprocess.run(['/usr/bin/systemd-run','--quiet','--collect','--unit='+UNIT,
                        f'--property=RuntimeMaxSec={OBSERVATION_RUNTIME_SECONDS}s','--property=TimeoutStopSec=5s',
                        '--property=RuntimeDirectory=powercell-fan-calibration',
                        '--property=RuntimeDirectoryPreserve=yes',
                        '--property=ExecStopPost=/usr/bin/python3 -I -B ' + json.dumps(str(Path(__file__).resolve())) + ' --restore-screen-test',
                        '--setenv=DECKY_PLUGIN_SETTINGS_DIR=' + os.environ['DECKY_PLUGIN_SETTINGS_DIR'],
                        '--setenv=POWERCELL_FAN_GENERATION=' + GENERATION,
                        f'--setenv=POWERCELL_FAN_RETRY={int(retry)}',
                        '/usr/bin/python3','-I','-B',str(Path(__file__).resolve())],
                       check=True,timeout=5,capture_output=True)
        return {'status': 'running'}
    except (CalibrationError, OSError, ValueError, subprocess.SubprocessError) as e:
        return {'status': 'error', 'message': str(e) if isinstance(e,CalibrationError) else 'Fan observation could not start.'}

async def observe_at_startup():
    first_attempted = False
    battery_polls = 0
    while GENERATION:
        previous = matching_record()
        if previous.get('status') == 'complete' and not needs_retry(previous):
            return
        try:
            source = power_source()
            battery_polls = battery_polls + 1 if source == 'battery' else 0
            stable_source = 'unknown' if source == 'battery' and battery_polls < 2 else source
            marker = retry_marker()
            armed = read_state(marker).get('generation') == GENERATION
            next_armed, retry = retry_transition(previous, armed, stable_source)
            if next_armed != armed:
                if next_armed:
                    write_state(marker, {'generation': GENERATION})
                else:
                    # Consume this edge before starting; never loop on battery.
                    marker.unlink(missing_ok=True)
            if retry:
                await asyncio.to_thread(start, True)
            elif (not first_attempted and not previous and not ARMED_FOR_REBOOT
                  and stable_source == 'battery'):
                result = await asyncio.to_thread(start)
                first_attempted = result['status'] != 'waiting'
                if result['status'] == 'error' and GENERATION and not matching_record():
                    write_state(curve_path(), {**result, 'generation': GENERATION})
        except (OSError, ValueError):
            pass
        await asyncio.sleep(2)


def main():
    def interrupted(*_):
        raise CalibrationInterrupted('Calibration was interrupted.')
    signal.signal(signal.SIGTERM, interrupted)
    previous = matching_record()
    retry = os.environ.get('POWERCELL_FAN_RETRY') == '1'
    if not GENERATION or (not needs_retry(previous) if retry else bool(previous)):
        return
    previous_fan = ({k: v for k, v in previous.items() if k not in
                    ('status', 'generation', 'message', 'screenPower', 'screenPowerMessage', 'screenFallbackMessage')}
                    if previous.get('status') == 'complete' else None)
    previous_screen = previous.get('screenPower')
    result, screen_delta = previous_fan, previous_screen
    try:
        dev = sensors()
        if not active(STOCK) or not on_battery():
            return
        run_state = {'status': 'running', 'generation': GENERATION,
                     'bootId': current_boot(), 'startedMonotonic': time.monotonic()}
        last_ticks, last_time = None, None
        def sample_phase():
            nonlocal last_ticks, last_time
            sample = read_sample(dev)
            ticks, now = nvme_busy_ticks(), time.monotonic()
            activity = storage_load(last_ticks, ticks, now-last_time) if last_time is not None else None
            last_ticks, last_time = ticks, now
            return (*sample, activity)
        fan_error = None
        fan_fallback = screen_fallback = False
        fan_fallback_note = screen_fallback_note = None
        if result is None:
            try:
                fan_window = track_calibration_phase(run_state, 'fan', FAN_PASSES * len(CALIBRATION_LEVELS))
                result = fan_power_check(dev, sample_phase, on_window=fan_window)
            except (CalibrationError, OSError, ValueError, subprocess.SubprocessError) as e:
                if isinstance(e, CalibrationInterrupted) or BRIGHTNESS_STATE.exists() or SCREEN_FAN_STATE.exists():
                    raise
                fan_error = str(e)
                fan_fallback = isinstance(e, (PowerFitError, BrightnessHoldError))
        reverse_error = None
        if screen_delta is None:
            try:
                screen_window = track_calibration_phase(run_state, 'backlight', BACKLIGHT_PASSES * len(CALIBRATION_LEVELS))
                screen_delta = screen_power_check(dev, sample_phase, on_window=screen_window)
            except (CalibrationError, OSError, ValueError, subprocess.SubprocessError) as e:
                if isinstance(e, CalibrationInterrupted) or BRIGHTNESS_STATE.exists() or SCREEN_FAN_STATE.exists():
                    raise  # Let the independent systemd stop hook retry restoration.
                reverse_error = str(e)
                screen_fallback = isinstance(e, PowerFitError)

        # Only retry a measurement problem, after both primary sweeps. No
        # fallback bypasses thermal, power-source, or cooling safety checks.
        if result is None and fan_fallback:
            try:
                fan_window = track_calibration_phase(run_state, 'fan', FAN_PASSES * len(CALIBRATION_LEVELS))
                result = fan_power_check(dev, sample_phase, on_window=fan_window, brightness=0)
            except (CalibrationError, OSError, ValueError, subprocess.SubprocessError) as e:
                if isinstance(e, CalibrationInterrupted) or BRIGHTNESS_STATE.exists() or SCREEN_FAN_STATE.exists():
                    raise
                fan_fallback_note = str(e)
        if screen_delta is None and screen_fallback:
            try:
                screen_window = track_calibration_phase(run_state, 'backlight', BACKLIGHT_PASSES * len(CALIBRATION_LEVELS))
                screen_delta = screen_power_check(dev, sample_phase, on_window=screen_window, fan_off=True)
                reverse_error = None
            except (CalibrationError, OSError, ValueError, subprocess.SubprocessError) as e:
                if isinstance(e, CalibrationInterrupted) or BRIGHTNESS_STATE.exists() or SCREEN_FAN_STATE.exists():
                    raise
                screen_fallback_note = str(e)

        if result is None:
            write_state(curve_path(), {'status': 'error', 'generation': GENERATION,
                        'message': fan_error or 'No usable fan estimate.',
                        'screenPower': screen_delta, 'screenPowerMessage': reverse_error,
                        'fanFallbackMessage': fan_fallback_note, 'screenFallbackMessage': screen_fallback_note})
            return
        write_state(curve_path(), {'status': 'complete', 'generation': GENERATION, **result,
                    'screenPower': screen_delta, 'screenPowerMessage': reverse_error,
                    'screenFallbackMessage': screen_fallback_note})
    except (CalibrationError,OSError,ValueError,subprocess.SubprocessError) as e:
        message = str(e) if isinstance(e, CalibrationError) else 'Calibration stopped; no new estimate saved.'
        if result:
            write_state(curve_path(), {'status': 'complete', 'generation': GENERATION, **result,
                        'screenPower': screen_delta, 'screenPowerMessage': None if screen_delta else message})
        else:
            write_state(curve_path(), {'status': 'error', 'generation': GENERATION,
                        'message': message, 'screenPower': screen_delta})

if __name__ == '__main__':
    if sys.argv[1:] == ['--restore-screen-test']:
        restore_screen_test()
    else:
        main()
