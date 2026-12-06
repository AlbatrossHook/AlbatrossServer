# AlbatrossServer

[中文](README_CN.md) · Version **4.9.0**

AlbatrossServer is a root-based Android instrumentation framework. It injects an agent into
application processes (and optionally `system_server`), exposes a line-based RPC service inside
each process, and lets a Python program on the host drive the whole workflow: attach or spawn
injection, Java/native hooking, tracing, in-process C modules, memory watching, plugin
management, and device automation.

> **Disclaimer**: use this project only on devices and applications you own or are explicitly
> authorized to test. Unauthorized use is prohibited.

---

## 1. What you can do (capability map)

| Area | Python entry points | What it does |
|---|---|---|
| Device / ADB | `albatross.get_device()`, `get_device_ids()`, `get_usb_devices()`, `get_health_snapshot()` | select a USB or wireless device, inspect connection health |
| Root service | `device.client` | pushes `albatross_server` + `libalbatross_base.so`, starts the root daemon, creates the adb forward |
| App control | `device.start_app()`, `stop_app()`, `install_if_not_exist()`, `uninstall_package()`, `silence_install()`, `get_user_packages()`, `get_package_uid()` | normal device/app automation |
| Attach injection | `device.attach()`, `attach_with_plugins()`, `attach_with_plugin_ids()` | inject into an already-running Java process |
| Spawn injection | `device.launch_fast()`, `launch_with_plugins()`, legacy `launch()` | start the target with the plugin already registered |
| Launch filtering | `device.attach(processes=..., component_types=...)`, `device.launch_fast(processes=..., component_types=...)`, `client.set_intercept_filter()` | after a uid match, narrow injection by package / process name (globs, `!` exclusions) / component type (the process creation reason); a miss means no broadcast at all |
| Plugin management | `device.register_plugin()`, `reload_plugin()`, `remove_plugin()`, `add_plugin_rule()`, `client.clear_plugins()` | push / register / update / remove plugins |
| Namespaces | `albatross namespace show|set|random|reset|map|cache`, `inject --namespace/--random-namespace/--namespace-seed` | rename the framework package per release or per injection; class names stay consistent with the shipped payload |
| Java instruction hook | `app.hook_method()`, `unhook_method()`, `hook_class()`, `unhook_class()`, `find_method()` | hook a dex-PC window or a whole class |
| Signature-free dynamic hook | `app.dyn_hook_method()`, `dyn_hook_method_return()`, `dyn_unhook_method()`, `dyn_hook_class()`, `dyn_unhook_class()` | trampoline hook by class/method/arg-count, no caller patch |
| Hook hit records | `app.hook_events_enable()`, `hook_events_status()`, `hook_events_pull()`, `hook_events()`, `hook_events_clear()` | pull structured hit records from an in-process ring buffer |
| Java method trace | `app.trace_call()`, `trace_return()`, `trace_keyword()`, `trace_string()`, `stop_trace()`, `set_trace_timeout()`, `set_trace_max_events()`, `trace_status()`, `trace_java_method()`, `untrace_java_method()`, `java_method_trace_status()` | method-level execution trace via OceanTracker |
| Native trace | `app.trace_native_function()`, `stop_native_trace()`, `native_trace_status()`, `native_trace_dump()` | call/ret/exec/block trace with registers and memory bytes |
| Native inspection | `app.get_modules()`, `app.get_functions()`, `app.watch_func()`, `app.watch_library_load()`, `app.dump_native_method()` | module/function discovery and library-load notifications |
| CModule | `app.cmodule_run/compile/call/call_v/get_symbol/free/run_isolated/...` | compile and run C inside the target process with tcc (bundles `jni.h`, supports C-side Java hooking via `AlbJavaHook*` and calling Java via `AlbJavaCall*`) |
| CModule pre-flight checks | `albatross cmodule lint <file|-> --arch`, `albatross cmodule compile <file|-> -s SERIAL`, `client.cmodule_compile_check()` | host-side clang lint (offline, virtual headers bundled) and root-server fork compile via tcc (no app injection) before deploying a script |
| JVM in a native process | `client.load_jvm()` (both root and injected clients) | create a JVM in a process that has none, then load dex/plugins |
| system_server | `device.system_server_client`, `device.load_system_plugin()`, `client.set_system_server_agent()` | rule/interception management and system plugins |
| Anti-detection / hiding | `AlbatrossInitFlags.FLAG_ANTI_DETECTION`, `InjectFlag.MEMFD`, `InjectFlag.WXORX`, `client.support_extend_kpm()`, `client.hide_path()`, `client.redirect_path()` | reduce injection traces; optional KPM support |
| Memory read/write watch | `client.rwbp_watch_add/del/drain/drain2`, `parse_rwbp_watch_drain()` | kernel-assisted watchpoints (requires the rwbp module) |
| Logging | `app.se_logger()`, `app.flush_log()`, `app.redirect_app_log()`, `app.init_native_log()` | file/logcat logging control |
| Custom RPC | `@rpc_api`, `@broadcast_api`, `RpcClient.create_subscriber()`, `register_broadcast_handler()` | expose your own methods/broadcasts from a plugin |

Everything above is implemented in this repository's `albatross-python` and `albatross-java`
trees; the root service and native library are shipped in `resource/jniLibs/`.

---

## 2. Requirements

### Device

- **Root** (Magisk, APatch or KernelSU). `su -c id` must return `uid=0`.
- **Android 8.0 (API 26) or newer** (API < 26 is rejected cleanly at runtime). Verified across
  **Android 8.0–17 (API 26–37, including 16 KB page-size devices)**. Expect ROM-specific differences
  in `system_server` internals.
- ABIs: `arm64-v8a`, `armeabi-v7a`, `x86_64`, `x86`.
- **LSPosed must not be present in the target process.** Disable it before a `launch`/`launch_fast`
  start, and make sure it was not injected before an `attach`; check
  `client.is_lsposed_injected()` first.
- SELinux: the framework patches the policy at runtime (`client.patch_selinux()`); if patching
  fails the client falls back to permissive mode. Do not disable SELinux globally.

### Host

- **Python 3.10+** — the package uses `str | None` (PEP 604) in runtime annotations.
- Install the wheel (3.1); for a source checkout run
  `pip install -r albatross-python/requirements.txt` (`toml`, `watchdog`).
- `adb` in `PATH`, or set `adb_path` in the config.
- Linux is the tested host. Windows code paths exist but are not regularly tested.

---

## 3. Quick start

### 3.1 Install the Python client

The distribution is named `albatross-server`; the installed command is `albatross` and the import package is `albatross`.

