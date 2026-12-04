from copy import deepcopy
import glob
import re


STOCK_LIMITS = {
  'tdp': 15,
  'cpu': 3500,
  'gpu': 1600,
}

LEGACY_ADVANCED_KEYS = (
  'deckCustomTdpLimits',
  'deckCustomCpuMaxEnabled',
  'deckCustomCpuMax',
  'deckCustomGpuMaxEnabled',
  'deckCustomGpuMax',
)


def default_hardware_locks():
  return {
    'cpu': {
      'enabled': False,
      'allowOverclock': False,
      'maximum': STOCK_LIMITS['cpu'],
    },
    'gpu': {
      'enabled': False,
      'allowOverclock': False,
      'maximum': STOCK_LIMITS['gpu'],
    },
  }


def _is_number(value):
  return isinstance(value, int) and not isinstance(value, bool)


def _read_int(path):
  try:
    with open(path, 'r') as file:
      return int(file.read().strip())
  except (OSError, TypeError, ValueError):
    return None


def _first_gpu_od_range():
  for path in glob.glob('/sys/class/drm/card?/device/pp_od_clk_voltage'):
    try:
      with open(path, 'r') as file:
        contents = file.read()
    except OSError:
      continue

    match = re.search(
      r'OD_RANGE:\s*SCLK:\s*(\d+)Mhz\s+(\d+)Mhz',
      contents,
      re.MULTILINE,
    )
    if match:
      return int(match.group(1)), int(match.group(2))
  return None


def _read_label(path):
  try:
    with open(path, 'r') as file:
      return file.read().strip()
  except OSError:
    return None


