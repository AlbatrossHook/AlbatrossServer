---
name: albatross-app-plugin
description: 编写、构建、注入并热重载 Albatross Android 插件（支持按次注入换框架命名空间 --namespace/--random-namespace；hook 目标 app 或 system_server；零 ClassLoader 装载（注入不新建 loader、进的是既有 system CL，loader 表与未注入一致）；改完插件代码要 --restart 重启进程才能换类（同 pid 换不了），agent/lib 改动同样 --restart；也覆盖把框架打进 APK（embedded）的写法差异）：Java 方法 hook（@TargetClass 镜像类；静态目标必须用 @StaticMethodHook/@StaticMethodBackup/@StaticMethodHookBackup，误用 @MethodHook* 会静默不装；指令级/动态；C 侧 CModule 回调 AlbJavaHook* 与主动调用 AlbJavaCall*）、native 函数/so/PLT/系统调用、插件 so 经 albatross_plugin_entry 拿 AlbatrossApi 表、stalker 与 OceanTracker/Prybar 追踪、rwbp 内存读写监听与反检测隐藏、CModule 进程内 C 脚本（写完先 `albatross cmodule lint` 编译自检，有设备再 `albatross cmodule compile` 真编译）、load_jvm、host-mode 免 root 多开。构建注入用全局 albatross CLI（build-plugin 自动识别插件类与 gradle project 依赖并写 sidecar；另有 rpc/doctor），裸 dex 源码任意目录、无需 gradle；python 侧 import albatross 无需 PYTHONPATH/ALBATROSS_CONFIG。插件仓库：publish 发布到静态 index.json+bundle、plugin install 装到本地、inject --plugin 名字注入，AlbatrossManager 有仓库页与广播。含插件模块结构、Api/RPC、attach/launch（launch 可按进程名/组件类型过滤，共享 uid 可按包区分）、多进程覆盖与排障。
---

# Albatross App 插件开发

Albatross 插件是注入到目标进程（app 或 system_server）里、由 agent 加载的 Java dex：通过注解声明的 hook 类修改方法行为，通过 RPC 接口接受宿主机 python 脚本的调用与控制。

## 开始之前：最短路径（宿主侧已全局安装）

`albatross-server`（`albatross` CLI + `import albatross`）已 pip 全局安装。写插件**不要求在本仓库里，也不需要 PYTHONPATH / ALBATROSS_CONFIG**：

```bash
albatross doctor                                          # 包/配置/payload/adb/构建工具/设备锁 自检
albatross build-plugin <源码目录|单个.java> -o /tmp/x.dex  # javac + d8 → 裸 dex；打印插件类并写 /tmp/x.dex.json
albatross inject <包名> --plugin /tmp/x.dex --mode launch -s <serial>   # 类名从 sidecar 自动读取
# 更短：--plugin 直接给源码目录/.java，CLI 自动编译（内容指纹缓存）+识别类+注入
albatross inject <包名> --plugin <源码目录> --mode launch -s <serial>
```

插件仓库（团队内复用/分发）：

```bash
albatross plugin publish <源码目录|--dex x.dex|--apk x.apk> --name NAME --version 1.2.0 --repo ./repo
albatross repo add official https://example.com/albatross-plugins/index.json
albatross plugin install NAME            # 下载到 ~/.albatross/plugins
albatross inject <包名> --plugin NAME    # 按名字注入（默认最高已装版本，name@ver 指定）
albatross plugin install https://host/x.zip                  # 单个 bundle 直链
albatross plugin install 'https://github.com/u/p#v1' --path plugins/foo   # git 仓库
albatross plugin publish ./myplugin --name my-plugin --version 1.0.0 --repo ./repo \
  --bundle-url https://cdn/x.zip --bundle-out dist/x.zip   # 仓库只放 index，zip 托管在别处
albatross plugin install ./myplugin/src --name my-plugin   # 源码目录：先编译再装（版本取 versionName）
albatross plugin install ./out/my-plugin.dex             # 裸 dex（类名读 .dex.json sidecar）
```

- 插件源码放在**任意目录**即可（不必 `src/main/java`，也不必建 gradle 模块）；CLI 自带的 `albatross.jar` 提供 annotation/core/server/app_agent_lib/agent_lib_common/ocean 的 compileOnly 类。
- `build-plugin` 自动识别 `AlbatrossPlugin` 子类（class 扫描 + manifest），打印 `plugin class: ...` 并写 `<dex>.json`；`inject` 不传 `--plugin-class` 时读它（恰好一个入口类），多个/缺失会要求显式指定。`--require-plugin-class` 可让构建在识别失败时直接报错。**需要含该功能的版本**（4.2.0+；更稳的判据是 `albatross build-plugin --help` 里能看到 `--require-plugin-class`/`--no-metadata`）。
- 迭代开发：`build-plugin`（默认，无需 `--cache`）或 `inject --plugin <源码目录>` 按内容指纹复用 `~/.cache/albatross/plugin-dex` 下的 dex（源码/classpath/工具链没变直接命中，未改约 0.1s；`--rebuild` 强制、`--no-cache` 关闭复用；`ALBATROSS_PLUGIN_CACHE` 改目录）。
- `albatross build-plugin --json` 机器可读（含 `plugin_classes/plugin_class/plugin_class_source/sidecar`）、`--dry-run` 只打印计划；`albatross inject --dry-run` 不碰设备、先校验 dex 里确实有该类（`"class_check": "found"`）。
- 需要资源（`res/`）、多 dex（编译期）、Kotlin/AIDL 时才回 gradle（`./gradlew :模块:assembleDebug`，见 `references/plugin-module.md` 的「路径 B」）。
- **目标核心包带 `manager_namespace`（Manager 设备端命名空间，C 档）时**：Manager 会把插件 APK 解出全部 `classes*.dex` 在设备上改写，输出是**只含 dex 的单路径 zip**（不含 APK 的 `res/`、`lib/`）。插件要读自己的资源或 APK 内 `.so` 时改用**裸 dex + `pluginLib`**（有独立 lib 时服务端保留插件 own 类名不映射，native 侧按 canonical 名解析）；纯逻辑插件用 APK 也可以。
- 换到没装过包的 python/venv 时（`albatross: command not found` 或 `ModuleNotFoundError`）：`pip install albatross-server`，再 `albatross doctor` 核对。
- 设备占用：单会话使用无需处理；多会话/多脚本并发操作同一台设备时，CLI 的 `--lock` 可选启用设备锁——wheel 不打包锁脚本，需要时设 `ALBATROSS_DEVICE_LOCK=<锁脚本路径>`（或让脚本在 PATH 上），`albatross doctor` 的 `lock` 行会显示状态。

