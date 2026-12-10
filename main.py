import ac_power
import decky_plugin
import plugin_update
import time
import plugin_timeout
import advanced_options
import power_utils
import cpu_utils
import os
from plugin_settings import merge_tdp_profiles, get_saved_settings, get_tdp_profile, get_active_tdp_profile, per_game_profiles_enabled, set_setting as persist_setting
from gpu_utils import get_gpu_frequency_range
import plugin_utils
import migrations
import steam_info
import device_utils
from devices import lenovo
import charge_limit
import i18n
import powertools_backend
import hardware_locks
import telemetry
import fan_calibration
import powercell_source_update
import asyncio
from pathlib import Path

def read_external_power_alert_sample(root=Path("/sys/class/power_supply")):
  """Read AC and system battery state without changing hardware settings."""
  try:
    adapters, batteries = [], []
    for device in sorted(root.iterdir()):
      try:
        kind = (device / "type").read_text().strip()
        if kind == "Mains" or device.name.startswith(("AC", "ADP")):
          online = (device / "online").read_text().strip()
          if online in ("0", "1"):
            adapters.append(online == "1")
        elif kind == "Battery" and device.name.startswith("BAT"):
          status = (device / "status").read_text().strip()
          capacity = int((device / "capacity").read_text())
          if 0 <= capacity <= 100:
            batteries.append((status, capacity))
      except (OSError, ValueError):
        continue
    if not adapters or len(batteries) != 1:
      return None
    status, capacity = batteries[0]
    if status not in ("Charging", "Discharging", "Full", "Not charging"):
      return None
    return {"online": any(adapters), "status": status, "capacity": capacity}
  except OSError:
    return None