**From a wheel (recommended).** Build a self-contained wheel; it bundles the Android payload
(`albatross_server` + `libalbatross_base.so` for all four ABIs, both agent dex files and the demo
plugin):

```bash
python3 script/build_wheel.py
python3 -m pip install dist/albatross_server-4.9.0-py3-none-any.whl
albatross doctor
```

`script/build_wheel.py` validates the payload, runs the offline tests, verifies the wheel
contents/metadata and installs it into a throw-away venv before printing the final path.
Before staging it also asserts payload consistency: `albatross.jar` must contain every AAR
class, and every native method declared by the AARs must exist in each bundled
`libalbatross_base.so` (`--skip-payload-check` bypasses this).
Useful options:

```bash
python3 script/build_wheel.py --resource resource_v4.0_20261020.zip  # bundle a release archive
python3 script/build_wheel.py --slim          # client only; payload via ALBATROSS_RESOURCE_DIR
python3 script/build_wheel.py --no-tests --keep-stage
```

The offline suite is plain `unittest`: `python3 -m unittest discover -s tests -t .` (no device or
network required).

**From a source checkout.** `pip install .` also bundles `resource/` when that directory contains
the payload. Alternatively install the requirements and point `PYTHONPATH` at the source tree as
shown in 3.3.

The installed command provides:

```bash
albatross build-info                   # server/albatross/android commits behind this wheel
albatross doctor                       # payload, config, adb and device check
albatross resources [--json]           # resolved resource directory + validation
albatross unpack-resources ./resource  # copy the bundled payload out
albatross inject <package> --plugin ./myplugin --mode attach  # source dir: build + detect + cache
albatross build-plugin <sources> -o Plugin.dex   # also writes Plugin.dex.json
albatross inject <package> --plugin Plugin.dex --mode attach|launch   # class from Plugin.dex.json
albatross inject <package> --plugin Plugin.dex --plugin-class <class> --mode attach|launch  # explicit
albatross inject <package>             # inject only the app_agent, then open the RPC console
```

`--json` and the `<output>.json` sidecar are UTF-8 (`ensure_ascii=False`): Chinese source paths
and manifest fields such as `plugin_name`/`description` stay readable instead of `\uXXXX`.

Compile a Java plugin and inject it into an app:

```bash
# compile the demo plugin (or any .java file / source directory) to a bare dex
albatross build-plugin albatross-java/plugin_demo/src/main/java -o DemoPlugin.dex

# attach to the running processes, or register a rule and cold-start through system_server
# (the entry class is read from DemoPlugin.dex.json; pass --plugin-class to override)
albatross inject qing.albatross --plugin DemoPlugin.dex --mode attach
albatross inject qing.albatross --plugin DemoPlugin.dex --mode launch
albatross inject qing.albatross --plugin DemoPlugin.dex \
  --plugin-class qing.albatross.plugin.app.DemoPlugin --mode attach   # explicit override
```

`--plugin` also accepts a Java source file or directory. The CLI compiles it with javac+d8,
detects the `AlbatrossPlugin` entry class (classes, then `AndroidManifest.xml`), caches the dex by
content fingerprint under `~/.cache/albatross/plugin-dex`, and injects it in one step:

```bash
albatross inject qing.albatross --plugin ./myplugin --mode attach
albatross inject qing.albatross --plugin ./myplugin --plugin-class demo.MyPlugin
albatross inject qing.albatross --plugin ./myplugin --rebuild   # ignore the cache
albatross inject qing.albatross --plugin ./myplugin --dry-run --json
```

`--plugin-class` only selects the entry class; it does not invalidate the cached dex. The cache
keeps the newest 5 fingerprints per source (`ALBATROSS_PLUGIN_CACHE_KEEP`) and prunes older,
unused ones (`ALBATROSS_PLUGIN_CACHE_MIN_AGE`, default 1h).

`build-plugin` uses the same content-addressed cache by default (no flag needed; an unchanged
source is a cache hit in about 0.1s); `--no-cache` forces a compile and `--rebuild` rebuilds once.
`-o out.dex` copies the dex (and sidecar) out of the cache; without `-o` it still lands next to the
source. `--no-metadata`, `--require-plugin-class` and the toolchain flags (`--android-sdk`,
`--javac`, `--d8`, ...) apply to cached/source builds too.

A plugin that lives in a Gradle project does not need `--classpath` for in-project dependencies:
`build-plugin` reads the module's `build.gradle(.kts)` and the nearest `settings.gradle(.kts)`, then
compiles `implementation` / `api` / `runtimeOnly` `project(":x")` dependencies (recursively) into the
dex and keeps `compileOnly` ones on the javac classpath only. Use `--no-gradle-deps` to disable this,
and `--gradle-settings PATH` when the build root is not above the plugin module.

Source builds are Java-only: external Maven coordinates (`"g:a:v"`), `res/` (aapt2), Kotlin and
AIDL are not resolved; pass those jars with `--classpath`, or build with Gradle /
`script/build_plugin_dex.py` first and inject the resulting dex.

Wheels embed `albatross/_build_info.json` with the server, AlbatrossAndroid and (when the
resource carries it) native Albatross commits plus payload SHA-256 values. Inspect it with
`albatross build-info [--json]` or `albatross doctor --json` (`.provenance`). Release builds can
use `script/build_wheel.py --require-provenance --require-clean`; `--vcs-version` adds a PEP 440
local version for development wheels only (PyPI rejects local versions).

### Plugin repository (publish / install / inject by name)

A repository is a static directory (`index.json` + `plugins/<name>/<version>/*.zip`) that any
static host can serve. Publishing builds a deterministic bundle, installing verifies SHA-256 and
copies it under `~/.albatross/plugins`, and `inject --plugin <name>` resolves the installed dex:

```bash
albatross plugin publish ./myplugin --name my-plugin --version 1.0.0 --repo ./repo
albatross plugin publish --dex out/x.dex --apk out/x.apk --name x --version 1.0.0 --repo ./repo
# index-only repository: keep index.json in git, host the zips on Releases/CDN
albatross plugin publish ./myplugin --name my-plugin --version 1.0.0 --repo ./repo \
  --bundle-url https://github.com/u/r/releases/download/v1.0.0/my-plugin-1.0.0.zip \
  --bundle-out dist/my-plugin-1.0.0.zip
albatross repo add official https://example.com/albatross-plugins/index.json
albatross plugin list --available
albatross plugin install my-plugin          # or my-plugin@1.0.0
albatross plugin info my-plugin
albatross inject <package> --plugin my-plugin
```

A single plugin can also be installed without a repository: `plugin install` accepts a bundle
`.zip` URL, any HTTP URL (content is detected), a local directory with `plugin.json`, a `.zip`
archive, or a GitHub/GitLab repository URL. Git URLs use the HTTPS source archive (no `git`
binary), with `#ref` / `--ref` / `--path` for tags, branches and monorepos.

