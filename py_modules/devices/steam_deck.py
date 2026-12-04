import advanced_options
import subprocess
import os
import decky_plugin
import plugin_timeout
import hardware_locks

STEAM_DECK_TDP_PATH="/sys/class/hwmon/hwmon*/power*_cap"


def set_tdp(tdp: int):
  return _execute_tdp_command(tdp, STEAM_DECK_TDP_PATH)


def _legacy_setting(enum_name, default=None):
  setting = getattr(advanced_options.SteamDeckSettings, enum_name, None)
  if setting is None:
    return default
  return advanced_options.get_setting(setting.value)


def get_gpu_range():
  limits = hardware_locks.detect_hardware_limits()['gpu']
  detected_max = limits['detectedMaximum']
  legacy_enabled = _legacy_setting('DECK_CUSTOM_GPU_MAX_ENABLED', False)
  legacy_max = _legacy_setting('DECK_CUSTOM_GPU_MAX', detected_max)
  if legacy_enabled and isinstance(legacy_max, int):
    detected_max = max(detected_max, legacy_max)
  return [limits['minimum'], detected_max]


def get_cpu_max(default_max):
  legacy_enabled = _legacy_setting('DECK_CUSTOM_CPU_MAX_ENABLED', False)
  legacy_max = _legacy_setting('DECK_CUSTOM_CPU_MAX', default_max)
  if legacy_enabled and isinstance(legacy_max, int):
    return max(default_max, legacy_max)
  return default_max


def _execute_tdp_command(tdp, tdp_path):
  tdp_microwatts = tdp * 1000000
  try:
    with plugin_timeout.time_limit(5):
      env = os.environ.copy()
      env["LD_LIBRARY_PATH"] = ""
      cmd = f"echo '{tdp_microwatts}' | tee {tdp_path}"
      result = subprocess.run(cmd, shell=True, check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
      decky_plugin.logger.info(f'tdp set with: {cmd}')
      return result
  except Exception as e:
    decky_plugin.logger.error(f'{__name__} Error: execute_tdp_command {e}')