## 关键路径

| 内容 | 路径 |
|---|---|
| 宿主 CLI / python 包（已全局安装） | `albatross`（pip 包 `albatross-server`）：`albatross doctor` 自检，`import albatross` 直接可用 |
| python 驱动库源码 | 本仓 `albatross-python/`——**只在改客户端本身时用**；正常使用不要 `sys.path.insert`，否则会盖掉全局安装、出现版本漂移 |
| python 侧运行配置 | 默认 `~/.albatross/albatross_config.toml`（`albatross config show` / `path` / `set`）；正常**不需要** `ALBATROSS_CONFIG` 环境变量 |
| 本仓（AlbatrossServer） | CLI/wheel 构建脚本（`script/`）、payload 与部署资产（`resource/`：jniLibs/agent/jar/cmodule_headers/plugins）、gradle 工程 `albatross-java/`（app_agent/app_agent_lib/agent_lib_common/system_agent/plugin_demo）、README §3 快速开始 / §6 插件开发 / §7 Python API / §8 trace·hook·CModule 配方 |
| 参考插件：app 插件（最小） | `albatross-java/plugin_demo/`（DemoPlugin/DemoApi/ActivityH/PluginActivity；`resource/plugins/` 里也有打好的 plugin_demo.apk/.dex 可直接注入试） |
| 参考插件：system_server 侧 | `albatross-java/system_agent/`（SystemServerInjectAgent + 一组 system_server 内部类 hook） |
| 注解/API 官方文档 | AlbatrossAndroid 仓（github.com/AlbatrossHook/AlbatrossAndroid）`docs/`（annotation_reference / api_documentation / exception_documentation，中英双语） |
| 带测试类的 demo APK | 同样在 AlbatrossAndroid 仓构建（app=`qing.albatross.demo64` / app32=`qing.albatross.demo32`，测试类在 `qing.albatross.demo` 包）；装上后 `adb shell am broadcast -a qing.albatross.demo.RUN_TEST -p qing.albatross.demo64 --es class <类名>` 触发 |
| 逐指令 trace（AndroidPrybar 外挂） | 封装与桥构建脚本随框架开发仓提供（未含在本仓）；机制/RPC 一览见 `references/prybar-trace.md` |
| trace 定时/上限、按方法 trace 的 RPC | `set_trace_timeout`/`set_trace_max_events`/`trace_status`、`trace_java_method` 等——用法与配方见 `references/java-trace.md`、`references/native-and-stalker.md` |

## 先做四个决定

1. **hook 哪个进程？**
   - 目标 app 进程 → 普通 app 插件（本页 + `references/plugin-module.md`、`references/hook-classes.md`）
   - system_server（影响全局：包列表、权限、定位下发等）→ `references/system-server.md`
   - 其它系统常驻进程（如 `com.android.phone` 的蜂窝）→ 仍是普通 app 插件，只是按 pid 注入那个进程
   - **宿主 App 进程里跑 guest App**（免 root 多开容器、宿主 App 内置 Albatross）→ host-mode：`AppHostAgent.init/loadPlugin/driveCallbacks` + `Albatross.setCurrentApplicationOverride/setCurrentPackageNameOverride` + `AppMetaInfo.setGuest`（不创建 RPC、不覆盖崩溃处理器、不自动驱动回调），见 `references/host-mode.md`
   - **不注入、把框架直接打进 APK（embedded）** → 写法与注入不同：字段访问用 `qing.albatross.reflection` 的 `FieldDef`（`@FieldRef` 依赖运行期改写镜像字段偏移，AOT 编译过的读取方会**静默读错字段**）；调原方法优先 `@MethodHook` 或独立 backup（hook==backup 自调用在 AOT 下与版本相关：A34 可用、A29 失效）；可用 AlbatrossAndroid demo 的 `AotBackupTest`/`AotInlineHookTest` 用例思路在目标机上自查。见 `references/hook-classes.md` 的「embedded 与 injected 的写法差异」
   - **无 Java VM 的 vendor 原生守护进程**（qcrild/qcrilNrd、rild 等，只有 native 面）→ `inject_albatross(pid)` 直接注入（Java RPC 返回 DEX_NO_JVM 是预期；`get_process_pid` 按名找不到这类进程——comm 常被改名，按 ps 拿 pid），SELinux 权限用 `add_selinux_rule` 按需动态补（execmem / 部署目录 dir search / adbd connectto）；**要在这类进程装 native hook 必须先开 W^X 模式**（注入 `INJECT_WXORX` flag 或进程内 `AlbatrossSetWxorxMode(1)`——它们的 minijail seccomp 禁 RWX，默认路径会 SIGSYS 杀掉守护进程），见 `references/runtime-rpc.md` 的「注入 vendor 守护进程」节