A Java source tree (a plugin module) or a bare `.dex`/`.apk` installs directly as well: the source
tree is compiled with the `build-plugin` pipeline (Gradle `project(...)` dependencies included,
cached dex reused) and the entry class comes from the build or the `.dex.json` sidecar. The name
defaults to the directory/file name and the version to the module's `versionName` (or top-level
`version`), then `1.0.0`; `--name` / `--version` override both. `description` / `author` / `support`
come from the plugin's `AndroidManifest.xml` (`plugin_description` / `plugin_author` /
`plugin_support`), and `--description` / `--author` / `--support` override them:

```bash
albatross plugin install ./myplugin/src --name my-plugin --version 1.0.0
albatross plugin install ./out/my-plugin.dex
albatross inject <package> --plugin my-plugin
```

`bundle.url` in `index.json` may also be an absolute `http`/`https`/`file` URL, so a repository
kept in git only needs to carry `index.json`; installs still verify the SHA-256 and size.

`plugin install` accepts a name (`name[@version]`), a bundle `.zip` or a direct URL. Multiple
repositories are merged by priority (`--repo NAME` disambiguates conflicting bundles); indexes are
cached under `~/.cache/albatross/plugin-repos` with automatic offline fallback. The same repository
is consumed by AlbatrossManager (repository page + `SET_PLUGIN_REPO` / `PLUGIN_REPO_LIST` /
`INSTALL_PLUGIN_FROM_REPO` broadcasts): APK bundles use the normal package install path, dex-only
bundles are registered as `repo:<name>` (hook-only, no plugin config UI).

Plugin options are optional: without `--plugin` the CLI injects only the app_agent (the built-in
AppApi RPC surface), which is the fast path for debugging without writing a plugin. When stdin is
a terminal it then opens an interactive RPC console (force it with `-i`, disable with
`--no-interactive`; `-c/--command` runs commands and exits):

```bash
albatross inject qing.albatross -s <serial>          # attach + console
albatross inject qing.albatross --mode launch        # cold start + console
albatross inject qing.albatross -c 'rpc getuid' -c 'methods'
albatross rpc qing.albatross -s <serial>             # connect without re-injecting
albatross rpc qing.albatross -s <serial> --inject-if-needed   # inject the agent first
albatross rpc qing.albatross -s <serial> --list-processes --json   # multi-process candidates
albatross rpc qing.albatross -s <serial> --process search --json -c 'rpc getuid'
albatross rpc qing.albatross -s <serial> --json -c 'ping'
albatross rpc qing.albatross -s <serial> --subscribe --json -c 'listen 10'
albatross rpc qing.albatross -s <serial> --transcript run.jsonl --events events.jsonl -c 'ping'
albatross rpc qing.albatross -s <serial> --lock --keep-forward -c 'ping'
printf 'ping\nrpc getuid\n' | albatross rpc qing.albatross -s <serial>
```

Console commands: `methods [--offset N] [--limit N] [--names-only] [pattern]` (names and
signatures), `describe <method>` (signature, types, method id, dynamic flag and usage), `ping`,
`refresh` (re-read the API table after a CModule/plugin registers RPC at runtime; unknown methods
also trigger one automatic refresh), `rpc [--raw] [--timeout S] [--args JSON] <method> [args...]`
(`call` is an alias), `subscribe [pattern]` / `unsubscribe` / `listen [SECONDS]` (broadcasts over
a second connection), `processes` (`pids` alias) and `connect <pid|#index|name>` (switch
processes), `reconnect` (re-discover/inject after a restart), `info`, `verbose on|off`, `quit`.
A blank line only reprints the prompt; `quit`/`exit`/Ctrl-D print
`detached from <target>:<pid>` plus a copy-paste `albatross rpc <target> --pid <pid> -s <serial>`
reconnect command (`--json` emits an `exit` event with `reattach` instead).

Multi-process selection: `attach` injects every Java process of the package while the console
connects to one. The main process (full name or comm equals the package) is preferred; a single
process is used directly; anything else is an `ambiguous_process` error (exit code 2) listing
`--process` candidates unless `--first` is given. `--process` accepts pid, `#index` (1-based), full
name, the suffix after `:` (`search` matches `pkg:search` before package substrings) or a unique
substring; `inject --mode attach --process ...` injects only that pid. Full names are read from
`/proc/<pid>/cmdline` because `uid_processes` comm is truncated to 15 characters.

After a mid-call socket close the console reconnects and retries **read-only** methods once
(`get_*`/`is_*`/`list_*`/`dump_*`/`*_status`/`ping`); mutating calls need `--retry-unsafe`
(they may already have run). In a terminal the prompt includes `target:pid`, tab completion is
enabled and history is stored in `~/.albatross/console_history` (`--no-history` disables it).
Arguments are converted using the server-reported signature: `42`/`0x10`, `true|false`, `1.5`,
plain strings, `'{"k":1}'` for JSON, `hex:0102ff` for bytes, a character for char;
`--args '[1, "text"]'` passes a JSON array directly.

`--json` emits JSON Lines (`connect`, `rpc`, `broadcast`, `reconnect`, `listen`, `error` events)
and keeps client logs and the interactive prompt on stderr, so stdout is line-parsable. Errors
carry `code` (`usage`/`no_process`/`not_injected`/`ambiguous_process`/`payload_capability`/
`device_busy`/...), `processes` candidates and `failures` for attach. Exit codes: 0 ok, 1 runtime
failure, 2 usage/process selection, 3 device busy, 4 no process/not injected, 6 device offline.
`-c/--command`, `--command-file FILE` (`-` = stdin) and piped stdin run batches; `--fail-fast`
stops at the first error; `--timing` appends the round-trip time; `--transcript FILE`
(`--transcript-append`, mode 0600) and `--events FILE` (JSONL broadcasts with timestamps) record
the session; `--keep-forward` keeps the adb forward for reuse; `--lock` acquires
`script/device_lock.sh` (`ALBATROSS_DEVICE_LOCK`). `--no-interactive` disables the prompt (for
`rpc` without commands it only reports the connection); `--connect-timeout` controls the wait for
the app RPC endpoint; `--activity` pins the activity used by agent-only `--mode launch`.

> Agent-only injection needs a payload built from current sources (`android_load_plugin`
> null-plugin handling plus an agent dex with the no-plugin path). The 4.0.0 and earlier
> prebuilt release assets predate it; the 4.1.0 resource rebuild includes both, so agent-only works
> with this release (plugin injection is unaffected either way).

