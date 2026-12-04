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
CAP_STATE = STATE.with_name('apu-caps.json')
CALIBRATION_CAP_UW = 7000000  # Only for recovering from the previous cap-based build.
CLOCK_STATE = STATE.with_name('apu-clocks.json')
CAP_LABELS = ('slowPPT', 'fastPPT')
SYSTEMCTL = '/usr/bin/systemctl'
APU_LIMIT_W = 12
APU_MATCH_TOLERANCE_W = .5
MIN_MATCHES = 10
NVME_ACTIVITY_MATCH = .05
SNAPSHOT_SECONDS = 5
SAMPLE_INTERVAL = .1
MAX_RPM_TOLERANCE = 500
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

def timed_snapshot(read, sleep, monotonic, start=None, rpm_target=None):
    if start is None:
        start = monotonic()
    deadline = start + SNAPSHOT_SECONDS
    samples = []
    for slot in range(round(SNAPSHOT_SECONDS / SAMPLE_INTERVAL)):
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
        try:
            sample = read()
        except PowerSampleError:
            if rpm_target is not None:
                raise  # Stop the fan override immediately on an over-limit sample.
            continue
        if monotonic() >= deadline:
            break
        if rpm_target is None or abs(sample[0] - rpm_target) <= MAX_RPM_TOLERANCE:
            samples.append(sample)
    remaining = deadline - monotonic()
    if remaining > 0:
        sleep(remaining)
    return samples

def matched_power_differences(a, b, c):
    # Compare each raised-speed sample to distinct baseline samples at similar
    # package power on both sides of the sweep. Residual = battery W minus APU W.
    matches = []
    for i, before in enumerate(a):
        for j, raised in enumerate(b):
            for k, after in enumerate(c):
                apu = (before[2], raised[2], after[2])
                span = max(apu) - min(apu)
                if span <= APU_MATCH_TOLERANCE_W and comparable_storage(before, raised, after):
                    matches.append((span, i, j, k))
    used = (set(), set(), set())
    deltas, baseline_drift = [], []
    for _, i, j, k in sorted(matches):
        if any(index in picked for index, picked in zip((i, j, k), used)):
            continue
        for index, picked in zip((i, j, k), used):
            picked.add(index)
        before, raised, after = a[i][1], b[j][1], c[k][1]
        baseline_drift.append(abs(before - after))
        deltas.append(raised - (before + after) / 2)
    if len(deltas) < MIN_MATCHES:
        raise CalibrationError('Not enough samples at comparable APU and storage loads across fan speeds. No calibration saved.')
    if statistics.median(baseline_drift) > .30 or max(deltas) - min(deltas) > .45:
        raise CalibrationError('Matched wattage differences fluctuated too much. No calibration saved.')
    return deltas

def estimate(a, b, c):
    slow = (med(a, 0) + med(c, 0)) / 2
    fast = med(b, 0)
    if fast - slow < 650 or abs(med(a, 0) - med(c, 0)) > 350:
        raise CalibrationError('Fan speeds did not settle at distinct levels.')
    all_samples = a + b + c
    if any(s[3] != all_samples[0][3] for s in all_samples):
        raise CalibrationError('Screen brightness changed during the wattage measurement.')
    matches = matched_power_differences(a, b, c)
    delta = statistics.mean(matches)
    if not .10 <= delta <= 4:
        raise CalibrationError('Fan power difference was not above the noise. No calibration saved.')
    def averages(samples):
        return {
            'samples': len(samples),
            'rpm': round(statistics.mean(x[0] for x in samples)),
            'apuWatts': round(statistics.mean(x[2] for x in samples), 2),
            'batteryWatts': round(statistics.mean(x[1] + x[2] for x in samples), 2),
        }
    return {'baselineRpm': round(slow), 'higherRpm': round(fast), 'extraWatts': round(delta, 2),
            'matchedSamples': len(matches), 'snapshots': {
                'before': averages(a), 'max': averages(b), 'after': averages(c),
            }}