2. **hook 哪一层？**
   - Java 方法行为 → 镜像类注解 hook（`references/hook-classes.md`）；**目标是 `static` 方法时必须用 `@StaticMethodHook`/`@StaticMethodBackup`/`@StaticMethodHookBackup`——按目标方法的 `static` 选注解，不是按 hooker 方法；写成 `@MethodHook*` 不报错但静默不装**
   - Java 方法但写不出镜像类 / 运行时才知道目标 → 指令级 `hookInstruction` 或免签名动态 `hookMethod`（`references/hook-classes.md` 末节）
   - **从 C/C++ 侧 hook/主动调用 Java 方法**（CModule 脚本或 native 插件，不写 Java 类）→
     - hook：`AlbJavaHookMethod`/`AlbJavaHookMember`/`AlbJavaUnhook` + `AlbJavaCallFrame*`（读写参数/基本类型与对象结果/`Get/SetThrowable`、跳过原方法、`InvokeOriginal` 非虚直调；`signature == NULL` 自动跳过桥方法与父类/接口被覆写方法；释放模块自动审计 `ALB_CMODULE_REF_JAVA_HOOK`；需 `Albatross.init` 已跑过，native/构造器/代理不支持）；
     - 主动调用：`AlbJavaCall`/`AlbJavaCallEx` + `AlbJavaFindClass`/`AlbJavaFindClassInLoader` + `AlbJavaDescribeException`（`cmodule_run` 守卫与 ART 安全联动，`cmodule_run_isolated` fork 子进程直接 `ERR_FORKED`）；CModule 里 `#include <jni.h>` 直接操作 Java 对象。见 `references/native-and-stalker.md` 的「C 侧 hook Java 方法」
   - Java 执行流分析（调用链/返回值/参数、方法级 trace、定时/事件数上限）→ OceanTracker，RPC 直接调或 Java 自写（`references/java-trace.md`）
   - **只追某一个 Java 方法**（"它每次调用里干了什么"：动态 hook + 进调用 arm、退出即 untrace 的单方法窗口）→ `trace_java_method`/`untrace_java_method`/`java_method_trace_status`（`references/java-trace.md` 的「按方法 trace」节）
   - native 函数参数/返回值、so 内符号、内存读写（含**分配器本体** libc `malloc`/`operator new` —— 2026-10-15 起可钩；老库上钩它会百毫秒内打死进程）→ `AlbNative.hookInstruction` / `hookNative`（`references/native-and-stalker.md`）；**目标符号是 local/hidden（不在 `.dynsym`，如 arm64 libc `__openat`）时先用 `AlbNative.resolveLocalSymbol` / C `AlbResolveModuleSymbol` 拿地址再按地址 hook**
   - **插件自带的 native so 里要用框架 native API**（hook/stalker/PLT/rwbp…）→ 导出 `int albatross_plugin_entry(const AlbatrossApi *api, void *server)`（签名同 `load_lib` 的 entry），`System.loadLibrary` 成功后框架自动把表递进来；**不要按名字 dlopen/链接 `libalbatross_base`**（注入时库名随机），写法/幂等/失败语义见 `references/plugin-module.md` 的「插件含 native so」
   - **只钩某个 so 自己发出的调用**（分析"某个 so 调了哪些 libc/libfoo 函数"、按 so 限定范围、不想动被调方代码页）→ PLT hook（GOT/导入表 hook）：C API `AlbPltHookSingle`/`AlbPltHookAll`/`AlbPltHookPartial`+`AlbPltUnhook`，从 CModule 脚本或扩展 so（`api->plt_hook_*`，AlbatrossApi v8+）调用；原函数经两阶段回调交付；**目标 so 未加载可先登记（加载后自动装，延迟语义是默认）**，与 `hookInstruction` 独立可叠加（`references/native-and-stalker.md` 的「PLT hook」节）
   - **系统调用级观察/拦截**（遍历代码找 `svc #0`/`syscall`/`int 0x80` 站点，按条件对系统调用指令装 enter-only hook，读/改系统调用号与参数；C API / CModule 可用）→ `AlbSyscallScan`/`AlbSyscallHookSite`/`AlbSyscallHookScan`（`references/native-and-stalker.md` 的「系统调用扫描 / hook」节）
   - native 执行流分析（调用序列、逐指令、覆盖率、定时/事件数上限自动停）→ stalker 追踪（Java 或 C/CModule，`references/native-and-stalker.md`）；**只读记录寄存器/访存字节时优先用下一行的内置 trace，不要先写 transformer**
   - **内存读写监听（谁动了这块内存、写/读的值是什么、盲窗丢没丢）与无痕 hook/更强的隐藏**（内核级藏注入痕迹、代码已 patch 读回原样）→ **rwbp KPM 内核模块**（需自行准备并加载，ARM64 + APatch/KernelPatch/KPatch-Next root，重启后要重装），再用 `AlbRwbpWatch*`（取值/时间戳/台账用 `AlbRwbpWatchEnableV2`/`DrainV2`/`StatusV2`）/`AlbatrossWatchMemory`（自动选内核后端）或根服务 RPC `rwbp_watch_add`/`rwbp_watch_drain2`/`support_extend_kpm`/`hide_path`/`redirect_path`（`references/native-and-stalker.md` 的「rwbp 内核模块」节）；**隐藏开启后判注入成败走 RPC 别看 maps**（RPC 连接 + ping/便宜 API 响应）；**Loader 表是否干净**用 `get_class_loader_census`（断言无 `InMemoryDexClassLoader`、agent 用的是既有 system CL、agent 与 app 的 identityHash **不同**；`references/runtime-rpc.md` 反检测节）
   - "追踪某个 native 函数并记录运行过程"（免写 listener、参数/执行寄存器、访存读/写字节（前 64 字节，可用 flags 关）、自动落盘、系统库过滤）→ 内置默认 native trace：`trace_native_function` 等 4 个 AppApi RPC；C 直连与 CModule 用 `AlbStalkerTrace*`（`Start` / `StartOffset` 偏移模式 / `StartEx` NDJSON+区间过滤，同实现同会话槽），目标 so 未加载时 `ALB_STALKER_TRACE_FLAG_DELAYED`/flags bit2 延迟登记、加载后自动开始（`references/native-and-stalker.md`）
   - **逐指令 + 寄存器/内存全流水、把函数抠出来单独跑（Unidbg dump）** → AndroidPrybar 外挂路线（`references/prybar-trace.md`，arm64）：`PrybarSession` 封装直接调（封装与桥构建脚本随框架开发仓提供，未含在本仓），桥源码当模板改
   - **不想写插件**：agent 内置 RPC 就能动态 hook 类/方法、dump 线程、重定向文件、枚举 native 函数（`references/runtime-rpc.md`）——探路阶段先用它
   - **改完插件让它生效（迭代插件时最常见）**：默认是**零 ClassLoader 装载**——插件类 define 进目标进程**既有的** loader（app 进程默认 system CL，不是 app 自己的 PathClassLoader），**同一 loader 内同名类不可重定义**，所以「内容变了」只能重启：`albatross inject <pkg> --plugin <src|dex> --restart`（`--reload` 只在 dex 内容没变时可用，等于卸钩 + 重新 new 实例；内容变了会明确报 `DEX_NEED_RESTART(22)`，不再"报成功跑旧代码"）。插件自装的动态/native/PLT/rwbp/CModule 与 `System.loadLibrary` 的 so 要在 `AlbatrossPlugin.unload()` 里自己撤（`references/inject-and-rpc.md` 的「改完插件怎么让它生效」节）
   - **不编 so，直接在目标进程里编译运行一段 C**（探路/一次性脚本/装 native hook）→ CModule RPC `cmodule_run`（运行后销毁，默认带 30s 非合作式超时）/ `cmodule_compile`+`cmodule_call`（保活）；脚本可自初始化、释放前自动清理（`alb_module_init`/`alb_module_fini` 生命周期回调，装着 hook 的常驻脚本用它替代手工卸 hook）（`references/runtime-rpc.md` 的「进程内跑 C 脚本」节）
   - **脚本写崩了 / 死循环了 / 想先"试跑"再上真身**（崩溃与超时默认被框架兜住：error 带信号名/故障地址/PC 符号化/寄存器现场，不再打死目标 app；危险脚本先 `cmodule_run_isolated` fork 子进程试跑——崩溃/死循环/副作用都隔离，确要改状态再 `cmodule_compile`+`cmodule_call`；常驻模块 `cmodule_set_timeout` 防挂。**上设备前必须先编译自检，两步硬性流程：① `albatross cmodule lint <file|-> --arch <目标架构>`——离线 clang 语法/类型检查（wheel 自带，Java 插件里嵌的 C 字符串先抽出源码从 stdin 喂入）；② 有设备再 `albatross cmodule compile <file|-> -s <serial>`——根服务 fork 子进程拿 tcc 真编译，抓 lint 查不到的未解析符号，不注入任何 app；注意它无 dlsym 兜底、注入符号不参与，32 位目标脚本仍要 `--arch arm/i386` lint**。脚本里另用 `AlbMemoryRead/AlbMemoryWrite` 与 `ALB_CHECK` 自检）（`references/runtime-rpc.md` 的「写崩了怎么办：守卫 / 超时 / 隔离试跑 / 上设备前自检」节）
   - **hook_method/dyn_hook 的结构化命中取数**（参数/返回值/this/tid，环形缓冲按游标拉取，免写观测插件）→ `hook_events_enable/status/pull/clear`（`references/runtime-rpc.md` 的「hook 命中记录」节）
   - **python 驱动收插件广播**（漏声明 @Broadcast 不再断连；服务端广播表 typed 自动发现；事后 register_broadcast_handler）→ 驱动侧已自动，写法见 `references/inject-and-rpc.md` 的「收插件广播」节
   - **python/java 侧没声明 RPC 方法**（CModule `AlbatrossRegisterRpcServer` 运行时注册、服务端新增方法）→ 按 `MSG_APIS v2` 签名动态调用：python `client.call_dynamic(name, *args)` / `client.<name>(...)` 自动绑定，`flush_api()` 后可见；Java `UnixRpcClient.callDynamic(name, args...)` / `callDynamicWithSignature`，`refreshApis()` 后可见；void 返回只发包不等响应（返回 None/null），无签名的老服务端方法仍需声明（`references/runtime-rpc.md` 的「进程内跑 C 脚本」节）
   - **进程重启后恢复武装现场**（cmodule/hook/trace 的 RPC 调用序列自动重放）→ `start_arm_recording`/`replay_arm`/`Device.replay_arm_scripts`（`references/inject-and-rpc.md` 的「武装记录与重放」节）
   - **高危 RPC（如 stalker arm）卡死不再挂死服务端**→ `trace_native_function` 已走异步（`MSG_ASYNC_CALL`，服务端超时代答 RPC_JOB_TIMEOUT/过载 RPC_JOB_OVERLOAD）；新高危方法标 `@AsyncRpc` + python `@rpc_api(is_async=True)`（`references/native-and-stalker.md` 的「异步 RPC」节）
   - **目标进程没有 Java VM**（纯原生进程：`load_dex`/Java hook 返回 `DEX_NO_JVM`）→ 先 RPC `load_jvm` 在目标进程里把 JVM 建起来，之后 Java 插件/dex/hook 全部可用（`references/runtime-rpc.md` 的「无 Java VM 的进程」节）
   - **插件分发/复用**（发布到静态仓库、按名字安装与注入、Manager 从仓库中心下载）→ `references/plugin-module.md` 的「插件仓库（发布 / 安装 / 按名注入）」节；协议细节见 `albatross-cli` skill 的插件仓库部分
