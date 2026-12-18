// parachute-keyboard: root daemon that types through Karabiner's DriverKit virtual HID keyboard.
// Skydive's composer only reads hardware-level keys (docs/DEVELOPMENT.md, Skydive facts), so parachute asks this helper to type.
//
//   parachute-keyboard --uid N [--socket PATH] [--key-delay-ms N]   daemon (root); serves only uid N on PATH (0600)
//   parachute-keyboard --map TEXT [--key-delay-ms N]   print the reports TEXT would send; no root
//   parachute-keyboard --map-key NAME           print the reports KEY NAME would send; no root
//   parachute-keyboard --keyboard-type-key       print our keyboard's com.apple.keyboardtype key; no root
//   parachute-keyboard --peer-requirement        print the peer code requirement; no root
//
// Peers: only /Applications/Parachute.app, notarized and Developer ID-signed by the team compiled in with
// -DPARACHUTE_TEAM_ID="\"TEAMID\"" (scripts/build_keyboard.sh --team), which every build must define; there is no
// uid-only mode. On top of that the socket is 0600 for uid N, and every connection's uid is checked.
// Protocol, one request line -> one reply line:
//   PING -> OK ready | ERR <reason>;  TYPE <printable ASCII, max 500> -> OK;  KEY return|backspace|paste -> OK
// Privacy: typed text is the user's voice command; it is never logged or echoed.
// Build: scripts/build_keyboard.sh --team ID. Install: Parachute.app's Setup menu (scripts/setup_keyboard.sh --binary).
#include <pqrs/karabiner/driverkit/virtual_hid_device_driver.hpp>
#include <pqrs/karabiner/driverkit/virtual_hid_device_service.hpp>
#include <pqrs/osx/autorelease_pool.hpp>
#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdarg>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <optional>
#include <string>
#include <thread>
#include <vector>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <Security/Security.h>
#include <bsm/libbsm.h>
#include <cerrno>
#include <climits>
#include <string_view>

#ifndef PARACHUTE_TEAM_ID  // also for test builds: no build may accept a peer on its uid alone
#error "build with -DPARACHUTE_TEAM_ID (scripts/build_keyboard.sh --team ID): the peer signature check is not optional"
#endif

namespace hr = pqrs::karabiner::driverkit::virtual_hid_device_driver::hid_report;
namespace vhid = pqrs::karabiner::driverkit::virtual_hid_device_service;
using pqrs::hid::usage::value_t;

constexpr size_t max_text = 500;
constexpr size_t max_line = 5 + max_text;  // "TYPE " + text, without '\n'; longer lines are refused untyped
static auto key_delay = std::chrono::milliseconds(12);  // after each report; the prototype proved 12 in Skydive
constexpr auto request_timeout = std::chrono::seconds(5);  // to receive one whole request line; typing not counted

struct key {
  value_t usage;
  bool shift;
  bool command = false;
};

// US ANSI layout: every printable ASCII char (0x20-0x7E) -> HID usage + left_shift.
static std::optional<key> key_for(unsigned char c) {
  using namespace pqrs::hid::usage::keyboard_or_keypad;
  if (c >= 'a' && c <= 'z') return key{value_t(type_safe::get(keyboard_a) + (c - 'a')), false};
  if (c >= 'A' && c <= 'Z') return key{value_t(type_safe::get(keyboard_a) + (c - 'A')), true};
  static const struct {
    char plain, shifted;
    value_t usage;
  } keys[] = {
      {'1', '!', keyboard_1}, {'2', '@', keyboard_2}, {'3', '#', keyboard_3}, {'4', '$', keyboard_4},
      {'5', '%', keyboard_5}, {'6', '^', keyboard_6}, {'7', '&', keyboard_7}, {'8', '*', keyboard_8},
      {'9', '(', keyboard_9}, {'0', ')', keyboard_0}, {'-', '_', keyboard_hyphen}, {'=', '+', keyboard_equal_sign},
      {'[', '{', keyboard_open_bracket}, {']', '}', keyboard_close_bracket}, {'\\', '|', keyboard_backslash},
      {';', ':', keyboard_semicolon}, {'\'', '"', keyboard_quote}, {'`', '~', keyboard_grave_accent_and_tilde},
      {',', '<', keyboard_comma}, {'.', '>', keyboard_period}, {'/', '?', keyboard_slash},
      {' ', '\0', keyboard_spacebar},
  };
  for (const auto& k : keys) {
    if (c == k.plain) return key{k.usage, false};
    if (c != '\0' && c == k.shifted) return key{k.usage, true};
  }
  return std::nullopt;
}

