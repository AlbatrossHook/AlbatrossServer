# 排障

症状 → 原因 → 处置。按"注入 → hook 生效 → 崩溃 → 取证"顺序查。

> 如果排查后确认**问题在 hook 框架自身**（已排除用法/目标 app/ROM 因素），到 AlbatrossServer 仓（github.com/AlbatrossHook/AlbatrossServer）提一份 issue（含最小复现 + 原始证据 + 已排查项），别只留在会话里；本文件里"既有问题"标注的行为**与描述不符**时同样要记。

## 1. 注入阶段失败

| 症状 | 原因 | 处置 |
|---|---|---|
| `attach`/`register_plugin` 返回空 | 目标没起干净、manager 缓存旧状态 | **先读 `attach` 打出的失败汇总**（2026-10-04 起：每条给出"阶段 + 设备端返回码 + 处置提示"，`process`=没进程/包名错、`inject_albatross`=注入阶段、`load_plugin`=加载阶段）；再 `stop_app`+`start_app`+sleep 后重试 2-3 次；要程序化处理传 `raise_on_fail=True` 让它抛 `AttachFailed` |
| 注入成功但行为没变 | **进程里已加载过同路径插件 dex** → 跳过不重载 | 重启目标进程，或拷一份唯一文件名的 dex 再注入 |
| 拿不到插件 RPC 地址 | 设备侧 manager 的旧规则插件占了 `get_address(pid)` 地址（`com.android.phone` 这类进程实测踩到） | 改用 plain 注入 `device.attach(pkg, dex, class)`，不要先 `add_plugin_rule` |
| 连上 socket 但调 API 全失败 | 连到了非插件 socket | **以"真调一次便宜 API 返回正常"为唯一判据**；客户端侧 API 表为空不能作为判据（会误杀好连接） |
| 反检测/KPM 隐藏开启后，`/proc/<pid>/maps` 里找不到 albatross/memfd/插件痕迹 | 不是注入失败——`FLAG_ANTI_DETECTION`/`InjectFlag.MEMFD`/KPM 隐藏本来就把这些映射从 maps/smaps/路径 syscall 里藏掉，查不到是预期 | **判据换 RPC，别看 maps**：`client.get_address(pid)` 非空（manager 实例表，不读 maps）→ forward → client 构造（握手失败即抛异常）→ `client.ping()`/真调一次便宜 API；辅助取证 `is_injected(pid)`。判据链见 runtime-rpc.md「隐藏开启后如何判断注入成功」 |
| 插件类加载失败 | manifest `plugin_class` 写错、或类没打进 dex | `strings`/`dexdump` 查产物里有没有这个类；对照 manifest meta-data |
| `load_plugin` 返回 `DEX_INIT_FAIL`/`DEX_CLASS_NO_FIND`，日志有 `NoClassDefFoundError: <ns>/agent/AlbatrossPlugin` | 进程已按**另一个**命名空间注入（agent 是进程级单例），本次插件却按新命名空间重写 | 同一进程只能一个框架命名空间：`device.current_agent_namespace()` 看设备记录，用 `--restart`（或显式 `--namespace <旧值>`）让进程按新命名空间重启后再注入；框架在失败汇总里会给出 `agent/plugin namespace mismatch` 提示 |
| `load_system_plugin` 返回 `DEX_INIT_FAIL`，logcat 里 `ClassNotFoundException: <插件类>` + suppressed `NoClassDefFoundError: Lqing/albatross/agent/AlbatrossPlugin;` | 设备核心包是**改名核心**（`namespace.json` 的 `manager_namespace` 非 canonical），system_server 里的框架类是 `<ns>.*`，而插件 dex/类名是 canonical；`legacy dex loader mode` 那行是正常日志，真正的失败是父类解析不到 | 升级到新版客户端（`load_system_plugin` 自动探测系统 agent 命名空间并改写插件）；或显式 `device.load_system_plugin(..., namespace='<ns>')`。判据：`device.get_agent_namespace(system_server_pid)` / `unzip -p /data/local/tmp/albatross-core.zip resource/namespace.json` |
| `load_system_plugin` 返回 `DEX_SEND_ERR`（不是 6），或重启 system_server 后系统插件全失败 | 根服务拿不到 system_server 客户端：agent 半死。常见原因=旧客户端用设备记录里的随机命名空间下发 app agent，而旧服务端误拿它当 system_server 的 core 类（`albatross_class_name`），该类在 system dex 里不存在 → `RegisterNatives` 失败（logcat：`Failed to register native method` + `No implementation found ... getRuntimeISA`） | 升级客户端 + `albatross_server`（服务端从 system dex 派生 core 类，客户端以运行中 system_server 实测命名空间为准、载荷不一致时拒绝覆盖）。现场恢复：装匹配核心 → `device.set_agent_namespace('qing.albatross')` → `stop`/`start`。判据：`get_agent_namespace` 返回 init 类名而不是命名空间 |
| `inject --reload --namespace ...` 报 "cannot change the framework namespace of a running process" | agent 一旦加载，命名空间就固定了；`--reload` 仅在同 dex 进程内重连 | 要换名或换插件代码用 `--restart` / 冷启动（`--mode launch`）；同 dex 重连就别传 `--namespace` |
| `pid X is running framework namespace 'A', but this injection targets 'B'` | 该进程实际已按 A 注入（agent 是进程级单例；可能由别的客户端/Manager 或旧部署注入，设备记录可能是 B） | 要换名就 `--restart`（或 `--namespace A` 复用 A）；先 `device.get_agent_namespace(pid)` / `albatross namespace show --package <pkg>` 确认真实值 |
| 注入报包名/uid 相关错 | 多进程 app 只注了主进程 | 循环 `get_java_processes_by_uid` 的每个 pid（见 inject-and-rpc.md） |
| Android 17 / API 37 设备（含 16KB 页镜像模拟器）注入稳定 `FAIL(-2)` | 老框架内置 libsepol 读不了 Android 17 的策略格式 → SELinux 补丁整体 no-op → 注入失败。**与 16KB 页无关**（初判已改） | 升级到已同步 Android 17 策略格式的框架版本（libsepol 策略镜像格式随内核/Android 演进，内置 libsepol 必须跟上） |
| 注入后崩（如 `NoSuchMethodError: AppInjectAgent.loadLibrary(...)`）或行为与当前源码不符 | 客户端推送的是 **resource 目录里的旧 lib / agent dex**——库与 dex 不同版本就会这样；陈旧 resource 还可能把设备上较新的部署换回旧的 | 先刷新部署（用当前构建产物/新 release 的 resource 重推）再注入；核对 `md5sum /data/dalvik-cache/arm64/lib<name>.so` 与本地 resource 一致（客户端推送前会告警 + 备份 `.bak`；`ALBATROSS_LIB_DOWNGRADE=refuse` 可直接拒绝推送）。**原生扩展 so（如 Prybar 桥）还会因表字段不足被 `AlbatrossApiCheck` 拒绝，日志有原因** |