`resource/jar/albatross.jar` bundles **all** plugin compileOnly dependencies (annotation, core,
server, ocean + agent_lib_common/app_agent_lib), so `build-plugin` only needs that one jar. Build
or refresh it after framework changes with:

```bash
cd albatross-java && ./gradlew albatrossJar      # writes ../resource/jar/albatross.jar
# or: python3 script/build_albatross_jar.py
```

Plugin Gradle projects use the same artifact:

```kotlin
compileOnly(files("path/to/resource/jar/albatross.jar"))
```

The jar is compile-only and is never packaged into the plugin dex. A wheel built from a resource
that contains `albatross.jar` ships only that jar: the four AARs stay as inputs for generating it
and are not bundled (they are only included for old resources without `albatross.jar`). Extra
dependencies go through `--classpath`; toolchain overrides are `--android-sdk`, `--javac`, `--d8`;
`--dry-run --json` prints the resolved commands. Older resource packages without
`albatross.jar` still fall back to the individual AARs plus `--framework-source` / `--classpath`.
`inject` supports `--pid`, `--restart`, `--plugin-lib`, `--plugin-params`, `--plugin-flags`,
`--skip-class-check` and `--dry-run` (validate + print the plan without touching a device).

### 3.2 Get the `resource` package

Skip this section when you installed a wheel above: the payload is already inside the package.
For a source checkout or a `--slim` wheel, the `resource/` directory in git is not a complete
runnable payload (it contains placeholders and possibly stale artifacts). Download the matching
release assets (or build them) and lay them out like this:

```text
resource/
├── jniLibs/
│   └── <abi>/
│       ├── albatross_server
│       └── libalbatross_base.so
├── agent/
│   ├── app_agent.dex
│   └── system_server.dex
├── jar/
│   ├── annotation-release.aar
│   ├── core-release.aar
│   ├── server-release.aar
│   └── ocean-release.aar
└── plugins/
    └── plugin_demo.apk
```

`device.client` pushes the server binary and library automatically the first time it runs.
The host-side library uses the AARs from `resource/jar` when building the Java modules.

### 3.3 Configure the client

Resolution order for the config file:

1. `ALBATROSS_CONFIG=/path/to/albatross_config.toml`
2. `albatross-python/albatross/albatross_config_local.toml`
3. `~/.albatross/albatross_config.toml` (created on first use)

`resource_dir` resolution order: the `resource_dir` config key → `ALBATROSS_RESOURCE_DIR` →
bundled payload inside the installed wheel → `<repo>/resource` (source checkout). The first
existing directory wins; a configured path that does not exist is ignored with a warning.

```bash
pip install -r albatross-python/requirements.txt
export PYTHONPATH="$PWD/albatross-python:$PWD"
export ALBATROSS_RESOURCE_DIR="$PWD/resource"

python3 - <<'PY'
import albatross
print("albatross", albatross.__version__)
device = albatross.get_device()          # first online device
print(device.serial_no, device.cpu_abi, device.sdk_version, device.is_root)
PY
```

Minimal config file (keep the trailing slash on `resource_dir`; the client concatenates paths):

```toml
resource_dir = "/absolute/path/to/resource/"
# adb_path = "/absolute/path/to/adb"
# server_port = 19088
```

`get_device(Serial)` accepts a USB serial or a wireless endpoint such as `192.168.1.10:5555`.

### 3.4 First injection

```python
import time
import albatross
from albatross.common import Configuration

device = albatross.get_device("emulator-5554")
assert device.is_root, "device must be rooted"
device.wake_up()

pkg = "com.example.app"
plugin_apk = Configuration.resource_dir + "plugins/plugin_demo.apk"
plugin_class = "qing.albatross.plugin.app.DemoPlugin"

# Register the plugin and cold-start the target through system_server.
ok = device.launch_fast(pkg, plugin_apk, plugin_class, plugin_params=pkg)
print("launch_fast:", ok)

time.sleep(3)
uid = device.get_package_uid(pkg)
print("java pids:", device.client.get_java_processes_by_uid(uid))
albatross.destroy()      # idempotent; also registered with atexit
```

`launch_fast` force-stops the target, registers the plugin rule and starts the app; do not call
`stop_app`/`start_app` around it. `attach` is the late-injection path for an app that is already
running.

---

## 4. How it works

```text
Host (Python)
  └─ albatross-python
       ├─ adb shell / adb forward
       ├─ albatross_server (root daemon on device, one RPC endpoint)
       │    └─ injects libalbatross_base.so into target processes
       ├─ app_agent.dex (runs in app processes, AppClient endpoint)
       ├─ system_server.dex (runs in system_server, SystemServerClient endpoint)
       └─ plugin APK/JAR/DEX (loaded into the target process)
```

Three RPC endpoints matter in practice:

| Endpoint | How to get it | Use it for |
|---|---|---|
| Root service | `device.client` | injection, plugin registration, `system_server` configuration |
| App process | `client.get_address(pid)` + `device.get_forward_port("localabstract:" + address)` then `AppClient(port, None, name)` | hooks, traces, CModule, app-specific RPC |
| `system_server` | `device.system_server_client` | process control, interception, permission/ID mocking |

The protocol is a binary-framed RPC (`wq` header + call id + payload length). Python methods are
declared with `@rpc_api`; broadcasts use
`@broadcast_api`. A plugin registers its own RPC interface with
`agent.registerApi(this, YourApi.class)` inside `load()`.

---

## 5. Injection modes

| Mode | API | Target state | Returns | Notes |
|---|---|---|---|---|
| Late attach | `device.attach(...)` | app already running | `list[pid]` | injects each Java process and loads the plugin; does not start the app |
| Rule-based spawn | `device.launch_fast(...)` | app stopped/will be started | `bool` | **recommended**; registers the plugin, force-stops and starts the app |
| Plugin spawn | `device.launch_with_plugins(...)` | app will be started | `bool` | for `Plugin` objects already returned by `register_plugin()` |
| Multi-plugin attach | `device.attach_with_plugins(...)` | app running | `list[(pid, Plugin)]` | injects and loads several plugins |
| Attach by id | `device.attach_with_plugin_ids(...)` | app running | `list[(pid, Plugin)]` | loads plugins by registered id |
| Legacy spawn | `device.launch(...)` | app stopped/will be started | `None` | **deprecated** (see `test/launch_test.py`); uses `system_server` interception + launch callbacks |

Important details:

- `attach` only considers Java processes returned by `get_java_processes_by_uid(uid)`. Native-only
  processes need explicit `client.inject_albatross(pid, ...)`.
- Late `attach` cannot replay the real `Application` lifecycle. `beforeMakeApplication` is only
  called for plugins present at agent init; the `before/after*Application*` callbacks may still be
  invoked when a plugin loads late, but the real creation/`onCreate` has already happened. Use
  the `launch*` paths when callback ordering matters.
