#!/usr/bin/env python3
"""Add a fail-closed single-player gate and a build-pinned AirJump backend."""
from pathlib import Path
import sys

if len(sys.argv) != 2:
    raise SystemExit("usage: apply_gameplay_patch.py <unpacked-client-source-dir>")

root = Path(sys.argv[1]).resolve()
source_path = root / "src/ClientMod.cpp"
stub_menu = root / "tests/stubs/pl/ModMenu.hpp"
stub_mod = root / "tests/stubs/pl/Mod.hpp"
stub_hook = root / "tests/stubs/pl/memory/Hook.hpp"
stub_vtable = root / "tests/stubs/pl/memory/Vtable.hpp"
readme_path = root / "README.md"
status_path = root / "docs/BUILD_STATUS.md"

for required in (source_path, stub_menu, stub_mod, readme_path, status_path):
    if not required.is_file():
        raise SystemExit(f"Required source file is missing: {required}")

s = source_path.read_text()
menu_stub = stub_menu.read_text()
mod_stub = stub_mod.read_text()
readme = readme_path.read_text()
status = status_path.read_text()

def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"Expected exactly one {label}; found {count}. Refusing a partial patch.")
    return text.replace(old, new, 1)

s = replace_once(
    s,
    '#include "ClientConfig.hpp"\n',
    '#ifndef _GNU_SOURCE\n#define _GNU_SOURCE\n#endif\n#include "ClientConfig.hpp"\n',
    "source preamble",
)
s = replace_once(
    s,
    '#include <pl/Config.hpp>\n',
    '#include <pl/Config.hpp>\n#include <pl/memory/Hook.hpp>\n#include <pl/memory/Vtable.hpp>\n',
    "Preloader include block",
)
s = replace_once(
    s,
    '#include <algorithm>\n',
    '#include <algorithm>\n#include <array>\n#include <chrono>\n#include <condition_variable>\n#include <cstddef>\n#include <cstdint>\n#include <cstring>\n#include <deque>\n#include <elf.h>\n#include <functional>\n#include <link.h>\n#include <mutex>\n#include <sys/uio.h>\n#include <thread>\n#include <unistd.h>\n',
    "standard include block",
)