3. **注入时机？**
   - **attach**：app 已在运行，注入即生效，但 Application/早期逻辑已执行完（读状态、动态控制够用）
   - **launch**：app 冷启动、逻辑加载之前注入，能 hook 到 `Application.onCreate`、`attachBaseContext`、静态初始化
   - **launch 过滤**：`device.launch(pkg, processes='main')` / `component_types=ComponentType.ACTIVITY`（`albatross.launch_filter.ComponentType` 枚举，字符串也兼容）只拦截匹配的进程/启动原因（`processes='!<pkg>'` 排除主进程；共享 uid 可按包区分）。组件类型是**进程创建原因**，被过滤的进程之后被 Activity 启动不会补注入，`restart` 跳过类型判
   - 详见 `references/inject-and-rpc.md`
4. **要不要 RPC 控制？** 插件不是只能被动 hook——声明 Api 接口后，宿主机 python 可以随时调用插件方法、收插件广播。

## 最小插件骨架（五要素）

以 `plugin_demo` 为模板（位置 `albatross-java/plugin_demo/`）：

> **用全局 CLI 时只需要后三项**（Plugin 类 + Api 接口 + hook 类）：不用建 gradle 模块、不用写 manifest——裸 dex 的插件类名由注入命令的 `--plugin-class` 显式给出。前两项只有在要打出可安装 APK（配置界面/资源）时才需要。