## 2. hook 装了但"不生效"

- **某个方法"装了但没生效"、`hookClass` 返回数比预期少（无异常）→ 第一件事查 static 注解**：目标是 `static` 方法却写了 `@MethodHook`/`@MethodBackup`/`@MethodHookBackup`。这三者的 `isStatic` 默认 `false`，框架把静态 hooker 的**第一个参数当 `thiz` 剥掉**再按"方法名+剩余参数"查目标方法，查不到就静默 `continue`——logcat（TAG `Albatross`）只有一行 `Cannot find target method for <hooker方法>`（少数路径是 `Cannot find target method argument for ...`）；目标有"同名、少一个参数"的重载时会装到**那个重载**上（更隐蔽）；0 参静态 hooker 会直接抛异常（`HookerStructErr("An instance method must have at least one parameter to save this")` 或数组越界）。判据：`Albatross.getMethodHookCount(目标方法)` 为 0，或 `hookClass` 返回值少 1。修法：换 `@StaticMethodHook`/`@StaticMethodBackup`/`@StaticMethodHookBackup`，hooker 方法保持 `static` 且**不收 thiz**。对照表见 hook-classes.md「静态 vs 实例」。
- **目标方法/字段的执行时机在注入之前**：attach 只能影响之后的调用。典型是类静态初始化时读走的静态字段（设备指纹等）——改用 launch 模式 + 直接写字段（见 hook-classes.md 的 StaticFieldDef）。
- **被 AOT/JIT 内联**：注解加 `targetExec = ExecutionOption.INTERPRETER`（`= DECOMPILE = 8`，强制解释执行；`DO_NOTHING = 0` 只是"不做额外编译"，**不**反编译）；或注入时带 `AlbatrossInitFlags.FLAG_NO_COMPILE`；阈值保持默认 32（`Albatross.getInlineMaxCodeUnits()` 可读；旧版 agent 自己设成 20，21–32 code unit 的靶方法会被漏掉）。trace 采样不全也是这个原因。
  - **"装钩之前就被内联的调用方"只有 decompile 一条路**（2026-10-27 起框架默认做，覆盖 boot 类目标与 `Base b = new Derived(); b.f()` 这种按基类写的调用点）。诊断三板斧：`Albatross.log` 里的 `inline-prevent: target=... found=N queued=M`（`found=0` = 没发现调用方）、`Albatross.getMethodEntryKind(调用方)`（还停在 `ENTRY_AOT`/`ENTRY_JIT` 说明没被 decompile）、`Albatross.getJitInlineGate()`（bitmap=0 表示编译期内联门槛一个符号都没解析到，这一版只剩 `kAccCompileDontBother` 兜底）。
  - **debug 包上复现不出来是正常的**：ART 对 java-debuggable 进程整体关闭内联、也不用 app 的 AOT 代码，内联问题只出现在 release / 非 debuggable 包上。
