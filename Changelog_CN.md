version 4.9.0
- 命名空间：客户端内置框架类/包映射（`class_map`）。发布构建可整体改 Java 树名，`albatross inject` 也能按次改写已编译的 agent dex 与插件 dex（`--namespace`、`--random-namespace`、`--namespace-seed`）；`albatross namespace show|set|random|reset|map|cache` 查看/切换设备记录的命名空间。三个默认入口类名（`albatross_class_name` / `albatross_agent_class` / `system_server_init_class`）改由映射派生，`common.py` 兜底读 `resource/namespace.json`。
- launch 二级过滤：uid 命中拦截规则后，system_server agent 再按包名、进程名（`main`、`:remote`、glob、`!` 排除）与组件类型（进程创建原因）收窄。判定在 system_server 侧完成，不命中就完全不广播（无 ack、无 `removeIntercept` 副作用）。Python：`client.set_intercept_filter()`、`device.attach(processes=..., component_types=...)`、`device.launch_fast(processes=..., component_types=...)`；根服务 RPC 为 `add_plugin_rule_ex`。
- shared uid 的包 token 改精确匹配（`PackageTokens`）：`com.foo` 的规则不再命中 `:com.foobar`，删除某个包也不会把其它 token 截断。
- 未捕获异常：app agent 只把异常交给平台 handler（`RuntimeInit$KillApplicationHandler` / `$UncaughtHandler`，精确 FQCN + boot classloader 同一性）。app 自己注册的 handler **绝不调用**，只记日志后退出。`ThreadHook` 把 app 可见的默认 handler 作为影子值（`get` 返回"我们没来过"时 app 会看到的值），`AppClient.get_app_visible_uncaught_handler()` / `get_class_loader_census()` 暴露两项反检测回归判据。
- 零 ClassLoader 插件装载：`DynamicPluginManager` 通过 `Albatross.definePluginDex` 把插件类 define 进既有 loader，卸载时按类卸钩；同一 dex 路径内容变化返回 `DEX_NEED_RESTART (22)`（类名已钉在旧 Class 上）。插件生命周期回调走线程级异步内联防护，不会把主线程拖停。
- 日志：`BufferedDailyRollingLogger` 为 trace 事件提供无损队列（`traceLog`）、背压/丢弃计数（`getQueueStats` / `logQueueStats`）与有界 `flushAndWait`，trace 不再丢行。
- 修复：`rpc_client.SocketMonitor` 改 daemon 线程且 `destroy()` 后不再复活；`PluginConnection` 支持插件 `.so`（`registerPlugin` 带 `pluginLib`）并补 A17 `memfd_file execute` SELinux 规则；`getLaunchPackage()` 改用 `ACTION_MAIN` + `resolveActivity`（部分 ROM 只查 category 返回空）；`JavaMethodTrace` 在无 `ActivityThread` 的宿主里优雅降级。
- agent：`system_server.dex` / `app_agent.dex` 由本树重新生成；`AGENT_VERSION` 升到 v4（客户端只在运行中 agent 更旧时才重启 system_server）。
- 最低支持基线收口到 **Android 8.0（API 26+）**：API < 26 运行期友好拒载；Android 8.0/8.1/9.0 全链路与 Manager E2E 适配验证通过，跨版本矩阵覆盖 Android 8.0–17（含 16KB 页设备）。
- CModule Java 互操作（AlbatrossApi v16）：内嵌 C 模式 `jni.h`，支持 C 侧直接 hook Java（`AlbJavaHook*` / `AlbJavaCallFrame*`）与主动调用 Java（`AlbJavaCall` / `AlbJavaCallEx` / `AlbJavaFindClass*` / `AlbJavaDescribeException`），执行守卫与 ART 安全联动，`cmodule_run_isolated` fork 子进程内调 Java fail-closed 返回 `ERR_FORKED`。
- Stalker 稳定性：修复 ctx pool 后台 GC 与 parked ctx 复活竞态（独立 `gc_scanning` 标志 + `session_seq` ABA 保护）；`max_events` 改为投递点精确扣减（停止收尾 ≤50ms）。
- AI Skills（`.agents/skills/`）：同步 CModule Java hook/调用、进程内 `AlbRwbpWatch*` 封装边界、改名核心下系统插件加载与 `DEX_SEND_ERR` 排障、Manager 设备端命名空间（C 档）及 Android 8.0+ 基线。
- 部署：`push_file_ex` 区分“设备暂时不可达”（adb 通道错误/超时，命令没在设备上执行）与“目录不可写/没有 root”——前者打可重试日志并抛 `DeviceOffline`，不再误报成权限问题、也不再让上层把设备当故障停用；后者日志带上两条路径各自的 adb 原始输出。目标已有自定义 SELinux 类型（`chcon` 过）时，shell 的 `mv` 被拒后直接用 root 对同一临时文件 `rename`，不重推、也不再报误导性错误。失败日志改为从 adb/mv 的整句里抽取原因（不再被长路径截成 `couldn't read fr…`），并识别老版 platform-tools（28.x）的 `couldn't read from device` / `no response:` 等断链措辞。插件 dex/so 推送不再走“比设备上旧就告警”的降级守卫（插件按调用方显式版本/命名空间推送，缓存产物的 mtime 不代表版本，设备上“更新”往往只是别的任务换了命名空间），避免误报“覆盖了更新的文件”和多余的 `.bak`；框架载荷（lib/agent dex）仍保留该守卫。