1. **gradle 模块**：`com.android.application`，依赖五件套全部 `compileOnly`（运行期由宿主进程提供）：

```kotlin
dependencies {
    compileOnly(project(":annotation"))
    compileOnly(project(":core"))
    compileOnly(project(":server"))
    compileOnly(project(":app_agent_lib"))
    compileOnly(project(":agent_lib_common"))
}
```

2. **AndroidManifest.xml** meta-data（框架靠它识别插件 APK）：

```xml
<application>
    <meta-data android:name="albatross_plugin" android:value="true" />
    <meta-data android:name="plugin_name" android:value="DemoPlugin" />
    <meta-data android:name="plugin_class" android:value="qing.albatross.plugin.app.DemoPlugin" />
    <meta-data android:name="plugin_description" android:value="……" />
    <meta-data android:name="plugin_author" android:value="…" />
</application>
```

3. **Plugin 类**：`extends AlbatrossPlugin implements XxxApi`，构造器签名必须是 `(String libName, String params, int flags)`，在 `load(UnixRpcInstance agent)` 里 `agent.registerApi(this, XxxApi.class)`。

4. **Api 接口**：方法名 Java 侧 camelCase ↔ python 侧 snake_case（框架自动转换）；服务端主动推送的方法加 `@Broadcast`；大结果返回 JSON 字符串。

5. **hook 类**：`@TargetClass` 镜像类 + `@MethodHookBackup` 方法（方法体内同名递归调用 = 调原方法），用 `Albatross.hookClass(XxxH.class)` 应用：

```java
@TargetClass(Activity.class)
public class ActivityH {
  @MethodHookBackup                    // 实例目标（Activity.onResume 非 static）
  static void onResume(Activity thiz) {
    onResume(thiz);                    // 调用原实现
    DemoPlugin.plugin.send(thiz.getClass().getName());  // native 方法，推给宿主机
  }
}
```

**静态目标换 `Static` 前缀注解（最容易静默踩的坑）**：选注解看**目标方法**的 `static` 修饰符，不看 hooker 方法自己写没写 `static`——hooker 几乎总是 `static`（实例目标也一样，首参收 `thiz`，仍用 `@MethodHookBackup`）。目标方法是静态时用 `@StaticMethodHook` / `@StaticMethodBackup` / `@StaticMethodHookBackup`，hooker 方法 `static` 且**不收 thiz**：

```java
@TargetClass(className = "com.target.app.CoreLogic")
public class CoreLogicH {
  @StaticMethodHookBackup                 // 静态目标 → 带 Static 前缀
  static boolean isVip(String name) {     // 签名 = 目标参数，没有 thiz
    return isVip(name);                   // 同名调用 = 调原方法
  }
}
```