- `attach`, `launch_fast`, `launch_with_plugins`, `attach_with_plugins` and
  `attach_with_plugin_ids` accept `raise_on_fail=True`; on total failure they raise
  `albatross.exceptions.AttachFailed` with per-stage details instead of silently returning an
  empty list. Use it in automation. The legacy `launch()` does not take this argument.
- `device.init_plugin_env` pushes the `system_server` agent and may restart `system_server` when
  the dex changed (`update_kill_system_server`). Expect a short system restart on upgrades.

---

## 6. Plugin development

A plugin is a Java class extending `qing.albatross.agent.AlbatrossPlugin`. The demo module is
`albatross-java/plugin_demo`.

```java
package com.example.plugin;

import android.app.Application;
import qing.albatross.agent.AlbatrossPlugin;
import qing.albatross.server.UnixRpcInstance;

public class MyPlugin extends AlbatrossPlugin {
  public MyPlugin(String libName, String params, int flags) {
    super(libName, params, flags);
  }

  @Override
  public boolean load(UnixRpcInstance agent) {
    agent.registerApi(this, MyApi.class);   // optional custom RPC
    return super.load(agent);
  }

  @Override
  public boolean parseParams(String params, int flags) {
    // params comes from plugin_params; return false to fail the load
    return true;
  }

  @Override
  public void beforeNewApplication(ClassLoader cl, String className, android.content.Context context) {
    // earliest Application-construction hook; requires launch/spawn injection
  }

  @Override
  public void beforeApplicationCreate(Application application) {
    // before Application.onCreate()
  }

  @Override
  public void afterApplicationCreate(Application application) {
    // after Application.onCreate()
  }

  @Override
  public void onAttachSystem(Application application) {
    // system plugin only
  }
}

public interface MyApi {
  void toast(String msg);
}
```

Lifecycle summary:

| Callback | When it runs |
|---|---|
| `load(UnixRpcInstance)` | plugin is loaded; register RPC here |
| `parseParams(params, flags)` | load and on config change |
| `beforeMakeApplication()` | agent init, before Application creation (spawn path) |
| `beforeNewApplication(cl, className, context)` / `afterNewApplication(app)` | around `Application` construction; a late plugin load runs them immediately with the current app |
| `beforeApplicationCreate(app)` / `afterApplicationCreate(app)` | around `Application.onCreate()` |
| `onAttachSystem(app)` | system plugin attached to `system_server` |
| `onConfigChange(config, flags)`, `enable()`, `disable()`, `unload()` | runtime management |

Plugin metadata in `AndroidManifest.xml` (used by the manager/demo tooling):

```xml
<meta-data android:name="albatross_plugin" android:value="true" />
<meta-data android:name="plugin_name" android:value="MyPlugin" />
<meta-data android:name="plugin_class" android:value="com.example.plugin.MyPlugin" />
<meta-data android:name="plugin_description" android:value="..." />
<meta-data android:name="plugin_author" android:value="..." />
```

If the plugin ships a native library, override `loadLibrary(String libName)` and call
`System.loadLibrary(libName)` there.

Build and deploy:

```bash
cd albatross-java
./gradlew :plugin_demo:assembleDebug
# output: plugin_demo/build/outputs/apk/debug/plugin_demo-debug.apk

# deploy with the Python client
python3 - <<'PY'
import albatross
from albatross.common import Configuration
d = albatross.get_device()
apk = Configuration.resource_dir + "plugins/plugin_demo.apk"
d.launch_fast("com.example.app", apk, "qing.albatross.plugin.app.DemoPlugin")
PY
```

`plugin_dex` may be a raw `.dex`, a `.jar`, or a multi-dex `.apk`. In anti-detection mode a
`/data/` plugin is loaded from memory; APK/JAR containers are supported in 4.0.0 and fall back
to `DexClassLoader` if memory loading fails.

---

## 7. Python API reference

### 7.1 Module `albatross`

```python
import albatross

albatross.__version__          # "4.9.0"
albatross.get_device(serial)   # AlbatrossDevice; serial may be None (first device)
albatross.get_cached_device(serial)
albatross.remove_device(serial)
albatross.get_device_ids()     # devices reported by adb
albatross.get_usb_devices()
albatross.get_health_snapshot()
albatross.destroy()            # idempotent cleanup
```

### 7.2 `AlbatrossDevice`

Device/ADB: `serial_no`, `get_serial()`, `adb_cmd()`, `shell()`, `su_shell()`, `root_shell()`,
`getprop()`, `is_root`, `is_adb_root`, `sdk_version`, `cpu_abi`, `is_64`, `support_32`,
`debuggable`, `wake_up()`, `home()`, `click()`, `swipe()`, `reboot()`, `setenforce()`,
`is_selinux_on()`.

App management: `get_user_packages()`, `is_app_install()`, `install_if_not_exist()`,
`uninstall_package()`, `silence_install()`, `start_app()`, `stop_app()`, `start_activity()`,
`get_app_main_activity()`, `dump_apk()`, `get_package_info()`, `get_package_uid()`,
`get_package_version_code()`, `get_processes_by_uid()`, `pidof()`.

Files/UI: `push_file()`, `pull_file()`, `delete_file()`, `get_file_md5()`,
`device_file_md5_matches()`, `check_deploy_downgrade()`, `screenshot()`, `dumpui()`,
`get_activity_stack()`, `top_app()`.

Network: `forward()`, `forward_tcp()`, `get_forward_port()`, `remove_forward_port()`,
`get_device_ip()`, `switch_to_ip_connect()`, `switch_to_usb_connect()`.

Injection/plugins: `attach()`, `launch()`, `launch_fast()`, `launch_with_plugins()`,
`attach_with_plugins()`, `attach_with_plugin_ids()`, `register_plugin()`, `reload_plugin()`,
`remove_plugin()`, `load_system_plugin()`, `add_plugin_rule()`, `clear_plugins()`,
`watch_plugin()`.

Flags: `device.app_init_flags` (default `FLAG_LOG | FLAG_CALL_CHAIN | FLAG_INIT_RPC`),
`device.app_inject_flags` (default `KEEP | UNIX`), `device.add_init_flags()`,
`device.add_inject_flags()`.

Cleanup: `device.close()`, `albatross.destroy()`.

### 7.3 `AlbatrossClient` (root service)

Obtained with `device.client`. It manages processes and plugins:

- Injection: `inject_albatross(pid, flags, temp_dir)`, `detach(pid, flags)`,
  `is_injected(pid)`, `get_java_processes_by_uid(uid)`, `get_process_isa(pid)`,
  `get_process_pid(name)`, `process_uid(pid)`.