runtime_code = r'''// The ClientInstance virtual slots below are from the current Bedrock interface.
// Slot 31 (getLocalPlayer) is independently verified on the 1.26.66.01 Android build.
// Every missing slot or unknown state blocks gameplay.
class SessionGuard {
public:
  enum class State { Unknown, NoWorld, Multiplayer, SinglePlayer };
  struct Snapshot {
    State state{State::Unknown};
    const void *client{};
    void *player{};
    const char *reason{"offline state cannot be verified"};
    [[nodiscard]] bool allowed() const noexcept { return state == State::SinglePlayer; }
  };

  static SessionGuard &instance() {
    static SessionGuard guard;
    return guard;
  }

  bool initialize(pl::log::Logger *logger) {
    std::lock_guard initializeLock(mInitializeMutex);
    mLogger = logger;
    if (mReady.load(std::memory_order_acquire)) return true;
    if (!isSupportedGameBuild()) {
      if (mLogger) mLogger->warn("Single-player guard blocked: this is not the verified 1.26.66.01 RC0 ARM64 game build.");
      return false;
    }

    constexpr std::string_view typeName = "14ClientInstance";
    constexpr std::string_view gameModule = "libminecraftpe.so";
    const auto resolve = [&](std::size_t slot) -> void * {
      const auto address = pl::memory::resolveVtableFunction(typeName, slot, gameModule);
      return address ? reinterpret_cast<void *>(address) : nullptr;
    };

    mGetLocalPlayer = reinterpret_cast<GetLocalPlayerFn>(resolve(31));
    mIsPrimaryLevelCrossPlatformMultiplayer =
        reinterpret_cast<BoolConstMethod>(resolve(111));
    mIsPrimaryLevelMultiplayer =
        reinterpret_cast<BoolConstMethod>(resolve(112));
    mIsWorldActive = reinterpret_cast<BoolConstMethod>(resolve(158));
    mIsInRealm = reinterpret_cast<BoolMethod>(resolve(159));
    mIsInMultiplayerGame = reinterpret_cast<BoolConstMethod>(resolve(171));
    mIsMultiPlayerClient = reinterpret_cast<BoolConstMethod>(resolve(172));

    if (!mGetLocalPlayer || !mIsPrimaryLevelCrossPlatformMultiplayer ||
        !mIsPrimaryLevelMultiplayer || !mIsWorldActive || !mIsInRealm ||
        !mIsInMultiplayerGame || !mIsMultiPlayerClient) {
      if (mLogger) mLogger->warn("Single-player guard blocked: required ClientInstance vtable slots did not resolve.");
      return false;
    }

    const auto target = pl::memory::resolveVtableFunction(typeName, 31, gameModule);
    if (!target) return false;
    mGetLocalPlayerHook = pl::memory::HookHandle(
        reinterpret_cast<pl::memory::FuncPtr>(target),
        reinterpret_cast<pl::memory::FuncPtr>(&SessionGuard::getLocalPlayerDetour),
        &mOriginalGetLocalPlayer,
        pl::memory::HookPriority::Normal);
    if (!mGetLocalPlayerHook.installed() || !mOriginalGetLocalPlayer) {
      if (mLogger) mLogger->warn("Single-player guard blocked: local-player capture hook failed.");
      mGetLocalPlayerHook.reset();
      return false;
    }

    mReady.store(true, std::memory_order_release);
    if (mLogger) mLogger->info("Single-player guard armed; multiplayer, Realm and unknown worlds are blocked.");
    return true;
  }

  void shutdown() {
    mReady.store(false, std::memory_order_release);
    mGetLocalPlayerHook.reset();
    mOriginalGetLocalPlayer = nullptr;
    mClient.store(nullptr, std::memory_order_release);
    mPlayer.store(nullptr, std::memory_order_release);
  }

  Snapshot check() const {
    if (!mReady.load(std::memory_order_acquire)) {
      const_cast<SessionGuard *>(this)->initialize(mLogger);
    }
    if (!mReady.load(std::memory_order_acquire) || !mGetLocalPlayer ||
        !mIsWorldActive || !mIsInMultiplayerGame || !mIsMultiPlayerClient ||
        !mIsPrimaryLevelMultiplayer || !mIsPrimaryLevelCrossPlatformMultiplayer ||
        !mIsInRealm) {
      return {State::Unknown, nullptr, nullptr, "offline state cannot be verified"};
    }

    const void *client = mClient.load(std::memory_order_acquire);
    void *player = mPlayer.load(std::memory_order_acquire);
    if (!client || !player) {
      return {State::Unknown, client, player, "waiting for a live local player"};
    }

    try {
      if (!mIsWorldActive(client) || mGetLocalPlayer(client) != player) {
        return {State::NoWorld, client, player, "no active local world"};
      }

      const bool multiplayer =
          mIsInMultiplayerGame(client) ||
          mIsMultiPlayerClient(client) ||
          mIsPrimaryLevelMultiplayer(client) ||
          mIsPrimaryLevelCrossPlatformMultiplayer(client) ||
          mIsInRealm(const_cast<void *>(client));
      if (multiplayer) {
        return {State::Multiplayer, client, player, "multiplayer or Realm session"};
      }
    } catch (...) {
      return {State::Unknown, client, player, "session check failed"};
    }

    return {State::SinglePlayer, client, player, "verified local single-player world"};
  }

  bool isCurrentLocalPlayer(void *player) const {
    const auto snapshot = check();
    return snapshot.allowed() && snapshot.player == player;
  }

private:
  struct GameImage {
    std::uintptr_t base{};
    bool found{};
    bool supported{};
  };
  static constexpr std::array<unsigned char, 20> kBuildId{
      0xe9, 0x6d, 0xdd, 0x68, 0x54, 0x18, 0x14, 0x92, 0x3c, 0x35,
      0x46, 0x0f, 0x8b, 0x99, 0xf2, 0x7a, 0x66, 0xc5, 0x12, 0x32};

  static int inspectImage(dl_phdr_info *info, std::size_t, void *opaque) {
    if (!info || !opaque || !info->dlpi_name) return 0;
    std::string_view name(info->dlpi_name);
    const auto slash = name.find_last_of('/');
    if (name.substr(slash == name.npos ? 0 : slash + 1) != "libminecraftpe.so") return 0;
    auto &result = *static_cast<GameImage *>(opaque);
    result.found = true;
    result.base = static_cast<std::uintptr_t>(info->dlpi_addr);
    for (ElfW(Half) i = 0; i < info->dlpi_phnum; ++i) {
      const auto &header = info->dlpi_phdr[i];
      if (header.p_type != PT_NOTE) continue;
      const auto *notes = reinterpret_cast<const unsigned char *>(info->dlpi_addr + header.p_vaddr);
      std::size_t cursor{};
      while (cursor + sizeof(ElfW(Nhdr)) <= header.p_filesz) {
        ElfW(Nhdr) note{};
        std::memcpy(&note, notes + cursor, sizeof(note));
        cursor += sizeof(note);
        const std::size_t names = (static_cast<std::size_t>(note.n_namesz) + 3u) & ~std::size_t(3u);
        const std::size_t desc = (static_cast<std::size_t>(note.n_descsz) + 3u) & ~std::size_t(3u);
        if (names > header.p_filesz - cursor || desc > header.p_filesz - cursor - names) break;
        const auto *nameBytes = notes + cursor;
        const auto *descBytes = notes + cursor + names;
        if (note.n_type == NT_GNU_BUILD_ID && note.n_namesz == 4 &&
            note.n_descsz == kBuildId.size() && std::memcmp(nameBytes, "GNU", 4) == 0 &&
            std::memcmp(descBytes, kBuildId.data(), kBuildId.size()) == 0) {
          result.supported = true;
          return 1;
        }
        cursor += names + desc;
      }
    }
    return 1;
  }

  static bool isSupportedGameBuild() {
    GameImage image{};
    dl_iterate_phdr(&SessionGuard::inspectImage, &image);
    return image.found && image.supported && image.base != 0;
  }

  using GetLocalPlayerFn = void *(*)(const void *);
  using BoolConstMethod = bool (*)(const void *);
  using BoolMethod = bool (*)(void *);

  static void *getLocalPlayerDetour(const void *self) {
    auto &guard = instance();
    const auto original = reinterpret_cast<GetLocalPlayerFn>(guard.mOriginalGetLocalPlayer);
    void *player = original ? original(self) : nullptr;
    if (self) {
      guard.mClient.store(self, std::memory_order_release);
      guard.mPlayer.store(player, std::memory_order_release);
    }
    return player;
  }

  pl::log::Logger *mLogger{};
  std::mutex mInitializeMutex;
  std::atomic<const void *> mClient{nullptr};
  std::atomic<void *> mPlayer{nullptr};
  void *mOriginalGetLocalPlayer{};
  pl::memory::HookHandle mGetLocalPlayerHook;
  GetLocalPlayerFn mGetLocalPlayer{};
  BoolConstMethod mIsWorldActive{};
  BoolConstMethod mIsInMultiplayerGame{};
  BoolConstMethod mIsMultiPlayerClient{};
  BoolConstMethod mIsPrimaryLevelMultiplayer{};
  BoolConstMethod mIsPrimaryLevelCrossPlatformMultiplayer{};
  BoolMethod mIsInRealm{};
  std::atomic_bool mReady{false};
};

// AirJump is enabled only on the exact ARM64 1.26.66.01 RC0 library whose
// Player::normalTick RVA and Actor state-vector layout were independently checked.
class AirJumpRuntime {
public:
  static AirJumpRuntime &instance() {
    static AirJumpRuntime runtime;
    return runtime;
  }

  bool enable(int extraJumps) {
    const auto session = SessionGuard::instance().check();
    if (!session.allowed()) return false;
    if (mHook.installed()) {
      setExtraJumps(extraJumps);
      mActive.store(true, std::memory_order_release);
      mReset.store(true, std::memory_order_release);
      return true;
    }

    std::uintptr_t base{};
    if (!findSupportedGameBase(base)) {
      if (mLogger) mLogger->warn("AirJump is unavailable: this libminecraftpe.so build is not the verified 1.26.66.01 RC0 ARM64 build.");
      return false;
    }

    constexpr std::uintptr_t playerTickRva = 0xAF5EB10;
    auto *target = reinterpret_cast<void *>(base + playerTickRva);
    mOriginalPlayerTick = nullptr;
    mHook = pl::memory::HookHandle(
        reinterpret_cast<pl::memory::FuncPtr>(target),
        reinterpret_cast<pl::memory::FuncPtr>(&AirJumpRuntime::playerTickDetour),
        &mOriginalPlayerTick,
        pl::memory::HookPriority::Lowest);
    if (!mHook.installed() || !mOriginalPlayerTick) {
      mHook.reset();
      if (mLogger) mLogger->warn("AirJump is unavailable: Player::normalTick hook failed.");
      return false;
    }

    setExtraJumps(extraJumps);
    mReset.store(true, std::memory_order_release);
    mActive.store(true, std::memory_order_release);
    if (mLogger) mLogger->info("AirJump active: verified local-only velocity hook installed.");
    return true;
  }

  void setLogger(pl::log::Logger *logger) { mLogger = logger; }

  void setExtraJumps(int value) {
    mExtraJumps.store(std::clamp(value, 1, 10), std::memory_order_release);
  }

  void requestJump() {
    // The game-thread detour performs the authoritative session check before writing.
    if (mActive.load(std::memory_order_acquire)) {
      mJumpRequested.store(true, std::memory_order_release);
    }
  }

  void disable() {
    mActive.store(false, std::memory_order_release);
    mJumpRequested.store(false, std::memory_order_release);
    mReset.store(true, std::memory_order_release);
    mHook.reset();
    mOriginalPlayerTick = nullptr;
  }

private:
  using PlayerTickFn = void (*)(void *);

  struct Vec3 {
    float x{};
    float y{};
    float z{};
  };

  struct GameImage {
    std::uintptr_t base{};
    bool found{};
    bool supported{};
  };

  static constexpr std::array<unsigned char, 20> kBuildId{
      0xe9, 0x6d, 0xdd, 0x68, 0x54, 0x18, 0x14, 0x92, 0x3c, 0x35,
      0x46, 0x0f, 0x8b, 0x99, 0xf2, 0x7a, 0x66, 0xc5, 0x12, 0x32};

  static int inspectImage(dl_phdr_info *info, std::size_t, void *opaque) {
    if (!info || !opaque || !info->dlpi_name) return 0;
    std::string_view name(info->dlpi_name);
    const auto slash = name.find_last_of('/');
    if (name.substr(slash == name.npos ? 0 : slash + 1) != "libminecraftpe.so") return 0;

    auto &result = *static_cast<GameImage *>(opaque);
    result.found = true;
    result.base = static_cast<std::uintptr_t>(info->dlpi_addr);
    for (ElfW(Half) i = 0; i < info->dlpi_phnum; ++i) {
      const auto &header = info->dlpi_phdr[i];
      if (header.p_type != PT_NOTE) continue;
      const auto *notes = reinterpret_cast<const unsigned char *>(info->dlpi_addr + header.p_vaddr);
      std::size_t cursor{};
      while (cursor + sizeof(ElfW(Nhdr)) <= header.p_filesz) {
        ElfW(Nhdr) note{};
        std::memcpy(&note, notes + cursor, sizeof(note));
        cursor += sizeof(note);
        const std::size_t names = (static_cast<std::size_t>(note.n_namesz) + 3u) & ~std::size_t(3u);
        const std::size_t desc = (static_cast<std::size_t>(note.n_descsz) + 3u) & ~std::size_t(3u);
        if (names > header.p_filesz - cursor || desc > header.p_filesz - cursor - names) break;
        const auto *nameBytes = notes + cursor;
        const auto *descBytes = notes + cursor + names;
        if (note.n_type == NT_GNU_BUILD_ID && note.n_namesz == 4 &&
            note.n_descsz == kBuildId.size() && std::memcmp(nameBytes, "GNU", 4) == 0 &&
            std::memcmp(descBytes, kBuildId.data(), kBuildId.size()) == 0) {
          result.supported = true;
          return 1;
        }
        cursor += names + desc;
      }
    }
    return 1;
  }

  static bool findSupportedGameBase(std::uintptr_t &base) {
    GameImage image{};
    dl_iterate_phdr(&AirJumpRuntime::inspectImage, &image);
    if (!image.found || !image.supported || image.base == 0) return false;
    base = image.base;
    return true;
  }

  static bool readMemory(std::uintptr_t address, void *output, std::size_t size) {
    if (!address || !output || size == 0) return false;
    iovec local{output, size};
    iovec remote{reinterpret_cast<void *>(address), size};
    return process_vm_readv(getpid(), &local, 1, &remote, 1, 0) == static_cast<ssize_t>(size);
  }

  static bool writeMemory(std::uintptr_t address, const void *input, std::size_t size) {
    if (!address || !input || size == 0) return false;
    iovec local{const_cast<void *>(input), size};
    iovec remote{reinterpret_cast<void *>(address), size};
    return process_vm_writev(getpid(), &local, 1, &remote, 1, 0) == static_cast<ssize_t>(size);
  }

  static bool finitePosition(const Vec3 &value) {
    return std::isfinite(value.x) && std::isfinite(value.y) && std::isfinite(value.z) &&
           std::abs(value.x) < 31'000'000.f && std::abs(value.z) < 31'000'000.f &&
           std::abs(value.y) < 100'000.f;
  }

  static void playerTickDetour(void *player) {
    auto &runtime = instance();
    const auto original = reinterpret_cast<PlayerTickFn>(runtime.mOriginalPlayerTick);
    if (original) original(player);
    runtime.processTick(player);
  }

  void resetPlayerState() {
    mTrackedPlayer = nullptr;
    mInitialized = false;
    mAirborne = false;
    mFalling = false;
    mRemaining = 0;
    mLastY = 0.f;
    mGroundY = 0.f;
    mLastVelocityY = 0.f;
  }

  void processTick(void *player) {
    if (!mActive.load(std::memory_order_acquire)) return;

    const auto session = SessionGuard::instance().check();
    if (!session.allowed() || session.player != player) {
      mActive.store(false, std::memory_order_release);
      mJumpRequested.store(false, std::memory_order_release);
      mReset.store(true, std::memory_order_release);
      return;
    }

    if (mReset.exchange(false, std::memory_order_acq_rel) || player != mTrackedPlayer) {
      resetPlayerState();
      mTrackedPlayer = player;
    }

    constexpr std::uintptr_t actorStateOffset = 0x228;
    constexpr std::uintptr_t statePositionOffset = 0x00;
    constexpr std::uintptr_t stateVelocityOffset = 0x18;
    void *state{};
    if (!readMemory(reinterpret_cast<std::uintptr_t>(player) + actorStateOffset,
                    &state, sizeof(state)) || !state ||
        reinterpret_cast<std::uintptr_t>(state) < 0x10000) {
      mJumpRequested.store(false, std::memory_order_release);
      return;
    }

    const auto stateAddress = reinterpret_cast<std::uintptr_t>(state);
    Vec3 position{}, velocity{};
    if (!readMemory(stateAddress + statePositionOffset, &position, sizeof(position)) ||
        !readMemory(stateAddress + stateVelocityOffset, &velocity, sizeof(velocity)) ||
        !finitePosition(position) || !std::isfinite(velocity.y) ||
        std::abs(velocity.y) > 100.f) {
      mJumpRequested.store(false, std::memory_order_release);
      return;
    }

    if (!mInitialized) {
      mInitialized = true;
      mLastY = position.y;
      mGroundY = position.y;
      mLastVelocityY = velocity.y;
      mAirborne = velocity.y > 0.02f || velocity.y < -0.02f;
      mFalling = velocity.y < -0.02f;
      mRemaining = mExtraJumps.load(std::memory_order_acquire);
    } else {
      if (!mAirborne && (velocity.y > 0.02f || position.y > mGroundY + 0.15f)) {
        mAirborne = true;
        mFalling = false;
        mRemaining = mExtraJumps.load(std::memory_order_acquire);
      }
      if (mAirborne && velocity.y < -0.02f) mFalling = true;
      if (mAirborne && mFalling && mLastVelocityY < -0.02f && velocity.y >= -0.01f) {
        mAirborne = false;
        mFalling = false;
        mGroundY = position.y;
        mRemaining = mExtraJumps.load(std::memory_order_acquire);
      }
      mLastY = position.y;
      mLastVelocityY = velocity.y;
    }

    if (!mJumpRequested.exchange(false, std::memory_order_acq_rel)) return;
    if (!mAirborne || mRemaining <= 0) return;

    constexpr float jumpVelocity = 0.42f;
    if (writeMemory(stateAddress + stateVelocityOffset + sizeof(float),
                    &jumpVelocity, sizeof(jumpVelocity))) {
      --mRemaining;
      mFalling = false;
      mLastVelocityY = jumpVelocity;
    } else if (mLogger) {
      mLogger->warn("AirJump: safe velocity write failed; no change was applied.");
    }
  }

  pl::log::Logger *mLogger{};
  pl::memory::HookHandle mHook;
  void *mOriginalPlayerTick{};
  std::atomic_bool mActive{false};
  std::atomic_bool mJumpRequested{false};
  std::atomic_bool mReset{true};
  std::atomic_int mExtraJumps{1};
  void *mTrackedPlayer{};
  bool mInitialized{};
  bool mAirborne{};
  bool mFalling{};
  int mRemaining{};
  float mLastY{};
  float mGroundY{};
  float mLastVelocityY{};
};

'''
if "class LeviClientMod" not in s:
    raise SystemExit("Cannot find LeviClientMod insertion point.")
