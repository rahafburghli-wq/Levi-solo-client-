#!/usr/bin/env python3
"""Apply a small runtime-safety/performance patch to the unpacked LeviClient source."""
from pathlib import Path
import json
import sys

if len(sys.argv) != 2:
    raise SystemExit("usage: apply_runtime_patch.py <unpacked-client-source-dir>")

root = Path(sys.argv[1]).resolve()
source_path = root / "src/ClientMod.cpp"
config_path = root / "src/ClientConfig.hpp"
stub_path = root / "tests/stubs/pl/ModMenu.hpp"
readme_path = root / "README.md"
status_path = root / "docs/BUILD_STATUS.md"
manifest_path = root / "manifest.json"

for required in (source_path, config_path, stub_path, readme_path, status_path, manifest_path):
    if not required.is_file():
        raise SystemExit(f"Required source file is missing: {required}")

s = source_path.read_text()
c = config_path.read_text()
stub = stub_path.read_text()
readme = readme_path.read_text()
status = status_path.read_text()
manifest = json.loads(manifest_path.read_text())

def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"Expected exactly one {label}; found {count}. Refusing a partial patch.")
    return text.replace(old, new, 1)

s = replace_once(
    s,
    'std::string asString(std::string_view value) { return std::string(value); }\n\n',
    '',
    'obsolete string helper',
)

old_load = '''    if (!mConfigFile->load()) {
      mSelf.getLogger().error("Failed to load or create client config.");
      mConfigFile.reset();
      return false;
    }
    mLoaded.store(true, std::memory_order_release);'''
new_load = '''    if (!mConfigFile->load()) {
      mSelf.getLogger().error("Failed to load or create client config.");
      mConfigFile.reset();
      return false;
    }
    // Remove persisted overlay controls and stale module toggles from earlier builds.
    // The client uses LeviLauncher's Mod Menu list, not a permanent HUD button.
    auto &persisted = mConfigFile->value();
    persisted.menuButtonEnabled = false;
    persisted.statusHudEnabled = false;
    persisted.enabledModules.clear();
    if (!mConfigFile->save()) {
      mSelf.getLogger().warn("Could not reset legacy overlay and module states.");
    }
    // Remove the previous LeviClient custom MENU button/HUD even when an older
    // package left them registered. Explicitly keep LeviLauncher's global shortcut visible.
    pl::modmenu::unregisterButton(kMenuButtonId);
    pl::modmenu::submitDrawCommands(kHudModuleId, {});
    pl::modmenu::unregisterModule(kHudModuleId);
    pl::modmenu::unregisterModule(kMenuButtonModuleId);
    pl::modmenu::setFloatingMenuButtonVisible(true);
    mLoaded.store(true, std::memory_order_release);'''
s = replace_once(s, old_load, new_load, 'config load block')

s = replace_once(
    s,
    '''  bool enable() {
    bool allRegistered = true;''',
    '''  bool enable() {
    // Remove only LeviClient's old button/HUD. Keep LeviLauncher's large floating
    // MENU shortcut visible so the user can still open the actual Mod Menu.
    pl::modmenu::unregisterButton(kMenuButtonId);
    pl::modmenu::submitDrawCommands(kHudModuleId, {});
    pl::modmenu::unregisterModule(kHudModuleId);
    pl::modmenu::unregisterModule(kMenuButtonModuleId);
    pl::modmenu::setFloatingMenuButtonVisible(true);

    bool allRegistered = true;''',
    'enable block',
)

s = replace_once(
    s,
    '"Single-player client module entry. Gameplay implementation is pending verified Bedrock 1.26.66 hooks; enabling this entry does not change the game yet."',
    '"Unavailable in this build: no verified single-player detector or Bedrock 1.26.66 gameplay hook is installed. This entry only stores a preference."',
    'module description',
)

start = s.find('    const bool hudRegistered =')
end_marker = '    allRegistered = menuButtonRegistered && allRegistered;\n'
end = s.find(end_marker, start)
if start < 0 or end < 0:
    raise SystemExit("Could not locate the old HUD/menu-button registration block.")
s = s[:start] + s[end + len(end_marker):]

old_tail = '''    mEnabled.store(true, std::memory_order_release);
    if (configSnapshot().statusHudEnabled) {
      renderStatusHud(true);
    }
    if (configSnapshot().menuButtonEnabled) {
      registerMenuButton();
    }

    mSelf.getLogger().info(
        "LeviClient registered {} feature entries plus native HUD/menu controls. Gameplay hooks are not installed.",
        kFeatures.size());'''