- Agents/plugins: `set_app_agent()`, `set_system_server_agent()`, `register_plugin()`,
  `delete_plugin()`, `modify_plugin()`, `add_plugin_rule()`, `delete_plugin_rule()`,
  `clear_plugins()`, `load_plugin()`, `load_plugin_by_id()`, `load_dex()`,
  `load_system_plugin()`, `unload_plugin_dex()`.
- App RPC endpoints: `get_address(pid)` → use with
  `device.get_forward_port("localabstract:" + address)`.
- Environment: `patch_selinux()`, `add_selinux_rule()`, `set_inject_flags()`,
  `set_dex_load_timeout()`, `mount()`, `umount()`, `hide_path()`, `redirect_path()`,
  `support_extend_kpm()`.
- Memory watch: `rwbp_watch_add()`, `rwbp_watch_del()`, `rwbp_watch_drain()`,
  `rwbp_watch_drain2()`.
- Launch callbacks: `register_launch_callback()`, `launch_process()`, `launch_callback()`,
  `create_subscriber()`.

### 7.4 `BaseClient` (injected process)

`AppClient` extends `BaseClient`. Common methods:

- Java hooks: `find_method()`, `hook_method()`, `unhook_method()`, `hook_class()`,
  `unhook_class()`, `find_class()`, `find_sub_class()`, `get_class_methods()`,
  `get_class_fields()`.
- Dynamic hooks: `dyn_hook_method()`, `dyn_hook_method_return()`, `dyn_unhook_method()`,
  `dyn_hook_class()`, `dyn_unhook_class()`.
- Hook records: `hook_events_enable()`, `hook_events_status()`, `hook_events_pull()`,
  `hook_events()` (returns `(events, next_cursor)`), `hook_events_clear()`.
- CModule: `cmodule_run()`, `cmodule_compile()`, `cmodule_call()`, `cmodule_call_v()`,
  `cmodule_get_symbol()`, `cmodule_free()`, `cmodule_run_isolated()`, `cmodule_layout()`,
  `cmodule_list()`, `cmodule_source()`, `cmodule_symbols()`, `cmodule_capabilities()`,
  `cmodule_annotate()`, `cmodule_audit()`, `cmodule_cancel()`, `cmodule_deadline()`,
  `cmodule_set_timeout()`, `cmodule_symbolize()`.
- Process/JVM: `getuid()`, `load_jvm()`, `load_lib()`, `register_native_handler()`,
  `dump_all_threads()`, `read_file()`, `read_maps()`, `read_smaps()`.
- Misc: `print_all_class_loader()`, `decompile_all()`, `set_to_string_config()`,
  `get_functions()`.

`hook_method(className, methodName, num_args, args=None, min_dex_pc=0, max_dex_pc=128,
safe_string=False)` returns `InsHookResult` (`HOOK_SUCCESS=0`, `ALREADY_HOOK=1`,
`CLASS_NOT_FIND=-1`, `METHOD_NOT_FIND=-2`, `HOOK_FAIL=-3`).

`args` is **a substring of the method signature** used to disambiguate overloads, not a JNI
descriptor. Call `get_class_methods()` first if the name/arg-count pair is ambiguous; passing
`None` is fine when it is unique.

### 7.5 `AppClient`

App-specific RPC plus tracing:

```python
from albatross.app_client import AppClient, EventType, TraceScope
```

- Package/log: `get_package_name()`, `se_logger()`, `flush_log()`, `redirect_app_log()`,
  `finish_redirect_app_log()`.
- Java trace: `trace_call(only_main_thread)`, `trace_return(only_main_thread, extra_flags=0)`,
  `trace_keyword(keyword, main_thread)`, `trace_string(keyword, main_thread)`,
  `trace_test(main_thread)`, `stop_trace()`, `trace_count()`, `set_trace_scope()`,
  `set_trace_timeout(timeout_ms)`, `set_trace_max_events(max_events)`, `trace_status()`.
- Per-method trace: `trace_java_method(class, method, num_args, args, events=0,
  timeout_ms=-1, max_events=0)`, `untrace_java_method(...)`, `java_method_trace_status()`.
- Native trace: `trace_native_function(lib, symbol, address, timeout_ms, max_events, flags,
  log_path)`, `stop_native_trace()`, `native_trace_status()`, `native_trace_dump(max_bytes=0)`.
- Native inspection: `get_modules(include_sys=False)`, `watch_func()`,
  `watch_library_load()`, `dump_native_method()`, `init_native_log()`.
- Misc: `class_loaders()`, `add_not_trace_package()`.

### 7.6 `SystemServerClient`

Obtained with `device.system_server_client`:

`init()`, `init_intercept()`, `get_top_activity()`, `get_front_activity()`,
`get_front_activity_quick()`, `get_all_processes()`, `start_activity()`, `start_app()`,
`set_top_app()`, `force_stop_app()`, `set_intercept_all()`, `set_intercept_app()`,
`add_watch_app()`, `set_app_android_id()`, `clear_uid()`, `get_version()`,
`allow_app_permission()`, `stability_test()`.

### 7.7 Connecting to an app process

```python
from albatross.app_client import AppClient

root = device.client
uid = device.get_package_uid("com.example.app")
for pid in root.get_java_processes_by_uid(uid):
    address = root.get_address(pid)
    port = device.get_forward_port("localabstract:" + address)
    app = AppClient(port, None, f"com.example.app:{pid}")
    try:
        print(app.get_package_name(), app.getuid())
        app.set_trace_timeout(30_000)
        app.trace_call(True)
        # ... exercise the app ...
        app.stop_trace()
        print(app.trace_status())
    finally:
        app.close()
```

### 7.8 Custom RPC

Declare the method on a Python client and implement it in the plugin:

```python
from albatross.rpc_common import rpc_api, void

class MyClient(AppClient):
    @rpc_api
    def toast_msg(self, msg: str) -> void:
        pass
```

```java
@Override
public boolean load(UnixRpcInstance agent) {
  agent.registerApi(this, MyApi.class);
  return super.load(agent);
}
public void toastMsg(String msg) { /* ... */ }
```

Broadcasts use `@broadcast_api`; call `client.create_subscriber()` before expecting them.
Methods marked `@rpc_api(arm=True)` are recorded in an arm script and can be replayed after a
process restart via `client.start_arm_recording()` / `device.replay_arm_scripts(uid, client)`.

---

## 8. Tracing, hooking, and CModule recipes

### 8.1 Java method trace

```python
app.set_trace_scope(TraceScope.kApplication | TraceScope.kEntryOnly)
app.set_trace_timeout(20_000)      # 0 = unlimited; default is 60s
app.set_trace_max_events(50_000)   # 0 = unlimited
app.trace_call(only_main_thread=True)
# ... trigger the code path ...
app.stop_trace()
print(app.trace_status())          # JSON: running/stop_reason/elapsed_ms/events
```