// Index of the first char key_for can't type, or npos.
static size_t first_unsupported(const std::string& text) {
  for (size_t i = 0; i < text.size(); ++i) {
    if (!key_for(static_cast<unsigned char>(text[i]))) return i;
  }
  return std::string::npos;
}

static std::string hex(unsigned char c) {
  char b[3];
  std::snprintf(b, sizeof b, "%02x", c);
  return b;
}

// The one definition of our virtual keyboard. Setup derives the com.apple.keyboardtype key from it as well.
static vhid::virtual_hid_keyboard_parameters keyboard_parameters() {
  vhid::virtual_hid_keyboard_parameters p;
  p.set_country_code(pqrs::hid::country_code::us);
  return p;
}

// ProductID-VendorID-CountryCode: macOS looks the keyboard up by this key, and opens Keyboard Setup Assistant if it's missing.
static int keyboard_type_key_mode() {
  auto p = keyboard_parameters();
  std::printf("%llu-%llu-%llu\n", (unsigned long long)type_safe::get(p.get_product_id()),
              (unsigned long long)type_safe::get(p.get_vendor_id()), (unsigned long long)type_safe::get(p.get_country_code()));
  return 0;
}

// Rollover: one report per key. {B} right after {A} releases A and presses B, and shift rides in each report, so a
// shift change is atomic too. An empty report (nullopt: all keys up) goes only between two presses of the same usage
// ("ll", "1!"), which would otherwise read as one held key, and after the last key.
static std::vector<std::optional<key>> reports(const std::vector<key>& keys) {
  std::vector<std::optional<key>> out;
  for (size_t i = 0; i < keys.size(); ++i) {
    if (i > 0 && keys[i].usage == keys[i - 1].usage) out.push_back(std::nullopt);
    out.push_back(keys[i]);
  }
  if (!keys.empty()) out.push_back(std::nullopt);
  return out;
}

static std::vector<key> keys_for(const std::string& text) {  // text must have passed first_unsupported()
  std::vector<key> keys;
  for (unsigned char c : text) keys.push_back(*key_for(c));
  return keys;
}

// The whitelist of KEY names: the socket never sends any other key or modifier combination.
static std::optional<key> named_key(const std::string& name) {
  using namespace pqrs::hid::usage::keyboard_or_keypad;
  if (name == "return") return key{keyboard_return_or_enter, false};
  if (name == "backspace") return key{keyboard_delete_or_backspace, false};
  if (name == "paste") return key{keyboard_v, false, true};  // Command-V
  return std::nullopt;
}

// --map output: "key <label> <usage> <shift>[ cmd]" per key report, "release" for the empty report (no keys, no modifiers).
static void print_report(const std::optional<key>& r, const std::string& label) {
  if (r) {
    std::printf("key %s 0x%02x %d%s\n", label.c_str(), unsigned(type_safe::get(r->usage)), r->shift, r->command ? " cmd" : "");
  } else {
    std::printf("release\n");
  }
}

static int map_mode(const std::string& text) {
  if (auto i = first_unsupported(text); i != std::string::npos) {
    std::printf("ERR unsupported_char %s\n", hex(text[i]).c_str());
    return 2;
  }
  std::printf("key_delay_ms %lld\n", (long long)key_delay.count());
  size_t i = 0;
  for (const auto& r : reports(keys_for(text))) print_report(r, r ? hex(text[i++]) : "");
  return 0;
}

static int map_key_mode(const std::string& name) {
  auto k = named_key(name);
  if (!k) {
    std::printf("ERR bad_request\n");
    return 2;
  }
  std::printf("key_delay_ms %lld\n", (long long)key_delay.count());
  for (const auto& r : reports({*k})) print_report(r, name);
  return 0;
}

// ---- daemon ----