- **`Albatross.compileMethod` 返回 false / `compileClass` 返回 0（静默不编译，无报错）**：2026-10-04 之前的框架在两类环境上必然如此——① Android 17（API 37）：ART 给 `Jit::CompileMethod` 多了一个形参，老符号解析不到；② Android 10–13：编译请求的写锁用非阻塞抢锁，后台一有 ART 自身的 JIT 编译就放弃。排查：`adb logcat -s Albatross` 看 `jit compileMethod: R=.. S=.. X=.. kindShifted=..` 是否解析到变体；升级到含这两个修复（JIT 编译符号随版本漂移、编译写锁 trywrlock）的版本即可。另：对静态方法的**首次**编译请求可能被 ART 拒绝（声明类尚未"可见初始化"，ART 同时异步请求初始化），重试一两次即可。
- **hook 装好后"自己消失了"（调用又返回原方法的返回值，无报错）**：宿主进程做了这些动作之一时会触发 ART 批量重写方法 entry，把我们的 hook trampoline 换回解释桥——`Debug.startMethodTracing()`（方法跟踪）、调试器 attach/detach、任何 entry/exit 仪器化需求。**2026-10-04 之前的框架版本在 Android 16/17 上必然如此**（ART 把 `InitializeMethodsCode` 改名 `ReinitializeMethodsCode`、框架守卫没跟上，现已修）；Android 15 及以前一直有守卫。识别：`Albatross.entryPointFromQuickCompiledCode(target)` 从 trampoline 地址变 0，同进程里**未 hook 的 JIT 方法** entry 也一起变 0。规避：在 16/17 上别在 hook 存活期间开方法跟踪/挂调试器；`Albatross.hookClass` 重挂可恢复。
- **目标类还没加载**：`@TargetClass(pendingHook = true)` 等类加载时再挂，或把 `Albatross.hookClass` 挪到更晚的回调。pendingHook 的落地依赖 ART 的类初始化回调（现行框架：`ClassLinker::InitializeClass` → native `classInitCallback`；≤14 另有一条 `FixupStaticTrampolines` 路径）。**2026-10-27 之前的框架在 Android 15+ 上这条回调完全不触发**（15 起 Fixup 调用点被 LTO 内联）→ 症状是 `hookClass` 返回 0、类后来也加载并初始化了，但方法上始终没有 hook（静默、无日志）。处置：升级框架；一时不能升级就在 dex 加载后（拿到 Class 时）显式再 `Albatross.hookClass(hooker, loader, targetClass, null)` 一次。排查时用 `getMethodHookCount(目标方法)` 判"到底装没装"，别只看 `hookClass` 返回值。
- **签名不匹配**：参数/返回类型对不上导致 hook 失败——看 `hookClass` 返回码（正值=成功数，`CLASS_ALREADY_HOOK` 等是负常量），或 `find_method`/`get_class_methods` 先确认真实签名。
- **方法随版本搬家/改名**：`className` 数组多版本 + `required=false`（缺了也不整体失败），多个候选类都挂同名 hook。
- **hook 到了但读不到预期值**：先怀疑"值的来源不是你 hook 的那条链路"——用 audit/dump 类 RPC 把同类数据的多条通道都读出来对照（audit/dump 类 API 就是这个设计目的）。
- **按偏移的延迟 hook 判 FAILED（`DelayedHookRecord.getState()==FAILED`，日志 `state=2`）**：vaddr 基准算错了。offset 的基准是**模块 load bias（`dl_iterate_phdr` 的 `dlpi_addr`）**，用 `DlInfo.getModuleBase()` 或 `dl_iterate_phdr` 取；**不要用 `dladdr` 的 `dli_fbase`**——16KB 页设备（Android 17 实测、"16k:" 匿名重映射）上它比 load bias 低 0x2000，算出的地址落到隔壁 rw 页被判"不可执行"（框架对偏移落点做可执行性检查，宁拒不挂）。
- **挂"函数中段"偏移的 instrument 钩：enter 有、leave 没有**（`hits` 在涨但 leave 回调一次不到）。原因：挂钩点之前的指令已把真实返回地址存进目标自己的栈帧，框架的 leave 陷阱种的是"进入目标时保存的那份返回地址"，目标的返回路径不经过它 —— **中段挂点收不到 leave 是设计语义，不是没生效**。处置：观测型用法**只挂 enter 监听器**（需要"配对"的逻辑挪到真入口/退出点）；别指望中段挂点收到 leave。**「只挂 enter」= `onLeave` 传 `null`（C 侧传 0），不要传一个空实现**——空实现同样会注册 leave 监听器、照样把陷阱装上（`hookInstructionDelayed` 的 Java 桥现已按 null 跳过注册）。（真入口钩不受影响。）框架行为：**2026-10-14 起** arm64 会在装钩期判定站点形态、把这类站点自动降级为 enter-only（条目不泄漏、`on_leave` 不触发，装钩时 `AlbLog` 告警一行说明）；升级前的老库上，中段站点 + `on_leave` 会**每命中一次泄漏一条**该线程的调用栈条目，且与任何真入口站点的 leave 同进程共存时会在"入口→(嵌套中段)→入口返回"序列上**直接崩**（用毒化后的返回地址恢复控制流）——见到这类崩溃先升级框架，或把中段站点改成 enter-only。
- **（旧版本框架）中段/窗口里含调用的偏移上装 instrument 钩，钩点首次执行即 `SIGILL`**：老实现把 `bl` 重定位成 `ldr lr,=目标; blr lr`，**跳板内地址**成了被调方看到的返回地址；读自己返回地址算续跑地址的目标（自校验/不透明跳转家族，如 metasec）跳进跳板尾部零区。判据：`signal 4 (SIGILL, ILL_ILLOPC)`、`pc == x1 == lr + 0x38`、backtrace 只有一帧 `/memfd:jit-zygote-cache`。**已修**（`bl`/`blr` 按"链接地址保真"改写，2026-10-13）——升级框架即可；未升级时规避：不挂中段偏移，或改用零字节写入手段（rwbp 硬件断点 / gdb hbreak）观测。
- **`dlopen` 自己的 so 报 `program alignment (4096) cannot be smaller than system page size (16384)`**：插件/扩展自带的 .so 是按 4KB 对齐链接的。16KB 页设备上 app 进程通常还能加载（bionic 的 16kb app-compat 重映射兜底），但非 app 宿主进程、或关闭/判 fatal 的 app-compat 配置会直接拒。打包前给所有 native target 加 `-Wl,-z,max-page-size=16384`，并用 `readelf -lW <lib.so>` 确认首个 `LOAD` 的 `Align=0x4000`。

## 3. hooker 结构违规（可直接定位的异常）

官方文档：AlbatrossAndroid 仓 `docs/` 的 exception_documentation（中英双语；异常层级 + 每个错误的正反例）。高频几条：

| 异常 | 触发 | 修法 |
|---|---|---|
| `RequiredClassErr` / `RequiredMethodErr` / `RequiredFieldErr` | 注解标了 `required=true` 但目标不存在 | 版本适配的系统类改 `required=false` 并检查返回码 |
| `RedundantFieldErr` / `FindRedundantMethodErr` | hooker 里有**未注解的实例**字段/方法 | 删掉，或改成 `static` |
| `VirtualCallBackupErr` | backup 实例方法不是 `private` | 改 `private`，或写成 `private static`（首参收 thiz） |
| `NotNativeBackupErr` | `@MethodBackup` 方法不是 native | 声明为 `private native ...`（只备份不实现的必须 native） |
| `MethodException` | 参数/返回值签名不匹配 | 对照目标方法真实签名改 hooker |
| `HookerStructErr`（`An instance method must have at least one parameter to save this`）/ 数组越界 | 静态目标用了非 `Static` 前缀注解，且 hooker 方法 0 参（被当成"实例方法缺 thiz 参数"） | 换成 `@StaticMethod*` 注解（`@StaticMethodBackup` 的 0 参 `native static` 是合法的） |

## 4. 崩溃