new_tail = '''    mSelf.getLogger().info(
        "LeviClient registered {} module entries. HUD/button overlays are disabled; gameplay hooks and offline-only gating are not installed.",
        kFeatures.size());'''
s = replace_once(s, old_tail, new_tail, 'old overlay activation block')

s = s.replace('  std::atomic_bool mEnabled{false};\n', '', 1)
if s.count('    mEnabled.store(false, std::memory_order_release);\n') != 2:
    raise SystemExit("Expected the two old enabled-state writes.")
s = s.replace('    mEnabled.store(false, std::memory_order_release);\n', '')
s = s.replace('    renderStatusHud(configSnapshot().statusHudEnabled);\n', '')

start = s.find('  void updateSimpleSetting(')
end = s.find('  void onFeatureToggle(', start)
if start < 0 or end < 0:
    raise SystemExit("Could not locate old HUD/button settings updater.")
s = s[:start] + s[end:]

start = s.find('  void renderStatusHud(')
end = s.find('  void unregisterAll()', start)
if start < 0 or end < 0:
    raise SystemExit("Could not locate old HUD drawing and floating button methods.")
s = s[:start] + s[end:]

old_cleanup = '''  void unregisterAll() {
    pl::modmenu::unregisterButton(kMenuButtonId);
    pl::modmenu::submitDrawCommands(kHudModuleId, {});
    for (const auto &feature : kFeatures) {'''
new_cleanup = '''  void unregisterAll() {
    pl::modmenu::unregisterButton(kMenuButtonId);
    pl::modmenu::submitDrawCommands(kHudModuleId, {});
    pl::modmenu::unregisterModule(kHudModuleId);
    pl::modmenu::unregisterModule(kMenuButtonModuleId);
    // Release our hide override when the mod is disabled or unloaded.
    pl::modmenu::setFloatingMenuButtonVisible(true);
    for (const auto &feature : kFeatures) {'''
s = replace_once(s, old_cleanup, new_cleanup, 'legacy overlay cleanup block')
s = replace_once(
    s,
    '    pl::modmenu::unregisterModule(kHudModuleId);\n    pl::modmenu::unregisterModule(kMenuButtonModuleId);\n  }\n};',
    '  }\n};',
    'duplicate legacy cleanup at end',
)

c = replace_once(c, 'bool menuButtonEnabled = true;', 'bool menuButtonEnabled = false;', 'default menu button value')
stub = replace_once(
    stub,
    'inline void submitDrawCommands(std::string_view, std::span<const DrawCommand>) {}\n',
    'inline void submitDrawCommands(std::string_view, std::span<const DrawCommand>) {}\ninline bool setFloatingMenuButtonVisible(bool) { return true; }\n',
    'test stub drawing declarations',
)

old_menu_doc = "- A real floating " + chr(96) + "MENU" + chr(96) + " button that requests LeviLauncher's Mod Menu.\n"
new_menu_doc = "- Removed LeviClient custom floating MENU button and HUD; LeviLauncher global in-game Mod Menu shortcut remains visible.\n"
readme = readme.replace(old_menu_doc, new_menu_doc)
readme = readme.replace("- A real optional text HUD using " + chr(96) + "pl::modmenu::submitDrawCommands" + chr(96) + ".\n", "- No LeviClient status HUD or custom floating MENU button is registered.\n")
readme = readme.replace(
    '## Modules\n',
    '## Modules\n\nThe listed gameplay entries are currently placeholders. No Bedrock 1.26.66 player/combat hooks or reliable single-player detector are installed, so toggling them only stores a preference and does not change gameplay.\n',
)
status = status.replace(
    '- [x] Added optional status HUD and floating Mod Menu button using documented Preloader APIs.\n',
    '- [x] Removed LeviClient custom MENU button/HUD while preserving LeviLaunchers global floating Mod Menu shortcut.\n- [x] Reset legacy overlay settings and saved module toggles to off on upgrade.\n- [ ] FPS recovery verified on the Redmi Note 14 4G: pending on-device comparison.\n',
)
status = status.replace(
    '- [ ] Offline-only session guard implemented: not yet.\n',
    '- [ ] Offline-only session guard implemented: not yet; the current public Preloader API has no documented local-player/session detector.\n',
)

source_path.write_text(s)
config_path.write_text(c)
stub_path.write_text(stub)
readme_path.write_text(readme)
status_path.write_text(status)
manifest["version"] = "0.2.2-dev"
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
print("LeviClient button/menu patch applied.")