For one method, arm on entry and disarm on exit:

```python
from albatross.app_client import EventType

rc = app.trace_java_method(
    "com.example.Foo", "bar", 1, None,
    events=EventType.CALL | EventType.RETURN,
    timeout_ms=10_000,
)
# rc: 0 ok / 1 already installed / -1 class not found / -2 method not found / -3 install failed
...
app.untrace_java_method("com.example.Foo", "bar", 1, None)
```

Notes:

- `EXEC` and `DUMP` event bits are not supported by `trace_java_method`; they are masked out.
- The trace window is process-wide; concurrent `trace_java_method` targets share the event
  counter and timeout.
- Trace output goes through the normal log channel: logcat tag `Albatross`, or a rolling file
  when `FLAG_LOG`/`se_logger` is configured.

### 8.2 Hook hit records

```python
client.hook_events_enable(8192)        # 0 = default 4096; -1 = disable
cursor = 0
while True:
    events, cursor = client.hook_events(cursor)
    for e in events:
        print(e["kind"], e["phase"], e["method"], e.get("args"), e.get("ret"))
    if not events:
        break
client.hook_events_clear()
```

Records are produced by `hook_method` / `dyn_hook_method` / `hook_class` / `dyn_hook_class`.
Recording is off by default; when disabled the hit path costs one volatile read.

### 8.3 Native trace

```python
ok = app.trace_native_function(
    lib_name="libtarget.so",
    symbol="target_func",
    address=0,                 # 0 = resolve by lib+symbol
    timeout_ms=10_000,         # -1 = default 60s, 0 = unlimited
    max_events=0,
    flags=0,                   # bit0 main-thread only; bit1 disable memory bytes; bit2 delayed registration
    log_path="/data/local/tmp/native_trace.log",
)
app.stop_native_trace()
print(app.native_trace_status())   # JSON
print(app.native_trace_dump())
```

`flags bit2` (delayed registration) is useful when the target library is not loaded yet: the
trace starts automatically after the library appears. Only one native trace target per process
is supported.

### 8.4 CModule (compile C inside the target)

```python
r = app.cmodule_run(r'''
#include <albatross.h>
#include <stdio.h>
long alb_main(const char *arg, char *out, int out_size) {
  snprintf(out, out_size, "arg=%s", arg);
  return 42;
}
''', arg="hello")
print(r.value, r.output, r.error)
```

Entry convention: `usize alb_main(const char *arg, char *out, int out_size)`.

- `cmodule_run()` compiles, calls the entry and **releases the module**. Do not use it for
  scripts that install hooks or register RPC: use `cmodule_compile()` + `cmodule_call()` and
  free explicitly.
- `cmodule_run_isolated()` forks a child: crashes/timeouts are contained, but hooks and memory
  writes do not affect the target.
- `cmodule_set_timeout(handle, ms)` protects against endless loops in `cmodule_call()`.
- Scripts can call the native API from `albatross.h` (`AlbDlopen`, `AlbDlsym`,
  `AlbGetModuleBase`, `AlbStalker*`, `AlbatrossHookFunc`, ...).

### 8.5 Memory watch (rwbp)

```python
from albatross.albatross_client import parse_rwbp_watch_drain2

ok = client.rwbp_watch_add(tid, addr, size, watch_type=3)   # 3 = read + write
raw = client.rwbp_watch_drain2(max_events=64)
batch = parse_rwbp_watch_drain2(raw)
for ev in batch.events:
    print(ev.pc, ev.lr, ev.operation(), ev.value() if ev.is_write else None)
client.rwbp_watch_del()
```

This requires the rwbp kernel module. Events are asynchronous: drain after a delay or poll.
`verified` is a reserved field and is always false; use `blindwin()` (the target page was
opened during the session) as the quality signal.

---

## 9. Flags

### `AlbatrossInitFlags` (client/agent behaviour)

| Flag | Meaning |
|---|---|
| `FLAG_DISABLE_JIT` | disable JIT in the target |
| `FLAG_ANTI_DETECTION` | remove RWX segments, hide injection traces, enable hiding paths |
| `FLAG_FIELD_BACKUP_INSTANCE` / `FLAG_FIELD_BACKUP_STATIC` | back up instance/static fields before hooks |
| `FLAG_INJECT` / `FLAG_INIT_RPC` | internal injection/RPC bootstrap (set by the helpers) |
| `FLAG_CALL_CHAIN` | enable call-chain support |
| `FLAG_INTERPRETER` | force interpreter execution |
| `FLAG_LOG` / `REDIRECT_LOG` | file logging / redirect app logs |

### `InjectFlag` (injection mechanics)

| Flag | Meaning |
|---|---|
| `KEEP` | keep the injected library resident |
| `UNIX` | use a Unix socket for the agent RPC endpoint |
| `MEMFD` | load the library from an anonymous memfd |
| `WXORX` | W^X mode for targets whose seccomp policy forbids RWX mappings |
| `SOCKET`, `DEBUG`, `UNLOAD`, `TEST` | lower-level/legacy switches |

Use `device.add_init_flags()` / `device.add_inject_flags()` to extend the defaults. Changing
inject flags after the root client exists pushes them to the server immediately.

---

## 10. Anti-detection, KPM, and hidden deployment

`AlbatrossDevice.anti_detection` defaults to `True`. It enables `FLAG_ANTI_DETECTION` and the
framework's path hiding/mount cleanup, but it does **not** silently switch every hiding mechanism
on:

- `InjectFlag.MEMFD` must be added explicitly (`device.add_inject_flags(InjectFlag.MEMFD)`); the
  test helper `hide_albatross()` does this when `support_kpm` is false.
- `device.hide_file = True` enables the Android 10+ bind-mount path for agent files (off by
  default).
- `client.support_extend_kpm()` reports whether a KPM module provides stronger hiding
  (`hide_path`, `redirect_path`, smaps zeroing). Supply a loader with
  `device.load_kpm_impl = your_loader` if your device needs one.

**Do not verify injection success by looking at `/proc/<pid>/maps` when anti-detection is on.**
Use `client.ping()` / `is_injected(pid)` / a cheap RPC call instead. Maps-based checks will
produce false negatives; the demo tests explicitly assert that the library path is absent.

---

## 11. Building the Java side

```bash
cd albatross-java

# default: consume the AARs from resource/jar
./gradlew :plugin_demo:assembleDebug
./gradlew :app_agent:assembleDebug
./gradlew :system_agent:assembleDebug

# release variants
./gradlew :plugin_demo:assembleRelease
./gradlew :app_agent:assembleRelease
./gradlew :system_agent:assembleRelease
```

