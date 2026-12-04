import decky_plugin
from plugin_settings import merge_tdp_profiles, get_saved_settings, set_setting
import device_utils
import hardware_locks

def migrate_hardware_locks():
  try:
    settings = get_saved_settings()
    advanced = settings.get('advanced', {})
    migrated, changed = hardware_locks.migrate_legacy_advanced(advanced)
    if changed:
      set_setting('advanced', migrated)
    return changed
  except Exception as e:
    decky_plugin.logger.error(f"{__name__} failed to migrate hardware locks: {e}")
    return False

# def migrate_smt():
#   try:
#     settings = get_saved_settings()
#     if not settings.get('tdpProfiles'):
#       settings['tdpProfiles'] = {}
#     tdp_profiles = settings.get('tdpProfiles')

#     for game_id in tdp_profiles:
#       profile = tdp_profiles[game_id]

#       smt = profile.get('smt', None)

#       if not isinstance(smt, bool):
#         profile['smt'] = True

#     merge_tdp_profiles(tdp_profiles)
#   except Exception as e:
#     decky_plugin.logger.error(f"{__name__} error while setting default smt values {e}")

# def migrate_gpu_mode():
#   try:
#     settings = get_saved_settings()
#     if not settings.get('tdpProfiles'):
#       settings['tdpProfiles'] = {}
#     tdp_profiles = settings.get('tdpProfiles')

#     for game_id in tdp_profiles:
#       profile = tdp_profiles[game_id]

#       mode = profile.get('gpuMode', None)

#       if mode == 'PERFORMANCE':
#         profile['gpuMode'] = 'BALANCE'

#     merge_tdp_profiles(tdp_profiles)
#   except Exception as e:
#     decky_plugin.logger.error(f"{__name__} error while setting default smt values {e}")