static volatile sig_atomic_t stop_requested = 0;
static std::unique_ptr<vhid::client> client;

// -1 unknown, 0 false, 1 true. Written on the dispatcher thread, read on the main thread.
static std::atomic<int> daemon_connected{-1}, driver_activated{-1}, driver_connected{-1},
    version_mismatched{-1}, keyboard_ready{-1};
// True once this connection to Karabiner's daemon has asked for our keyboard; only .closed clears it.
static std::atomic<bool> keyboard_requested{false};

static void note(const char* fmt, ...) __attribute__((format(printf, 1, 2)));
static void note(const char* fmt, ...) {
  va_list ap;
  va_start(ap, fmt);
  std::vfprintf(stderr, fmt, ap);
  va_end(ap);
  std::fputc('\n', stderr);
}

static void set_state(std::atomic<int>& state, bool value, const char* name) {
  if (state.exchange(value) != int(value)) note("%s %d", name, int(value));
}

static void initialize_keyboard() { client->async_virtual_hid_keyboard_initialize(keyboard_parameters()); }

// "" if keys can be typed now, else the ERR reason.
static std::string not_ready_reason() {
  if (daemon_connected != 1) return "daemon_not_connected";
  if (version_mismatched == 1) return "driver_version_mismatched";
  if (driver_activated == 0) return "driver_not_activated";
  if (driver_connected == 0) return "driver_not_connected";
  if (keyboard_ready != 1) return "not_ready";
  return "";
}

static void post(const std::optional<key>& k) {
  hr::keyboard_input report;
  if (k && k->shift) report.modifiers.insert(hr::modifier::left_shift);
  if (k && k->command) report.modifiers.insert(hr::modifier::left_command);
  if (k) report.keys.insert(type_safe::get(k->usage));
  client->async_post_report(report);
}

static void release_all() { post(std::nullopt); }

// Releases every key and modifier (an empty report) when it goes out of scope, so no exit path leaves a key or
// Command down (a stuck Command would turn the user's typing into shortcuts).
struct release_guard {
  ~release_guard() { release_all(); }
};

static std::string handle(const std::string& line) {
  if (line == "PING") {
    auto reason = not_ready_reason();
    return reason.empty() ? "OK ready" : "ERR " + reason;
  }
  std::vector<key> keys;
  if (line.rfind("TYPE ", 0) == 0) {
    auto text = line.substr(5);  // <= max_text: serve() refuses longer lines
    // Every char is checked before the first key goes down.
    if (auto i = first_unsupported(text); i != std::string::npos) return "ERR unsupported_char " + hex(text[i]);
    keys = keys_for(text);
  } else if (line.rfind("KEY ", 0) == 0) {
    auto k = named_key(line.substr(4));
    if (!k) return "ERR bad_request";
    keys = {*k};
  } else {
    return "ERR bad_request";
  }
  if (auto reason = not_ready_reason(); !reason.empty()) return "ERR " + reason;
  {
    release_guard guard;
    for (const auto& r : reports(keys)) {
      if (stop_requested) return "ERR stopping";
      if (auto reason = not_ready_reason(); !reason.empty()) return "ERR " + reason;  // stop at the first loss
      post(r);
      std::this_thread::sleep_for(key_delay);
    }
  }
  // Reports are dropped silently if the keyboard went away mid-request; don't claim success then.
  auto reason = not_ready_reason();
  return reason.empty() ? "OK" : "ERR " + reason;
}

// ---- the peer must be Parachute.app, notarized and Developer ID-signed by our team ----

