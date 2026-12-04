import glob
import os
import re
import subprocess
import time
from pathlib import Path

import cpu_utils
import decky_plugin
import fan_calibration


GPU_CLOCK_FILES = (
  '/sys/class/drm/card?/device/hwmon/hwmon*/freq1_input',
  '/sys/class/drm/card?/device/pp_dpm_sclk',
)
POWER_FILES = (
  '/sys/class/hwmon/hwmon*/power*_average',
  '/sys/class/hwmon/hwmon*/power*_input',
)
GAMESCOPE_STATS_PATHS = (
  '/run/user/{uid}/gamescope-stats',
  '/run/user/{uid}/gamescope.w*/stats.pipe',
)


def _read_int(path):
  try:
    with open(path, 'r') as file:
      return int(file.read().strip())
  except Exception:
    return None



def _glob_first(patterns):
  for pattern in patterns:
    for path in glob.glob(pattern):
      if os.path.exists(path):
        return path
  return None



def _parse_pp_dpm_sclk(path):
  try:
    with open(path, 'r') as file:
      for line in file:
        match = re.search(r'(\d+)Mhz\s*\*', line)
        if match:
          return int(match.group(1))
  except Exception:
    return None
  return None



def get_current_gpu_clock_mhz():
  freq_path = _glob_first([GPU_CLOCK_FILES[0]])
  if freq_path:
    value = _read_int(freq_path)
    if value:
      return int(round(value / 1000000)) if value > 100000 else value

  sclk_path = _glob_first([GPU_CLOCK_FILES[1]])
  if sclk_path:
    return _parse_pp_dpm_sclk(sclk_path)

  return None



def get_package_power_watts():
  for path in POWER_FILES:
    for candidate in glob.glob(path):
      value = _read_int(candidate)
      if value and value > 0:
        return round(value / 1000000, 2)
  return None



def _gamescope_stats_pipe():
  uid = os.getuid()
  for template in GAMESCOPE_STATS_PATHS:
    for path in glob.glob(template.format(uid=uid)):
      if os.path.exists(path):
        return path
  return None



def get_gamescope_stats():
  path = _gamescope_stats_pipe()
  if not path:
    return {}

  fd = None
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    payload = os.read(fd, 4096).decode('utf-8', 'replace')
  except BlockingIOError:
    payload = ''
  except Exception as error:
    decky_plugin.logger.error(f'{__name__} failed to read gamescope stats: {error}')
    payload = ''
  finally:
    if fd is not None:
      os.close(fd)

  result = {}
  for line in payload.splitlines():
    if '=' not in line:
      continue
    key, value = line.split('=', 1)
    key = key.strip()
    value = value.strip()
    if not key:
      continue
    result[key] = value

  fps = result.get('fps')
  if fps is not None:
    try:
      fps_value = float(fps)
      result['fps'] = round(fps_value, 2)
      if fps_value > 0:
        result['frameMs'] = round(1000.0 / fps_value, 2)
    except Exception:
      result.pop('fps', None)

  return result




# Identify Controller ratings from the installed 2 TB MP600 MINI. Not live watts.
_NVME_MAX_W = (5.70, 3.00, 1.90, 0.050, 0.005)
_NVME_CACHE_SECONDS = 5.0
_nvme_poll_at = float('-inf')
_nvme_state = None

def _read_text(path):
  try:
    return Path(path).read_text().strip()
  except OSError:
    return None

def _nvme_reported_state():
  global _nvme_poll_at, _nvme_state
  now = time.monotonic()
  if now - _nvme_poll_at < _NVME_CACHE_SECONDS:
    return _nvme_state
  _nvme_poll_at = now
  _nvme_state = None
  sectors = _read_int('/sys/block/nvme0n1/size')
  if (_read_text('/sys/class/nvme/nvme0/model') != 'Corsair MP600 MINI'
      or sectors is None or not 1900000000000 <= sectors * 512 <= 2100000000000):
    return None
  try:
    response = subprocess.run(
      ['/usr/bin/nvme', 'get-feature', '/dev/nvme0', '-f', '2', '-s', '0', '-H'],
      capture_output=True, text=True, check=True, timeout=0.5,
      env={'LC_ALL': 'C', 'PATH': '/usr/bin:/bin'},
    )
    match = re.search(r'Power State\s*\(PS\):\s*([0-9]+)', response.stdout)
    if match and int(match[1]) < len(_NVME_MAX_W):
      _nvme_state = int(match[1])
  except (OSError, subprocess.SubprocessError, UnicodeError):
    pass
  return _nvme_state