s = replace_once(s, "class LeviClientMod {\n", runtime_code + "class LeviClientMod {\n", "LeviClientMod insertion point")

s = replace_once(
    s,
    "  bool load() {\n    std::lock_guard lock(mConfigMutex);",
    "  bool load() {\n    SessionGuard::instance().initialize(&mSelf.getLogger());\n    AirJumpRuntime::instance().setLogger(&mSelf.getLogger());\n    std::lock_guard lock(mConfigMutex);",
    "load method",
)
s = replace_once(
    s,
    "  bool enable() {\n    // Remove only LeviClient's old button/HUD. Keep LeviLauncher's large floating\n",
    "  bool enable() {\n    startMenuWorker();\n    // Remove only LeviClient's old button/HUD. Keep LeviLauncher's large floating\n",
    "start menu worker",
)
s = replace_once(
    s,
    "  bool disable() {\n    unregisterAll();",
    "  bool disable() {\n    stopMenuWorker();\n    unregisterAll();",
    "stop menu worker on disable",
)
s = replace_once(
    s,
    "  bool unload() {\n    mLoaded.store(false, std::memory_order_release);\n    unregisterAll();",
    "  bool unload() {\n    mLoaded.store(false, std::memory_order_release);\n    stopMenuWorker();\n    unregisterAll();",
    "stop menu worker on unload",
)
s = replace_once(
    s,
    "  std::atomic_bool mLoaded{false};\n\n  ClientConfig configSnapshot()",
    """  std::atomic_bool mLoaded{false};
  std::mutex mMenuQueueMutex;
  std::condition_variable mMenuQueueCv;
  std::deque<std::function<void()>> mMenuQueue;
  std::thread mMenuWorker;
  bool mMenuWorkerStopping{false};

  void startMenuWorker() {
    std::lock_guard lock(mMenuQueueMutex);
    if (mMenuWorker.joinable()) return;
    mMenuWorkerStopping = false;
    mMenuWorker = std::thread([this] {
      for (;;) {
        std::function<void()> action;
        {
          std::unique_lock queueLock(mMenuQueueMutex);
          mMenuQueueCv.wait(queueLock, [this] {
            return mMenuWorkerStopping || !mMenuQueue.empty();
          });
          if (mMenuWorkerStopping) return;
          action = std::move(mMenuQueue.front());
          mMenuQueue.pop_front();
        }
        try {
          action();
        } catch (const std::exception &e) {
          mSelf.getLogger().warn("Deferred Mod Menu operation failed: {}.", e.what());
        } catch (...) {
          mSelf.getLogger().warn("Deferred Mod Menu operation failed.");
        }
      }
    });
  }

  void enqueueMenuAction(std::function<void()> action) {
    {
      std::lock_guard lock(mMenuQueueMutex);
      if (mMenuWorkerStopping || !mMenuWorker.joinable()) return;
      mMenuQueue.emplace_back(std::move(action));
    }
    mMenuQueueCv.notify_one();
  }

  void stopMenuWorker() {
    {
      std::lock_guard lock(mMenuQueueMutex);
      mMenuWorkerStopping = true;
      mMenuQueue.clear();
    }
    mMenuQueueCv.notify_all();
    if (mMenuWorker.joinable()) mMenuWorker.join();
  }

  ClientConfig configSnapshot()""",
    "deferred Mod Menu worker",
)
s = replace_once(
    s,
    '      .description("Unavailable in this build: no verified single-player detector or Bedrock 1.26.66 gameplay hook is installed. This entry only stores a preference.")',
    '      .description(feature.id == "movement.airjump" ? "Single-player-only extra jump. Enable it in a verified local world, then tap the AIR button while airborne. Requires the verified Minecraft 1.26.66.01 RC0 ARM64 game build." : "Unavailable in this build: gameplay backend not implemented. Activation is refused outside verified local single-player.")',
    "module description",
)