consteval bool valid_team(std::string_view team) {
  if (team.size() != 10) return false;
  for (char c : team) {
    if (!((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9'))) return false;
  }
  return true;
}
static_assert(valid_team(PARACHUTE_TEAM_ID), "PARACHUTE_TEAM_ID must be a 10-character Apple team ID");

// Code requirement for a Developer ID build of `identifier` by `team`: Apple-anchored, our team's leaf certificate,
// issued by the Developer ID intermediate (certificate 1), and notarized (which implies the hardened runtime and no
// get-task-allow, so no injected code). setup_keyboard.sh builds the same text for the helper.
static std::string requirement_text(const std::string& identifier, const std::string& team) {
  return "anchor apple generic and identifier \"" + identifier + "\" and certificate leaf[subject.OU] = \"" + team +
         "\" and certificate 1[field.1.2.840.113635.100.6.2.6] and notarized";
}

// What the peer must be. Only test builds (PARACHUTE_TEST) can point these elsewhere.
static std::string peer_requirement = requirement_text("io.github.adamnaghs.parachute", PARACHUTE_TEAM_ID);
static std::string peer_app_path = "/Applications/Parachute.app";  // macOS App Management protects it
static SecRequirementRef peer_req = nullptr;                       // compiled once from peer_requirement
constexpr SecCSFlags static_check_flags = kSecCSCheckNestedCode | kSecCSStrictValidate;

template <class T>
struct cf {  // releases a CoreFoundation object at scope end
  T ref = nullptr;
  ~cf() {
    if (ref) CFRelease(ref);
  }
};

static bool compile_requirement() {
  cf<CFStringRef> text{CFStringCreateWithCString(nullptr, peer_requirement.c_str(), kCFStringEncodingUTF8)};
  return text.ref && SecRequirementCreateWithString(text.ref, kSecCSDefaultFlags, &peer_req) == errSecSuccess;
}

// Processes that passed the static check (b), keyed by pid + pidversion (which changes on exec and on pid reuse), so
// that costly check runs once per app process; (a) and (c) still run on every connection. Bounded; pruned on exit.
struct peer_pass {
  pid_t pid;
  int pidversion;
};
static std::vector<peer_pass> passed;
constexpr size_t max_passed = 4;

// The peer's code path, canonicalised (symlinks and ".." resolved): for an app's main executable, the .app bundle.
static std::string code_path(SecStaticCodeRef code) {
  cf<CFURLRef> url;
  char raw[PATH_MAX], real[PATH_MAX];
  if (SecCodeCopyPath(code, kSecCSDefaultFlags, &url.ref) != errSecSuccess ||
      !CFURLGetFileSystemRepresentation(url.ref, true, reinterpret_cast<UInt8*>(raw), sizeof raw) || !realpath(raw, real))
    return "";
  return real;
}

// "" if the connected peer is Parachute.app from our team, else the reason (logged only).
static std::string peer_rejection(int cfd) {
  audit_token_t token;
  socklen_t len = sizeof token;
  if (getsockopt(cfd, SOL_LOCAL, LOCAL_PEERTOKEN, &token, &len) != 0) return "no_audit_token";
  auto start = std::chrono::steady_clock::now();
  cf<CFDataRef> data{CFDataCreate(nullptr, reinterpret_cast<const UInt8*>(&token), sizeof token)};
  const void* keys[] = {kSecGuestAttributeAudit};
  const void* values[] = {data.ref};
  cf<CFDictionaryRef> attrs{CFDictionaryCreate(nullptr, keys, values, 1, &kCFTypeDictionaryKeyCallBacks,
                                               &kCFTypeDictionaryValueCallBacks)};
  cf<SecCodeRef> code;
  if (SecCodeCopyGuestWithAttributes(nullptr, attrs.ref, kSecCSDefaultFlags, &code.ref) != errSecSuccess) return "no_code";
  // (a) Every connection: the running process's signature is still valid and meets the requirement.
  if (SecCodeCheckValidity(code.ref, kSecCSDefaultFlags, peer_req) != errSecSuccess) return "dynamic_check_failed";
  // (c) It runs from the protected install location; compared exactly after canonicalising.
  if (code_path(code.ref) != peer_app_path) return "wrong_path";
  pid_t pid = audit_token_to_pid(token);
  int version = audit_token_to_pidversion(token);
  auto hit = std::find_if(passed.begin(), passed.end(), [&](const peer_pass& p) { return p.pid == pid; });
  if (hit != passed.end()) {
    if (hit->pidversion == version) return "";  // this process already passed (b)
    passed.erase(hit);                           // same pid, different process: its pass doesn't carry over
  }
  // (b) Once per process, as it is costly: the bundle on disk, sealed resources included: the app's .py files are resources, not code pages, so (a)
  // alone would pass a modified copy.
  cf<SecStaticCodeRef> static_code;
  if (SecCodeCopyStaticCode(code.ref, kSecCSDefaultFlags, &static_code.ref) != errSecSuccess ||
      SecStaticCodeCheckValidity(static_code.ref, static_check_flags, peer_req) != errSecSuccess)
    return "static_check_failed";
  if (passed.size() == max_passed) passed.erase(passed.begin());
  passed.push_back({pid, version});
  note("peer check passed in %lld ms", (long long)std::chrono::duration_cast<std::chrono::milliseconds>(
                                           std::chrono::steady_clock::now() - start).count());
  return "";
}

static void prune_passes() {
  std::erase_if(passed, [](const peer_pass& p) { return kill(p.pid, 0) != 0 && errno == ESRCH; });
}

static int peer_requirement_mode() {
  std::printf("%s\n", peer_requirement.c_str());
  return compile_requirement() ? 0 : 1;
}

// Waits for the listening socket to be readable; false on stop request. Signals interrupt poll(), the timeout bounds the race.
static bool wait_readable(int fd) {
  while (!stop_requested) {
    pollfd p{fd, POLLIN, 0};
    if (poll(&p, 1, 1000) > 0) return true;
  }
  return false;
}

static void serve(int cfd) {
  timeval send_timeout{2, 0};  // a client that never reads its reply can't block the daemon
  setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof send_timeout);
  std::string buf;
  char chunk[1024];
  // A stalled or trickling client gets request_timeout per line in total, then is closed with nothing typed.
  auto deadline = std::chrono::steady_clock::now() + request_timeout;
  for (;;) {
    auto left = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - std::chrono::steady_clock::now());
    pollfd p{cfd, POLLIN, 0};
    if (stop_requested || left.count() <= 0 || poll(&p, 1, int(left.count())) <= 0) return;
    ssize_t n = read(cfd, chunk, sizeof chunk);
    if (n <= 0) return;  // EOF or error: a partial line is dropped, nothing typed
    buf.append(chunk, size_t(n));
    size_t nl;
    while ((nl = buf.find('\n')) <= max_line) {  // npos > max_line
      auto reply = handle(buf.substr(0, nl)) + "\n";
      buf.erase(0, nl + 1);
      if (write(cfd, reply.data(), reply.size()) != ssize_t(reply.size())) return;
      deadline = std::chrono::steady_clock::now() + request_timeout;
    }
    if (buf.size() > max_line) {
      note("request line too long; closing");
      const char err[] = "ERR line_too_long\n";
      (void)!write(cfd, err, sizeof err - 1);
      return;
    }
  }
}

// The socket's directory must be root-owned and not group/world-writable, and any existing entry must be a socket,
// so --socket can't make root unlink, chown or chmod something it shouldn't.
static bool socket_path_safe(const std::string& path) {
  auto slash = path.rfind('/');
  std::string parent = slash == std::string::npos ? "." : slash == 0 ? "/" : path.substr(0, slash);
  struct stat st;
  // Group write is allowed only for wheel (0) and daemon (1), whose only member is root: /var/run is root:daemon 0775.
  if (lstat(parent.c_str(), &st) != 0 || !S_ISDIR(st.st_mode) || st.st_uid != 0 || (st.st_mode & S_IWOTH) ||
      ((st.st_mode & S_IWGRP) && st.st_gid > 1)) {
    note("refusing socket dir %s: must be a root-owned directory, not world- or user-group-writable", parent.c_str());
    return false;
  }
  if (lstat(path.c_str(), &st) == 0 && !S_ISSOCK(st.st_mode)) {
    note("refusing %s: exists and is not a socket (symlink or file)", path.c_str());
    return false;
  }
  return true;
}

static int listen_on(const char* path, uid_t uid) {
  sockaddr_un addr{};
  addr.sun_family = AF_UNIX;
  if (std::strlen(path) >= sizeof addr.sun_path) {
    note("socket path too long");
    return -1;
  }
  std::strcpy(addr.sun_path, path);
  int fd = socket(AF_UNIX, SOCK_STREAM, 0);
  if (fd < 0) return -1;
  unlink(path);              // stale socket from a previous run
  mode_t old = umask(0177);  // socket file is 0600 from the moment it exists
  int rc = bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof addr);
  umask(old);
  if (rc != 0 || chown(path, uid, gid_t(-1)) != 0 || chmod(path, 0600) != 0 || listen(fd, 4) != 0) {
    note("socket %s: %s", path, std::strerror(errno));
    close(fd);
    return -1;
  }
  return fd;
}

