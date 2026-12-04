import decky_plugin
import plugin_timeout
from time import sleep
import advanced_options
from plugin_settings import bootstrap_profile, merge_tdp_profiles, get_tdp_profile, set_setting as persist_setting
from cpu_utils import ScalingDrivers, set_tdp, set_cpb_boost, get_scaling_driver, set_smt, supports_cpu_boost, set_cpu_frequency_range, get_cpu_frequency_range
from gpu_utils import set_gpu_frequency_range, get_gpu_frequency_range
import power_utils
import charge_limit
import device_utils
import hardware_locks

SCALING_DRIVER = get_scaling_driver()

def set_values_for_game_id(game_id):
  tdp_profile = get_tdp_profile(game_id)
  if tdp_profile:
    set_values_for_tdp_profile(tdp_profile)

def set_values_for_tdp_profile(tdp_profile, set_tdp = True, set_gpu = True, set_governor = True):
  charge_limit.initialize_charge_limit()
  if device_utils.is_steam_deck():
    hardware_lock_info = hardware_locks.get_hardware_lock_info()
    tdp_profile = hardware_locks.apply_hardware_lock_ceilings(
      tdp_profile,
      hardware_lock_info['locks'],
      hardware_lock_info['limits'],
    )

  if set_tdp:
    set_tdp_for_tdp_profile(tdp_profile)
  if set_gpu:
    set_gpu_for_tdp_profile(tdp_profile)

  # PowerCell now leaves CPU governor, EPP, SMT, and boost management to the
  # system and only applies explicit CPU clock ceilings from the active profile.
  set_cpu_clock_for_tdp_profile(tdp_profile)

def set_power_governor_for_tdp_profile(tdp_profile):
  default_power_governor = power_utils.RECOMMENDED_DEFAULTS.get(SCALING_DRIVER, {}).get('powerGovernor')
  power_controls = tdp_profile.get('powerControls', {}).get(SCALING_DRIVER, {})

  governor = power_controls.get('powerGovernor', default_power_governor)

  if governor:
    power_utils.set_power_governor(governor)

    if governor != power_utils.PowerGovernorOptions.PERFORMANCE.value and (
      SCALING_DRIVER == ScalingDrivers.PSTATE_EPP.value or
      SCALING_DRIVER == ScalingDrivers.INTEL_PSTATE.value
    ):
      # epp cannot be changed when governor is performance
      # this is to handle for all other governor options
      sleep(0.3)
      set_epp_for_tdp_profile(tdp_profile)

def set_epp_for_tdp_profile(tdp_profile):
  default_epp = power_utils.RECOMMENDED_DEFAULTS.get(SCALING_DRIVER).get('epp')
  power_controls = tdp_profile.get('powerControls', {}).get(SCALING_DRIVER, {})

  epp = power_controls.get('epp', default_epp)

  if epp:
    power_utils.set_epp(epp)

def set_smt_for_tdp_profile(tdp_profile):
    smt = tdp_profile.get('smt', False)

    set_smt(smt)

def set_cpu_boost_for_tdp_profile(tdp_profile):
  cpu_boost = tdp_profile.get('cpuBoost', False)

  if supports_cpu_boost():
    set_cpb_boost(cpu_boost)

def set_cpu_clock_for_tdp_profile(tdp_profile):
  min_frequency = tdp_profile.get('minCpuFrequency')
  max_frequency = tdp_profile.get('maxCpuFrequency')

  if min_frequency is None and max_frequency is None:
    return

  try:
    current_info = get_cpu_frequency_range()
    if not current_info.get('supported'):
      return current_info

    if min_frequency is None:
      min_frequency = current_info.get('currentMin') or current_info.get('min')
    if max_frequency is None:
      max_frequency = current_info.get('currentMax') or current_info.get('max')

    if min_frequency is None or max_frequency is None:
      return

    set_cpu_frequency_range(min_frequency, max_frequency)
  except Exception as e:
    decky_plugin.logger.error(f'{__name__} failed to set CPU clock range: {e}')

def set_tdp_for_tdp_profile(tdp_profile):
  if tdp_profile.get('tdp'):
    try:
      with plugin_timeout.time_limit(3):
        set_tdp(tdp_profile.get('tdp'))
    except Exception as e:
      decky_plugin.logger.error(f'main#set_tdp_for_tdp_profile timeout {e}')

def set_gpu_for_tdp_profile(tdp_profile):
  min_frequency = tdp_profile.get('minGpuFrequency')
  max_frequency = tdp_profile.get('maxGpuFrequency')
  detected_min, detected_max = get_gpu_frequency_range()

  if min_frequency is None and max_frequency is None:
    return False

  if min_frequency is None or min_frequency <= 0:
    min_frequency = detected_min
  if max_frequency is None or max_frequency <= 0:
    max_frequency = detected_max

  if min_frequency > max_frequency:
    min_frequency = max_frequency

  try:
    with plugin_timeout.time_limit(3):
      set_gpu_frequency_range(min_frequency, max_frequency)
      return True
  except Exception as e:
    decky_plugin.logger.error(f'main#set_gpu_for_game_id timeout {e}')
    return False


def persist_tdp(tdp, game_id):
  bootstrap_profile(game_id)
  tdp_profile = {
    f"{game_id}": {
      "tdp": tdp
    }
  }
  merge_tdp_profiles(tdp_profile)

  try:
    with plugin_timeout.time_limit(3):
      set_values_for_game_id(game_id)
  except Exception as e:
    decky_plugin.logger.error(f'{__name__} timeout {e}')


def persist_gpu(minGpuFrequency, maxGpuFrequency, game_id):
  bootstrap_profile(game_id)

  detected_min, detected_max = get_gpu_frequency_range()
  min_gpu_frequency = int(minGpuFrequency)
  max_gpu_frequency = int(maxGpuFrequency)

  if min_gpu_frequency <= 0 or max_gpu_frequency <= 0:
    min_gpu_frequency = detected_min
    max_gpu_frequency = detected_max

  if min_gpu_frequency > max_gpu_frequency:
    return

  tdp_profile = {
    f"{game_id}": {
      'gpuMode': None,
      'fixedGpuFrequency': None,
      'minGpuFrequency': min_gpu_frequency,
      'maxGpuFrequency': max_gpu_frequency,
    }
  }
  merge_tdp_profiles(tdp_profile)

  try:
    with plugin_timeout.time_limit(3):
      return set_values_for_game_id(game_id)
  except Exception as e:
    decky_plugin.logger.error(f'{__name__} error {e}')


def persist_cpu_clock_limits(min_cpu_frequency, max_cpu_frequency, game_id):
  bootstrap_profile(game_id)
  tdp_profile = {
    f"{game_id}": {
      "minCpuFrequency": min_cpu_frequency,
      "maxCpuFrequency": max_cpu_frequency,
    }
  }
  merge_tdp_profiles(tdp_profile)

  try:
    with plugin_timeout.time_limit(3):
      return set_values_for_game_id(game_id)
  except Exception as e:
    decky_plugin.logger.error(f'{__name__} failed to persist CPU clock range: {e}')
    return {'supported': False, 'error': str(e)}