def _battery_sample_watts(sample):
  def number(key):
    try:
      return int(sample[key])
    except (KeyError, TypeError, ValueError):
      return None

  if sample.get('PRESENT') == '0':
    return None
  status = sample.get('STATUS')
  voltage, current, power = (number(key) for key in
                            ('VOLTAGE_NOW', 'CURRENT_NOW', 'POWER_NOW'))
  if status in ('Full', 'Not charging'):
    if (current == 0 and power in (None, 0)) or (power == 0 and current is None):
      return 0.0
    return None
  if status not in ('Charging', 'Discharging'):
    return None
  if power is not None:
    watts = abs(power) / 1e6
  elif voltage is not None and voltage > 0 and current is not None:
    watts = abs(voltage * current) / 1e12
  else:
    return None
  return watts if status == 'Charging' or watts == 0 else -watts


def _battery_state(sample):
  if sample.get('PRESENT') == '0':
    return None
  try:
    capacity = int(sample.get('CAPACITY'))
  except (TypeError, ValueError):
    capacity = None
  if capacity == 0:
    return 'empty'
  if capacity == 100 or (capacity is None and sample.get('STATUS') == 'Full'):
    return 'full'
  return None


_BATTERY_DELTA_SAMPLES = []
_BATTERY_DELTA_MIN_SECONDS = 15
_BATTERY_DELTA_MAX_SECONDS = 30


def _battery_number(sample, key):
  try:
    value = int(sample.get(key))
    return value if value >= 0 else None
  except (TypeError, ValueError):
    return None


def _battery_charge_values(sample):
  if str(sample.get('PRESENT')) == '0':
    sample = {}
  values = {}
  for source, field in (('CHARGE_NOW', 'batteryRemainingMah'),
                        ('CHARGE_FULL', 'batteryFullMah'),
                        ('CHARGE_FULL_DESIGN', 'batteryDesignMah')):
    value = _battery_number(sample, source)
    values[field] = value / 1000 if value is not None and (value > 0 or source == 'CHARGE_NOW') else None
  return values


def _battery_sample():
  base = '/sys/class/power_supply/BAT1/'
  # Prefer the kernel's grouped read. A charge counter does not require a
  # working watts sensor, and an energy-only gauge does not report mAh.
  sample = {}
  for line in (_read_text(base + 'uevent') or '').splitlines():
    key, sep, value = line.partition('=')
    if sep and key.startswith('POWER_SUPPLY_'):
      sample[key.removeprefix('POWER_SUPPLY_')] = value
  if not sample:
    for key in ('STATUS', 'PRESENT', 'CAPACITY', 'VOLTAGE_NOW', 'CURRENT_NOW',
                'POWER_NOW', 'CHARGE_NOW', 'CHARGE_FULL', 'CHARGE_FULL_DESIGN'):
      sample[key] = _read_text(base + key.lower())
  elif (_battery_sample_watts(sample) is None
        and sample.get('PRESENT') != '0'
        and sample.get('STATUS') in ('Charging', 'Discharging', 'Full', 'Not charging')):
    for key in ('VOLTAGE_NOW', 'CURRENT_NOW', 'POWER_NOW'):
      if key not in sample:
        sample[key] = _read_text(base + key.lower())
  if sample.get('STATUS') != _read_text(base + 'status'):
    # Keep the independent capacity readings if AC changed during the sample.
    sample['STATUS'] = None
  return sample


def get_battery_capacity():
  return _battery_charge_values(_battery_sample())


def _battery_delta_watts(sample, ac_online, now=None):
  status = sample.get('STATUS')
  charge, voltage = (_battery_number(sample, key) for key in ('CHARGE_NOW', 'VOLTAGE_NOW'))
  samples = _BATTERY_DELTA_SAMPLES
  if (status not in ('Charging', 'Discharging') or str(sample.get('PRESENT')) == '0'
      or charge is None or not voltage):
    samples.clear()
    return None
  now = time.monotonic() if now is None else now
  mode = (status, ac_online)
  if samples and (samples[-1][3] != mode or now < samples[-1][0] or now - samples[-1][0] > 4):
    samples.clear()
  if not samples or now - samples[-1][0] >= .75:
    samples.append((now, charge, voltage, mode))
  end, latest_charge, latest_voltage, _ = samples[-1]
  while samples and end - samples[0][0] > _BATTERY_DELTA_MAX_SECONDS:
    samples.pop(0)
  start, initial_charge, initial_voltage, _ = samples[0]
  elapsed = end - start
  delta = latest_charge - initial_charge
  if elapsed < _BATTERY_DELTA_MIN_SECONDS or (delta > 0 if status == 'Discharging' else delta < 0):
    return None
  if delta == 0:
    return None  # A stationary/quantized counter isn't a reliable zero watts.
  watts = delta * (initial_voltage + latest_voltage) / 2 * 3600 / (elapsed * 1e12)
  return watts if abs(watts) <= 100 else None