// Serves one connection at a time until a stop signal. Each peer must have our uid and be Parachute.app from our
// team; a refused peer gets one ERR line and is closed.
static void accept_loop(int lfd, uid_t uid) {
  while (wait_readable(lfd)) {
    int cfd = accept(lfd, nullptr, nullptr);
    if (cfd < 0) continue;
    uid_t euid = uid_t(-1);
    gid_t egid;
    if (getpeereid(cfd, &euid, &egid) != 0 || euid != uid) {
      note("rejected peer uid %u", unsigned(euid));
    } else if (auto reason = peer_rejection(cfd); !reason.empty()) {
      note("rejected peer: %s", reason.c_str());
      const char err[] = "ERR peer_not_parachute\n";
      (void)!write(cfd, err, sizeof err - 1);
    } else {
      serve(cfd);  // the only call: reached only after both the uid and the signature check
    }
    close(cfd);
    prune_passes();
  }
}

static void install_signal_handlers() {
  struct sigaction sa{};
  sa.sa_handler = [](int) { stop_requested = 1; };  // no SA_RESTART: interrupts poll()
  sigaction(SIGTERM, &sa, nullptr);
  sigaction(SIGINT, &sa, nullptr);
  signal(SIGPIPE, SIG_IGN);
}

static int daemon_mode(const char* path, uid_t uid) {
  if (geteuid() != 0) {
    note("must run as root (Karabiner's daemon socket is root-only)");
    return 2;
  }
  if (!socket_path_safe(path)) return 2;
  if (!compile_requirement()) {
    note("peer requirement does not compile");
    return 2;
  }
  int lfd = listen_on(path, uid);
  if (lfd < 0) return 1;

  pqrs::dispatcher::extra::initialize_shared_dispatcher(pqrs::osx::autorelease_pool::execute_with_autorelease_pool);
  client = std::make_unique<vhid::client>();
  auto conn = client->connect({
      .warning_reported = [](const std::string& m) { note("warning %s", m.c_str()); },
      .connected = [] {
        set_state(daemon_connected, true, "daemon_connected");
        // The only keyboard creation: once per connection to Karabiner's daemon (again only after .closed, i.e.
        // that daemon restarted and took the keyboard with it). Each new device can pop Keyboard Setup Assistant.
        if (!keyboard_requested.exchange(true)) initialize_keyboard();
      },
      .connect_failed = [](auto&&) { set_state(daemon_connected, false, "daemon_connected"); },
      .closed = [] {
        set_state(daemon_connected, false, "daemon_connected");
        set_state(keyboard_ready, false, "virtual_hid_keyboard_ready");
        driver_activated = driver_connected = version_mismatched = -1;
        keyboard_requested = false;
      },
      .error_occurred = [](const auto& e) { note("error %s", e.message().c_str()); },
      // A driver problem drops readiness until the daemon itself reports the keyboard ready again.
      .driver_activated = [](bool v) {
        set_state(driver_activated, v, "driver_activated");
        if (!v) set_state(keyboard_ready, false, "virtual_hid_keyboard_ready");
      },
      .driver_connected = [](bool v) {
        set_state(driver_connected, v, "driver_connected");
        if (!v) set_state(keyboard_ready, false, "virtual_hid_keyboard_ready");
      },
      .driver_version_mismatched = [](bool v) {
        set_state(version_mismatched, v, "driver_version_mismatched");
        if (v) set_state(keyboard_ready, false, "virtual_hid_keyboard_ready");
      },
      .virtual_hid_keyboard_ready = [](bool v) { set_state(keyboard_ready, v, "virtual_hid_keyboard_ready"); },
  });
  client->async_start();
  note("listening on %s for uid %u", path, unsigned(uid));
  accept_loop(lfd, uid);

  note("stopping");
  release_all();
  std::this_thread::sleep_for(std::chrono::milliseconds(150));  // let the dispatcher deliver the release
  close(lfd);
  unlink(path);
  conn.reset();
  client = nullptr;
  pqrs::dispatcher::extra::terminate_shared_dispatcher();
  return 0;
}

