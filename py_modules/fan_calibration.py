"""Jupiter-only relative fan power calibration; no persistent fan override."""
import glob
import json
import os
import re
import stat
import sys
from pathlib import Path
import signal
import statistics
import subprocess
import time

STOCK = 'jupiter-fan-control.service'
UNIT = 'powercell-fan-calibration.service'
STATE = Path('/run/powercell-fan-calibration/state.json')
CURVE_STATE = STATE.with_name('last-calibration.json')
CAP_STATE = STATE.with_name('apu-caps.json')
CALIBRATION_CAP_UW = 7000000  # Only for recovering from the previous cap-based build.
CLOCK_STATE = STATE.with_name('apu-clocks.json')
CAP_LABELS = ('slowPPT', 'fastPPT')
SYSTEMCTL = '/usr/bin/systemctl'
APU_LIMIT_W = 12
APU_MATCH_TOLERANCE_W = .5
MIN_STEP_SAMPLES = 4
MIN_FIT_STEPS = 5
RAMP_STEPS = 10
NVME_ACTIVITY_MATCH = .05
STEP_SECONDS = 1
SAMPLE_INTERVAL = .1
STOCK_FAN_CONFIG = Path('/usr/share/jupiter-fan-control/jupiter-config.yaml')

class CalibrationError(Exception):
    pass

class PowerSampleError(CalibrationError):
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
        raise CalibrationError('Calibration is only enabled on the LCD Steam Deck.')
    devices = {}
    for path in glob.glob('/sys/class/hwmon/hwmon*'):
        d = Path(path)
        devices[text(d / 'name')] = d
    try:
        fan, gpu, cpu = (devices[n] for n in ('steamdeck_hwmon','amdgpu','k10temp'))
        if text(fan/'fan1_label') != 'System Fan' or text(gpu/'power1_label') != 'slowPPT':
            raise ValueError()
        return fan, gpu, cpu
    except (KeyError, ValueError, OSError) as e:
        raise CalibrationError('Required fan and APU sensors are unavailable.') from e

def stock_max_fan_rpm(path=STOCK_FAN_CONFIG):
    # Read the LCD model's stock limit, not a guessed or user-supplied RPM.
    try:
        info = path.lstat()
        if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise ValueError()
        speeds = re.findall(r'^fan_max_speed:[ \t]*(\d+)[ \t]*(?:#.*)?$', text(path), re.M)
        if len(speeds) != 1 or not 2000 <= int(speeds[0]) <= 8000:
            raise ValueError()
        return int(speeds[0])
    except (ValueError, OSError) as e:
        raise CalibrationError('Could not verify the stock maximum fan speed. The fan was not overridden.') from e

def apu_cap_device():
    devices = []
    for path in glob.glob('/sys/class/hwmon/hwmon*'):
        dev = Path(path)
        try:
            if text(dev / 'name') == 'amdgpu' and tuple(
                    text(dev / f'power{i}_label') for i in (1, 2)) == CAP_LABELS:
                devices.append(dev)
        except OSError:
            continue
    if len(devices) != 1:
        raise CalibrationError('Could not uniquely identify the Deck APU power caps.')
    return devices[0]

def restore_apu_cap():
    if not CAP_STATE.exists():
        return
    hold = json.loads(CAP_STATE.read_text())
    device = apu_cap_device()
    if str(device.resolve()) != hold['device']:
        raise CalibrationError('Could not identify the original APU controls for restoration.')
    caps = hold['caps']
    if len(caps) != 2 or any(
            type(original) is not int or type(target) is not int
            or not 0 < target == min(original, CALIBRATION_CAP_UW)
            for original, target in caps):
        raise CalibrationError('The APU cap recovery record is invalid.')
    for i, (original, target) in enumerate(caps, 1):
        path = device / f'power{i}_cap'
        # Respect an externally changed cap rather than overriding it.
        if original != target and number(path) == target:
            path.write_text(str(original))
            if number(path) != original:
                raise CalibrationError('Could not restore the original APU cap.')
    CAP_STATE.unlink()

def clock_policies():
    return {p.name: p for p in Path('/sys/devices/system/cpu/cpufreq').glob('policy*')
            if re.fullmatch(r'policy[0-9]+', p.name)}

