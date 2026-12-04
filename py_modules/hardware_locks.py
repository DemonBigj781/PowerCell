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
  return {}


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
      minimum, maximum = map(int, match.groups())
      if 0 < minimum <= maximum:
        return minimum, maximum
  return None


def _read_label(path):
  try:
    with open(path, 'r') as file:
      return file.read().strip()
  except OSError:
    return None


def classify_form_factor(vendor, product, chassis_type, family=None, version=None):
  vendor = (vendor or '').strip().casefold()
  product = (product or '').strip().casefold()
  identity = ' '.join((product, (family or '').casefold(), (version or '').casefold()))
  # Some gaming handhelds identify the enclosure as Portable or Notebook.
  if vendor == 'valve' and product in ('jupiter', 'galileo'):
    return 'handheld'
  if vendor.startswith(('asustek', 'asus')) and re.search(r'\brog ally\b', identity):
    return 'handheld'
  if vendor.startswith('lenovo') and re.search(r'\blegion go\b', identity):
    return 'handheld'
  # SMBIOS System Enclosure types; these classify the chassis, not fan voltage.
  if chassis_type == 11:
    return 'handheld'
  if chassis_type in (3, 4, 5, 6, 7, 13, 35, 36):
    return 'desktop'
  if chassis_type in (9, 10, 14):
    return 'laptop'
  if chassis_type in (17, 23):
    return 'server'
  if chassis_type in (30, 31, 32):
    return 'tablet-convertible'
  return 'unknown'


def detect_form_factor():
  dmi = '/sys/class/dmi/id/'
  return classify_form_factor(_read_label(dmi + 'sys_vendor'),
                              _read_label(dmi + 'product_name'),
                              _read_int(dmi + 'chassis_type'),
                              _read_label(dmi + 'product_family'),
                              _read_label(dmi + 'product_version'))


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
      limit = min(slow, fast) // 1000000
      if limit > 0:
        caps.append(limit)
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
    if value and value >= 1000:
      cpu_max_values.append(value // 1000)
  detected_cpu_min = min(cpu_min_values) if cpu_min_values else 400
  detected_cpu_max = min(cpu_max_values) if cpu_max_values else None

  gpu_range = _first_gpu_od_range()
  detected_gpu_min = gpu_range[0] if gpu_range else 200
  detected_gpu_max = gpu_range[1] if gpu_range else None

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
      'driverReported': detected_cpu_max is not None,
      'step': 50,
      'unit': 'MHz',
    },
    'gpu': {
      'minimum': detected_gpu_min,
      'stockMaximum': STOCK_LIMITS['gpu'],
      'detectedMaximum': detected_gpu_max,
      'driverReported': detected_gpu_max is not None,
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
    detected_maximum = raw.get('detectedMaximum')
    if not _is_number(detected_maximum) or detected_maximum <= 0:
      detected_maximum = None
    minimum = raw.get('minimum', defaults[domain]['minimum'])
    if not _is_number(minimum) or minimum <= 0:
      minimum = defaults[domain]['minimum']
    extended_available = raw.get(
      'extendedAvailable',
      detected_maximum is not None and detected_maximum > stock_maximum,
    )
    extended_available = bool(extended_available and detected_maximum is not None and detected_maximum > stock_maximum)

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


def normalize_hardware_locks(raw_locks, detected_limits=None):
  # All ceilings now come from Linux, not per-domain lock preferences.
  return {}


def migrate_legacy_advanced(advanced, detected_limits=None):
  original = deepcopy(advanced) if isinstance(advanced, dict) else {}
  migrated = deepcopy(original)
  for key in ('forceDisableSuspendActions', 'enableApuSlowLimit',
              'enableRyzenadjUndervolt', 'ryzenadjUndervolt'):
    migrated.pop(key, None)
  migrated.pop('enableMaxTdpOverride', None)
  migrated.pop('forceDisableTdpOnResume', None)
  migrated.pop('maxTdpOnResume', None)
  migrated.pop('maxTdpOnGameProfileChange', None)
  migrated.pop('maxTdpOnAcPower', None)  # Use the saved AC profile, not the maximum.
  migrated.pop('acPowerProfiles', None)  # AC profiles are automatic.
  migrated.pop('enableTdpControl', None)  # Absence enables TDP in the existing backend.
  migrated.pop('hardwareLocks', None)
  for key in LEGACY_ADVANCED_KEYS:
    migrated.pop(key, None)

  return migrated, migrated != original


def visible_advanced_options(options):
  result = []
  retired = {'enableTdpControl', 'acPowerProfiles', 'maxTdpOnAcPower',
             'maxTdpOnResume', 'maxTdpOnGameProfileChange', 'forceDisableTdpOnResume',
             'enableMaxTdpOverride', 'forceDisableSuspendActions', 'enableApuSlowLimit',
             'enableRyzenadjUndervolt', 'ryzenadjUndervolt'}
  for option in options:
    if option.get('statePath') in retired:
      continue
    visible = deepcopy(option)
    disabled = visible.get('disabled')
    if isinstance(disabled, dict) and 'ifFalsy' in disabled:
      disabled['ifFalsy'] = [path for path in disabled['ifFalsy'] if path not in retired]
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

  # The ceiling is always active but never creates a profile power setting.
  profile_tdp = effective.get('tdp')
  tdp_ceiling = limits['tdp']['detectedMaximum']
  if tdp_ceiling is None:
    effective.pop('tdp', None)
  elif _is_number(profile_tdp):
    effective['tdp'] = min(profile_tdp, tdp_ceiling)

  cpu_ceiling = limits['cpu']['detectedMaximum']
  profile_max = effective.get('maxCpuFrequency')
  if cpu_ceiling is None:
    # Skip CPU writes without a Linux ceiling; do not erase the saved profile.
    effective.pop('minCpuFrequency', None)
    effective.pop('maxCpuFrequency', None)
  elif _is_number(profile_max):
    maximum = min(profile_max, cpu_ceiling)
    minimum = effective.get('minCpuFrequency')
    if _is_number(minimum) and minimum > maximum:
      effective['minCpuFrequency'] = maximum
    effective['maxCpuFrequency'] = maximum

  gpu = limits['gpu']
  gpu_ceiling = gpu['detectedMaximum']
  gpu_fields = ('minGpuFrequency', 'maxGpuFrequency', 'fixedGpuFrequency')
  if gpu_ceiling is None:
    for key in gpu_fields:
      effective.pop(key, None)
  else:
    # Negative/zero values encode native GPU modes; clamp only actual clocks.
    for key in gpu_fields:
      value = effective.get(key)
      if _is_number(value) and value > 0:
        effective[key] = min(max(value, gpu['minimum']), gpu_ceiling)
    fixed = effective.get('fixedGpuFrequency')
    if effective.get('gpuMode') == 'FIXED' and _is_number(fixed) and fixed > 0:
      effective['minGpuFrequency'] = fixed
      effective['maxGpuFrequency'] = fixed
    minimum, maximum = (effective.get(key) for key in gpu_fields[:2])
    if _is_number(minimum) and _is_number(maximum) and 0 < maximum < minimum:
      effective['minGpuFrequency'] = maximum

  return effective