误用 `@MethodHook`/`@MethodBackup`/`@MethodHookBackup` 打静态目标**不报错**：框架按实例方法处理，把 hooker 的第一个参数当 `thiz` 剥掉再去查目标方法，查不到就跳过——`hookClass` 返回数比预期少、目标方法静默不生效（logcat TAG `Albatross` 里只有一行 `Cannot find target method for <hooker方法>`，少数路径是 `Cannot find target method argument for ...`）。判据与全套对照见 `references/hook-classes.md` 的「静态 vs 实例」。

生命周期回调在哪个时机被调、hook 放在哪个回调里装，见 `references/plugin-module.md`；hook 注解的完整用法见 `references/hook-classes.md`。

## 构建与注入

### 构建：全局 `albatross build-plugin`（首选，零配置）

```bash
albatross build-plugin /path/to/myplugin/src -o /tmp/myplugin.dex
albatross build-plugin /path/to/myplugin/src --json      # output/classes/size/tools（脚本消费）
albatross build-plugin /path/to/myplugin/src --dry-run   # 只打印 javac + d8 计划
```

- 自带的 `albatross.jar` 已含全部 compileOnly 框架类，**普通插件零参数可编**；JDK / Android SDK / build-tools(d8) 自动探测。
- 默认产物在源码旁边（目录 `foo/src` → `foo/src.dex`），`--min-api` 默认 26、`--java-version` 默认 8（**下限**：经 Gradle `project(...)` 参与编译的模块各按自己 `sourceCompatibility`——框架模块是 Java 17，`instanceof` 模式匹配不会再把 `-source 8` 编炸）；`--classpath`/`--framework-source` 补额外依赖。
- 源码目录没有 `plugin.json` 时，`plugin install <目录>` 自动编译并按 `AndroidManifest.xml` 的 `plugin_name/plugin_description/plugin_author/plugin_support` 填元信息（`--name/--version/--description/--author/--support` 可覆盖）。
- **工程内 gradle 依赖自动处理**：从最近的 `settings.gradle(.kts)` + 模块 `build.gradle(.kts)` 读 `project(":x")`——`implementation`/`api` 的源码递归编进 dex，`compileOnly` 只进 javac classpath（不进 dex）；`--no-gradle-deps` 关闭，`--gradle-settings PATH` 指定构建根。**`flatDir` 仓库自动进 classpath**（`dirs(...)`/`File(rootDir.parentFile, "resource/jar")`/变量引用都认；其中的 jar 与 AAR 的 classes.jar 排在 CLI 自带 `albatross.jar` 之前——工程自己的框架 AAR 与源码配套），其余外部坐标（`"g:a:v"`）仍需 `--classpath`。
- **不吃**：`res/` 资源（不生成 R.java/BuildConfig）、Kotlin/AIDL、**编译期多 dex**——这些回 gradle（运行期加载 APK 时多 dex 是支持的，反检测内存加载也会把 `classes*.dex` 全部解出）。
- 框架更新了 annotation/core 而 CLI 自带 jar 还是旧版时编译会报缺符号：从本仓重建 wheel 重装（见 `references/plugin-module.md` 的「版本漂移」）。

### 注入：CLI 一条命令或 python API

最快闭环（不写 python）：

```bash
albatross inject <pkg> --plugin /tmp/myplugin.dex --mode launch -s <serial>
# 类名默认从 /tmp/myplugin.dex.json（build-plugin 写的 sidecar）自动读取；
# 多个入口类/没有 sidecar 时再显式 --plugin-class qing.example.MyPlugin；--dry-run 先校验
albatross rpc <pkg> -s <serial> -c 'info'      # 连已注入进程；-c 可重复，-i 进交互控制台
```

需要复杂编排时用 python（完整流程见 `references/inject-and-rpc.md`）：

```python
import time
import albatross                       # 全局安装：无需 PYTHONPATH / ALBATROSS_CONFIG
# 先跑 `albatross doctor` 确认 package/resources/adb/build tools 正常

DEVICE_ID = "<serial>"                 # 多设备必须带序列号
pkg = "target.package"
PLUGIN_DEX = "/tmp/myplugin.dex"       # CLI 产物；或 xxx-debug.apk
PLUGIN_CLASS = "qing.example.MyPlugin" # 源码目录注入会自动识别；预编译 dex 才需要显式传入

device = albatross.get_device(DEVICE_ID)

# attach 模式（时机晚;app 的早期逻辑已执行完）
# 前置:进程要在跑、且要是干净的 —— 先 stop_app + start_app 再注入;
#      attach 返回 [] 表示"没有任何进程成功";失败原因会打进日志(阶段 + 设备端返回码),
#      要程序化处理就传 raise_on_fail=True 直接抛 AttachFailed,见 references/inject-and-rpc.md
device.stop_app(pkg); time.sleep(1)
device.start_app(pkg); time.sleep(4)
plugin = device.register_plugin(PLUGIN_DEX, PLUGIN_CLASS)
device.attach_with_plugin_ids(pkg, [plugin])      # 多进程 app 要按 pid 逐个注入，见 inject-and-rpc.md

# launch 模式（app 未起；时机早，app 逻辑加载前注入）
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS)      # 经 system_server 拦截冷启动
device.launch_fast(pkg, PLUGIN_DEX, PLUGIN_CLASS) # 注册 uid 插件规则后重启 app
# 只注入部分进程 / 只在 Activity 拉起时注入（launch 二级过滤，见 inject-and-rpc.md）
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS, processes='main', component_types='activity')

# 只注入 app_agent（调试：直接用内置 RPC，不写插件）——插件参数传 None
device.attach(pkg, None, None)                     # 或 device.launch(pkg, None, None)

# 建 RPC 通道
client = device.client
pid = client.get_process_pid(pkg)
port = device.get_forward_port("localabstract:" + client.get_address(pid))
app_client = MyApiClient(port, name="test", timeout=30)   # Api 镜像类定义见 inject-and-rpc.md 最小流程
```