- **用了 UI 自动化类插件（遍历 View/AccessibilityNodeInfo 的 dump/audit）后目标 app 随机 FATAL（`NullPointerException` 或任意插件侧异常，栈在主线程）**：插件的主线程任务没接住异常——`view.post(...)` 的 Runnable 与"已在主线程就直接执行"的快路径一旦抛 Throwable 就穿透到 app 主线程未捕获，**不是 dump 失败，是把别人 app 干崩**。典型触发：`AccessibilityNodeInfo.getClassName()` 返回 `null`（AOSP 里 `mClassName` 无初值，自绘 `AccessibilityNodeProvider` 很常见），而 `String.contentEquals(null)` 会抛 NPE。判据：`AndroidRuntime` 栈顶是插件类、且崩前刚做过 dumpui；同一操作在非主线程路径不崩（那条路径本来就有 catch）。**修复是否已包含在使用的框架版本里要先确认**——未包含时升级也不会消失。自保写法（无论版本都建议做）：① 自己取 className 时先判空再比较（`CharSequence cls = node.getClassName(); if (cls == null || !"android.view.View".contentEquals(cls)) ...`）——`getClassName()` 返回 null 时直接当作非 Compose/无类名，**绝不能把它喂给 `String.contentEquals`**（首行就是 `cs.length()`，必 NPE）；② 自己写插件时**任何要在目标 app 主线程跑的任务体都必须自己 try/catch**，插件异常一律降级成"这次操作失败"，绝不能让它逃到主线程。
- **stalker 裸 follow 崩**：`followCurrentThread` 前必须 `Stalker.excludeNamed("jit-code-cache")`（JIT 缓存被 ART 回收，重写执行必崩）；不要 exclude libart（JNI 返回断链）。`followThread`（跨线程 infect）在 arm64/x86_64/x86 可用，失败用 `Stalker.tryFollowThread(tid, config)` 判断；i386 事件投递有既有缺口。`putCallout` arm32 需较新框架（旧库会抛 UnsupportedOperationException）。
- **裸 follow 了却收不到目标代码的事件（"no inner call event"）**：这是可见性边界不是丢事件——`Albatross.init` 后解释器分发在框架库内（被自排除），经分发的被调方（Java 方法体 / JNI native 方法）原生执行、不产生事件。改 `followFunction(addr)` 或追纯 native 线程。
- **`unfollow` 后立刻再 follow 崩**：unfollow/follow 的线程时序问题，部分真机 C 用例本就挂起（既有问题）；插件里避免在目标函数执行中 unhook。
- **32 位 app 在 `Albatross.init` 崩**：`InterpretOnly_hook` 调用 ART 备份函数的既有问题，与具体插件无关——32 位验证优先用 C 测试链路。
- **多 hook 相互叠加后行为异常**：用 `Albatross.getMethodHookCount(member)` 查同一方法上挂了几层，`unhookMethod` 逐层拆。
- **静态方法的 backup hook 在 Java 调用路径上"自己递归自己"**：hook 里调 backup（或 `@StaticMethodHookBackup` 的同名调用）后栈帧全是 hook 自己，最终 `StackOverflowError`/栈上限（真机观测 126 层）。触发条件：目标类**在装钩时未完成可见初始化**，其静态方法 entry 还是 resolution trampoline——旧库（< 2026-10-17）的 backup 跳板会把这个 stub 当"原入口"，类初始化后 stub 按"方法当前 entry"分发就落回 hook。JNI 调用的同型目标常常正常（类在装钩前已初始化），容易误判成"JNI/Java 路径差异"。**规避（旧库）**：装钩前先 `Class.forName(name, true, loader)` 强制初始化目标类（再 `decompileAll` 更稳），或改用动态 `hookMethod`/native 边界 hook；**根治**=升级到含 resolution-stub 分支处理的库（2026-10-17 之后）。
- **实例方法的 backup hook（`@MethodHookBackup`）里调用 backup 后栈帧全是 hook 自己，最终 `StackOverflowError`**：`StackOverflowError: stack size ...KB`，所有帧都是 hook 方法里"同名调用 = backup"那一行，没有业务/日志帧。根因在框架：backup-call 装钩会在 hooker 方法的编译体上再装一层 native inline hook，用它把"进入 hook 方法"路由回目标原实现；**旧库（< 2026-10-29）不检查这层 inline hook 的返回值**，装失败（near 分配失败 / 读窗口认证被策略拒绝 / 该入口被别的框架占用）时既不回退 hooker 方法的 entry 也不报错 ⇒ 自调用读回自己的编译体，无界递归（真机实测 4 千多帧）。**规避（旧库）**：关掉该组 hook，或给 hook 体加 `ThreadLocal` 深度守卫兜住；**根治**=升级到含回退逻辑的库。判别：升级后的库在 logcat（TAG `albatross`）会有 `[diag] backupCall install: ... codeHooked=1`；真出现失败回退时打 `[hook] hook-code inline failed rc=...; fallback to entry trampoline`（此时功能正常，只是少了那层代码 hook）。
- **装 native 钩时安装线程/主线程崩（`SIGSEGV_MAPERR`，`pc/lr` 在 `libalbatross_base.so` 里、fault addr 是 32 位外观野值）**：两个线程**同时装/卸钩**的竞态——旧库（< 2026-10-15）的 interceptor 没有互斥（`lock()/unlock()` 空实现），并发装钩会打坏空闲切片链表/共享 relocator，跳板写到野地址。典型触发=插件从 Java 线程装钩的同时又在自起的 native 线程里连续装钩。**规避（旧库）**：自己加一把互斥锁串行化所有装/卸钩调用（含 `get_backup`）；**根治**=升级到 2026-10-15 之后的库。
- **装 native 钩后目标进程百毫秒内直接死（无 Java 异常、无 tombstone 文本，进程就是没了）——钩的是 `libc malloc/calloc/realloc/free`、`operator new/delete` 这类"分配器本体"**：老库（< 2026-10-15）的 `get_current()` 在**线程第一次命中钩子**时惰性 `new task_struct`，被钩函数就在分配路径上 ⇒ 这次 `new` 立刻重入同一蹦床分发、而此刻线程 TLS 还没发布 ⇒ 无界递归栈爆（典型装钩后 0.1~1.4 s 死；enter-only、监听器零副作用、改 flags 都照死，**与监听器怎么写无关**）。**规避（旧库）**：别钩分配器本体，改钩**目标模块自己的 PLT 桩**（框架自身分配不经过它；实测可长期存活）；**根治**=升级到 2026-10-15 之后的库。
- **A16/ARMv8.5-BTI 设备上装 native 钩后，间接调用（虚函数/函数指针/PLT）到该函数 SIGILL，直接调用正常**：目标入口首指令是 `bti c`（`0xd503245f`），旧库（< 2026-10-21）的入口补丁从函数首字节写跳转，把 BTI 落点抹掉；硬件对 `blr` 落点做 BTI 校验，直接 `bl` 不校验，所以看起来"只有部分调用崩"。**规避（旧库）**：别对首指令为 BTI 的入口做替换式钩子；**根治**=升级到 2026-10-21 之后含 `entry_skip` + BTI 近跳板/直接续跑的库（BTI 原样留在入口，补丁从 +4 开始；备份续跑不能用 `ldr+br` 跳回函数中段，否则 W^X 路径备份仍 SIGILL）。
- **入口首指令是 `PACIASP`（`0xd503233f`）/`PACIBSP`（`0xd503237f`）的函数**（A14+ OEM 库与 A15+ Armv9 设备很常见：A14 真机 libc 的 `open/realpath/faccessat/getcwd/...` 与 libart 的 `DoCall/LinkCode` 都是它，`-mbranch-protection=standard` 下 PAC 与 BTI 合成同一条 hint；也常与 `bti c` 连用）。**2026-10-23 起库已支持**（`entry_pac` + AUT stub）：装钩后入口 hint 原样保留、调用/backup/卸载都正常。**旧库（< 2026-10-23）**在这类入口上会有两种症状：W^X/免翻转写路径（`bt` 在位）间接调用 SIGILL；或按 `bti c` 的 +4 写法改后返回时 SIGSEGV（LR 已签名）。旧库规避=先别钩 PAC 入口，只钩 `bti c` 的 choke point。**另外**：想自己读入口字节验"补丁写没写进去"，必须按**可执行映射**（`maps` 里 perms 含 `x` 那条）算基址 —— 同一个 .so 常有 `r--s` 整文件映射排在前面，按第一条读会看到文件原样、误判成"没写进去"。
- **字节系 app（豆包/头条族）java trace 停止后数十秒内 GC 崩溃**（`HeapTaskDaemon` → `MonitorList::SweepMonitorList` SEGV，fault=页对齐指针+0x44）：历史缺陷：trace 停止沿的插桩派发重入会逐轮累积堆损坏（**已修**；修复后循环开停复验 25 轮存活）。旧版本框架上仍建议勿高频开停 trace、停后静置 ≥30s。**规避：不要反复 开→停→再开 trace**（每轮停止开一个 ~15s 风险窗），一次会话用 timeout 兜底自然停止后静置 ≥30s 再开下一轮；连续不停的长窗反而安全。定点需求改 `hook_method`。
- **Java 方法 trace 做过一次以后，进程间歇崩（API ≥ 34；`FindOatMethodFor`/`/memfd:jit-cache (deleted)`/`Check failed: IsNative()`/trace 阶段挂起四选一）**：
  trace 一旦要求 ART 的 dex-pc 事件，ART 会对**所有线程栈**做反优化（entry→解释桥）；阻塞在 JNI 里的线程
  （主线程 Looper、网络/IO 线程）永远到不了 checkpoint，旧编译帧与"entry 已是解释桥"长期共存，之后任何栈
  遍历（GC、untrace、`fillInStackTrace`）都可能错位。**规避**：在含该开关的构建上 `adb shell setprop
  debug.albatross.nodxpc 1`（需 root/shell；进程内可用
  `Runtime.exec("setprop ...")` 或由部署脚本设置）让纯 CALL 追踪不注册 dex-pc（入口事件仍可用，行级内容不可见）；进程一旦出过这种崩，
  **重启 app** 再做长 trace（陈旧帧在该进程内是永久的）。诊断：logcat 里 `[diag] nonnative-noncode` /
  `suspect[...] NOT-contains-pc` 出现过就说明已进入该状态。