def gpu_clock_state(gpu):
    text_value = text(gpu / 'pp_od_clk_voltage')
    active = re.search(r'^OD_SCLK:[ \t]*\n0:[ \t]*(\d+)Mhz[ \t]*\n1:[ \t]*(\d+)Mhz',
                       text_value, re.M | re.I)
    limits = re.search(r'^SCLK:[ \t]*(\d+)Mhz[ \t]+(\d+)Mhz', text_value, re.M | re.I)
    mode = text(gpu / 'power_dpm_force_performance_level')
    if not active or not limits or mode not in ('auto', 'manual'):
        raise CalibrationError('The GPU clock range or its current mode could not be verified.')
    low, high = map(int, active.groups())
    floor, ceiling = map(int, limits.groups())
    if not 0 < floor <= low <= high <= ceiling:
        raise CalibrationError('The GPU clock range is outside the reported hardware limits.')
    return mode, low, high

def write_gpu_range(gpu, low, high):
    path = gpu / 'pp_od_clk_voltage'
    for command in (f's 0 {low}', f's 1 {high}', 'c'):
        path.write_text(command)

def lock_apu_clocks(gpu):
    if CAP_STATE.exists():
        restore_apu_cap()
    if CLOCK_STATE.exists():
        restore_apu_clocks()
    device = apu_cap_device()
    if device.resolve() != gpu.resolve():
        raise CalibrationError('APU sensors and GPU clock controls do not match.')
    policies = clock_policies()
    if not policies:
        raise CalibrationError('Linux did not expose CPU clock controls.')
    cpu = {}
    for name, policy in policies.items():
        low = number(policy / 'scaling_min_freq')
        high = number(policy / 'scaling_max_freq')
        if not 0 < low <= high:
            raise CalibrationError('Linux did not expose a valid CPU clock range.')
        cpu[name] = (low, high)
    mode, low, high = gpu_clock_state(device)
    target = max(low, min(800, high))
    held = {'device': str(device.resolve()), 'cpu': cpu, 'gpu': (mode, low, high, target)}
    tmp = CLOCK_STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(held))
    tmp.replace(CLOCK_STATE)
    for name, (minimum, maximum) in cpu.items():
        policy = policies[name]
        if (number(policy / 'scaling_min_freq'), number(policy / 'scaling_max_freq')) != (minimum, maximum):
            raise CalibrationError('A CPU clock range changed before the sweep.')
        if maximum != minimum:
            (policy / 'scaling_max_freq').write_text(str(minimum))
    if gpu_clock_state(device) != (mode, low, high):
        raise CalibrationError('The GPU clock range changed before the sweep.')
    if mode != 'manual':
        (device / 'power_dpm_force_performance_level').write_text('manual')
    if (low, high) != (target, target):
        write_gpu_range(device, target, target)
    verify_apu_clocks(device, held)
    return held

def verify_apu_clocks(gpu, held):
    policies = clock_policies()
    for name, (minimum, _) in held['cpu'].items():
        policy = policies.get(name)
        if policy is None or (number(policy / 'scaling_min_freq'), number(policy / 'scaling_max_freq')) != (minimum, minimum):
            raise CalibrationError('A CPU clock limit changed during calibration. No estimate saved.')
    target = held['gpu'][3]
    if gpu_clock_state(gpu) != ('manual', target, target):
        raise CalibrationError('The GPU clock limits changed during calibration. No estimate saved.')

def restore_apu_clocks():
    if not CLOCK_STATE.exists():
        return
    held = json.loads(CLOCK_STATE.read_text())
    errors = []
    policies = clock_policies()
    for name, (minimum, maximum) in held['cpu'].items():
        try:
            policy = policies[name]
            high = policy / 'scaling_max_freq'
            if maximum != minimum and (number(policy / 'scaling_min_freq'), number(high)) == (minimum, minimum):
                high.write_text(str(maximum))
                if number(high) != maximum:
                    raise OSError('CPU maximum readback failed')
        except (KeyError, OSError, ValueError):
            errors.append(name)
    try:
        gpu = apu_cap_device()
        if str(gpu.resolve()) != held['device']:
            raise CalibrationError('Original GPU no longer matches the clock snapshot.')
        mode, low, high, target = held['gpu']
        observed = gpu_clock_state(gpu)
        # Restore only our temporary values; leave a new external profile alone.
        if observed in (('manual', target, target), ('manual', low, high)):
            if observed == ('manual', target, target) and (low, high) != (target, target):
                write_gpu_range(gpu, low, high)
            if mode != 'manual':
                (gpu / 'power_dpm_force_performance_level').write_text(mode)
            if gpu_clock_state(gpu) != (mode, low, high):
                raise CalibrationError('GPU range did not restore.')
    except (CalibrationError, OSError, ValueError):
        errors.append('GPU')
    if errors:
        raise CalibrationError('Could not verify clock restoration: ' + ', '.join(errors))
    CLOCK_STATE.unlink()