system_server 插件用 `device.load_system_plugin(PLUGIN_DEX, PLUGIN_CLASS)` 加载，插件在 `onAttachSystem` 里装 hook —— 完整做法见 `references/system-server.md`。

按次换框架命名空间：`attach/launch/launch_fast/register_plugin(..., namespace="kq7m.zz9pr2")` 或
CLI `--namespace`/`--random-namespace`（主机侧重写 agent+插件 dex，预编译插件也能换名；同进程
只能一个命名空间，换名要 `--restart`）—— 详见 `references/inject-and-rpc.md`「按次注入命名空间」。
非 canonical 命名空间下**框架类名/包段和插件作者自己的类名都会变**（方法名不变）：分析堆栈时
先用 `albatross namespace show --package <pkg>` 确认进程实际命名空间，再用
`albatross namespace map --decode` 反查，判据与边界见 `references/troubleshooting.md` §5.1。

## 先探路，再固化（推荐顺序）

不知道目标该 hook 什么时，**别急着建插件模块**：agent 注入后内置 RPC 就能动态 hook 类/方法、开 trace、dump native 函数（`references/runtime-rpc.md`）。用 RPC 验证"hook 这个点确实能拿到数据"之后，再把逻辑写成插件固化下来（长期运行、需要复杂状态、需要 native/so 能力时）。

遇到注入失败、hook 不生效、崩溃，先查 `references/troubleshooting.md`（按症状分类，含 hooker 结构异常与日志取证）。

## 工作流

1. 明确 hook 目标（类/方法/字段）→ 确认它在哪个进程、什么时机执行 → 选 attach 或 launch。
2. 写 Plugin 类 + Api 接口 + hook 类（纯 Java 插件不需要 gradle 模块/manifest，源码目录随意）。
3. `albatross build-plugin <源码目录> -o /tmp/x.dex` 构建裸 dex（同时打印插件类、写 sidecar）；要资源/编译期多 dex/Kotlin/AIDL 才回 gradle。
4. 注入并验证：先 `albatross inject ... --dry-run` 校验类，再 `albatross inject`（类名默认从 sidecar 读；或 python `device.attach/launch`）→ 建 RPC 通道 → 调 API。
5. **验证注入成功的标准是"真调一次便宜的插件 API"**（如返回状态字符串的方法），不要靠客户端侧 API 表是否为空判断——空表是真机上踩过的误判。开了反检测/KPM 隐藏时判据不变（RPC 连接 + ping/便宜 API 有响应），**不要换用 `/proc/<pid>/maps`**——隐藏生效后 maps 里查不到注入痕迹是预期，不是注入失败。

## 参考文件

| 文件 | 何时读 |
|---|---|
| `references/plugin-module.md` | 新建插件模块、写 Plugin 类/Api 接口、生命周期回调选择、构建两条路（全局 CLI / gradle）与产物自检、native RPC 桥 |
| `references/hook-classes.md` | 写 hook 类（@TargetClass/@MethodHookBackup/@FieldRef；**静态目标用 @StaticMethod* 前缀注解**）、hook 框架 API、指令级/动态 hook、命中记录通道（hook_events_*） |
| `references/runtime-rpc.md` | **不写插件**：用 agent 内置 RPC 动态 hook 类/方法、dump 线程、重定向文件、枚举 native 函数、进程内编译运行 C 脚本（CModule RPC，崩溃/死循环默认兜底：守卫返回带信号名/故障地址/PC 符号化的 error、cmodule_run 带 30s 超时；cmodule_run_isolated fork 试跑、cmodule_set_timeout 防挂、`albatross cmodule lint` 上设备前自检、AlbMemoryRead/Write 安全带 API）；hook 命中记录环形缓冲（hook_events_*，免写观测插件）；**注入 vendor 原生守护进程（qcrild/qcrilNrd，无 Java VM）与 SELinux 动态规则接口 add_selinux_rule**；反检测与注入 flags（**反检测下插件 dex/APK 从内存加载，支持多 dex APK**；**rwbp KPM 级隐藏与跨进程内存监视 RPC**；**隐藏开启后判断注入成功：RPC 判据链，禁看 maps**） |
| `references/java-trace.md` | Java 方法级 trace：RPC（set_trace_scope/trace_return/trace_keyword/set_trace_timeout/trace_status）、OceanTracker 自定义 sinker、hook_method 单点观察、定时追踪工作流；trace 日志的落盘格式（行形态/文件命名/分卷）与取回（flush_log/pull/se_logger 隔离/logcat 兜底） |
| `references/native-and-stalker.md` | hook native（hookInstruction/hookNative、符号与内存读写）、stalker 代码追踪（followFunction/transformer/callout、include/exclude、timeout/maxEvents 窗口与 STOPPED 事件）、内置默认 native trace（trace_native_function 等 4 个 RPC：免写 listener 追踪 native 函数，寄存器级记录+访存读/写字节(mem 行)+系统库过滤+自动落盘，**异步执行/超时代答**；同一实现暴露为 native C API `AlbStalkerTrace*`(C/CModule 直用)与延迟登记(flags bit2，目标 so 未加载也能先等) ）、**rwbp 内核模块（内存读写断点 + 无痕 hook/内核级隐藏；模块需自行准备）** |
| `references/inject-and-rpc.md` | 写 python 驱动：attach/launch 注入、**按次注入命名空间（namespace=/--namespace）**、多进程与 launch 回调、RPC 通道、广播（**typed 自动发现，漏声明不断连**）、**武装记录与重放（进程重启自动恢复现场）**、常见坑 |
| **`albatross-cli` skill（另一个 skill）** | **只操作不写插件**：CLI 全命令地图、`--json` 机器接口/退出码、多进程选择、设备锁、控制台行为、插件仓库、build-info 溯源——驱动/排障/脚本化时用它，别在本 skill 里找这些 |
| `references/host-mode.md` | **宿主 App 进程内跑 guest App**（免 root 多开容器）：`AppHostAgent.init/loadPlugin/driveCallbacks`、guest 身份 override、不建 RPC/不覆盖崩溃处理 |
| `references/system-server.md` | 写 system_server 插件（参考 `albatross-java/system_agent/`） |
| `references/prybar-trace.md` | **逐指令 trace（AndroidPrybar/Unicorn VCPU，外挂，arm64）**：`PrybarSession` 封装用法、桥的 `pb_*` RPC 一览、改桥模板、产物解码、**四条**硬约束与排障 |
| `references/troubleshooting.md` | 注入失败、hook 不生效、崩溃、hooker 结构异常、日志取证——**排查问题时先读它** |