- **Android 17（API 37）上 system_server 侧 agent 装钩"已被 JIT 编译"的方法后，system_server 直接 SIGSEGV 重启**（tombstone `SIGSEGV (SEGV_ACCERR)` 写违例、fault addr 落在 `[anon_shmem:dalvik-jit-code-cache]`，栈顶 `X86Writer::put_jmp_address` / `X86Interceptor::activate_trampoline`；同时 dmesg/logcat 有 `avc: denied { execute } ... tclass=memfd_file tcontext=u:object_r:system_server_startup:s0 scontext=u:r:system_server:s0`）：A17 把 memfd 文件独立成 `memfd_file` 类，而 system_server 的 JIT 缓存 memfd 是启动域（`system_server_startup`）创建的、只对启动域放行 `execute`；稳态 `system_server` 域对 JIT 页做 `mprotect(RWX)` 被拒（EACCES）后拦截器仍直写只读页 → 崩。**app 进程不受影响**（app 的 JIT memfd 在自身域创建，`appdomain:memfd_file execute` 已放行）。处置：连上服务后补一条规则 `client.add_selinux_rule('system_server','system_server_startup','memfd_file','execute')`（Java 客户端：`AlbatrossClient.addSelinuxRule`）；**Manager / 插件宿主从 2026-10-21 起在 SDK≥37 自动补**，Python 驱动也已默认补。规则写进内核策略、重启前一直有效。

## 5. 取证：日志与现场

```bash
# logcat：Albatross.log 与 native 侧日志都在这
adb -s $SERIAL logcat -v threadtime | grep -iE 'Albatross|your_plugin_tag'
```
native 侧 tag：主库是 `Albatross`，stalker 子系统用 `albatross`，dlfcn 用 `QING:q_dlfcn`。注意同 tag 可能有不同优先级/来源混在一起，**优先用 grep 关键字而不是只靠 `-s tag`**（实测有同名双优先级导致 `-s` 漏日志的坑）。

- 落盘日志：注入带 `FLAG_LOG` 时 Albatross/插件日志写 app 私有目录 `files/log/`，用 `device.pull_file(f'/data/data/{pkg}/files/log/', 本地目录)` 拉回（拉之前先 `flush_log()`，拉完再 `stop_app`；root 回退拉取时本地会多 `pull/log/` 一层嵌套，别当成没日志）。
- **trace 事件有计数、files/log 里却没有对应行**，按顺序排查三种原因：
  1. 进程在 flush 前被杀（写缓冲在后台线程里，随进程丢）——logcat tag=Albatross 里若能 grep 到 sinker 行即为佐证，可按 pid 从 logcat 抢救尾部；
  2. 旧 agent 部署（keyword/string 尚未接落盘通道的版本）：`trace_keyword`/`trace_string` 的 KeyWordSinker/StringSinker 写死 logcat、永不落盘（症状：call/return 模式落盘正常、仅 keyword 模式文件空）——升级 agent；
  3. keyword 零匹配：`trace_count` 计的是过滤前调用数（见 java-trace.md"输出去哪"），零匹配落 0 行是正常行为不是故障。