int main(int argc, char** argv) {
  if (argc == 2 && std::string(argv[1]) == "--keyboard-type-key") return keyboard_type_key_mode();
  if (argc == 2 && std::string(argv[1]) == "--peer-requirement") return peer_requirement_mode();
#ifdef PARACHUTE_TEST
  // Test-only switches, compiled only with -DPARACHUTE_TEST (scripts/test_keyboard.sh); build_keyboard.sh never sets
  // it and refuses to ship a binary containing them. --test-serve listens as the current user on a temp socket, with
  // no root, socket-dir check or Karabiner (requests answer ERR daemon_not_connected), and may replace the peer
  // requirement and app path (the signature check itself always runs). --test-static times the static check.
  std::string test_mode = argc > 1 ? argv[1] : "";
  if (test_mode == "--test-serve" && (argc == 3 || argc == 5)) {
    if (argc == 5) {
      peer_requirement = argv[3];
      peer_app_path = argv[4];
    }
    if (!compile_requirement()) return 2;
    install_signal_handlers();
    int lfd = listen_on(argv[2], getuid());
    if (lfd < 0) return 1;
    accept_loop(lfd, getuid());
    close(lfd);
    unlink(argv[2]);
    return 0;
  }
  if (test_mode == "--test-static" && argc == 4) {
    cf<CFURLRef> url{CFURLCreateFromFileSystemRepresentation(nullptr, reinterpret_cast<const UInt8*>(argv[2]),
                                                             CFIndex(std::strlen(argv[2])), true)};
    cf<SecStaticCodeRef> code;
    peer_requirement = argv[3];
    if (SecStaticCodeCreateWithPath(url.ref, kSecCSDefaultFlags, &code.ref) != errSecSuccess || !compile_requirement())
      return 2;
    auto start = std::chrono::steady_clock::now();
    OSStatus status = SecStaticCodeCheckValidity(code.ref, static_check_flags, peer_req);
    auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - start).count();
    std::printf("static_check %s %lld ms (OSStatus %d)\n", status == errSecSuccess ? "pass" : "fail", (long long)ms,
                int(status));
    return status == errSecSuccess ? 0 : 1;
  }