def _detect_deck_tdp_max():
  # Only trust the matched AMD package limits. Other hwmon devices can
  # publish power caps that do not constrain the Deck's CPU/GPU package.
  caps = []
  for dev in glob.glob('/sys/class/hwmon/hwmon*'):
    if (_read_label(dev + '/name') != 'amdgpu'
        or _read_label(dev + '/power1_label') != 'slowPPT'
        or _read_label(dev + '/power2_label') != 'fastPPT'):
      continue
    slow = _read_int(dev + '/power1_cap_max')
    fast = _read_int(dev + '/power2_cap_max')
    if slow is not None and fast is not None and slow > 0 and fast > 0:
      caps.append(min(slow, fast) // 1000000)
  return min(caps) if caps else None


def detect_hardware_limits():
  detected_tdp_max = _detect_deck_tdp_max()

  cpu_min_values = []
  cpu_max_values = []
  for path in glob.glob('/sys/devices/system/cpu/cpufreq/policy*/cpuinfo_min_freq'):
    value = _read_int(path)
    if value and value > 0:
      cpu_min_values.append(value // 1000)
  for path in glob.glob('/sys/devices/system/cpu/cpufreq/policy*/cpuinfo_max_freq'):
    value = _read_int(path)
    if value and value > 0:
      cpu_max_values.append(value // 1000)
  detected_cpu_min = min(cpu_min_values) if cpu_min_values else 400
  detected_cpu_max = min(cpu_max_values) if cpu_max_values else STOCK_LIMITS['cpu']

  gpu_range = _first_gpu_od_range()
  detected_gpu_min = gpu_range[0] if gpu_range else 200
  detected_gpu_max = gpu_range[1] if gpu_range else STOCK_LIMITS['gpu']

  return normalize_detected_limits({
    'tdp': {
      'minimum': 3,
      'stockMaximum': STOCK_LIMITS['tdp'],
      'detectedMaximum': detected_tdp_max,
      'driverReported': detected_tdp_max is not None,
      'step': 1,
      'unit': 'W',
    },
    'cpu': {
      'minimum': detected_cpu_min,
      'stockMaximum': STOCK_LIMITS['cpu'],
      'detectedMaximum': detected_cpu_max,
      'step': 50,
      'unit': 'MHz',
    },
    'gpu': {
      'minimum': detected_gpu_min,
      'stockMaximum': STOCK_LIMITS['gpu'],
      'detectedMaximum': detected_gpu_max,
      'step': 50,
      'unit': 'MHz',
    },
  })


def normalize_detected_limits(limits):
  normalized = {}
  defaults = {
    'tdp': {'minimum': 3, 'step': 1, 'unit': 'W'},
    'cpu': {'minimum': 400, 'step': 50, 'unit': 'MHz'},
    'gpu': {'minimum': 200, 'step': 50, 'unit': 'MHz'},
  }

  for domain, stock_maximum in STOCK_LIMITS.items():
    raw = (limits or {}).get(domain, {})
    detected_maximum = raw.get('detectedMaximum', stock_maximum)
    if not _is_number(detected_maximum) or detected_maximum <= 0 or (domain != 'tdp' and detected_maximum < stock_maximum):
      detected_maximum = stock_maximum
    minimum = raw.get('minimum', defaults[domain]['minimum'])
    if not _is_number(minimum) or minimum <= 0:
      minimum = defaults[domain]['minimum']
    extended_available = raw.get(
      'extendedAvailable',
      detected_maximum > stock_maximum,
    )
    extended_available = bool(extended_available and detected_maximum > stock_maximum)

    normalized[domain] = {
      'minimum': minimum,
      'stockMaximum': stock_maximum,
      'detectedMaximum': detected_maximum,
      'driverReported': bool(raw.get('driverReported', False)),
      'extendedAvailable': extended_available,
      'step': raw.get('step', defaults[domain]['step']),
      'unit': raw.get('unit', defaults[domain]['unit']),
    }

  return normalized


def _normalize_domain(raw, default, limit, permission_key):
  raw = raw if isinstance(raw, dict) else {}
  permission = bool(raw.get(permission_key, default[permission_key]))
  enabled = bool(raw.get('enabled', default['enabled']))
  allowed_maximum = limit['stockMaximum']
  if permission and limit['extendedAvailable']:
    allowed_maximum = limit['detectedMaximum']

  # Locks now apply the detected ceiling directly instead of requiring a
  # second manually-entered cap.
  if enabled:
    maximum = allowed_maximum
  else:
    maximum = raw.get('maximum', default['maximum'])
    if not _is_number(maximum):
      maximum = default['maximum']
    maximum = max(limit['minimum'], min(maximum, allowed_maximum))

  return {
    'enabled': enabled,
    permission_key: permission,
    'maximum': maximum,
  }


def normalize_hardware_locks(raw_locks, detected_limits=None):
  defaults = default_hardware_locks()
  limits = normalize_detected_limits(detected_limits or detect_hardware_limits())
  raw_locks = raw_locks if isinstance(raw_locks, dict) else {}

  return {
    'cpu': _normalize_domain(
      raw_locks.get('cpu'),
      defaults['cpu'],
      limits['cpu'],
      'allowOverclock',
    ),
    'gpu': _normalize_domain(
      raw_locks.get('gpu'),
      defaults['gpu'],
      limits['gpu'],
      'allowOverclock',
    ),
  }


def migrate_legacy_advanced(advanced, detected_limits=None):
  original = deepcopy(advanced) if isinstance(advanced, dict) else {}
  migrated = deepcopy(original)
  migrated.pop('enableTdpControl', None)  # Absence enables TDP in the existing backend.
  locks = deepcopy(migrated.get('hardwareLocks', default_hardware_locks()))

  locks.pop('tdp', None)  # Drop the retired preference from saved settings.
  if migrated.get('deckCustomCpuMaxEnabled') is True:
    locks.setdefault('cpu', {})['allowOverclock'] = True
  if _is_number(migrated.get('deckCustomCpuMax')):
    locks.setdefault('cpu', {})['maximum'] = migrated['deckCustomCpuMax']
  if migrated.get('deckCustomGpuMaxEnabled') is True:
    locks.setdefault('gpu', {})['allowOverclock'] = True
  if _is_number(migrated.get('deckCustomGpuMax')):
    locks.setdefault('gpu', {})['maximum'] = migrated['deckCustomGpuMax']

  for domain in ('cpu', 'gpu'):
    locks.setdefault(domain, {})['enabled'] = bool(
      locks.get(domain, {}).get('enabled', False)
    )

  migrated['hardwareLocks'] = normalize_hardware_locks(locks, detected_limits)
  for key in LEGACY_ADVANCED_KEYS:
    migrated.pop(key, None)

  return migrated, migrated != original


def visible_advanced_options(options):
  result = []
  for option in options:
    if option.get('statePath') == 'enableTdpControl':
      continue
    visible = deepcopy(option)
    disabled = visible.get('disabled')
    if isinstance(disabled, dict) and 'ifFalsy' in disabled:
      disabled['ifFalsy'] = [path for path in disabled['ifFalsy'] if path != 'enableTdpControl']
    result.append(visible)
  return result


def get_hardware_lock_info(settings=None, detected_limits=None):
  if settings is None:
    from plugin_settings import get_saved_settings
    settings = get_saved_settings()
  limits = normalize_detected_limits(detected_limits or detect_hardware_limits())
  advanced = settings.get('advanced', {}) if isinstance(settings, dict) else {}
  locks = normalize_hardware_locks(advanced.get('hardwareLocks'), limits)
  return {'locks': locks, 'limits': limits}


def apply_saved_hardware_lock_ceilings(profile, settings=None, detected_limits=None):
  if settings is None:
    from plugin_settings import get_saved_settings
    settings = get_saved_settings()
  info = get_hardware_lock_info(settings, detected_limits)
  return apply_hardware_lock_ceilings(profile, info['locks'], info['limits'])


def apply_hardware_lock_ceilings(profile, locks, detected_limits=None):
  effective = deepcopy(profile) if isinstance(profile, dict) else {}
  limits = normalize_detected_limits(detected_limits or detect_hardware_limits())
  locks = normalize_hardware_locks(locks, limits)

  # The ceiling is always active but never creates a profile power setting.
  profile_tdp = effective.get('tdp')
  if _is_number(profile_tdp):
    effective['tdp'] = min(profile_tdp, limits['tdp']['detectedMaximum'])

  cpu_lock = locks['cpu']
  cpu_ceiling = limits['cpu']['detectedMaximum'] \
    if cpu_lock['allowOverclock'] else limits['cpu']['stockMaximum']
  if cpu_lock['enabled']:
    cpu_ceiling = min(cpu_ceiling, cpu_lock['maximum'])
  if _is_number(effective.get('maxCpuFrequency')) or cpu_lock['enabled']:
    profile_max = effective.get('maxCpuFrequency')
    maximum = min(profile_max, cpu_ceiling) \
      if _is_number(profile_max) else cpu_ceiling
    minimum = effective.get('minCpuFrequency')
    if _is_number(minimum) and minimum > maximum:
      effective['minCpuFrequency'] = maximum
    effective['maxCpuFrequency'] = maximum

  gpu_lock = locks['gpu']
  gpu_ceiling = limits['gpu']['detectedMaximum'] \
    if gpu_lock['allowOverclock'] else limits['gpu']['stockMaximum']
  if gpu_lock['enabled']:
    gpu_ceiling = min(gpu_ceiling, gpu_lock['maximum'])
  if gpu_lock['enabled'] or not gpu_lock['allowOverclock']:
    maximum = gpu_ceiling
    gpu_mode = effective.get('gpuMode')
    if gpu_mode == 'FIXED':
      fixed = effective.get('fixedGpuFrequency')
      if gpu_lock['enabled'] and (
        not _is_number(fixed) or fixed > maximum
      ):
        effective['gpuMode'] = 'RANGE'
        effective['minGpuFrequency'] = limits['gpu']['minimum']
        effective['maxGpuFrequency'] = maximum
      else:
        effective['fixedGpuFrequency'] = min(fixed, maximum) \
          if _is_number(fixed) else maximum
    elif gpu_mode != 'BATTERY':
      minimum = effective.get('minGpuFrequency')
      if not _is_number(minimum):
        minimum = limits['gpu']['minimum']
      if gpu_lock['enabled'] and minimum > maximum:
        minimum = maximum
      else:
        minimum = max(limits['gpu']['minimum'], min(minimum, maximum))
      profile_max = effective.get('maxGpuFrequency')
      profile_max = min(profile_max, maximum) \
        if _is_number(profile_max) else maximum
      effective['gpuMode'] = 'RANGE'
      effective['minGpuFrequency'] = minimum
      effective['maxGpuFrequency'] = max(minimum, profile_max)
    elif gpu_lock['enabled']:
      effective['gpuMode'] = 'RANGE'
      effective['minGpuFrequency'] = limits['gpu']['minimum']
      effective['maxGpuFrequency'] = maximum

  return effective