old_toggle = r'''  void onFeatureToggle(std::string_view moduleId, bool enabled) {
    {
      std::lock_guard lock(mConfigMutex);
      if (!mConfigFile) {
        return;
      }
      auto &active = mConfigFile->value().enabledModules;
      const auto it = std::find(active.begin(), active.end(), moduleId);
      if (enabled && it == active.end()) {
        active.emplace_back(moduleId);
      } else if (!enabled && it != active.end()) {
        active.erase(std::remove(active.begin(), active.end(), moduleId), active.end());
      }
      saveConfigLocked(moduleId);
    }

    const auto feature = std::find_if(kFeatures.begin(), kFeatures.end(),
        [moduleId](const FeatureSlot &candidate) { return candidate.id == moduleId; });
    const std::string_view label = feature == kFeatures.end() ? moduleId : feature->shortName;
    mSelf.getLogger().warn(
        "{} {} in the menu. Runtime is UI/config only: no verified Bedrock 1.26.66 gameplay hook is installed.",
        label, enabled ? "enabled" : "disabled");
  }'''
new_toggle = r'''  void storeModuleEnabled(std::string_view moduleId, bool enabled) {
    std::lock_guard lock(mConfigMutex);
    if (!mConfigFile) return;
    auto &active = mConfigFile->value().enabledModules;
    const auto it = std::find(active.begin(), active.end(), moduleId);
    if (enabled && it == active.end()) active.emplace_back(moduleId);
    else if (!enabled && it != active.end()) {
      active.erase(std::remove(active.begin(), active.end(), moduleId), active.end());
    }
    saveConfigLocked(moduleId);
  }

  bool registerAirJumpButton() {
    pl::modmenu::ButtonBuilder button("client.airjump.touch", "Air Jump");
    return button.moduleId("movement.airjump")
        .modId(mSelf.getId())
        .label("AIR")
        .behavior(pl::modmenu::ButtonBehavior::Click)
        .defaultVisible(true)
        .onEvent([](std::string_view, pl::modmenu::ButtonEvent event, float) {
          if (event == pl::modmenu::ButtonEvent::Click) {
            AirJumpRuntime::instance().requestJump();
          }
        })
        .registerButton();
  }

  void onFeatureToggle(std::string_view moduleId, bool enabled) {
    if (moduleId == "movement.airjump") {
      if (!enabled) {
        AirJumpRuntime::instance().disable();
        enqueueMenuAction([] { pl::modmenu::unregisterButton("client.airjump.touch"); });
        storeModuleEnabled(moduleId, false);
        return;
      }

      const auto session = SessionGuard::instance().check();
      if (!session.allowed()) {
        enqueueMenuAction([id = std::string(moduleId)] { pl::modmenu::setModuleEnabled(id, false); });
        mSelf.getLogger().warn("AirJump blocked: {}.", session.reason);
        storeModuleEnabled(moduleId, false);
        return;
      }

      if (!AirJumpRuntime::instance().enable(configSnapshot().extraAirJumps)) {
        enqueueMenuAction([id = std::string(moduleId)] { pl::modmenu::setModuleEnabled(id, false); });
        mSelf.getLogger().warn("AirJump blocked: this exact game build or its tick hook is unsupported.");
        storeModuleEnabled(moduleId, false);
        return;
      }

      storeModuleEnabled(moduleId, true);
      enqueueMenuAction([this] {
        if (!registerAirJumpButton()) {
          AirJumpRuntime::instance().disable();
          storeModuleEnabled("movement.airjump", false);
          pl::modmenu::setModuleEnabled("movement.airjump", false);
          mSelf.getLogger().warn("AirJump stopped: the on-screen AIR button could not be registered.");
        }
      });
      mSelf.getLogger().info("AirJump enabled in verified local single-player. Tap AIR while airborne.");
      return;
    }

    if (enabled) {
      enqueueMenuAction([id = std::string(moduleId)] { pl::modmenu::setModuleEnabled(id, false); });
      const auto feature = std::find_if(kFeatures.begin(), kFeatures.end(),
          [moduleId](const FeatureSlot &candidate) { return candidate.id == moduleId; });
      const std::string_view label = feature == kFeatures.end() ? moduleId : feature->shortName;
      const auto session = SessionGuard::instance().check();
      mSelf.getLogger().warn("{} is not implemented and remains OFF. Session gate: {}.",
                             label, session.reason);
      storeModuleEnabled(moduleId, false);
      return;
    }
    if (moduleId == "movement.airjump") {
      AirJumpRuntime::instance().disable();
      enqueueMenuAction([] { pl::modmenu::unregisterButton("client.airjump.touch"); });
    }
    storeModuleEnabled(moduleId, false);
  }'''