def restore_apu_controls():
    try:
        restore_apu_clocks()
    finally:
        restore_apu_cap()

def stop_cleanup():
    try:
        restore_apu_controls()
    finally:
        ctl('--no-block', 'start', STOCK)


def check_thermal_safety(temps):
    if max(temps) >= 66000:
        raise CalibrationError(f"Safety cutoff: CPU {temps[0]/1000:.1f} °C / GPU {temps[1]/1000:.1f} °C (limit 66 °C).")

def check_calibration_power(apu_w, battery_w):
    if not 0 < battery_w < 30:
        raise CalibrationError(f"Battery discharge read {battery_w:.1f} W; calibration requires a valid reading below 30 W.")
    if not 0 < apu_w <= APU_LIMIT_W:
        raise PowerSampleError(f"APU draw read {apu_w:.1f} W; calibration requires draw at or below {APU_LIMIT_W} W.")

def read_sample(dev):
    fan, gpu, cpu = dev
    b=Path('/sys/class/power_supply/BAT1')
    if number('/sys/class/power_supply/ACAD/online') or text(b/'status') != 'Discharging':
        raise CalibrationError('Unplug USB-C to measure battery draw.')
    if number(b/'capacity') < 25:
        raise CalibrationError('Battery must be at least 25%.')
    if number(fan/'fan1_fault'):
        raise CalibrationError('Fan fault detected.')
    temps=[number(cpu/'temp1_input'),number(gpu/'temp1_input')]
    try:
        w = number(gpu / 'power1_input') / 1e6
    except (OSError, ValueError):
        w = number(gpu / 'power1_average') / 1e6
    voltage=number(b/'voltage_now'); current=abs(number(b/'current_now'))
    if text(b/'status')!='Discharging' or number('/sys/class/power_supply/ACAD/online'):
        raise CalibrationError('Power source changed during the test.')
    check_thermal_safety(temps)
    check_calibration_power(w, voltage*current/1e12)
    levels=tuple((p.name,text(p/'actual_brightness')) for p in sorted(Path('/sys/class/backlight').glob('*')))
    return (number(fan/'fan1_input'),voltage*current/1e12-w,w,levels)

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