- 合并 app 自身日志：`app_client.redirect_app_log('app_self')` / `finish_redirect_app_log()`。
- 崩溃现场：agent 的默认 uncaught handler 会把异常写到 `files/crash_logs/crash_<时间戳>.log`（`AppInjectAgent.writeCrashLogToLocal`），连同 `Albatross.log(msg, throwable)` 一起看。
- 卡住不返回：`dump_all_threads()` 看是哪个线程在做主；RPC 调用都带 timeout，超时先怀疑目标在等一个 hook 前的锁。

### 5.1 堆栈里的类名是随机的：怎么判断是不是映射后的类

命名空间不是 canonical（`--namespace` / `--random-namespace` / 随机化部署）时，框架的
**包段和类简单名**都按命名空间确定性派生：`qing.albatross.core.Albatross` →
`zz1.qq2.d6gpia.T4c5cb40c5`。stack trace 里的框架帧因此长成
`zz1.qq2.xxx.T4c5cb40c5.method`（**方法名不变**），`source_file` 也变成
`T4c5cb40c5.java`。按下面顺序确认，别靠猜：

1. **查进程实际命名空间**：`albatross namespace show -s <serial> --package <pkg>`
   （进程内 RPC，比设备记录可靠；同一 app 的不同进程可能被不同会话/Manager 注入过）。
   是 `qing.albatross`（canonical）⇒ 类名就是原名，堆栈里的 `qing.albatross.*` 不是映射结果。
2. **反查可疑 FQCN**：`albatross namespace map --namespace <ns> --decode <FQCN>`，接受
   dotted / slash / `L...;`；带包名的输入必须精确命中，只有**裸简单名**才跨包候选
   （同名类会报 ambiguous）。`--json` 机器可读，不带参数打印整张框架类表。
   **`--namespace` 省略时用 payload 命名空间**，分析设备上的进程时显式传
   `namespace show` 查到的值；`--encode` 只接受框架类（插件 own 类的映射依赖构建上下文）。
3. 命中表里的某一行 ⇒ 就是该框架类的映射形态；查不到且是插件自己的类 ⇒ 反查表不覆盖
   （见下），用方法名/行号跟插件源码对齐。

哪些会变、哪些不变：

- **变**：框架类的 FQCN/描述符、包段、`source_file`；插件**作者自己写的类**的简单名
  （`build-plugin`/`inject --plugin <源码>` 会一起映射，包在 `qing.albatross.*` 下时包段也映射；
  预编译 canonical dex 只映射**入口类所在包及子包**的 own 类）。
- **不变**：方法名、字段名、native 符号（`alb_*`/`JNI_*`）、`@TargetClass` 指向的**目标 app
  类**（以及 demo/Manager/第三方库包）、`R`/`BuildConfig` 的类名（包段会变）——**例外**是带
  `.so` 的插件（`--plugin-lib`）走保守模式，插件自身类名也不变。
- 反查表只覆盖 `framework_classes.py`（从 resource dex/jar 生成）里的框架类。插件自己的类
  没有 canonical 清单 ⇒ `--decode` 查不到，只能按插件源码的 `@TargetClass`/方法名/行号对齐。
- 后缀是通用标记，不是特征：`T4c5cb40c5$Image`、`T4c5cb40c5$$ExternalSyntheticLambda0`、
  `...-IA` 只保留 `$`/`-` 之后的嵌套/合成后缀，外层类名已经换过。
- 这套映射只作用于 Java 类名/包段；native 崩溃栈（tombstone）里的符号仍是原名（so 文件名
  是否随机化由 `lib_name` 配置单独决定），不要拿命名空间去解释 native 帧。

## 6. 环境类坑（与插件无关但会误导判断）

### 6.1 RPC 调用整条通道挂死（ping 也不通）→ 优先怀疑异步骨架缺失的 handler 卡了循环

agent 的 RPC 是单线程循环，某个 handler 卡死（stalker arm 撞锁/超热目标）会挂掉
全部客户端与全部方法。`trace_native_function` 已走异步（卡死只占工作线程，服务端
60s 超时代答 `RPC_JOB_TIMEOUT`，过载回 `RPC_JOB_OVERLOAD`）。如果自己新增的 RPC
也可能卡死（长锁/长循环），标 `@AsyncRpc`（Java）+ `@rpc_api(is_async=True)`
（python）接入同一骨架。注入后 RUN_TEST 一类的 demo 广播让进程消失（二次 init），
与本骨架无关。

### 6.1b 声明式 RPC 偶发卡满约 60s 后抛"超时/失败" → 旧库的 GC 互等缺陷，升级即可

症状：`UnixRpcClientInstance` 的声明式调用（含服务端 `@Broadcast`）在"高分配压力 +
循环调用"下偶发卡住，几乎正好 60 秒后失败（服务端同时像"整个卡住不响应"）。原因：
旧实现把阻塞 `read` 跑在**仍是 `kRunnable`** 的调用线程里，并发 GC 的挂起把所有线程
等齐时与服务端线程互等；`debuggerd` 能看到三方（调用线程在 `read`、GC 在
`SuspendAll`、服务端线程在 `PushLocalFrame`）。处置：升级到 2026-10-31 之后的库
（声明式 stub 改为在真正的 JNI 过渡帧里阻塞）；插件侧没有可靠的临时规避（缩短
socket 超时只是缩短卡住时间）。不要把这类超时归因成"服务端慢"——它精确等于
`SO_RCVTIMEO`。

### 6.2 python 驱动收广播莫名 AttributeError/断连 → 已修（自动发现），升级驱动即可

漏声明插件的一条 `@Broadcast` 曾导致订阅循环 AttributeError 断连（带返回值广播还会
把错位回包交回插件）。现驱动对未声明广播自动合成解析器（按服务端下发的参数类型），
`register_broadcast_handler` 可事后挂 handler。仍断连时先 `client.flush_api()` 重拉
API 表，再对照 `client.broadcast_types`（v2 类型串）核对参数个数。