#endif
  std::optional<std::string> map_text, map_key;
  const char* path = "/var/run/parachute-keyboard.sock";
  std::optional<uid_t> uid;
  bool ok = argc % 2 == 1;
  for (int i = 1; ok && i + 1 < argc; i += 2) {
    std::string flag = argv[i];
    const char* value = argv[i + 1];
    if (flag == "--map") {
      map_text = value;
    } else if (flag == "--map-key") {
      map_key = value;
    } else if (flag == "--socket") {
      path = value;
    } else if (flag == "--key-delay-ms") {
      char* end;
      unsigned long v = std::strtoul(value, &end, 10);
      ok = std::isdigit((unsigned char)*value) && !*end;  // digits only (strtoul would also take a sign or spaces)
      // 1-20: even all-repeated text (two reports per char) then fits keyboard.py's 40 ms/char reply timeout.
      key_delay = std::chrono::milliseconds(std::clamp(v, 1UL, 20UL));
    } else if (flag == "--uid") {
      char* end;
      unsigned long v = std::strtoul(value, &end, 10);
      ok = *value && !*end && v < 0xffffffffUL;
      uid = uid_t(v);
    } else {
      ok = false;
    }
  }
  if (ok && map_text) return map_mode(*map_text);
  if (ok && map_key) return map_key_mode(*map_key);
  if (!ok || !uid) {
    std::fprintf(stderr,
                 "usage: parachute-keyboard --uid N [--socket PATH] [--key-delay-ms 1-20] | --map TEXT [--key-delay-ms 1-20]"
                 " | --map-key NAME | --keyboard-type-key\n");
    return 2;
  }
  if (*uid == 0) {
    std::fprintf(stderr, "refusing --uid 0: the helper serves one ordinary user account, never root\n");
    return 2;
  }
  install_signal_handlers();
  return daemon_mode(path, *uid);
}