def average_step(target, samples):
    if len(samples) < MIN_STEP_SAMPLES:
        return None
    if any(x[3] != samples[0][3] for x in samples):
        raise CalibrationError('Screen brightness changed during the ramp.')
    storage = [x[4] for x in samples if x[4] is not None]
    return {
        'targetRpm': target,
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

def estimate(steps):
    if len(steps) < MIN_FIT_STEPS:
        raise CalibrationError('Not enough valid one-second averages. No estimate saved.')
    if any(x['brightness'] != steps[0]['brightness'] for x in steps):
        raise CalibrationError('Screen brightness changed during the ramp.')
    # Use a group with overlapping APU and storage draw. Fit the ten-point
    # averages, not individual samples or commanded fan speeds.
    groups = []
    for seed in sorted(steps, key=lambda x: x['apuWatts']):
        group = [seed]
        for row in steps:
            if row is not seed and all(comparable_steps(row, prev) for prev in group):
                group.append(row)
        if len(group) >= MIN_FIT_STEPS:
            groups.append(sorted(group, key=lambda x: x['rpm']))
    if not groups:
        raise CalibrationError('APU or storage load differed too much across fan speeds. No estimate saved.')
    points = max(groups, key=lambda g: (g[-1]['rpm'] - g[0]['rpm'], len(g)))
    lo, hi = points[0]['rpm'], points[-1]['rpm']
    if hi - lo < 1000 or len({round(x['rpm'] / 150) for x in points}) < 4:
        raise CalibrationError('Fan RPM did not span enough distinct speeds. No estimate saved.')
    x = [(p['rpm'] / hi) ** 3 for p in points]
    y = [p['residualWatts'] for p in points]
    xbar, ybar = statistics.mean(x), statistics.mean(y)
    slope = sum((u-xbar)*(v-ybar) for u,v in zip(x,y)) / sum((u-xbar)**2 for u in x)
    intercept = ybar - slope*xbar
    delta = slope * (1 - (lo / hi)**3)
    if not .10 <= delta <= 4 or max(abs(v-intercept-slope*u) for u,v in zip(x,y)) > .35:
        raise CalibrationError('The fan power difference was below the noise or did not fit the curve. No estimate saved.')
    def reported(row):
        return {name: (round(value) if name == 'rpm' else round(value, 2))
                for name, value in row.items()
                if name in ('targetRpm', 'samples', 'rpm', 'apuWatts', 'batteryWatts')}
    return {
        'baselineRpm': round(lo), 'higherRpm': round(hi), 'extraWatts': round(delta, 2),
        'cubicModelAtFullWatts': round(slope, 2), 'fitSteps': len(points),
        'snapshots': [reported(row) for row in steps],
        'fitEndpoints': [reported(points[0]), reported(points[-1])],
    }

def ramp_targets(max_rpm, cooling_floor):
    if not 0 <= cooling_floor <= max_rpm / 2:
        raise CalibrationError('Automatic cooling is already requesting more than half speed. No fan override applied.')
    presets = [round(max_rpm * index / RAMP_STEPS) for index in range(1, RAMP_STEPS+1)]
    first_allowed = next(rpm for rpm in presets if rpm >= cooling_floor)
    return [max(first_allowed, rpm) for rpm in presets]


def wattage_targets(max_rpm, cooling_floor, bounds):
    if not bounds:
        raise CalibrationError('Run RPM calibration once before selecting wattage.')
    lo, hi, extra = bounds
    if not 0 <= cooling_floor <= max_rpm / 2 or hi > max_rpm:
        raise CalibrationError('The recorded range does not fit the current safe fan limits.')
    presets = [round(hi * ((lo / hi)**3 + (i / RAMP_STEPS) * (1 - (lo / hi)**3))**(1/3))
               for i in range(1, RAMP_STEPS+1)]
    first_allowed = next((rpm for rpm in presets if rpm >= cooling_floor), None)
    if first_allowed is None:
        raise CalibrationError('Automatic cooling is already above the recorded fan range.')
    return [max(rpm, first_allowed) for rpm in presets]


def sweep(read, target, take, restore, max_rpm, stock_target, sleep=time.sleep,
          monotonic=time.monotonic, mode='speed', reference=None):
    original = read()
    # Never command a speed lower than the stock controller's pre-test
    # request. Rounding up the first targets is safer than slowing the fan.
    cooling_floor = max(original[0], stock_target)
    targets = (wattage_targets(max_rpm, cooling_floor, reference) if mode == 'watts'
               else ramp_targets(max_rpm, cooling_floor))
    steps = []
    try:
        take()
        start = monotonic()
        for index, goal in enumerate(targets):
            step_start = start + index * STEP_SECONDS
            if monotonic() >= step_start + STEP_SECONDS:
                continue
            target(goal)
            samples = timed_snapshot(read, sleep, monotonic, start=step_start)
            row = average_step(goal, samples)
            if row is not None:
                steps.append(row)
    finally:
        restore()
    return estimate(steps)

def write_state(path, info):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(info))
    tmp.replace(path)

def write_status(**info):
    write_state(STATE, info)

def status():
    available = bool(calibrated_range())
    try:
        if active(UNIT):
            return {'status': 'running', 'wattageAvailable': available}
        current = json.loads(STATE.read_text())
        if current.get('status') == 'running':
            return {'status': 'error', 'message': 'Calibration ended before producing a result.',
                    'wattageAvailable': available}
        return {**current, 'wattageAvailable': available}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'status': 'idle', 'wattageAvailable': available}


def validate_manual_reference(value):
    if not isinstance(value, dict):
        return None
    rpm, watts = value.get('rpm'), value.get('watts')
    if type(rpm) is not int or not 0 < rpm <= 10000:
        return None
    if type(watts) not in (int, float) or not 0 < watts <= 20:
        return None
    return {'rpm': rpm, 'watts': watts}

def saved_curve():
    for path in (CURVE_STATE, STATE):
        try:
            data = json.loads(path.read_text())
            if data.get('status') != 'complete':
                continue
            lo, hi, extra = (data[k] for k in ('baselineRpm', 'higherRpm', 'extraWatts'))
            if 0 <= lo < hi and hi-lo >= 650 and .1 <= extra <= 4:
                return data
        except (OSError, ValueError, KeyError, TypeError):
            continue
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

def estimate_manual_at_rpm(rpm, reference):
    reference = validate_manual_reference(reference)
    if not reference or not isinstance(rpm, (int, float)):
        return None
    # A measured reference is directly usable near the measured speed.
    if abs(rpm - reference['rpm']) <= 100:
        return round(reference['watts'], 2)
    bounds = calibrated_range()
    if bounds:
        lo, hi, extra = bounds
        # Anchor the sweep only if the manual point is within its measured window.
        if lo <= rpm <= hi and lo <= reference['rpm'] <= hi:
            offset = reference['watts'] - extra * cubic_fraction(reference['rpm'], lo, hi)
            if offset > 0:
                return round(offset + extra * cubic_fraction(rpm, lo, hi), 2)
    return None