### 6.3 进程重启后 cmodule/hook/trace 全丢 → 武装记录器（见 inject-and-rpc.md）

launch 模式自动补注入只恢复 agent 与插件；python 侧远程武装的现场用
`start_arm_recording` + `Device.replay_arm_scripts(uid, client)` 重放，
插件生命周期内的武装本来就随注入自动重放。

### 6.3b 根服务重启后 attach/hook 全失败、或进程里多一个连不上的线程（2026-10-21 已修）

症状：`albatross_server`（Manager 拉起的那份）重启后，对已经注入过、且 JVM 已 attach 的 app 调
`attach` / `load_plugin` / `load_dex`：要么报"没注入"或注入失败，要么返回成功但目标进程里多出一个
`alb_worker` 线程（它永远绑不上 RPC 名），后续 RPC 连不上。

原因（已修）：设备端原先按线程名 `alb_worker` 认注入 worker，而 worker 首次 attach JVM 时 ART 会把
comm 改成 `Thread-N`/`main`（`load_jvm` 是 `main`），服务端重启后按名扫描必然落空 → 误判"没注入"再注入一次。

处置：设备端 `libalbatross_base.so` + `albatross_server` + agent dex 升级到**同一构建**再重新部署；
升级后同一场景直接复用已注入的 agent，server 日志出现
`reattach by unix socket (worker tid=...)`。**不要**手工给 `alb_worker` 线程改名——线程名本身是检测面。

### 6.4 内存监视在敌对 app 上"命中即死"/rwbp 探测报"不可用" → 装（或重装）rwbp 内核模块

症状两型：① `AlbatrossWatchMemory` 在自带信号 handler 链的 app（字节系等）里 arm 后目标进程
静默死亡（无新 tombstone）——这是用户态页保护后端的致死路径，rwbp 模块在位时
`WatchMemory` 会自动走内核后端，不走这条路；② `AlbRwbpWatchSupported()=0` /
`client.support_extend_kpm()` 返回 False——模块未加载（**设备重启后必现**：superkey 手动加载
不驻留），判定别看 `/data/adb/kpm*` 目录（手动加载不建目录，曾把在位模块误判成缺失）。

处置：准备并加载模块（ARM64 + APatch/KernelPatch/KPatch-Next root；模块需自行准备，
见 `native-and-stalker.md` 的「rwbp 内核模块」节），装完用模块自带控制工具的
status 子命令或 `support_extend_kpm()` 复验。返回值判据与 watch 目标红线见下面
`AlbRwbpWatchEnable` 一条与 `native-and-stalker.md` 的「rwbp 内核模块」节。

### 进程内 app 库符号/库解析在 Android 16(API 36) 模拟器上失手（2026-10-05）

症状：`loaded_module` 按库名找模块、`AlbDlopen`+`AlbDlsym`、跨模块符号扫描, 在
API 36 模拟器的 app 进程里**全都找不到 app 自己的库**（系统库能找到）；
`dl_iterate_phdr` 枚举结果里没有任何 /data 下的模块。API ≤35 的设备/模拟器同一套路径正常。

影响：依赖按库名+符号定位的 API（如 `trace_native_function` 的 lib+symbol 形式、
`AlbNative.openLib` 系列、延迟 hook 的按名登记）在这类系统上可能拿不到目标。

规避：
- 优先用**地址**直传（`trace_native_function` 的 address 参数; 地址可由目标 app 的
  JNI 接口自报——加一个返回函数入口地址的 JNI 方法即可）;
- 或确认目标 APK `extractNativeLibs=true`（库落盘, maps 兜底能按路径匹配；若该路径被
  KPM `hide_path`/内核级隐藏覆盖，maps 里同样查不到，此兜底失效——优先地址直传）。



- **原生扩展 so 的注入/解码问题（`LOAD_LIB_OPEN_ERR`、没产出 trace、trace 全是系统库、入口只有跳板）**：见 `prybar-trace.md` 的排障表。
- **resource 目录陈旧 = 部署被"降级"**：客户端连接/注入时会把 `Configuration.jni_libs`、`app_agent_file` 指向的文件推到设备（`/data/dalvik-cache/…`）。resource 没跟上最新构建时，设备上较新的部署会被静默换成旧的，症状是"注入崩/行为与源码对不上/新加的 API 在设备上不存在"。处置：用当前构建产物/新 release 的 resource 重新部署（lib + agent dex 一起换）；客户端现在推送前会比较设备侧 mtime，设备上更新时告警并把设备副本备份成 `<dst>.bak`（`ALBATROSS_LIB_DOWNGRADE=refuse` 拒绝、`=allow` 关掉）。排查时先对齐 `md5sum`：本地 resource ↔ `/data/dalvik-cache/arm64/lib<name>.so`。