Outputs:

```text
plugin_demo/build/outputs/apk/debug/plugin_demo-debug.apk
app_agent/build/outputs/apk/debug/app_agent-debug.apk
system_agent/build/outputs/apk/debug/system_agent-debug.apk
```

The root client consumes `resource/agent/app_agent.dex` and
`resource/agent/system_server.dex` (single dex files, not APKs). The release package ships
prebuilt ones; if you rebuild the agents yourself, run `python3 script/build_agent_dex.py`
after the gradle build. It merges the APK's `classes*.dex` into one raw dex with the SDK's
`d8` (`--check` verifies the files without building). Copying an APK over these `.dex` files
still loads, but ART inflates the deflated `classes*.dex` entries into anonymous memory: the
injected process then has no file-backed mapping of the agent dex, so maps/sha256 based
verification of what was loaded fails.

The default and tested build mode for this repository is AAR mode. `settings.gradle.kts` also
contains a source-mode hook (`project.albatross.dir`), but this repository does not ship the
Albatross core sources; use the AARs from the release package unless you maintain that tree
yourself.

---

## 12. Troubleshooting and pitfalls

| Symptom | Likely cause | What to do |
|---|---|---|
| `DeviceNotRoot` | `su` denied / no root | verify `su -c id`; on emulators use an image with real root |
| `NoDeviceFound` | no device / wrong adb server port | `adb devices`; set `adb_path` or `ALBATROSS_ADB_SERVER_PORTS` |
| `PackageNotInstalled` | package missing for user 0 | `device.is_app_install(pkg)` first |
| `attach` returns `[]` | app not running or no Java process | `start_app` and wait; check `get_java_processes_by_uid` |
| `DexLoadResult.DEX_LOAD_FAIL` | agent/plugin mismatch or bad dex | read `/data/local/tmp/albatross.log` and logcat tag `Albatross`; rebuild/reship the plugin |
| `DexLoadResult.DEX_SYSTEM_SERVER_ERR` | `system_server` agent not ready | run `device.init_plugin_env`; check whether `system_server` restarted |
| `InjectResult.INJECT_PROCESS_SLEEPING(-6)` | target frozen/not started | start the app and retry; check `pidof` |
| Plugin callback never fires | late `attach`, `Application` already created | use `launch_fast`/`launch` for early callbacks |
| `hook_method` returns `-2` | overload ambiguity | call `get_class_methods()`, pass a signature substring as `args` |
| `hook_method` returns `-1` | wrong class loader/name | try `find_class()` / `find_sub_class()`; use the app class loader |
| Trace stops immediately | default 60s window elapsed or timeout too small | `set_trace_timeout(ms)`; `trace_status()` shows the reason |
| Trace produces no lines | wrong scope / not main thread / log not configured | `set_trace_scope()`, check `only_main_thread`, use `se_logger`/`FLAG_LOG` |
| Hook records empty | recording disabled | `hook_events_enable()` before installing hooks |
| CModule hook disappears | `cmodule_run` released the module | use `cmodule_compile` + `cmodule_call` and free explicitly |
| CModule compile error | missing include / implicit declaration | include `albatross.h`; check `r.error` |
| `rwbp` no events | kernel module absent or page blind window | `support_extend_kpm()`, check `blindwin()`, drain after a delay |
| `load_jvm` fails | non-Android/static build, or no `BOOTCLASSPATH` | use an Android `USE_LIBC` build and a process that inherited the Android environment |
| `launch` produces nothing | LSPosed injected or interception failed | `client.is_lsposed_injected()`; use `launch_fast` |
| Anti-detection check fails | looking for paths in maps | do not use maps; use RPC `ping`/`is_injected` |

More ground rules:

- **Do not edit `resource/` in git.** It is a local/release payload, not source. The placeholders
  in the repository are not runnable.
- **Match versions.** The server binary, `libalbatross_base.so`, agent dex files and AARs must
  come from the same release. A stale `resource/` is the most common source of silent failures.
- **Clean up.** `AppClient.close()` closes its socket; `device.close()` also removes forwards;
  `albatross.destroy()` is idempotent and registered with `atexit`.
- **Do not double-load an agent.** `inject_albatross` returns `ALREADY` when the process is
  already injected; reload the plugin instead of trying to re-inject.
- **Respect the device.** `launch_fast`, `init_plugin_env` and system-plugin changes can restart
  `system_server`; do not run them in a loop.

---

## 13. For AI agents and automation

If you are an AI writing code against this repository:

1. **Source of truth.** The exact API is in
   `albatross-python/albatross/*.py` (Python), `albatross-java/**/src/main/java/**` (Java), and
   `test/*.py` (working examples). Do not invent method names; when unsure, inspect:
   ```python
   import inspect
   print([m for m in dir(device) if not m.startswith("_")])
   print(inspect.signature(device.attach))
   ```
   RPC methods declared with `@rpc_api` are resolved on **connected instances** via the
   `RpcMeta` metaclass. `hasattr(AppClient, "hook_method")` is false by design; inspect a live
   `app` instance instead.
2. **Minimum viable flow.**
   `get_device → assert is_root → wake_up → launch_fast/attach → client.get_address + forward →
   AppClient → operate → close/destroy`.
3. **Prefer `launch_fast`** for new code; `launch` is deprecated. Use `attach` only when the app
   must keep running.
4. **Check return values.** `DexLoadResult`, `InjectResult`, `SetResult`, `InsHookResult` and
   `MountResult` are enums with meaningful failure codes; do not treat non-zero as success.
   Use `raise_on_fail=True` where available.
5. **Never commit `resource/`.** It contains local/release binaries and is intentionally
   untracked in normal workflows.
6. **Do not guess from maps** when `anti_detection` is on; use RPC liveness checks.
7. **Use the demo as a template.** `test/attach_test.py`, `test/launch_fast_test.py` and
   `albatross-java/plugin_demo/` are end-to-end examples that run against real devices.
8. **Version.** 4.0.0 adds the tracing/hook-event/async-RPC/CModule APIs listed above; older
   servers may return `NO_HANDLE` for new RPC methods. The Python client degrades where
   documented (for example async calls fall back to synchronous calls).

---

## 14. Legal, community, license

This tool is for authorized security research, testing and education only. You must have
explicit permission before testing any system or application. Unauthorized access or
modification may violate laws and regulations.

- QQ group: **478564202**
- Plugin development reference: <https://github.com/AlbatrossHook/HideApp>
- License: Apache License 2.0, see [LICENSE](LICENSE).

*© 2025 AlbatrossServer Project. For research use only.*