class Plugin:

  async def log_info(self, info):
    decky_plugin.logger.info(info)

  async def is_steam_running(self):
    return steam_info.is_steam_running()

  async def get_power_control_info(self):
    response = {
      'powerControlsEnabled': False,
      "eppOptions": [],
      "powerGovernorOptions": [],
      "scalingDriver": '',
      'supportsCpuBoost': False,
      'deviceName': ''
    }
    try:
      with plugin_timeout.time_limit(5):
        pstate_status = cpu_utils.get_pstate_status()
        response['pstateStatus'] = pstate_status
        if pstate_status == 'passive' and device_utils.is_intel():
          cpu_utils.set_pstate_active()
          response['pstateStatus'] = 'active'

        response['deviceName'] = device_utils.get_device_name()
        response['supportsSmt'] = cpu_utils.supports_smt()
        response['scalingDriver'] = cpu_utils.get_scaling_driver()
        response['supportsCpuBoost'] = cpu_utils.supports_cpu_boost()
        response['powerControlsEnabled'] = power_utils.power_controls_enabled()
        if response['powerControlsEnabled']:
          response['eppOptions'] = power_utils.get_available_epp_options()
          response['powerGovernorOptions'] = power_utils.get_available_governor_options()
    except Exception as e:
      decky_plugin.logger.error(f'{__name__} get_power_control_info {e}')
    return response

  async def get_settings(self):
    try:
      settings = get_saved_settings()
      try:
        with plugin_timeout.time_limit(5):
          settings['advancedOptions'] = hardware_locks.visible_advanced_options(advanced_options.get_advanced_options())
          settings['hardwareLockInfo'] = hardware_locks.get_hardware_lock_info(settings)

          settings['supportsCustomAcPowerManagement'] = ac_power.supports_custom_ac_power_management()
          settings['cpuVendor'] = device_utils.get_cpu_manufacturer()

          if device_utils.is_intel():
            # hardcode min/max TDP values for Intel
            min_tdp, max_tdp = cpu_utils.get_intel_tdp_limits()
            settings['maxTdp'] = max_tdp
            settings['minTdp'] = min_tdp

          if device_utils.is_steam_deck():
            gpu = settings['hardwareLockInfo']['limits']['gpu']
            gpu_min, gpu_max = gpu['minimum'], gpu['detectedMaximum']
          else:
            gpu_min, gpu_max = get_gpu_frequency_range()
          if gpu_min and gpu_max:
            settings['minGpuFrequency'] = gpu_min
            settings['maxGpuFrequency'] = gpu_max
      except Exception as e:
        decky_plugin.logger.error(f"main#get_settings failed to get info {e}")

      settings['deviceFormFactor'] = hardware_locks.detect_form_factor()
      settings['systemLanguage'] = i18n.get_steam_lang()
      settings['pluginVersionNum'] = f'{decky_plugin.DECKY_PLUGIN_VERSION}'
      return settings
    except Exception as e:
      decky_plugin.logger.error(f"get_settings failed to get settings {e}")

  async def set_setting(self, name: str, value):
    try:
      if name == "advanced":
        value, _ = hardware_locks.migrate_legacy_advanced(value)
        advanced_options.handle_advanced_option_change(value)

      return persist_setting(name, value)
    except Exception as e:
      decky_plugin.logger.error(f"error failed to set_setting {name}={value} {e}")

  async def set_values_for_game_id(self, gameId):
    plugin_utils.set_values_for_game_id(gameId)
  
  async def persist_tdp(self, tdp, gameId):
    if device_utils.is_steam_deck() and hardware_locks.detect_hardware_limits()['tdp']['detectedMaximum'] is None:
      return False
    plugin_utils.persist_tdp(tdp, gameId)

  async def persist_gpu(self, minGpuFrequency, maxGpuFrequency, gameId):
    if device_utils.is_steam_deck() and hardware_locks.detect_hardware_limits()['gpu']['detectedMaximum'] is None:
      return False
    plugin_utils.persist_gpu(minGpuFrequency, maxGpuFrequency, gameId)

  async def set_power_governor(self, powerGovernorInfo, gameId):
    scaling_driver = powerGovernorInfo.get('scalingDriver')
    powerGovernor = powerGovernorInfo.get('powerGovernor')

    tdp_profiles = {
      f'{gameId}': {
        'powerControls': {
          f'{scaling_driver}': {
            'powerGovernor': powerGovernor
          }
        }
      }
    }
    merge_tdp_profiles(tdp_profiles)

    tdp_profile = get_tdp_profile(gameId)
    if tdp_profile:
      plugin_utils.set_power_governor_for_tdp_profile(tdp_profile)

  async def set_epp(self, eppInfo, gameId):
    scaling_driver = eppInfo.get('scalingDriver')
    epp = eppInfo.get('epp')

    tdp_profiles = {
      f'{gameId}': {
        'powerControls': {
          f'{scaling_driver}': {
            'epp': epp
          }
        }
      }
    }
    merge_tdp_profiles(tdp_profiles)

    tdp_profile = get_tdp_profile(gameId)
    if tdp_profile and scaling_driver and epp:
      plugin_utils.set_epp_for_tdp_profile(tdp_profile)

  async def persist_smt(self, smt, gameId):
      tdp_profiles = {
          f'{gameId}': {
              'smt': smt
          }
      }
      merge_tdp_profiles(tdp_profiles)

      tdp_profile = get_tdp_profile(gameId)

      cpu_utils.set_smt(smt)
      time.sleep(0.3)
      plugin_utils.set_power_governor_for_tdp_profile(tdp_profile)
      plugin_utils.set_cpu_boost_for_tdp_profile(tdp_profile)


  async def on_suspend(self):
    decky_plugin.logger.info(f'main#on_suspend started')
    cpu_utils.set_smt(True)
    decky_plugin.logger.info(f'main#on_suspend complete')

  async def on_resume(self):
    decky_plugin.logger.info(f'main#on_resume started')
    if device_utils.is_legion_go():
      lenovo.invalidate_platform_profile_cache()
      lenovo.wait_for_wmi_ready(timeout_seconds=10)
    decky_plugin.logger.info(f'main#on_resume complete')

  async def persist_cpu_boost(self, cpuBoost, gameId):
    tdp_profiles = {
      f'{gameId}': {
        'cpuBoost': cpuBoost
      }
    }
    merge_tdp_profiles(tdp_profiles)

    return plugin_utils.set_values_for_game_id(gameId)
  
  async def get_latest_version_num(self):
    return plugin_update.get_latest_version()

  async def poll_tdp(self, currentGameId: str):
    settings = get_saved_settings()
    tdp_profile = get_tdp_profile('default')

    if settings.get('enableTdpProfiles'):
      tdp_profile = get_tdp_profile(currentGameId) or tdp_profile

    try:
      with plugin_timeout.time_limit(3):
        plugin_utils.set_values_for_tdp_profile(tdp_profile)
    except Exception as e:
      decky_plugin.logger.error(f'main#poll_tdp file timeout {e}')
      return False

    return True      

  async def save_tdp(self, tdpProfiles, currentGameId, advanced):
    try:
      merge_tdp_profiles(tdpProfiles)
      advanced, _ = hardware_locks.migrate_legacy_advanced(advanced)
      persist_setting('advanced', advanced)

      tdp_profile = get_active_tdp_profile(currentGameId)

      try:
        with plugin_timeout.time_limit(3):
          plugin_utils.set_values_for_tdp_profile(tdp_profile)
      except Exception as e:
        decky_plugin.logger.error(f'main#save_tdp file timeout {e}')

    except Exception as e:
      decky_plugin.logger.error(e)

  async def set_max_tdp(self):
    # Older frontends may still call this while Decky replaces them.
    # Never force the hardware maximum outside the saved profile.
    return False

  async def ota_update(self):
    # trigger ota update
    try:
      with plugin_timeout.time_limit(15):
        return plugin_update.ota_update()
    except Exception as e:
      decky_plugin.logger.error(e)

  async def reset_settings(self):
    try:
      task = getattr(self, 'fan_observation_task', None)
      if task is not None:
        task.cancel()
      if await asyncio.to_thread(fan_calibration.active, fan_calibration.UNIT):
        await asyncio.to_thread(fan_calibration.ctl, 'stop', fan_calibration.UNIT)
      await asyncio.to_thread(fan_calibration.forget_calibration)
      with plugin_timeout.time_limit(15):
        return plugin_update.reset_settings()
    except Exception as e:
      decky_plugin.logger.error(e)

  async def check_ryzenadj_coall(self):
    # Retired: stale panels must not probe voltages or restart Decky.
    return False

  async def supports_custom_ac_power_management(self):
    return ac_power.supports_custom_ac_power_management()

  async def get_external_power_alert_sample(self):
    return read_external_power_alert_sample()

  async def get_ac_power_status(self):
    ac_power_path = ac_power.custom_ac_power_management_path()

    if ac_power_path and os.path.exists(ac_power_path):
      with open(ac_power_path, 'r') as file:
        current_status = file.read().strip()
        file.close()
        return current_status
    return None


  async def get_cpu_clock_info(self):
    try:
      return cpu_utils.get_cpu_frequency_range()
    except Exception as e:
      decky_plugin.logger.error(f"main#get_cpu_clock_info {e}")
      return {'supported': False, 'error': str(e)}

  async def start_fan_power_calibration(self, mode="speed"):
    # An older panel may still display the button until it is closed.
    return {"status": "idle", "message": "Fan power is observed automatically at startup."}

  async def get_fan_power_calibration_status(self):
    return fan_calibration.status()

  async def install_powercell_source_update(self):
    return await asyncio.to_thread(powercell_source_update.update_now)

  async def get_usb_c_contract_limit(self):
    return telemetry.get_pd_contract_limit_watts()

  async def get_fan_supply(self):
    return telemetry.read_fan_supply()

  async def set_fan_power_reference(self, reference):
    # A cached old frontend cannot change measured or calibrated values.
    return {'status': 'error', 'message': 'Fan wattage and RPM are read-only.'}

  async def get_battery_capacity(self):
    return telemetry.get_battery_capacity()

  async def get_performance_snapshot(self):
    try:
      return telemetry.get_performance_snapshot()
    except Exception as e:
      decky_plugin.logger.error(f"main#get_performance_snapshot {e}")
      return {}

  async def set_cpu_clock_limits(self, minMhz, maxMhz, gameId='default'):
    try:
      if hardware_locks.detect_hardware_limits()['cpu']['detectedMaximum'] is None:
        return {'supported': False, 'error': 'Linux did not report a CPU clock ceiling.'}
      return plugin_utils.persist_cpu_clock_limits(minMhz, maxMhz, gameId)
    except Exception as e:
      decky_plugin.logger.error(f"main#set_cpu_clock_limits {e}")
      return {'supported': False, 'error': str(e)}

  async def get_powertools_backend_status(self):
    return powertools_backend.status()

  # Asyncio-compatible long-running code, executed in a task when the plugin is loaded
  async def _main(self):
    decky_plugin.logger.info("PowerCell Starting")
    migrations.migrate_hardware_locks()
    powertools_backend.start_backend()
    try:
      saved = get_saved_settings()
      if saved.get('fanPowerReference') is not None:
        persist_setting('fanPowerReference', None)
      prior = saved.get('fanCalibrationLifecycle')
      lifecycle, _ = fan_calibration.prepare_startup(prior)
      if lifecycle != prior:
        persist_setting('fanCalibrationLifecycle', lifecycle)
      self.fan_observation_task = asyncio.create_task(fan_calibration.observe_at_startup())
    except (KeyError, OSError, ValueError) as e:
      decky_plugin.logger.warning(f"Fan calibration lifecycle unavailable: {e}")
    if charge_limit.supports_charge_limit():
      charge_limit.initialize_charge_limit()

  # Function called first during the unload process, utilize this to handle your plugin being removed
  async def _unload(self):
    task = getattr(self, 'fan_observation_task', None)
    if task is not None:
      task.cancel()
    decky_plugin.logger.info("PowerCell Unloading")
    powertools_backend.stop_backend()
    pass

  async def _uninstall(self):
    task = getattr(self, 'fan_observation_task', None)
    if task is not None:
      task.cancel()
    decky_plugin.logger.info("PowerCell Uninstalling")
    powertools_backend.stop_backend()
    pass

  # Migrations that should be performed before entering `_main()`.
  async def _migration(self):
    decky_plugin.logger.info("Migrating")
    migrations.migrate_hardware_locks()

    # migrations.migrate_smt()
    # migrations.migrate_gpu_mode()