- **`AlbRwbpWatchEnable` 成功返回环容量而不是 0**：rwbp 内核断点族成功 `>=0`、失败 `<0`（值即 -errno）；`Enable` 成功返回**环可容纳的记录数**（默认 64 页；模块 ≥0.4.28 起 576 条，旧模块 704 条），成功判据必须写 `ret >= 0`——写 `== 0` 会把工作正常的模块判成"不可用"（2026-10-05 评估轮实际案例，模块在位却被判无 KPM）。另几条使用红线：watch 目标必须是**安静的数据页**（打在与代码同页的 tcc cmodule static 缓冲上会保护代码页，目标线程陷入内核取指陷阱风暴）；**arm 之前那一页要已在页表里**——自己 `mmap` 还没写过的页设点返回 **-EFAULT(-14)**（`Bad address`，不是权限问题），先让目标写一次；tagged-heap（TBI/scudo，Android 12+ 常见）app 上监视活动堆块后 `free()` 可能因指针标签在内核陷阱路径被清洗而 abort——这类目标改用 `AlbatrossWatchMemory`（页保护后端）或快照比对。
- **想知道"谁写了什么值"/盲窗丢没丢**：用 v2 通道（模块 ≥0.4.28）：C 侧 `AlbRwbpWatchEnableV2`+`AlbRwbpWatchDrainV2`（事件带 `data[]` 落地字节/读快照 + fault 时间戳）、`AlbRwbpWatchStatusV2`；python 侧 `rwbp_watch_drain2` + `parse_rwbp_watch_drain2`（`d.blindwin`/`d.v2`）。**盲窗判据分两种作用域**：`page_opens`/`blindwin`（python）/`kind=3 PAGE_OPEN` 记录（C）是**目标作用域**（"你监视的那页被放开过"），`win_opens`/`uaccess_opens` 是**模块全局**计数（会话期间任何规则页，别人用 rwbp 或框架开了 modify 规则就非零）——判可信度用前者。旧模块（≤0.4.27）自动降级：v2 字段全 0、无盲窗记录——**别把"没报盲窗"当"没丢事件"**；模块记录尺寸与头文件不符时 drain 也会自动退回 v1 前缀（`rec_size` 能看出）。注意 v2 会话的 in-process drain 会混入 `kind=3 PAGE_OPEN` 记录（不是命中，按 kind 过滤）。
- **`assert` 在 demo 的 dex 里是生效的**：javac 的 `$assertionsDisabled` 守卫在 dex 化时被去掉，`assert` 等价于 `if (!cond) throw new AssertionError()`；APK 广播链路与 `run_java_tests.sh` 宿主链路都真跑断言，失败就是真失败（只有 release 的 R8 会剥离；需要跨变体稳定校验就显式抛异常）。旧文档"新 ART 上 assert 不生效、进程静默退出"的结论已作废。
- **厂商后台管理杀进程**：OPPO/一加（OplusHansManager）在前台模式约 13 秒杀占用广播回调整的进程；重量级操作放后台线程/拉长等待，真机单用例可能要 30s+。
- **广播/`am start` 没反应、用例"不跑"或超时（真机熄屏后尤其常见）**：屏幕熄灭/锁屏时 app 会被系统冻结，OPPO/一加/realme 的 OFreezer 更狠——广播只入队不投递、Activity 起不来。处置：先亮屏解锁（python 驱动 `device.wake_up()`；手工/脚本用 `adb -s "$SERIAL" shell input keyevent KEYCODE_WAKEUP` + `adb -s "$SERIAL" shell wm dismiss-keyguard`），长跑再加 `svc power stayon true`（结束恢复 `stay_on_while_plugged_in` 原值），`dumpsys power | grep mWakefulness` 确认 `Awake`；真机安全锁屏（PIN/图案）dismiss-keyguard 无效，需先手工解锁。仓库 runner（`run_apk_tests.sh` 等）已内置这套亮屏准备。
- **system_server 重启丢一切**：system 插件是动态加载的，system_server 重启（改 system_agent 触发、或框架判断需要）后插件与规则全没——驱动脚本要能重放（重新 `load_system_plugin` + 重设规则）。
- **用了 shell user 跑 server**：部分机型上 `device.shell_user == 'shell'` 会限制 `init_plugin_env` 的写路径与杀进程行为，驱动脚本开头要 `assert device.is_root`。
- **32 位（armeabi-v7a）进程在 Android 14 上一调 `Debug.startMethodTracing` 就整进程消失（SIGILL）**：不是 hook 的问题，是 ART 自己的缺陷——API 34 的 `art::Trace::Start → InitializeTimestampCounters` 在 arm32 分支裸执行 `mrc p15,0,r0,c14,c0,0` 读 CNTFRQ，而这条指令在 AArch32 EL0 上是 UNDEFINED（内核只对 32 位进程关掉用户态访问），于是进程在 libart 里直接 SIGILL，Java 侧 `try/catch` 完全拦不住。判据：tombstone `signal 4 (SIGILL), code 1 (ILL_ILLOPC)`、`#00` 是 `art::Trace::Start+148`，且 64 位进程/API 33/API 35+ 不重现（AOSP b/289178149，A15 起改成 `clock_gettime`）。规避：这类 ROM 上 32 位进程别用 `Debug.startMethodTracing`/`--start-profiler`（需要方法级 trace 就用 64 位进程，或改用框架自己的 trace：`trace_java_method`/OceanTracker 不经过 ART 的 timestamp 初始化）。

## 7. host-mode 与 R8

- **插件四个回调（beforeNewApplication/afterNewApplication/beforeApplicationCreate/afterApplicationCreate）不触发、插件日志没输出**：先确认插件被 `load` 过——`appendPlugin` 只创建实例，不设 `enable`；host-mode 用 `AppHostAgent.loadPlugin`（内部会 `plugin.load`），或自己 `plugin.load(agent)`。回调还要容器显式驱动（`AppHostAgent.driveCallbacks` 或直接调四个 `xxxCall`），host-mode 不会像 injector 那样按宿主 Application 自动调。
- **`Albatross.currentApplication()` / `currentPackageName()` 返回宿主而不是 guest**：host-mode 下 packageName 由 `AppHostAgent.init` 设置，Application 要在 guest Application 创建后 `Albatross.setCurrentApplicationOverride(guestApp)`；清除用 `Albatross.clearIdentityOverride()`。**不要**改 `mBoundApplication.appInfo.packageName`——它和宿主 `LoadedApk.mApplicationInfo` 是同一对象，会污染宿主身份。
- **release/R8 后 `init` 抛 `UnsatisfiedLinkError` / hooker 注解全部不生效 / 动态加载的插件 `NoClassDefFoundError`**：消费方 R8 把框架类改名或删了（JNI_OnLoad 的 `FindClass("qing/albatross/core/Albatross")` 落空、注解/成员被重命名）。AAR 接入会带 `consumer-rules.pro`；用 `albatross.jar`（compileOnly 单 jar）接入时拿不到 consumer rules，要手工拷规则，见 `host-mode.md` 的「R8 / 混淆」。静态验证：`:app:assembleRelease` 后在 `mapping.txt` 里确认 `qing.albatross.core.Albatross -> qing.albatross.core.Albatross`（未改名），`usage.txt` 里不再出现框架类。
- **host-mode 里插件重写的 `load(agent)` 调 `agent.registerApi(...)` 报 NPE**：不要传 `null`。`AppHostAgent.loadPlugin` 传的是无 server 的 owner（`registerApi` 空操作）；自己驱动时用 `AlbatrossPlugin.load(agent)` 并给一个非 null 的 `UnixRpcInstance`（host-mode 默认没有 RPC server，`registerApi` 不会真的注册）。