def read_fan_supply():
  # hwmon voltage is millivolts, current is milliamps. Require an explicit
  # fan supply label, not generic 5/12 V rails, CPU rails, or USB-PD contracts.
  channels = []
  for dev in glob.glob('/sys/class/hwmon/hwmon*'):
    for label_path in Path(dev).glob('in*_label'):
      label = re.sub(r'[^a-z0-9]+', ' ', (_read_text(label_path) or '').lower()).strip()
      match = re.fullmatch(r'((?:system |internal )?fan)(?: supply)? voltage', label)
      if not match or not re.fullmatch(r'in[0-9]+_label', label_path.name):
        continue
      value = _read_int(label_path.with_name(label_path.name.replace('_label', '_input')))
      if value is not None and 0 < value <= 30000:
        channels.append((Path(dev), match[1], value))
  if len(channels) != 1:
    return None
  dev, label_prefix, millivolts = channels[0]
  current = []
  for label_path in dev.glob('curr*_label'):
    label = re.sub(r'[^a-z0-9]+', ' ', (_read_text(label_path) or '').lower()).strip()
    if label not in (label_prefix + ' supply current', label_prefix + ' current'):
      continue
    if not re.fullmatch(r'curr[0-9]+_label', label_path.name):
      continue
    value = _read_int(label_path.with_name(label_path.name.replace('_label', '_input')))
    if value is not None and value >= 0:
      current.append(value)
  result = {'volts': millivolts / 1000}
  if len(current) == 1:
    result['amps'] = current[0] / 1000
    result['watts'] = millivolts * current[0] / 1000000
  return result


def get_pd_contract_limit_watts():
  if _read_int('/sys/class/power_supply/ACAD/online') != 1:
    return None
  for dev in glob.glob('/sys/class/hwmon/hwmon*'):
    if (_read_text(dev + '/name') == 'steamdeck_hwmon'
        and _read_text(dev + '/in0_label') == 'PD Contract Voltage'
        and _read_text(dev + '/curr1_label') == 'PD Contract Current'):
      mv = _read_int(dev + '/in0_input')
      ma = _read_int(dev + '/curr1_input')
      if mv is not None and ma is not None and mv > 0 and ma > 0:
        return round(mv * ma / 1e6, 2)
  return None

def _thermal_readings():
  fields = {}
  for dev in glob.glob('/sys/class/hwmon/hwmon*'):
    name = _read_text(dev + '/name')
    if name == 'steamdeck_hwmon':
      rpm = _read_int(dev + '/fan1_input')
      fields['internalFanRpm'] = rpm if rpm is not None and rpm >= 0 else None
    elif name in ('k10temp', 'amdgpu'):
      temp = _read_int(dev + '/temp1_input')
      label = 'cpuTempC' if name == 'k10temp' else 'gpuTempC'
      fields[label] = round(temp / 1000, 1) if temp is not None else None
  return fields

def _power_budget(apu, state, battery, contract):
  rated = _NVME_MAX_W[state] if isinstance(state, int) and 0 <= state < len(_NVME_MAX_W) else None
  subtotal = apu + rated if apu is not None and rated is not None else None
  return {
    'nvmePowerState': state if rated is not None else None,
    'nvmeRatedWatts': rated,
    'apuNvmeEstimatedWatts': round(subtotal, 2) if subtotal is not None else None,
    'batteryNetWatts': round(battery, 2) if battery is not None else None,
    'accountedInputWatts': round(subtotal + battery, 2)
      if subtotal is not None and battery is not None else None,
    'pdContractWatts': contract,
  }

def get_performance_snapshot():
  cpu_info = cpu_utils.get_cpu_frequency_range()
  cpu_clock = cpu_info.get('current') if cpu_info.get('supported') else None
  gamescope = get_gamescope_stats()
  state = _nvme_reported_state()
  apu = get_package_power_watts()
  battery = _battery_sample()
  ac_online = _read_int('/sys/class/power_supply/ACAD/online') == 1
  delta_watts = _battery_delta_watts(battery, ac_online)
  battery_watts = delta_watts if delta_watts is not None else _battery_sample_watts(battery)
  budget = _power_budget(apu, state, battery_watts, get_pd_contract_limit_watts())
  budget.update(_battery_charge_values(battery))
  budget['batteryState'] = _battery_state(battery)
  budget['batteryStatus'] = battery.get('STATUS')
  budget['batteryAcOnline'] = ac_online
  budget['batteryWattsFromDelta'] = delta_watts is not None
  thermal = _thermal_readings()
  thermal['fanModelEstimatedWatts'] = fan_calibration.estimate_model_at_rpm(thermal.get('internalFanRpm'))
  fan_supply = read_fan_supply() or {}
  thermal['fanMeasuredWatts'] = fan_supply.get('watts')
  thermal['backlightEstimatedWatts'] = fan_calibration.estimate_backlight_watts()
  thermal['calibrationPhase'] = fan_calibration.active_calibration_phase()
  return {
    **budget,
    **thermal,
    'cpuClockMHz': cpu_clock,
    'gpuClockMHz': get_current_gpu_clock_mhz(),
    'powerWatts': apu,
    'fps': gamescope.get('fps'),
    'frameMs': gamescope.get('frameMs'),
    'focus': gamescope.get('focus'),
  }