def start(mode='speed'):
    try:
        if mode not in ('speed', 'watts'):
            raise CalibrationError('Unknown fan calibration mode.')
        if mode == 'watts' and not calibrated_range():
            raise CalibrationError('Run RPM calibration once before selecting wattage.')
        if active(UNIT):
            return {'status':'running'}
        try:
            read_sample(sensors())
        except PowerSampleError:
            pass  # The service can wait briefly without changing fan speed.
        stock_max_fan_rpm()
        if not active(STOCK):
            raise CalibrationError('Automatic Jupiter fan control must be running first.')
        subprocess.run(['/usr/bin/systemd-run','--quiet','--collect','--unit='+UNIT,
                        '--property=RuntimeMaxSec=55s','--property=TimeoutStopSec=5s',
                        '--property=RuntimeDirectory=powercell-fan-calibration',
                        '--property=RuntimeDirectoryPreserve=yes',
                        '--property=ExecStopPost=/usr/bin/python3 -I -B ' + json.dumps(str(Path(__file__).resolve())) + ' --restore',
                        '/usr/bin/python3','-I','-B',str(Path(__file__).resolve()),mode],
                       check=True,timeout=5,capture_output=True)
        return {'status':'running'}
    except (CalibrationError,OSError,ValueError,subprocess.SubprocessError) as e:
        return {'status':'error','message':str(e) if isinstance(e,CalibrationError) else 'Calibration could not start.'}

def main(mode='speed'):
    def interrupted(*_):
        raise CalibrationError('Calibration was interrupted.')
    signal.signal(signal.SIGTERM,interrupted)
    previous = saved_curve()
    reference = calibrated_range()
    if previous and not CURVE_STATE.exists():
        write_state(CURVE_STATE, previous)
    write_status(status='running', mode=mode)
    try:
        dev=sensors()
        max_rpm = stock_max_fan_rpm()
        if not active(STOCK):
            raise CalibrationError('Stock fan service was not active.')
        try:
            read_sample(dev)
        except PowerSampleError:
            pass
        try:
            clocks = lock_apu_clocks(dev[1])
        except (CalibrationError, OSError, ValueError):
            # Do not sweep if recovery fails. Otherwise the matched snapshots
            # can work with stock clocks, without inventing a fixed wattage.
            restore_apu_controls()
            clocks = None
        phase = 'baseline'
        def take():
            nonlocal phase
            if not active(STOCK):
                raise CalibrationError('Stock fan service changed before the sweep.')
            phase = 'half/full-speed test'
            ctl('stop',STOCK)
        def restore():
            nonlocal phase
            ctl('start',STOCK)
            if not active(STOCK):
                raise CalibrationError('Stock fan service did not restart; systemd will retry.')
            phase = 'baseline after automatic control resumed'
        last_ticks, last_time = None, None
        def sample_phase():
            nonlocal last_ticks, last_time
            try:
                if clocks is not None:
                    verify_apu_clocks(dev[1], clocks)
                sample = read_sample(dev)
                ticks, now = nvme_busy_ticks(), time.monotonic()
                activity = storage_load(last_ticks, ticks, now - last_time) if last_time is not None else None
                last_ticks, last_time = ticks, now
                return (*sample, activity)
            except CalibrationError as e:
                raise type(e)(f'{phase.capitalize()}: {e}') from e
        stock_target = number(dev[0] / 'fan1_target')
        result=sweep(sample_phase,lambda rpm:(dev[0]/'fan1_target').write_text(str(rpm)),take,restore,max_rpm,stock_target,
                     mode=mode, reference=reference)
        restore_apu_controls()
        complete = {'status': 'complete', 'clocksPinned': clocks is not None, 'mode': mode, **result}
        write_state(CURVE_STATE, complete)
        write_status(**complete)
    except (CalibrationError,OSError,ValueError,subprocess.SubprocessError) as e:
        write_status(status='error',message=str(e) if isinstance(e,CalibrationError) else 'Calibration stopped; no result saved.')
    finally:
        try:
            restore_apu_controls()
        except (CalibrationError, OSError, ValueError):
            write_status(status='error', message='Could not verify APU clock restoration. The service will retry cleanup.')

if __name__=='__main__':
    if sys.argv[1:] == ['--restore']:
        stop_cleanup()
    else:
        main(sys.argv[1] if sys.argv[1:] in (['speed'], ['watts']) else 'speed')