s = replace_once(s, old_toggle, new_toggle, "feature toggle handler")

s = replace_once(
    s,
    '''    } else if (moduleId == "movement.airjump") {
      if (key == "extraJumps") config.extraAirJumps = std::clamp(parseInt(value, config.extraAirJumps), 1, 10);
      else return;
    } else if (moduleId == "movement.speed")''',
    '''    } else if (moduleId == "movement.airjump") {
      if (key == "extraJumps") config.extraAirJumps = std::clamp(parseInt(value, config.extraAirJumps), 1, 10);
      else return;
      AirJumpRuntime::instance().setExtraJumps(config.extraAirJumps);
    } else if (moduleId == "movement.speed")''',
    "AirJump config handler",
)

s = replace_once(
    s,
    '''  void unregisterAll() {
    pl::modmenu::unregisterButton(kMenuButtonId);''',
    '''  void unregisterAll() {
    AirJumpRuntime::instance().disable();
    SessionGuard::instance().shutdown();
    pl::modmenu::unregisterButton("client.airjump.touch");
    pl::modmenu::unregisterButton(kMenuButtonId);''',
    "unregisterAll method",
)

menu_stub = replace_once(
    menu_stub,
    '  ButtonBuilder& behavior(ButtonBehavior) { return *this; }\n',
    '  ButtonBuilder& behavior(ButtonBehavior) { return *this; }\n  ButtonBuilder& defaultVisible(bool) { return *this; }\n',
    "button stub behavior",
)
menu_stub = replace_once(
    menu_stub,
    'inline void unregisterButton(std::string_view) {}\n',
    'inline void setModuleEnabled(std::string_view, bool) {}\ninline void unregisterButton(std::string_view) {}\n',
    "module enabled stub",
)
if "namespace pl::log" not in mod_stub:
    mod_stub += "\nnamespace pl::log { using Logger = ll::mod::Logger; }\n"