## 兼容性底线

- 目标 app 与所在系统是 **Android 8.0–17（API 26–37）**（API < 26 不支持，框架会主动拒载）；可能面对**异常（厂商定制）系统**——尽量兼容 Android 26（8.0）及以上，**必须**兼容 Android 29（10）——遇到与 AOSP 不同的类名/布局/符号要优雅降级，不能崩。
- hook 系统类/方法一律版本容错：`@TargetClass(required = false)`、`className` 多候选数组、探测失败降级（写法见 `references/hook-classes.md` 的坑一节）；system_server 插件尤其如此（`references/system-server.md`）。
- 涉及 ART/native 内部符号时，符号随版本改名/搬家：一律 `AlbDlsym` + 多候选名回退（解析失败返回错误码降级）；要核对某版本符号是否存在与叫什么名，可在目标设备上直接探测，或对照同版本 AOSP 源码/符号表（android.googlesource.com）。同版本**厂商变体**（EMUI/MIUI 等）可能与 AOSP 布局不同，多候选 + 能力探测双保险。
- 核对某版本系统类/隐藏 API 的真实签名与实现，对照对应版本的 AOSP 源码（`frameworks/base`、`libcore`；ART 内部看 `art/runtime`；android.googlesource.com 按 android-<version> 标签取），**先读实现定语义再写适配**，不要凭记忆或单个版本推断。

## 发现框架问题（bug / 需求）

用本 skill 开发时，如果确定问题出在 hook 框架自身（已排除用法、目标 app、ROM 因素），或框架能力不足但可在框架内实现——请到 AlbatrossServer 仓（github.com/AlbatrossHook/AlbatrossServer）提 issue，不要只留在对话里：

- 报告要可离线定位：环境（框架版本、设备 ROM/API/ABI、注入方式与 flags）+ 最小复现步骤与复现率 + 原始证据（tombstone/logcat/日志片段）+ 已排查项与排除结论 + 怀疑点 + workaround。
- 证据分级：直接观察 / 推断 / 待验证分开写。
- 提交前先排除误报：用法问题先查 `references/troubleshooting.md`；对照组换设备/换 app 复验；已声明限制不算新 bug，但"行为与声明不符"要记并引用声明出处。
- 先搜仓库已有 issue，重复的补充到原 issue；修复/实现后在原 issue 回填版本与结论。

## 维护本 skill

新增/变更 hook 能力、RPC、注入链路后，除更新对应 reference 外，**必须把新功能关键词写进本文件的「hook 哪一层」路由，并把最能说明"何时用"的短词补进 `description` 的前 250 字符**（description 有 1024 上限，见下）——AI 只根据这两处决定是否触发与读哪份 reference，只写进深层 reference 等于没写。涉及 API 的描述要对照源码/可运行 demo 核实，不留过时说法。

宿主侧命令默认按**全局安装**（`albatross` CLI + `import albatross`）写，示例要能在仓库外直接跑；只有必须进仓库的步骤（gradle 模块、wheel 构建脚本、源码级调试）才写仓库路径，并说明为什么必须进仓库。

**ZCode 的 skill 扫描有两条硬限制**（2026-10-25 定位，超限静默丢弃、不报错）：frontmatter `description` 超过 **1024 字符会整条丢弃**（skill 不出现在可调用列表——`albatross-app-plugin` 此前 3375 字符，长期未被加载）；会话里的 skill 列表每条只展示 description 的**前 250 字符**。因此 `description` 必须 ≤1024，前 250 字符放最关键的身份与触发词；完整能力清单写在本页的「hook 哪一层」与 references 里，不要往 description 堆。