version 4.6.0
- `plugin install` 除 `plugin.json` 目录、bundle 与 URL/git 源外，还接受 Java 源码目录/模块与裸 `.dex`/`.apk`。源码树按 `build-plugin` 同一套流程编译（含 gradle `project(...)` 依赖、复用缓存 dex）并合成 manifest：`--name` 缺省取目录名、`--version` 缺省取模块的 `versionName`/`version`（没有则 `1.0.0`）、入口类取构建结果（`--plugin-class` 可覆盖）；`.dex`/`.apk` 的入口类读 `<artifact>.json` sidecar。
- `plugin install`：目录里已有 `plugin.json` 时以 manifest 为准（传 `--name`/`--version` 会报错）；空目录给出"既没有 plugin.json 也没有 Java 源码"的提示；成功输出补上装好的 dex/apk 路径与对应的 `albatross inject <package> --plugin <name>` 用法。
- `plugin install` 支持共享的插件构建参数（`--classpath`、`--framework-source`、`--min-api`、`--no-gradle-deps` 等）以及源码安装的 `--rebuild`/`--no-cache`。
- `prepare_plugin` 允许在传普通路径时把 `PluginSource` 作为 `build_options`，顺带修掉 `plugin publish <源码>` 透传构建参数的问题。
- `plugin install <源码目录>` 的版本改为读模块：`build.gradle(.kts)` 里的 `versionName`（Android）或顶层 `version`，都没有/不合法才回落 `1.0.0`；`--version` 仍然优先。嵌套的 `version "x"`（如 cmake 版本）不会被误认。
- `plugin install` / `plugin publish` 会从插件的 `AndroidManifest.xml` 补 bundle 元信息：`plugin_description`→`description`、`plugin_author`→`author`、`plugin_support`→`support`（与 AlbatrossManager 读已安装 APK 的口径一致），`--description`/`--author`/`--support` 仍然优先。`build-plugin` 把它们写进 `<dex>.json`，所以装裸 dex 也能带上；`plugin info` 会打印。
- 仓库条目可以指向仓库之外的 bundle：`bundle.url` 支持绝对 `http`/`https`/`file` URL，所以放在 git 里的仓库可以只有一个 `index.json`。`plugin publish --bundle-url URL [--bundle-out PATH]` 会以该 URL 写 index 条目，并把构建出的 zip 写到 `--bundle-out`（默认 `./<name>-<version>.zip`）供上传；安装时仍校验 sha256/size。
- apk 安装支持 split 多包：`install_if_not_exist` / `silence_install` 接受单个 apk、apk 列表，或含 `*.apk` 的目录（`dump_apk` 拉多 apk 包得到的形态），一次装齐（设备侧 `pm install-create`/`install-write`/`install-commit`；AOSP/Google 设备走 `adb install-multiple`）。单 apk 命令保持不变；某个分片没推上去不会再用残缺集合开 session；`install_if_not_exist` 改为返回本次是否真的装成功；`dump_apk` 的多 apk 分支改为返回目录（此前只返回路径最后一个字符）。