stub_hook.parent.mkdir(parents=True, exist_ok=True)
stub_hook.write_text(r'''#pragma once
#include <cstddef>
namespace pl::memory {
using FuncPtr = void *;
enum class HookPriority : int { Highest = 0, High = 100, Normal = 200, Low = 300, Lowest = 400 };
class HookHandle {
public:
  HookHandle() = default;
  HookHandle(FuncPtr, FuncPtr, FuncPtr *, HookPriority = HookPriority::Normal) : mInstalled(true) {}
  HookHandle(const HookHandle &) = delete;
  HookHandle &operator=(const HookHandle &) = delete;
  HookHandle(HookHandle &&other) noexcept : mInstalled(other.mInstalled) { other.mInstalled = false; }
  HookHandle &operator=(HookHandle &&other) noexcept {
    if (this != &other) { mInstalled = other.mInstalled; other.mInstalled = false; }
    return *this;
  }
  bool installed() const noexcept { return mInstalled; }
  void reset() { mInstalled = false; }
private:
  bool mInstalled{};
};
}
''')
stub_vtable.parent.mkdir(parents=True, exist_ok=True)
stub_vtable.write_text(r'''#pragma once
#include <cstdint>
#include <cstddef>
#include <string_view>
namespace pl::memory {
inline std::uintptr_t resolveVtableFunction(std::string_view, std::size_t, std::string_view) { return 0; }
}
''')
stub_menu.write_text(menu_stub)