def sweep(read, target, take, restore, max_rpm, sleep=time.sleep, monotonic=time.monotonic):
    first = timed_snapshot(read, sleep, monotonic)
    if len(first) < MIN_MATCHES:
        raise CalibrationError('Could not collect enough valid baseline wattage samples; the fan was not overridden.')
    old = med(first, 0)
    if not 0 <= old <= 3250:
        raise CalibrationError('Stock fan speed is too high for a quiet baseline.')
    if max_rpm - old < 650:
        raise CalibrationError('Stock maximum is too close to normal fan speed.')
    try:
        take()
        read()
        start = monotonic()
        target(max_rpm)
        high = timed_snapshot(read, sleep, monotonic, start=start, rpm_target=max_rpm)
    finally:
        restore()
    if len(high) < MIN_MATCHES:
        raise CalibrationError('Fan did not stay near its stock maximum long enough in the five-second window. No estimate saved.')
    for _ in range(8):
        if abs(read()[0]-old)<=350:
            break
        sleep(1)
    else:
        raise CalibrationError('Normal fan speed did not settle after restoration.')
    last = timed_snapshot(read, sleep, monotonic)
    if len(last) < MIN_MATCHES:
        raise CalibrationError('Could not collect enough valid readings after restoring automatic fan control.')
    return estimate(first, high, last)

def write_status(**info):
    tmp=STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(info))
    tmp.replace(STATE)

def status():
    try:
        if active(UNIT):
            return {'status':'running'}
        current=json.loads(STATE.read_text())
        if current.get('status')=='running':
            return {'status':'error','message':'Calibration ended before producing a result.'}
        return current
    except (OSError,ValueError,subprocess.SubprocessError):
        return {'status':'idle'}

def validate_manual_reference(value):
    if not isinstance(value, dict):
        return None
    rpm, watts = value.get('rpm'), value.get('watts')
    if type(rpm) is not int or not 0 < rpm <= 10000:
        return None
    if type(watts) not in (int, float) or not 0 < watts <= 20:
        return None
    return {'rpm': rpm, 'watts': watts}

def calibrated_range():
    try:
        data = json.loads(STATE.read_text())
        if data.get('status') != 'complete':
            return None
        lo, hi, extra = (data[k] for k in ('baselineRpm', 'higherRpm', 'extraWatts'))
        if 0 <= lo < hi and hi-lo >= 650 and .1 <= extra <= 4:
            return lo, hi, extra
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None

def estimate_extra_at_rpm(rpm):
    bounds = calibrated_range()
    if bounds and isinstance(rpm, (int, float)):
        lo, hi, extra = bounds
        if lo <= rpm <= hi:
            return round(extra * (rpm-lo)/(hi-lo), 2)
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
            slope = extra / (hi-lo)
            if reference['watts'] + (lo-reference['rpm']) * slope > 0:
                return round(reference['watts'] + (rpm-reference['rpm']) * slope, 2)
    return None

def start():
    try:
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
                        '/usr/bin/python3','-I','-B',str(Path(__file__).resolve())],
                       check=True,timeout=5,capture_output=True)
        return {'status':'running'}
    except (CalibrationError,OSError,ValueError,subprocess.SubprocessError) as e:
        return {'status':'error','message':str(e) if isinstance(e,CalibrationError) else 'Calibration could not start.'}

def main():
    def interrupted(*_):
        raise CalibrationError('Calibration was interrupted.')
    signal.signal(signal.SIGTERM,interrupted)
    write_status(status='running')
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
            phase = 'raised-speed test'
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
        result=sweep(sample_phase,lambda rpm:(dev[0]/'fan1_target').write_text(str(rpm)),take,restore,max_rpm)
        write_status(status='complete', clocksPinned=clocks is not None, **result)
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
        main()