version 4.5.0
- build-plugin：从插件模块的 `build.gradle(.kts)` 与最近的 `settings.gradle(.kts)`（`include(":x")` / `project(":x").projectDir`）解析 Gradle `project(":x")` 依赖。`implementation`/`api`/`runtimeOnly`（含 `debug*`/`release*` 变体）递归编进 dex（模块间依赖同样递归）；`compileOnly`/`compileOnlyApi`/`provided` 只进 javac classpath，且仅当这些类不在载荷（`albatross.jar`）里时才从源码编译一份临时 classes 目录。`test*`/`androidTest*`/`kapt`/`ksp`/`annotationProcessor` 与字符串坐标忽略。
- build-plugin：新增 `--no-gradle-deps`（关闭识别）与 `--gradle-settings PATH`（指定构建根）；识别结果会打印（`gradle deps (bundled|compileOnly): ...`）并进入 `--json` 的 `gradle`（`bundled`/`classpath`/`missing`/`compiled`）。解析不到的工程依赖会列出，javac 失败提示里也会带上。
- build-plugin：入口类扫描只考虑插件模块自身编译出的类，避免把被编进 dex 的依赖类误判成插件入口。
- 缓存：内容指纹纳入解析出的工程依赖树（以及 `--no-gradle-deps`/`--gradle-settings`），缓存元数据记录 Gradle 解析结果；改动被编入的模块会触发重建。
- 支持类提示：javac 因其它原因失败（只是回显了含类名的源码行）时，不再误附 "AlbatrossPlugin 不在载荷里" 的建议。

version 4.2.0
- build-plugin/inject：支持直接编译 Java 源文件/目录；从 class 继承链与 `AndroidManifest.xml` 自动发现 `AlbatrossPlugin` 入口类；按内容指纹缓存 dex（`--cache`/`--rebuild`），写 `<dex>.json` sidecar，`inject` 在 sidecar 只有一个入口类时可省略 `--plugin-class`。
- build-plugin：`--cache -o` 先走缓存再复制到输出；cache/source 路径完整透传 `--no-metadata`/`--require-plugin-class` 与 `--android-sdk`/`--javac`/`--d8` 等工具链参数；`--json` 字段与普通构建一致（额外带 `cached`/`fingerprint`）。
- 类发现会沿 `--classpath`/`--framework-source` 提供的插件基类继续解析；`doctor` 能识别 AAR-only 载荷中的 support class，并报告构建工具链/设备锁状态。
- 文件传输：恢复 md5 三态（`None`=无法判定）、拉取始终校验、mismatch 不删源文件；push 失败先清理残缺目标再走 `/data/local/tmp` 备用路径；shell 路径统一引用。
- 错误信息：设备缺失/离线/无 root 给出可读信息与退出码。
- 测试：文件传输 md5 回归（18 例）、source cache/output/JSON、继承类发现、CLI cache 参数覆盖。

version 4.1.0
- CLI：命令行改为 `albatross`（发行包名仍是 `albatross-server`）；`python -m albatross` 不变。
- inject：`--plugin`/`--plugin-class` 可选；不传时只注入 app_agent，并在注入后进入 RPC 控制台。
- RPC 控制台：新增 `rpc` 子命令，直接连已注入进程、不重复注入；JSON Lines 输出（`--json`）、`methods` / `describe` / `ping` / `refresh`、`rpc --args`、广播 `subscribe` / `unsubscribe` / `listen`、`reconnect`（断线自动重试一次）、`--inject-if-needed`、`--transcript`、`--fail-fast`、`--timing`、管道/命令文件批量、readline 历史与 Tab 补全。
- 运行期：agent-only 依赖 null 插件路径；4.1.0 载荷重建了单裸 dex app_agent 与四 ABI lib/server（含 JNI null 修复）。

version 4.0.0
- 新增结构化的 hook 命中记录：进程内环形缓冲（HookEventBuffer）与 hook_events_enable / status / pull / clear，覆盖指令级 hook 与动态 hook（方法、参数、this、返回值、tid）。
- 新增按方法的 Java trace：trace_java_method 在进入方法时 arm OceanTracker、退出即 disarm，配套 untrace_java_method 与 java_method_trace_status；新增 trace 窗口超时、事件数上限与 trace_status。
- 新增内置 native trace：trace_native_function / stop_native_trace / native_trace_status / native_trace_dump，记录 call / ret / exec / block 事件、寄存器现场、访存读写字节，支持系统库过滤与延迟登记。
- 暴露免签名动态 hook：dyn_hook_method / dyn_hook_method_return / dyn_unhook_method / dyn_hook_class / dyn_unhook_class。
- RPC：新增异步调用（MSG_ASYNC_CALL，服务端超时与过载代答）、武装脚本记录/重放、typed 广播自动发现（MSG_APIS v2）与参数签名校验。
- CModule：新增 compile / call / call_v、隔离执行、layout / list / source / symbols / capabilities、annotate / audit / cancel / deadline / timeout 与地址符号化。
- Python：attach / launch 系列新增 AttachFailed 与 raise_on_fail 失败汇总、部署降级守卫、带校验的文件推送/拉取、JVM 加载参数，以及 rwbp 命中事件解析（v1 / v2）。
- 打包：新增 `pyproject.toml` 与 `script/build_wheel.py`，一条命令产出自带 Android 载荷的 `albatross-server` wheel；新增 `albatross-server` 命令行（doctor / resources / unpack-resources）与离线打包测试。
- 插件：内存 dex 加载支持 APK / JAR 与多 dex（失败回退 DexClassLoader）；新增注入 flag / KPM 链路（setInjectFlags / supportExtendKpm）与 ocean trace AAR 依赖。
- 测试改用 plugin_demo.apk。