readme = readme.replace(
    'The listed gameplay entries are currently placeholders. No Bedrock 1.26.66 player/combat hooks or reliable single-player detector are installed, so toggling them only stores a preference.',
    'A fail-closed ClientInstance vtable guard blocks unknown, multiplayer and Realm sessions. AirJump has a touch-triggered backend gated to the exact 1.26.66.01 RC0 ARM64 build ID. Other gameplay catalogue entries remain unavailable until their own native backends are verified.'
)
status = status.replace(
    '- [ ] Offline-only session guard implemented: not yet; the current public Preloader API has no documented local-player/session detector.\n',
    '- [x] Added fail-closed ClientInstance vtable session gate (slots 31, 111, 112, 158, 159, 171 and 172); on-device verification still required.\n- [x] Added touch-triggered AirJump, gated to the verified 1.26.66.01 RC0 ARM64 build ID, Player::normalTick RVA and Actor state-vector layout.\n- [ ] AirJump tested in a live 1.26.66.01 RC0 world on the Redmi Note 14 4G: pending.\n- [ ] Other catalogue gameplay modules implemented: pending; combat/entity enumeration and ESP render backends are not yet present.\n'
)
source_path.write_text(s)
stub_menu.write_text(menu_stub)
stub_mod.write_text(mod_stub)
readme_path.write_text(readme)
status_path.write_text(status)
print("Single-player guard and build-pinned touch AirJump patch applied.")