version 3.6.1
- 修复注入时未传入设备临时路径（temp_path）的问题。
- 测试新增共享 helper（check_client / hide_albatross），并为测试脚本添加 python path 引导，确保 albatross 与 test 包能正确 import。

version 3.6.0
- 新增 InjectApi 接口与 InjectAgentBase，并配套 Python 端 inject_client，向上层暴露统一的注入 API。
- 新增 adb 连接管理：adb server / 端点探测、设备列表、带冷却与失败隔离及恢复探测的连接协调器，以及连接指标与健康快照。
- 重构原生日志：有界队列、批量写盘、按天滚动与保留，以及丢弃 / 写入错误上报。
- 新增线程 hook 工具：ThreadDumper，以及线程池执行器与未捕获异常的 hook。
- 注入 agent 新增注入标志（inject flags）与路径重定向；destroy 幂等并注册到 atexit。
- shell 命令超时时结束整个进程组。

version 3.5.0
- 新增类 hook API：hook_class / unhook_class，支持静态、实例与构造方法作用域，并可开启 safe tostring。
- 新增 native 库监控 API：获取模块 / 函数、监视函数、监听库加载、dump native 方法及 onLibLoad 回调。
- 新增 read_file / read_maps / read_smaps，以及用于配置 SafeToString 输出的 set_to_string_config。
- 新增 dump_all_threads，dump 目标应用的全部 java 线程。
- system_server 新增：stability_test、clear_uid、set_intercept_all 与 set_app_android_id。
- 新增 mount / umount、launch mount / umount 与 hide_path；新增 set_dex_load_timeout。
- 添加规则时自动补充应用的包名与版本信息；新增 set_app_info / get_app_info。
- 应用进程崩溃时自动将崩溃日志保存到本地。
- 优化系统应用的拦截：支持 Android 13+ 的 PidMap 与 registerReceiver hook，并适配小米的 attachApplicationLocked 变体。
- 插件加载失败时返回具体的失败原因（dex load result）。

version 3.4.0
- 新增授予权限的 API。
- 优化系统应用的拦截。
- 指令 hook 支持 trace 返回值。
- 优化对无线设备的支持。

version 3.3.0
- Rpc 调用改进。
- 优化对 inline 方法的 hook。

version 3.2.0
- 插件新增 beforeNewApplication 与 afterNewApplication 回调方法。
- 优化方法指令的 hook，在应用创建前后实现插件相关方法的回调。
- 新增插件 rpc 调用示例。
- 支持通过读取环境变量获取配置文件。
- 注册插件时同时发送应用的包名与版本信息。

version 3.1.0
- 优化消息发送，新增日志保存与应用日志重定向支持。
- rpc 增加长字符串解析，新增应用注入成功回调。
- 优化测试代码并增加异常捕获。

version 2.1.0
- 通过移除可写可执行内存片段实现反检测。

version 2.0.2:
- rpc 改进。
- 为 rpc 方法添加注解。
- 新增 AlbatrossServerApi。

version 2.0.1:
- 支持监控插件的本地变化，重新编译后自动重新注入。
- 优化 attach，基于 uid 获取应用的所有 java 进程。
- 优化插件的管理、状态切换与方法回调。
- 新增一系列插件相关 api。

version 2.0.0:
- 新增 clean api。
- 新增插件的增删改查 api。
- 支持系统插件。
- 新增 launch fast 注入模式，速度更快。

version 1.0.2:
- Java rpc 调用改进。

version 1.0.1:
- 兼容 window 系统。
- 默认不关闭 Selinux。

version 1.0.0:
- 初始版本。
