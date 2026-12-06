# Java hook native 与代码追踪（stalker）

插件里除了 Java 方法 hook，还能从 Java 直接 hook native 函数、逐指令追踪执行流。API 都在 `qing.albatross.nativehook` 包（core 模块，插件 `compileOnly` 已可见）。可运行用例：AlbatrossAndroid 仓（github.com/AlbatrossHook/AlbatrossAndroid）demo 的 `NativeHookTest.java`、`NativeInstructionHookTest.java`、`StalkerTest.java`（含 native 目标函数，见 demo 的 `src/main/cpp/`）；装上 demo APK 后 `adb shell am broadcast -a qing.albatross.demo.RUN_TEST -p qing.albatross.demo64 --es class NativeInstructionHookTest` 触发（demo 的 dex 里 assert 是静态开启的，失败即真失败；寄存器/数值正确性仍以 C 测试为准）。

## 先选对能力

| 需求 | 用什么 |
|---|---|
| 改 Java 方法行为/返回值 | 镜像类 hook（见 hook-classes.md） |
| **看 Java 代码执行流（调用链/方法级 trace）** | **OceanTracker，见 java-trace.md** |
| 观察/改某个 native 函数的参数、返回值 | `AlbNative.hookInstruction`（指令级拦截） |
| **只钩某个 so 发出的调用（按导入表/GOT，不动被调方代码页）** | **PLT hook（GOT/导入表 hook）→ 下文「PLT hook」节：C API `AlbPlt*`，CModule / 扩展 so 里调用** |
| 声明式 hook 一组 native 符号（类似镜像类风格） | `@TargetLibrary` + `@FuncHook`/`@FuncBackup` + `AlbNative.hookNative` |
| 看一段执行流（调用序列、每条指令、覆盖率；需要自定义聚合/回调） | `Stalker` 代码追踪 |
| **只读记录**一个 native 函数/区间的执行：调用序列 + 每条指令 + 寄存器值 + 访存字节 | **内置默认 trace**（`AlbStalkerTraceStart/StartOffset`；要 NDJSON/区间过滤用 `StartEx`）——一次调用，不必写 transformer |
| **分析 VM / 解释器 / VMP 的分派循环**（要 opcode 调用序列 + 指令 + 寄存器） | **`AlbStalkerTraceStartEx`（线程或函数目标 + `record_ranges`）→ NDJSON → 离线解析**，见下文「VM / 解释器分析」；CModule 一次调用搞定，不必写 transformer。arm64 太慢先 `| ALB_STALKER_TRACE_FLAG_REPLAY(0x8)`（回放档：文本逐字节一致，再提速 ~1.5x；**不能与 `MEM_BYTES_OFF` 同用**，见 vm-analysis skill 的「提速档位」节） |
| **分不清该用 rwbp 还是 stalker** | 见下文「rwbp vs stalker 决策表」：数据面（谁读写了这块内存）→ rwbp；控制面（执行了哪些指令/寄存器/调用顺序）→ stalker |
| **逐指令 + 寄存器/内存/外部调用全流水，或把函数抠出来单独跑（Unidbg dump）** | **AndroidPrybar 外挂路线 → `prybar-trace.md`（不写进框架，走 `load_lib`，arm64）** |
| 在某条指令处**改**寄存器/内存、按值做回调/过滤，或读指令没读写的寄存器 | stalker transformer + `putCallout`（只读采集先用上一行的内置 trace） |
| 找符号/模块、读目标进程内存 | `AlbNative.openLib` / `DlInfo` / `readBytes` 系列 |
| **拿 local/hidden 符号**（不在 `.dynsym`，如 arm64 libc 的 `__openat`） | **`AlbNative.resolveLocalSymbol(lib, symbol, errorOut)`（C 侧 `AlbResolveModuleSymbol`）** |
| **监控某块内存被谁读/写（读写断点，命中带 PC/寄存器现场）** | **rwbp 内核读写断点 / `AlbatrossWatchMemory` → 下文「rwbp 内核模块」节（要内核模块，先装）** |
| **无痕 hook / 更强的隐藏**（藏注入痕迹、代码已 patch 读回原样） | **rwbp 内核模块的隐藏族 → 下文「rwbp 内核模块」节** |

## 符号与内存基础

```java
DlInfo lib = AlbNative.openLib("libc.so");
long openAddr = lib.getSymbolAddress("open");
lib.enumerateFunctions((symbol, addr, size, idx) -> true);   // 迭代导出符号，返回 false 提前停
lib.close();

// local/hidden 符号：只在 .symtab、不在 .dynsym，DlInfo.getSymbolAddress（libc dlsym）取不到。
// 典型：arm64 bionic libc 的 __openat（libc.map.txt 标 `# arm x86`）；open/openat/
// fopen/__open_2/opendir 最终都 bl __openat，是 io 拦截的 choke point。
int[] symErr = new int[1];
long openat = AlbNative.resolveLocalSymbol("libc.so", "__openat", symErr);
// 返回 0 时 symErr[0] 是明确原因：SYM_ERR_MODULE / SYM_ERR_NOT_FOUND / SYM_ERR_NO_SYMTAB
// （后者=libc 被 strip，按 degraded 路径处理，别按偏移硬编码兜底）

AlbNative.enumerateModules((path, addr, offset, idx) -> true);          // 遍历已加载模块
AlbNative.registerLibraryCallback(cb, "libfoo.so");                     // so 加载回调（延迟加载的场景）

// 内存读写（hook 回调里拿到的地址、JNI 参数指向的缓冲区）
byte[] b = AlbNative.readBytes(addr, len);      AlbNative.writeBytes(addr, data);
int[]  i = AlbNative.readInts(addr, len);       AlbNative.writeInts(addr, data);
String s = AlbNative.readString(addr, maxLen);  AlbNative.writeString(addr, str);
long mem = AlbNative.mallocNative(size);        AlbNative.freeAddress(mem);
```

## rwbp 内核模块（KPM）：内存读写监听与内核级隐藏

**什么时候需要它**：

- **内存读写监听**——"这块内存被谁读了/改了"：内核级读写断点，命中给 PC/LR/SP/全寄存器现场；走内核陷阱+环形缓冲，**不经过目标进程的信号路径**，自带 handler 链的敌对 app（字节系等）上也能用（用户态页保护监视器在这类进程里有致死案例，2026-10-06 复测仍在）。
- **无痕 hook / 更好的隐藏**——两层：
  - 把**注入痕迹**从内核层面藏掉：agent 的 dex/lib 路径、`/memfd:` 映射、vdso 匿名段在 maps/路径 syscall 里"不存在"，libart/libc 的 smaps 脏页归零；
  - **modify-on-read**：代码已经被 patch（hook 跳板在），但目标读这段代码时**返回原始字节**——骗过 CRC/自校验类反篡改检测。

这些能力全部来自 **rwbp KPM 内核模块**（ARM64，跑在 APatch/KernelPatch/KPatch-Next 的 KPM 机制上）。模块没装时：`AlbRwbpWatchSupported()`=0、`WatchMemory` 退回用户态页保护后端（敌对 app 上可能致死）、内核级隐藏全部不可用。**所以需要这两类能力时，第一步是准备并加载模块。**

### 模块的准备与加载

模块**不在本仓发布**，需自行准备（rwbp 内核模块源码/构建 + 对应的控制工具；安装方式随你拿到的模块分发而定）。前置条件与行为约定：

- **前置**：设备有 APatch/KernelPatch（superkey）或 KPatch-Next 的 root；ARM64 真机。Magisk-only 环境没有 KPM 机制，装不了（模拟器上的"真 Magisk"也不行）。
- 加载方式是 `su` 下把 `rwbp.kpm` 装进 KPM 机制（superkey 加载）；模块通常带一个控制工具（如 `rwbp_demo`）用于设点/取事件/查状态。
- **重启后模块不驻留**：superkey 手动加载不落任何启动目录，设备重启后模块就没了，要重新加载。判断模块在位**别看 `/data/adb/kpm*` 目录**（手动加载不建目录，曾把在位的模块误判成缺失）——用 `AlbRwbpWatchSupported()`、根服务 `client.support_extend_kpm()`，或模块自带控制工具的 status 子命令。

### 用法一：内存读写断点

三条路，按"监视代码跑在哪"选：

```c
/* ① in-process（C 插件/CModule，同 uid 自监视无需 root，一次 prctl 即生效） */
if (!AlbRwbpWatchSupported()) { /* 模块未加载：先装，见上 */ }
AlbRwbpWatchAdd(0, buf, 64, ALB_RWBP_RW);      // tid=0 = 当前进程；1=读 2=写 3=读写
int cap = AlbRwbpWatchEnable(0);               // 0 = 默认环 64 页（模块 ≥0.4.28 起 576 条，旧模块 704 条）
if (cap < 0) { /* 失败，值即 -errno */ }        // 成功返回环容量(>=0)，不是 0！
/* ...目标线程访问 buf... */
AlbRwbpWatchEvent ev[16];
int n = AlbRwbpWatchDrain(ev, 16);             // 每条：far/pc/lr/sp/regs[31]/is_write/tid/esr
AlbRwbpWatchStop();  AlbRwbpWatchDel(0, buf);
```

- **CModule 脚本里这一族已全部在内置面**（2026-10-15 起，19 个：v1 七件 + v2 四件 +
  journal 三件 + probe/guard 五件）——上面这段 C 可直接贴进脚本；此前它们只有原型，
  脚本编译过、设备上才报 unresolved。取事件记得 `Stop`+`Del` 收尾（通道是模块级
  单会话，`Enable` 会停掉既有会话）。

- **32 位目标（armeabi-v7a / x86）**：记录是**定宽线协议**（424 字节恒等，与指针宽度无关；
  老版本模块头在 32 位下曾把 far/pc/sp 读成别的字段——已修）。两点须知：① **模块是否服务
  32 位任务取决于模块版本/ROM**——多数机型从 32 位进程调 `PR_RWBP_*` 直接 `-EINVAL`，
  于是 `AlbRwbpWatchSupported()`=0、这一族整体不可用（不是模块没装，也不是 ABI 问题；
  装机前先用 32 位进程实测，别拿 64 位进程的结果推断）；② AArch32 帧里 SP/LR 在
  `regs[13]`/`regs[14]`（`sp`/`regs[30]` 槽位是 0），框架已按 `pstate.M[4]` 归一到事件的
  `sp`/`lr`，`regs[]` 保持原值（`regs[0..14]` 就是 r0..r14）。

- **要"谁写了什么值"用 v2 通道**（模块 ≥0.4.28，逐会话 opt-in；旧模块自动退化为 v1 会话）：

```c
AlbRwbpWatchEnableOptions opt = {0};           // flags/PC 过滤只有 v2 支持，旧模块给 v2 专属选项会返回 -ENOTSUP
AlbRwbpWatchEnableV2(&opt);                    // 成功仍返回环容量
AlbRwbpWatchEventV2 e2[16];
int n2 = AlbRwbpWatchDrainV2(e2, 16);          // e2[i].v1 是完整 v1 前缀
/* e2[i].data[0..data_len)：写事件=单步后**落地字节**（含 stp/SIMD 这类寄存器重建不出的写，
 * 带 ALB_RWBP_DATA_AFTER），读事件=**访问前内存**——读写值都直接给，不用再解指令；
 * 宽度仍要从指令/寄存器解（data_len 是「从 far 起页内连续可读字节数」，不是访问宽度）。
 * e2[i].time_mono_ns/time_real_ns：fault 时刻时间戳（用 StatusV2 的 ts_src 判断可用性）。 */
AlbRwbpWatchStatsV2 st;
AlbRwbpWatchStatusV2(&st);                     // rec_size/abi_version/ts_src + 盲窗台账
/* 盲窗（模块 ≥0.4.28 才有计数）：判定"**你的页**有没有被放开过"用 v2 会话里的
 * kind=3 PAGE_OPEN 记录（in-process 的 pid_filter=tgid，只剩本进程的）；
 * st.win_opens/win_open_now/win_ns/uaccess_opens 是**模块全局**计数（会话期间模块里
 * 任何规则的页、不区分 mm——别人在用 rwbp 或框架自己开了 modify 规则就会非零），
 * 只作信息透出。st.rec_size 与本地 sizeof(struct rwbp_trace_rec) 不一致 =
 * 模块/头文件 ABI 漂移：drain 会自动退回 v1 前缀（v2 尾全 0），不会静默错位。 */
```

- **v2 会话的 drain 里会混入 `kind=3` 的 PAGE_OPEN 记录**（"某页被放开"的盲窗时刻，带时间戳；`is_write=0`、far 可能落在监视范围里）——它不是对监视地址的访问，**消费方必须按 kind 过滤**，只按地址范围过滤会冒出假命中；server 侧 RPC 已过滤（v2 头里只给 `page_opens` 计数）。
- **写事件的 data 是 best-effort**：内核在记录进环（dl=0）之后的单步陷阱里才回填 data，任何 drainer（journal、自建轮询线程）若抢在回填前把记录取走，该事件就是 `data_len=0/data_flags=0`（"未捕获"，**不会补发**）。框架 journal 的 drain 线程启动时先错开一拍规避此竞态；自建 drainer 请别在 Enable 后立即密集 drain（先 sleep 几十毫秒再进轮询），并按 df/dl==0 识别这类记录。
- **arm 之前那一页必须已经在页表里**：模块 ADD 会立刻保护目标页，对 `mmap` 后没碰过的页返回 **-EFAULT(-14)**（`Bad address`）——自己 mmap 的缓冲先写一次再 arm（既有堆块天然满足）。

- ② **`AlbatrossWatchMemory`（C/CModule 的页监视 API）自动选后端**：模块在位时走 rwbp（内核环投递，敌对 app 安全），缺失时退回页保护解释器——后者在敌对 app 上有致死案例，**对敌对目标做内存监视前先装模块**。传带 TBI 标签的指针（bionic malloc 在 arm64 上的默认形态）是支持的（需 rwbp ≥0.4.27：模块在用户地址边界做 untag 归一），回调上报统一为剥标签形态；旧模块（≤0.4.26）下监视带标签堆指针会判不中 → 故障风暴/丢事件，先升级模块。
- **TBI 标签地址**：rwbp ≥0.4.27 在用户地址边界做 untag 归一（带标签/剥标签都能用）；≤0.4.26 的命中判据按原始 `far`/页整值比较、**不剥标签**，带标签访问会判不中 → 访存指令上故障风暴（线程 R 态自旋，可拖重启设备）或静默丢事件（`AlbRwbpWatchStatus` 的 `written=0`）——旧模块上监视带标签堆指针前先升级。
- ③ python 跨进程（根服务执行，目标进程不必注入）：

```python
client = device.client                          # 根服务客户端
r = client.rwbp_watch_add(tid, addr, size, 3)   # tid 必须是目标进程真实 tid（不能 0）；
if r < 0: ...                                   # 返回 0 成功 / 负 errno（与 in-process C API 的"容量"约定不同）
drain = parse_rwbp_watch_drain(client.rwbp_watch_drain())   # drain.events: pc/lr/regs/is_write...
# v2（服务端模块 ≥0.4.28；旧模块自动降级、v2 字段全 0）：事件带值 + 盲窗证据
d2 = parse_rwbp_watch_drain2(client.rwbp_watch_drain2())
#   d2.events[i].data/data_len（写=落地字节、读=访问前内存）、time_mono_ns/time_real_ns
#   d2.blindwin / d2.page_opens：**目标进程**的页被放开过（窗口内命中可能被静默丢弃；
#   服务端已按目标 tid/tgid 过滤，v1 会话与 ≤0.4.27 恒 0——别把"没报盲窗"当"没丢事件"）
#   d2.win_opens / d2.uaccess_opens：**模块全局**计数（别的 rwbp 使用者/框架 modify
#   规则页都会算），只作参考
#   d2.rec_size 应为 424（不符 = 模块/客户端 ABI 漂移，此时服务端按 v1 前缀交付）
client.rwbp_watch_del()                         # 结束务必 del（服务端起有后台 pump 线程）
```

### 用法二：无痕 hook / 更好的隐藏

- `client.support_extend_kpm()`（根服务 RPC）：**一次调用 = "模块在位则开启框架自身的内核级隐藏"**——agent/插件的 dex 与 lib 路径、`/memfd:albatross`、vdso 匿名段从 maps/proc 路径里消失，libart/libc/libmediadrm 的 smaps 脏页归零；同时 arm64 拦截器切到 rwbp **影子页跳板**模式、给框架自身代码段登记 PC bypass（自己的访问不触发断点规则；Java hook 初始化时 `CodeSlice::check_support` 也会自动探测）。开启后不可撤销。python 反检测注入流程（`anti_detection` + `enable_kpm`，均默认开）在注入时**自动**调它；返回 False = 模块未加载，此时 API ≥29 会退回 bind-mount 式隐藏（弱一档）。
- `client.hide_path(path, uid)` / `client.redirect_path(uid, src, dst)`（根服务 RPC）：按 uid 加**内核级**路径隐藏/文件重定向（app 读到指定假内容），比 mount namespace 方案更难发现；scope 粒度与上限见模块自带的头文件/文档注释。
- **modify-on-read**（代码已 patch、读回原样）：rwbp 的 `PR_RWBP_ADD_MODIFY`（假字节 ≤256B，**先 patch 完再加规则**）。框架尚未包成 API：用模块自带控制工具操作，或在 native 代码里按模块头的 `PR_RWBP_*` 常量直接 `prctl`。同族还有 PC bypass 规则（指定 PC 范围绕过断点/隐藏规则——比如让框架自己的访问不触发）。
- **隐藏生效后判注入成败一律走 RPC，不看 maps**：上面任一隐藏生效后，`/proc/<pid>/maps`
  里查不到 agent/插件/`/memfd:` 映射是**预期效果**（拿 maps 判断必然假阴性）——判据 =
  `get_address(pid)` 非空 + RPC 连接 + `client.ping()`/便宜 API 有响应，python 判据链见
  `runtime-rpc.md`「反检测与注入 flags」的「隐藏开启后如何判断注入成功」。

### 限制与坑（判据都写在 `albatross.h` 的 rwbp 节注释里）

- **同页非命中访问的放开窗口**：普通断点命中后整页放开 5ms，窗口内的后续命中**静默丢失且无计数**——热页按尽力而为对待；用 `AlbRwbpWatchProbe`（no-op 写探针）或 `AlbRwbpWatchGuardStartSampling`（定时采样）探盲区，连续判盲达阈值即会话 `reliable=0`，别把"静默丢"当"没人访问"。
- **监视目标必须是安静的数据页**：别 watch 代码页或与代码同页的缓冲（tcc cmodule 的 static 缓冲与代码同页）——保护代码页 = 取指陷阱风暴，目标线程内核态空转。
- **tagged heap（TBI/scudo，Android 12+ 常见）app 别监视活动堆块**：内核单步路径会清洗指针标签，后续 `free()` 触发 `Pointer tag was truncated` abort——这类目标改用 `AlbatrossWatchMemory` 或快照比对。
- 事件通道是**模块级单例环**（同时只能一个 enable 者），由 enable 的一方独占 drain。
- **返回值约定**：除 `Supported()`（1/0）外，成功 `>=0`、失败 `<0` 且值即 `-errno`；`Enable` 成功返回的是**环容量**——判据写 `ret == 0` 会把好模块判死（2026-10-05 评估轮真实事故）。

模块完整 ABI、hide scope、redirect 语义等细节以你拿到的 rwbp 模块自带文档与头文件（`README` / `USER_API` / `rwbp.h`）为准。

## 延迟 hook：库还没加载就先登记（C / 插件）

要 hook 的符号属于"目标 app 运行中才会 dlopen 的 so"时，用延迟 hook：登记
`(库名, 符号名, 替换/插桩)`，库被加载时自动解析并安装，安装发生在 `dlopen` 返回调用方之前。

```c
static void *(*orig_foo)(int);
static int my_foo(int v) { return orig_foo ? orig_foo(v) + 1 : v + 1; }
static void on_applied(long id, int state, void *addr, void *backup, void *ud) {
  if (state == ALB_DELAYED_APPLIED)
    orig_foo = (void *(*)(int)) backup;   // 备份(原函数跳板)只在这里拿得到
}
long h = AlbatrossHookFuncDelayed("libtarget.so", "_Z3fooi", (void *) my_foo, on_applied, NULL);
/* 库已加载则注册调用内立即安装; 取消(已安装会先卸载): AlbatrossCancelDelayedHook(h) */

/* 符号拿不到(未导出/只有 ID 里的地址)时按偏移: offset 是 ELF vaddr,
 * 实际地址 = 模块基址 + offset; 已加载时 offset = AlbDlsym(handle,符号) - AlbGetModuleBase(handle)
 * 基址必须取 load bias(dlpi_addr)——别用 dladdr 的 dli_fbase: 16KB 页设备上它低 0x2000 */
long h2 = AlbatrossHookInstrumentDelayedOffset("libtarget.so", 0x1A2B0, on_enter, 0 /* on_leave=NULL */, 0,
    on_applied, 0, INSTRUMENT_NO_GUARD);
```

**`on_leave` 传 NULL（如上）就是 enter-only**：不注册 leave 监听器 ⇒ 派发层不种"改写入参返回
地址"的陷阱。按偏移挂函数中段时**必须**这样写（中段站点上 leave 永远到不了，注册它只是白装
陷阱）；只观测 enter/参数/返回值时这也是最省的写法。别用"空实现"替代 NULL（一样会注册）。

- 只要加载事件不做 hook：`AlbatrossRegisterLibraryCallback("libtarget.so", listener, ud)`，
  回调返回 0 自动注销。
- 两个 API 同时出现在 `AlbatrossApi` 插件表与 CModule 符号表里，插件/CModule 直接按名调用；
  Java 侧走 `AlbNative.hookInstructionDelayed(lib, symbol|offset, ...)`（返回
  `DelayedHookRecord`，可查 `getState/getAddress/getBackup` 与 `unHook`；按偏移的
  重载取 long offset，配合 `DlInfo.getModuleBase()` 换算）与声明式的
  `AlbNative.hookNativeDelayed(Hooker.class, lib)`（注解语义同 `hookNative`，只是等库加载）；
  既有 `AlbNative.registerLibraryCallback` 内部已复用同一套加载通知核心。
- 平台：Android 挂 bionic `do_dlopen`（覆盖 dlopen/android_dlopen_ext/__loader_dlopen），
  Linux(glibc) 挂 libc `dlopen`/`dlmopen`；默认只生效一次，dlclose 后重新加载不会重挂。
  模块查找优先 `dl_iterate_phdr`、符号解析优先读**已加载镜像的内存 ELF**，所以
  extractNativeLibs=false（so 从 apk 直载、maps 里只有 apk 路径）的库按符号名与按偏移
  都能 hook；内存解析也接进了 `AlbDlopen`/`AlbDlsym`，`DlInfo`/`hookNative` 同样可用
  （该模式只看 `.dynsym`，非导出符号仍需文件解析）。
  APK 端到端用例（AlbatrossAndroid demo）：`NativeDelayedHookTest`
  （指令级）与 `NativeDelayedFuncHookTest`（声明式），靶子库启动时不加载。

## PLT hook：按 so 的导入表钩（GOT 改写；C / CModule / 扩展 so）

**什么时候用它**：只想钩**某个特定 so 发出的调用**（如"libtarget.so 调用的 SSL_read/open/malloc"）、
不想动被调方的代码页（天然不受禁 RWX 的 seccomp 影响）、或同一符号在不同 so 里要不同处理。

- 它是 **native C API**（`albatross.h` 的 PLT hook 段，`AlbPlt*`），**Java 层没有对应包装**：
  插件里从 **CModule 脚本**（`#include <albatross.h>` 直接调）或**原生扩展 so**（entry 拿到的
  `api->plt_hook_single` 等，AlbatrossApi **v8+**；老库上这些字段不存在，用
  `ALBATROSS_API_HAS_FIELD` 判一下）使用。
- 与 `hookInstruction` 的分工：hookInstruction 改**被调方函数入口**（全进程生效、要目标可重定位）；
  PLT hook 改 **caller 自己的 GOT 槽**（按 so 精确限定、不碰代码页、不受 W^X/seccomp(RWX) 限制）。

```c
/* CModule 脚本示例: 钩 libtarget.so 对 getpid 的导入, 观测后透传 */
#include <albatross.h>
static int (*g_orig_getpid)(void);
static int proxy_getpid(void) { return g_orig_getpid(); }        /* 观测/改写点 */
static void on_hooked(AlbPltStub stub, int status, const char *caller, const char *sym,
    void *new_func, void *prev_func, void *arg) {
  (void) stub; (void) caller; (void) sym; (void) new_func; (void) arg;
  if (status == ALB_PLT_STATUS_ORIG_ADDR)                        /* 写 GOT 之前: 必须当场存好 */
    g_orig_getpid = (int (*)(void)) prev_func;
}
int alb_main(int arg, char *out, int size) {
  AlbPltStub stub = AlbPltHookSingle("libtarget.so", 0 /*callee*/, "getpid",
      (void *) proxy_getpid, on_hooked, 0);
  if (stub == 0) return -1;              /* 参数非法/内存不足; 模块级结果看回调 */
  /* ... 目标 so 运行 ... */
  AlbPltUnhook(stub);                    /* 恢复 GOT(库已卸载/被外力改过时安全跳过) */
  return 0;
}
```

- 三种入口：`AlbPltHookSingle`（一个 so；还没加载就先登记，dlopen 后自动装）、`AlbPltHookAll`
  （所有导入了该符号的 so，含之后加载的）、`AlbPltHookPartial`（caller 过滤回调，返回非 0 才钩）。
- **延迟登记 = 三种入口的默认行为**（与 `AlbNative.hookInstructionDelayed` /
  `AlbatrossHookFuncDelayed` 同一用法，**没有也不需要单独的 delayed 入口**）：目标 so 没加载时
  任务静默挂起，它被 dlopen 时在**返回调用方之前**装好（首次调用即命中）；库 dlclose 后重新
  加载会重装；`callee_path_name` 指定的库晚于 caller 加载也会补解析。
- **与指令级 hook 独立、可叠加**：`hookInstruction`/`AlbatrossHookInstrument` 改被调方入口
  （全进程生效），PLT hook 改 caller 自己的 GOT（按 so 限定）；同一符号两层同时钩互不影响。
  Java 方法调用与
  Java→native 调用都不经 PLT，所以 PLT hook 与 Java 方法 hook 无交集。
- `callee_path_name` 非空时只钩"槽位确实解析到该库"的导入（同名多实现 / linker namespace）；
  库在但不导出该符号 → SINGLE 报 `ALB_PLT_ERR_NO_SYMBOL`，库没加载 → 静默等待。
- **两阶段回调**：先 `ALB_PLT_STATUS_ORIG_ADDR`（prev_func = 原函数，**必须在这条回调里存好**——
  写 GOT 与代理被调用之间没有时间窗），后 `ALB_PLT_OK` / `ALB_PLT_ERR_*`（DUP/PROT/CALLEE/…，
  完整表见 `albatross.h` 该节注释）。回调在框架锁内：可以再调 `AlbPlt*`（同线程可重入），
  别跨线程等另一个持锁路径。
- 同一 (so, 符号) 同时只允许一个 PLT 钩（第二个任务报 `ALB_PLT_ERR_DUP`）；`AlbPltUnhook` 恢复原值。
- 主可执行体、匿名映射、框架自身库不会被钩（主程序按 auxv `AT_PHDR` 识别，
  Android/bionic 上它的 `dlpi_name` 不是空串）；`AlbPltAddIgnore("libxxx.so")` 追加忽略名单。
- 覆盖 `.rel.plt`（JUMP_SLOT）与 `.rel.dyn`（GLOB_DAT/ABS + Android APS2 压缩）——所以
  `.data.rel.ro` 里保存的函数指针（"数据里的导入地址"）也会被一起改写。
- 限制：只能钩 `.dynsym` 里的导入（隐藏/私有符号没有导入表项，用 hookInstruction 或按偏移）；
  不支持同一 (so,符号) 的多钩链式（一个代理里组合多路观测）；目标 so 正被其它线程 dlclose 时
  没有跨映射的原子性保证（分析场景避开这个窗口）。

## 系统调用扫描 / hook：`AlbSyscall*`

不想按函数、按 so 钩，而是直接找**代码里的系统调用指令**时用这一层（C API，CModule 脚本可直接
调用；当前没有 Java 包装）：

- **扫描**：`AlbSyscallScan(module_filter, flags, cb, user_data)` 遍历已加载模块的 `PT_LOAD+PF_X`
  段，找 arm64/arm32 `svc #0`、x86-64 `syscall`、i386 `int 0x80`，对每个站点回调
  `AlbSyscallSite{module, module_base, address, offset, number, arch, size, resolved}`。
  `number` 是**静态推断**（向前最多 64 条，遇控制流停）；推不出为 `ALB_SYSCALL_NR_UNKNOWN(-1)`、
  `resolved=0`。`ALB_SYSCALL_SCAN_KNOWN_ONLY` 只报能推断的；`ALB_SYSCALL_SCAN_ANON` 额外扫匿名
  可执行映射（JIT/vdso）；`ALB_SYSCALL_SCAN_SKIP_SELF` 跳过框架自身模块。
- **单地址检查**：`AlbSyscallInspect(address, &site)` → 1=是站点、0=不是、<0 错误（x86 上从包含
  它的可执行段起点线性扫到站点，O(offset)）。
- **条件 hook**：`AlbSyscallHookSite(&site, on_enter, NULL, user_data, 0)` 或
  `AlbSyscallHookScan(&options)`（`decide` 回调按条件返回 `ALB_SYSCALL_SCAN_HOOK`）。hook 落在
  **系统调用指令本身**，等价于 `AlbNative.hookInstruction` 的 enter-only 中段插桩。
- **运行期读写**（回调里）：
  `AlbSyscallContextGetNumber/SetNumber`（arm64 x8 / arm32 r7 / x86-64 rax / i386 eax）、
  `GetArgument/SetArgument(n)`（0..5；x86-64 第 4 个是 r10）、
  `GetRegister/SetRegister(name)`（逃逸口，按名读写通用寄存器）、`GetSite/GetUserData`。

```c
static void on_enter(AlbSyscallContext *ctx, void *user_data) {
  unsigned long nr = AlbSyscallContextGetNumber(ctx);
  if (nr == __NR_openat) {
    const char *path = (const char *) AlbSyscallContextGetArgument(ctx, 1);
    if (path && strstr(path, "/proc/")) {
      // 改参数：把本次 openat 换到别处 / 换一个系统调用
      AlbSyscallContextSetNumber(ctx, __NR_faccessat);
      AlbSyscallContextSetArgument(ctx, 0, AT_FDCWD);
    }
  }
}

// 例：只钩 libc 里能静态推断出 openat 的站点
int want(const AlbSyscallSite *site, void *ud) {
  return site->number == __NR_openat ? ALB_SYSCALL_SCAN_HOOK : ALB_SYSCALL_SCAN_CONTINUE;
}
AlbSyscallHookScanOptions opt = {0};
opt.struct_size = sizeof(opt);
opt.module_filter = "libc.so";
opt.decide = want;
opt.on_enter = on_enter;
long installed = AlbSyscallHookScan(&opt);   // 返回安装数；失败计数在 out_failed
// ...
AlbSyscallUnhookAll();
```

要点与限制：

- **本轮只有 pre 回调**：`on_leave` 必须为 NULL（非 NULL 返回 `ALB_SYSCALL_ERR_UNSUPPORTED`），
  也不能"跳过系统调用"；`execve`/`exit` 这类不返回的调用只保证 pre 回调。
- **扫描回调运行在 `dl_iterate_phdr` 的持锁期**：不要在里面 `dlopen` / 大量分配；
  `AlbSyscallHookScan` 会先收集站点、枚举结束后才装钩（内部已处理）。
- **module 字符串只在扫描回调期间有效**；要留存请拷 `module_base`/`offset` 或直接存
  `AlbSyscallSite`（hook 记录只依赖 address/arch）。
- **一个站点只允许一个 syscall hook**（重复 `ALB_SYSCALL_ERR_DUP`）；装不上（重定位/近切片/
  权限）返回 `ALB_SYSCALL_ERR_HOOK`。
- **arm32 Thumb**：扫描能报 Thumb `svc #0`（只报 r7 能静态推断的，`0xdf??` 在数据里误报太多）；
  装钩要求站点起 4 字节可重定位，SVC 后常紧跟 `bx lr`，框架已允许跨过 SVC 再读一条指令凑够
  4 字节；W^X 模式 + 站点在 2 mod 4 时仍不支持。ARM 模式站点无此限制。
- **arm64**：SVC 不 clobber x16/x17，框架在 SVC 站点自动改用直接 B 续跑（普通中段 hook 的
  ldr+br 会破坏这两个寄存器）。
- 号推断是局部启发式：跨基本块/间接构造号报 unknown；不扫之后新 dlopen 的库；不扫 JIT
  （除非开 ANON）；arm32 A32/Thumb 双扫不去重。**i386 bionic** 的 syscall 走
  `__kernel_syscall` 共享 trampoline（包装函数设 eax 后间接 call），真正 `int 0x80` 前的号
  静态不可推断；`KNOWN_ONLY` 下扫不到 libc `write` 这类站点，需钩该 trampoline 并在回调里按
  运行期号过滤（会命中所有经它的 syscall）。

## 指令级 native hook：`AlbNative.hookInstruction`

按"库名（不带 lib 前缀 .so 后缀）+ 符号名"拦截 native 函数（**隐藏符号先
`resolveLocalSymbol` 拿地址，再用 `hookInstruction(address, ...)` 的地址重载**；
libc dlsym 看不到 `.symtab` 里的 local 符号），onEnter/onLeave 两个回调读写参数与返回值：

```java
HookRecord record = AlbNative.hookInstruction("api",
    "Java_qing_..._getInt",                       // JNI 导出符号或任意导出函数
    (invokeContext, userdata) -> {                // onEnter：函数进入
      long a2 = invokeContext.getNthArgument(2);  // 第 n 个"机器参数"（见下）
      invokeContext.setNthArgument(2, 4);
      long pc = invokeContext.getRegister("x0");  // 按名读写寄存器（架构相关）
    },
    (invokeContext, userdata) -> {                // onLeave：函数返回前
      long result = invokeContext.getResult();
      invokeContext.setResult(1222);
    }, null);                                     // userdata 原样透传给回调
...
record.unHook();   // 撤销；重复 unHook 返回 false
```

`NativeInvokeContext` 全部能力（蓝本：AlbatrossAndroid demo 的 `NativeInstructionHookTest`）：

| 方法 | 说明 |
|---|---|
| `isJavaThread()` | 回调发生在 Java 线程还是 Attach 过来的纯 native 线程——native 线程上 JNI 的 jclass 参数读出为 null |
| `getNthArgument(n)` / `setNthArgument(n, v)` | 第 n 个参数的机器值（long），**0 起算**。**JNI 函数**：0 是 JNIEnv、1 是 jclass，业务参数从 2 开始；**普通 C 函数**：0 就是第一个参数（`getNthArgument(0)`） |
| `getNthArgument(n, Class.class)` | 指针参数按 JNI 引用解成 Java 对象（jclass/jstring 等） |
| `getResult()` / `setResult(v)` | onLeave 里读写返回值（onEnter 里读无意义） |
| `getRegister/setRegister(name)` | arm64: x0-x30/w0-w30/fp/lr/sp/pc；arm32: r0-r15…；x64: rax…r15/rip；x86: eax…ebp/eip。名字不支持抛 IllegalArgumentException |
| `getPC()/getSP()/getFP()/getLR()` | 便捷读；**x86/x64 没有 LR，调 getLR 抛异常**（arm 上必非零） |

架构注意：

- **不需要 leave 就把 onLeave 传 `null`**：`onEnter`/`onLeave` 都可为 null（不能同时为 null）。只有注册了 onLeave，派发层才会去种"改写入参返回地址"的 leave 陷阱 —— 观测型用法（尤其"符号 + 偏移"挂函数中段）**只给 onEnter、onLeave 传 null** 是最省也最稳的写法。**别传"空实现"充数**（`(ctx, ud) -> {}`）：它同样会注册 leave 监听器、照样把陷阱装上（`hookInstructionDelayed` 的 Java 桥 2026-10-14 起会在 onLeave 为 null 时不再注册对应监听器；老版本即使不传也会注册一个空跳板）。
- **挂钩点必须在函数入口才有 `onLeave`**：leave 的派发靠"改写进入目标时保存的那份返回地址"，只有函数入口站点上它才会被目标的序言存进自己的帧、epilogue 取出来 `ret`。挂"符号 + 偏移"的**函数中段**时 `onEnter` 正常、`onLeave` 永远不到（语义如此）。**2026-10-14 起** arm64 装钩期会判定站点形态并自动把中段站点降级为 enter-only（装钩 `AlbLog` 告警一行；不做无效记账）；老库上中段站点 + onLeave 会泄漏调用栈条目，与真入口站点的 leave 共存时会崩 —— 中段观测点请只挂 onEnter（onLeave 传 null）。
- **参数寄存器**：arm64 前 8 个参数在 x0-x7、arm32 在 r0-r3，x86 参数全在栈上——`getRegister` 拿不到"参数寄存器"（demo 的 `firstIntArgRegister()` 在 x86 返回 null）。写寄存器只对通用寄存器生效，改 pc/lr/sp 不影响控制流。
- **读/改参数用按序号 API**：stalker 的 `cpu.getArgument(n)`/`cpu.setArgument(n, v)`（拦截器侧对应 `getNthArgument/setNthArgument` 语义一致：寄存器+栈回退）。按名写 "rdi" 一类在 i386 上无处可写，跨架构用例一律用按序号。
- **回调里能做重活**：onEnter/onLeave 在拦截器分发线程执行，demo 里在回调中跑 GC 也稳定；但仍应快进快出，别死等。
- **多线程装/卸钩是安全的（2026-10-15 起）**：框架内部把所有"改状态"的入口（装钩/卸钩/查询 backup/审计、以及 `AlbatrossTransactionBegin/End` 包住的成批装钩）用一把可重入锁串起来，派发路径（被钩函数的每次调用）不取锁。**2026-10-15 之前的库没有这把锁**：从两个线程同时装钩（典型：Java 装载线程 + 插件自起的 native 安装线程）会并发改空闲切片链表/共享 relocator，症状是安装期 `SIGSEGV_MAPERR`（`pc/lr` 落在 `libalbatross_base.so` 里，fault addr 是 32 位外观野值），或 `assert fail codeSlice->taken == false`。旧库上的规避=自己串行（同一把互斥锁包住所有装/卸钩调用）；根治=用 2026-10-15 之后的库。
- **可以钩"分配器本体"（`libc malloc/calloc/realloc/free`、`operator new/delete`、以及任何会分配的函数）—— 2026-10-15 起**：老库（< 2026-10-15）上钩这些函数会让目标进程**百毫秒内直接死**（线程第一次命中钩子时框架自己的 `new task_struct` 又走被钩的分配路径 ⇒ 无界递归栈爆；监听器里省分配、只挂 onEnter、改 flags 都没用 —— 钩**目标模块自己的 PLT 桩**才躲得开）。升级到含该修复的库即可。窗口内**框架自身**的少量分配对监听器不可见（与 guard 同语义），按尺寸/调用点过滤时不必为它们写特例。

## 声明式 native hook：`hookNative` + 注解

类似镜像类的写法（蓝本：AlbatrossAndroid demo 的 `NativeHookTest.ApiHooker`）：

```java
@TargetLibrary("api")                       // 目标 so：libapi.so
static class ApiHooker {
  @FuncBackup
  static native int getInt$Backup(int v);   // 备份原函数：native 声明，命名习惯 <符号>$Backup

  @FuncHook                                 // 替换实现：方法名 = 符号名
  static int getInt(int v) {
    return getInt$Backup(v + 100);          // 调备份即调原函数
  }
}
AlbNative.hookNative(ApiHooker.class, "api");   // 第二参数可省略（读 @TargetLibrary）
```

同族注解：`@FuncReplace`（完全替换）、`@FuncBeforeCall`/`@FuncAfterCall`（前后插回调不替换，**尚未实现，hookNative 遇到只记日志跳过**）、`@FuncBackup`（只备份）；`@Symbol` 标在 `long` 字段上可先把符号地址抓出来。

`@FuncHook` 的替换方法签名限制：参数/返回支持 `int/short/char/byte/boolean/long/String`（参数最多 16 个）；`float/double/byte[]` 不支持（安装期拒绝并打日志）——拦截器上下文读不到浮点寄存器，`byte[]` 无法从裸指针反推长度。`String` 返回值走线程级复用缓冲，调用方不得跨调用长期持有该指针。替换方法抛异常时清除异常并放行原函数兜底执行。

卸载：`AlbNative.unHookFunc(Method)` 或 `AlbNative.unHookFunc(hookerClass, "getInt")`——只移除该 FuncHook（`$Backup` 不受影响，原函数指令恢复），句柄一次性，二次调用返回 false。

### 目标返回"非平凡/大结构体"时（sret）：替换式钩子的返回约定必须一致

返回 `Return<void>`（HIDL）、`Return<T>`、或任何 **>16 字节/非平凡**类型的函数，ABI 上不由寄存器返回，
而是调用方把**返回缓冲的地址**交给被调方（arm64 = `x8`，arm32 = `r0`（隐藏首参），x86-64 = `rdi`）。
替换式钩子（C 侧 `AlbatrossHookFunc`、Java 侧 `@FuncHook`/`@FuncReplace`）把入口直接跳到你的实现，
框架**无法代你决定自己实现的 ABI**，于是：

- **要改返回值**：替换函数的声明/签名必须按同样的返回约定（C：返回 >16 字节的结构体/非平凡类型，
  让编译器把调用方的返回缓冲原样转给你对 backup 的调用；哪怕只用前两个字段也照这样声明）。
  写错（声明成 `void`/标量）的后果**不是装钩报错**，而是原函数经 backup 拿到的 sret 指针是
  你实现里留下的垃圾 → 目标写自己的返回值时崩在**目标自身**（症状极易被误判成"框架把 x8 弄丢了"）。
  arm64 上框架会在**装钩时告警一次**（logcat/stdout，`AlbatrossHookFunc` 路径）；C/CModule 侧还可以先查
  `AlbatrossTargetUsesIndirectReturn(addr)`（1/0/-1，声明在 `albatross.h`；插件 ABI 表里是
  `target_uses_indirect_return`，v5 起）确认目标形态。
- **只是观测/旁路**：用观测式（C 侧 `AlbatrossHookInstrument`、Java 侧 `AlbNative.hookInstruction`）——
  派发层在栈帧里全量保存/恢复寄存器，对 ABI 透明，不需要关心返回约定。
- 典型场景：qcrild 这类 RIL 接口 agent——`setResponseFunctions`/`getImsiForApp` 这一类
  `Return<void>` 目标用**观测式**；会改返回值的（卡状态/槽位结构体）用替换式，且替换函数返回
  结构化类型与目标一致。

## CModule：进程内动态编译 C（对齐 frida CModule）

`qing.albatross.nativehook.CModule` 用内置 tinycc 在目标进程内把 C 源码编译成可执行代码，适合高频回调（免 Java marshalling）或不想写辅助 so 的场景。蓝本：AlbatrossAndroid demo 的 `CModuleTest`。

**写完先编译自检（硬性流程）**：插件里的 C 源码是 Java 字符串拼接（见下例），编译发生在**设备上首次 arm/compile 时**——错误只有跑到那里才暴露。上设备前：①把 SOURCE 字符串的 C 内容抽出来（去掉 Java 拼接引号与 `\n`）喂 `albatross cmodule lint - --arch <目标架构>`（离线 clang，抓语法/类型/漏声明）；②有设备再 `albatross cmodule compile <file> -s <serial>`（根服务 fork 真编译，抓 lint 查不到的未解析符号；注意注入符号 `Map<String,Long>` 不参与、32 位 app 用 `--arch arm`）。Java 侧编译失败的 `CModuleCompileException` message 同样是带行号的完整 tcc 文本，读它定位。详见 `runtime-rpc.md`「上设备前自检」。

```java
CModule cm = CModule.compile(
    "#include <albatross.h>\n"
    + "static int count = 0;\n"
    + "static void on_enter(InvocationContext *ctx, void *data) { count++; }\n"
    + "int alb_install(void *target) {\n"
    + "  return AlbatrossHookInstrument(target, on_enter, 0, 0, 0, 0) >= 0;\n"
    + "}\n"
    + "int alb_count(void) { return count; }\n",
    symbols);                        // 可选: Map<String,Long> 注入外部符号
NativeFunction cnt = cm.getFunction("alb_count", Const.ARG_INT);
```

- **C 侧可用**：`#include <albatross.h>`（全部框架 API：HookFunc/HookInstrument/WatchMemory/AlbJavaHook*/AlbJavaCall*…）、常用 libc 头（string/stdlib/stdio/math/stdint/stdatomic/dlfcn…）、**`jni.h`**（随框架内嵌的 C 模式版本：`JNIEnv` 就是函数表指针，用 `(*env)->Xxx(env, ...)`；配套 `base_types.h`）、`android/log.h`（`__android_log_print`）、`AlbLog(tag, fmt, ...)`/`AlbLogPrio(ALB_LOG_*, tag, fmt, ...)`（logcat）。头文件构建期内嵌，设备无文件系统依赖。
- **免 include 有原型**：编译入口在用户源码前强制预置一份 `cmodule_prelude.h`（引入全部内置头），`malloc/strtoul/dlopen` 等常用函数不写 `#include` 也返回完整 64 位值；预置头未覆盖的符号按 `-Werror=implicit-function-declaration` 判编译失败（错误信息点名符号）。旧版对未声明函数按 C89 隐式声明成 `int func()`，指针/64 位返回值被静默截断（hook 挂垃圾地址那类事故）。
- **可用 libc 面与边界（2026-10-07 扩容；2026-10-13 补 A 档）**：虚拟头（time/fcntl/dirent/sys/types/sys/time，
  2026-10-13 增 sys/stat、sys/socket、sys/un、sys/epoll、sys/wait、sys/syscall、sys/prctl、netinet/in、arpa/inet）
  + 静态符号表约 140 项。**注入 app 的都是 libc 构建，
  预置头声明过的函数经 `dlsym(RTLD_DEFAULT)` 兜底，进程全局可见的（libc/libm/系统库，
  含 sin/cos/pow 等 math）基本全能直接调**；nolibc 构建（静态 server）没有 dlsym 兜底，
  内置表即全部。2026-10-13 新增的常用面（两种构建都可用）：**`syscall(number, ...)` +
  按架构 `__NR_*` 号表**（长尾系统调用免逐个内置）、**stat 族**（`stat/fstat/fstatat/chmod`，
  `struct stat` = 内核写入口径，32 位是 stat64 布局）、**socket 族**（unix/抽象 unix/IPv4
  TCP·UDP 全套 + `hton*/ntoh*/inet_addr/inet_aton`）、**epoll 三件**、**prctl**、
  **pipe/pipe2/dup2/fcntl/faccessat/readlink/pread/waitpid/raise**、**pthread 线程私有
  数据四件**。边界：math 仅 `sqrt/fabs/floor/ceil/round/trunc/fmod/fmin/fmax`、printf
  家族 **不支持 `%f/%e/%g`**（内核 vsprintf 移植——遇浮点转换输出 `{flt}` 占位并正常
  消费参数，不静默截断）、`localtime` 在 nolibc 是空壳桩（返回全零 struct tm，**未进表**；
  要可读时间用 `clock_gettime` 自算，或 libc 构建里 AlbDlsym 取平台 `localtime_r`）、
  `gmtime/strftime/getauxval` 没有提供。预置头没声明的函数别裸写（编译报错点名符号），在脚本里
  `AlbDlopen`+`AlbDlsym` 取地址 + 自写 typedef——app 自己的 so 是 RTLD_LOCAL 加载的
  （dlsym 兜底看不见），也只能这么取，示例见 `runtime-rpc.md`「进程内跑 C 脚本」。
  （arm32 脚本的 double 值错已修复——tcc float ABI 对齐 bionic softfp，2026-10-07。）
- **外部符号注入**：`CModule.compile(src, Map<String,Long>)` 传 name→地址（来自 `@Symbol`、`AlbNative.dlsym` 等），C 源码 `extern` 声明直接调用。
- **Java 调 C**：`cm.getFunction(符号, 返回类型, 参数类型...)` 返回 `NativeFunction`，`call(Object...)` 按签名调用（INT→Integer、LONG/PTR→Long、STR→String 传参/返回、FLOAT/DOUBLE 装箱；32 位平台 long 自动拆槽）。`NativeFunction` 也可独立用于任意地址。
- **错误处理**：编译失败抛 `CModuleCompileException`，message 是完整 tcc 错误文本（含行号）。
- **符号必须非 static**：`getFunction`/`CModule.getAddress`/RPC `cmodule_get_symbol` 只能取到有外部链接的符号——文件内 `static` 的函数/全局变量取不到（tcc 符号哈希只收录非 STB_LOCAL 符号），表现为返回 0 / "entry symbol not found"。
- **生命周期**：C 侧装的 hook 必须在最后一个引用 `cm.close()` 前卸载，否则代码页释放后回调悬空。相同 (源码, 选项, 注入符号) 的编译共享底层模块（缓存+引用计数），各实例独立 close；编译线程安全（内部串行）。
- **自省/调试（2026-10-13 新增，P0-P5）**：`AlbatrossCModuleDescribe/List/GetSource/GetSymbols/GetCapabilities/SetNote/Symbolize/Audit` + 脚本侧 `AlbatrossCModuleCheckpoint`（合作式取消/死线）/`AlbMemoryReadable`/`AlbMemoryWritable`/`AlbatrossCModuleCall`（argv 形态入口）；编译/释放台账自动打 logcat（tag `AlbatrossCModule`，含代码页区间与符号偏移），tombstone 里的 PC 可用 `cmodule_symbolize` 离线归因；`cmodule_free` 释放前自动审计残留引用（hook/延迟钩/RPC/Java hook `ALB_CMODULE_REF_JAVA_HOOK`）并告警。RPC 用法见 `runtime-rpc.md`「CModule 自省与调试」。
- 虚拟头清单与解析链见 `albatross.h` 的 CModule API 注释（payload 的 `resource/cmodule_headers/` 里有这份头；C 插件也可经 `AlbatrossApi->compile_cmodule` 使用）。
- **不写插件也能跑 CModule**：RPC `cmodule_run` / `cmodule_compile`+`cmodule_call` 在目标进程里直接编译执行一段 C（入口约定与生命周期红线见 `runtime-rpc.md` 的「进程内跑 C 脚本」节）；脚本里可用 `AlbatrossGetRpcServer()` + `AlbatrossRegisterRpcServer` 注册自己的 RPC 方法。

### C 侧 hook Java 方法（`AlbJavaHook*`）和 CModule 里用 JNI

CModule 脚本（或 native 插件）可以**不写任何 Java 类**，直接把一个 Java 方法的调用交给 C 函数：

```c
#include <albatross.h>
#include <jni.h>                      /* C 形态：JNIEnv 是函数表指针 */

static int on_enter(AlbJavaCallFrame *f, void *ud) {
  JNIEnv *env = (JNIEnv *) AlbJavaCallFrameGetEnv(f);   /* 分发所在 JNI native 的 env */
  jstring s = (jstring) AlbJavaCallFrameGetParamObject(f, 0);
  if (s != 0) {
    const char *utf = (*env)->GetStringUTFChars(env, s, 0);
    AlbLog("demo", "arg=%s", utf ? utf : "null");
    if (utf) (*env)->ReleaseStringUTFChars(env, s, utf);
  }
  AlbJavaCallFrameSetResultInt(f, 4242);
  return 0;                         /* 0 = 跳过原方法；非 0 = 继续执行原方法 */
}

int alb_install(const char *cls) {  /* cls 用 Class.getName() 换斜杠传进来 */
  AlbJavaHookCallback cb = { on_enter, 0 };
  AlbJavaHookOptions opt = { sizeof(opt), cls, "target", "(Ljava/lang/String;)I",
                             0 /*class_loader*/, &cb, 0 /*user_data*/, 0 /*flags*/ };
  long long id = AlbJavaHookMethod(&opt);   /* >0 = hook id；<0 = ALB_JAVA_HOOK_ERR_* */
  return id > 0 ? 0 : (int) id;
}
```

- 参数索引：实例方法 `0 = this`，静态方法 `0 = 第一个参数`；`bool/byte/char/short` 用 Int
  访问器；**类型不符的访问器返回 0 / 空操作**（不会读到相邻槽的垃圾）。引用参数、`this`、
  OBJECT 结果、`GetThrowable` 都是**引擎持有的全局引用**——别 `DeleteLocalRef/DeleteGlobalRef`，
  要长期持有自己 `NewGlobalRef` 一份。
- 读取返回值/异常：`on_leave` 或 `InvokeOriginal` 之后可用 `AlbJavaCallFrameGetResult{Int,Long,Float,Double,Object}`
  读取原方法返回值（`byte/short` 按有符号扩展，`char` 无符号，`bool` 0/1），用
  `AlbJavaCallFrameGetThrowable(f)` 读取待抛异常（`SetThrowable(f, 0)` 可吞掉异常）。
- `signature == NULL` 按名匹配：沿本类→父类→接口查找唯一方法，自动跳过 `BRIDGE/SYNTHETIC`
  桥方法，且同参数签名的父类/接口被覆写方法不视为歧义（真正不同参数重载返回 `ERR_AMBIGUOUS`）。
- `on_enter` 自己调过 `AlbJavaCallFrameInvokeOriginal` 之后**要返回 0**（否则原方法执行两次）；
  实例方法走 `CallNonvirtual*MethodA` 按声明类直调，hook 父类方法时子类 `super.foo()` 不会二次虚派发。
  `on_leave` 无论跳过还是原方法抛异常都会跑，可改结果 / `SetThrowable` 替换异常。
- 卸载：`AlbJavaUnhook(id)` 先摘除入口再有界等待在途回调退出（回调内自卸载立即返回 `ERR_BUSY`
  不空等 1s；重复卸载/乱传 id 返回 `ERR_ARG`，不会踩已释放内存），批量 `AlbJavaUnhookAll()`
  （**进程级**，只适合模块收尾）。`CLOSE` 红线：**`cm.close()` / `cmodule_free` 前必须先
  unhook**（或在 `alb_module_fini` 里卸）——释放前审计会检查 `ALB_CMODULE_REF_JAVA_HOOK` 并告警，
  强行释放后回调指针悬空。
- 前置/边界：目标进程 `Albatross.init` 已跑过（否则 `ERR_NO_VM`）；**不支持** native 方法、
  构造器、`abstract`/代理方法（`ERR_UNSUPPORTED`）；`AlbJavaHookMethod`/`AlbJavaUnhook` 支持直接在 native 线程调用
  （内部自动 daemon attach/detach）。flags：`NO_INLINE_PREVENT`（跳过调用方内联防护）、
  `NO_CLASS_INIT`（静态方法不强制可见化初始化）、`NO_LOCAL_FRAME`（回调承诺不建局部引用，
  省两次 ART 调用；别在回调里循环建引用，JNI 只保证 16 个默认容量）。
- 机制：C 回调运行在动态 hook 的 `nDispatch*` JNI native 里，trampoline 的桥入口仍是 Java 方法
  （ART 自建的过渡帧是栈遍历/GC 的前提），但避免了 Java 侧回调装箱与反射，真机实测比 Java 回调快约 11×。
- **CModule 里能用 JNI**：虚拟头含随框架内嵌的 C 模式 `jni.h` + `base_types.h`，脚本可以造/读
  Java 对象、取 `ClassLoader` 传给 `AlbJavaHookOptions.class_loader`、给 `SetThrowable`
  造异常；不需要（也不该）自己声明 JNI 类型。
- **CModule 主动调 Java（`AlbJavaCall` / `AlbJavaFindClass` / `AlbJavaDescribeException`）**：
  `cmodule_run`/`cmodule_call` 跑在 native 线程上，没有 JNIEnv——用 `AlbJavaCall(fn, user)`
  包一层，框架负责 attach（daemon）/detach、局部引用帧、detach 前的异常清理；`fn` 的签名是
  `int fn(void *env, void *user_data)`，里面一行 `JNIEnv *env = (JNIEnv *) env_ptr;` 就回到
  C 形态 JNI。类查找别用裸 `FindClass`（attached 的 native 线程只看 boot 类），用
  `AlbJavaFindClass(env, "com/foo/Bar")` 或 `AlbJavaFindClassInLoader(env, name, loader)`
  （点号/斜杠/`L...;`/数组描述符 `[Ljava/lang/String;`、`[I` 都支持，返回**局部引用**；
  框架缓存最多 8 个成功过的 loader，含动态 dex 扫描命中的自定义 ClassLoader）：

  ```c
  static int job(void *env_ptr, void *ud) {
    JNIEnv *env = (JNIEnv *) env_ptr;
    jclass c = (jclass) AlbJavaFindClass(env, "com/example/Foo");
    if (!c) return -1;
    jmethodID m = (*env)->GetStaticMethodID(env, c, "version", "()I");
    if (!m) return -2;
    *(int *) ud = (*env)->CallStaticIntMethod(env, c, m);
    if ((*env)->ExceptionCheck(env)) {
      char err[256];
      AlbJavaDescribeException(env, err, sizeof(err)); /* 格式化 Throwable.toString()，保留异常 */
      AlbLog("demo", "Java threw: %s", err);
    }
    return 0;
  }
  /* 非 Java 线程：内部 attach → 跑 job → detach；已是 Java 线程则直接用它的 env */
  int rc = AlbJavaCall(job, &version);  /* 0=OK，负=ALB_JAVA_CALL_ERR_*（含 ERR_THROW） */

  /* 想把"框架状态"和"job 自己返回了什么"分开，用 Ex（ERR_THROW 时也能拿到 job 的值） */
  int job_out = 0;
  int status = AlbJavaCallEx(job, &version, &job_out);
  ```

  约定：`fn` 里建的局部引用返回后全部失效（要跨调用持有自己 `NewGlobalRef`）；`fn` 别用 -1..-7
  表达业务结果（那是 `ALB_JAVA_CALL_ERR_*`）；抛过异常返回 `ERR_THROW`（非 Java 线程上异常已被
  框架清掉——不 clear 会在 detach 时被交给未捕获异常处理器，直接杀掉进程）；**进包装前线程上要是
  还留着 pending exception，`AlbJavaCall` 返回 `ERR_PENDING`、`AlbJavaFindClass` 返回 NULL 且都
  不执行也不清**——pending 状态下任何会抛的 JNI（例如按名找一个不存在的类）都会让 ART
  `LOG(FATAL)` 打死进程，自己先 `AlbJavaDescribeException` + `ExceptionClear` 再调；
  **不要在 `cmodule_run_isolated`（fork 子进程）里调 Java**——子进程里父进程 ART 锁/线程已失效，
  `AlbJavaCall`/`AlbJavaHook*` 会直接返回 `ERR_FORKED`；`cmodule_run` 的执行守卫在 `AlbJavaCall`
  期间会自动延迟 `SIGURG` 超时并在 C 侧崩溃跳出时补齐 detach/清帧；非 Java 线程上每次调用都是一次
  attach/detach，别放进每条事件的热路径，批量工作放同一个 `fn` 里。想在 logcat 看异常明细：
  `setprop debug.albatross.javacall 1`（异常路径按 1s 节流热读，**运行期随时生效免重启**）。

## Stalker 代码追踪

入口 `Stalker`，蓝本：AlbatrossAndroid demo 的 `StalkerTest`（8 个用例，注释即文档）。

**只读采集先别写 transformer**：只要“记录这个函数的调用序列/每条指令/寄存器/访存字节”，用内置默认 trace（Java `AlbNative.stalkerTraceFunction`，C/CModule `AlbStalkerTraceStart/StartOffset`，见下文「内置默认 native trace」）；transformer + `putCallout` 是给“要改寄存器/内存、按值回调、读指令没读写的寄存器”的场景。

### 配置与事件

```java
StalkerConfig config = new StalkerConfig().call(true).ret(true).block(true);  // 链式开关事件
// exec(true)/compile(true) 可选；eventBatchSize 默认 4096
config.transformer = iterator -> {          // 编译期：逐块改写翻译产物（可选）
  while (iterator.next()) {                 // 不 keep() 的指令会被丢弃！
    if (iterator.address() == innerAddr)    // iterator: address()/size()/mnemonic()/operands()
      iterator.putCallout(cpu -> {          // 执行期回调：cpu.getRegister/setRegister/getArgument/setArgument/getPC/SP/FP/LR
        cpu.setRegister("x0", 42);          // 改寄存器 = 改本次调用的参数（架构相关）
        cpu.setArgument(0, 42);             // 按序号改第 1 个参数（ABI 无关：i386 写栈、x64/arm64 写参数寄存器）
      });
    iterator.keep();
  }
};
config.eventListener = events -> {          // 事件在专用投递线程批量回调，可安全做任何事
  for (StalkerEvent e : events) {
    // e.type: CALL/RET/EXEC/BLOCK/COMPILE; e.location/e.target/e.depth
  }
};
```

### 四种 follow 入口

| 入口 | 语义 | 备注 |
|---|---|---|
| `Stalker.followFunction(addr, config)` | **推荐**：hook 目标函数，进入时开追踪、退出自动关；只追目标函数调用树 | 返回 handle，`handle.unhook()` 撤销（幂等） |
| `Stalker.followSymbol(lib, symbol, config)` | 按符号查址后 followFunction | 内部 openLib→getSymbolAddress |
| `Stalker.followCurrentThread(config)` | 裸 follow 当前线程后续全部执行（**注意可见性边界**，见下） | **必须先 `Stalker.excludeNamed("jit-code-cache")`**：JIT 缓存被 ART 持续回收，重写执行必崩；**不能 exclude libart**（JNI 返回路径进排除区会断链） |
| `Stalker.followThread(tid, config)` | 追其它线程（ptrace 感染，仅同进程） | arm64 / x86_64 / x86 可用；i386 事件投递有既有缺口。失败不再静默：用 `Stalker.tryFollowThread(tid, config)` 拿 boolean |

在 `hookInstruction` 的 onEnter 里 `followCurrentThread`、onLeave 里 `unfollowCurrentThread` = 精确追踪本次调用（回调内调用会自动延迟到回调边界生效，见 Stalker javadoc）。

**裸 follow 的可见性边界（2026-10-10 复核）**：`Albatross.init` 之后解释器的 `DoCall`
分发被框架的 Java hook 机制接管（分发代码在框架库里，而框架库对 stalker 自排除），
**经该分发执行的被调方（Java 方法体、JNI native 方法）整段原生执行** —— 裸 follow
只能看到解释器分发前后的转移，看不到被调方内部（因此"裸 follow 一个 Java 线程，
再断言目标 native 函数里的 CALL 事件"这种用法看不到事件；实测 26 个 CALL 事件全部
指向解释器/框架分发）。要看目标代码的执行：用 `followFunction`（追踪起点在目标函数
体内）或 `followThread` 追纯 native 线程；想在回调附近追踪用 onEnter/onLeave 的
`followCurrentThread`（同样只覆盖回到 native 之后的部分）。

### include/exclude 过滤

- `Stalker.includeModule("libfoo.so")` 白名单只翻译指定 so；多次调用并集；配了 include 才生效，集合外调用目标原生执行。
- `Stalker.exclude(addr, size)` / `excludeModule(name)` / `excludeNamed(substring)` 在白名单内挖洞或排除区域（断链语义：从排除区跳出的调用不再被追踪）。
- 过滤表是**会话级全局配置**：用完 `clearInclusions()`/`clearExclusions()`，否则污染后续用例。**arm32 后端过滤是 no-op**（`Exclude*/Include*` 都不生效，只有 bail 路径查表）；要在 arm32 上收窄"看到什么"，用**记录过滤** `AlbStalkerTraceOptions::record_ranges`（四架构一致，且不动插桩范围）。
- 过滤在 follow 之前配置（调用时快照）。

### 追踪窗口：定时（timeout）与事件数上限（AI 追踪必看）

**默认 60s 兜底**：没显式设置时, 会话在第一个 follow 起 60s 后自动停止——防止"忘了停"的
追踪一直占用目标进程。显式 `0` = 不限时（长追踪/需要人工停止时才这样写）。

```java
StalkerConfig config = new StalkerConfig().call(true).ret(true)
    .timeout(5000)      // 5s 窗口; 0 = 不限时; 不设 = 默认 60000
    .maxEvents(2000);   // 抓到 2000 条事件就停(投递点精确扣减, 停止收尾 ≤50ms); 0 = 不限
config.eventListener = events -> {
  for (StalkerEvent e : events) {
    if (e.isStopped())                  // 窗口结束的终止标记事件(不是真实执行事件)
      log("stopped, reason=" + e.stopReason());   // REASON_TIMEOUT / REASON_MAX_EVENTS
    ...
  }
};
StalkerFollowHandle handle = Stalker.followFunction(addr, config);
// 会话中随时改窗口: Stalker.setTimeout(ms) / setMaxEvents(n)
int reason = Stalker.getStopReason();   // 0 未自动停止 / 1 超时 / 2 事件数上限
long events = Stalker.getEventCount();  // 引擎已生成的事件数(含未投递/被桥丢弃的; 开新窗口时清零)
```

语义与边界（写进代码注释了, 别按直觉推断）：

- **窗口从第一次真正 follow 起算**：followFunction 是目标函数第一次被调用的那一刻（不是
  `followFunction()` 调用时刻）；followCurrentThread/followThread 就是 follow 那一刻。
  **目标始终没被调用就一直没有窗口计时**（超时不会触发）——"等了 5s 什么都没看到"时先确认
  目标真的跑过。窗口从**第一次** follow 起算，同一窗口内再次 follow（含 hook 内按次
  follow/unfollow 的写法）**既不重新计时也不清零计数**；只有上一次窗口被超时/上限停掉后
  再显式 follow、或调用 `setTimeout(ms)` 才开新窗口。长跑场景注意累计时长受同一个窗口的
  60s 兜底约束。
- **到点后事件流立即断**（不再投递、不再计数、内存不再涨）；但被追踪线程要走到下一个块边界
  才真正退出插桩代码——长块内（如紧循环）可能持续到函数返回，期间目标进程会偏慢。
- **只解除武装，不卸载 hook**：目标函数执行中 unhook 不受支持（Stalker javadoc 的硬约束），
  所以超时后 hook 仍在（进入不再 follow，开销是每次调用一次空回调）。彻底撤销仍用
  `handle.unhook()`。
- **重新开窗**：`Stalker.setTimeout(ms)` 清除停止状态并重新武装已有 hook（不必重新
  followFunction），下一次调用就恢复追踪；`followFunction(...)` 再次调用同样开新窗口
  （C API 侧同理：超时后重新 `AlbStalkerFollowFunction/Follow*` 就是新会话，不必先
  再调 SetTimeout）。
- 事件回调里拿到的 STOPPED 标记会把"窗口结束"作为事件流的一部分给出——插件把事件攒进列表
  时, 看到它能判定"数据已完整", 不必轮询。**但 STOPPED 只在窗口被超时/上限自动停止时产生；
  手工 unfollow/`unfollowFunction` 不产生**——那种情况按下面"追踪结束取尾部事件"一段的姿势
  取尾部事件（轮询 `getEventCount()` 至连续 3×200ms 稳定）。
  AI/宿主侧轮询请用 `Stalker.getStopReason()`（插件暴露成 RPC 转发即可）。
- **框架自身库永不进入 trace**（2026-10-06 起）：`followFunction/followCurrentThread/followThread`
  会自动把 Albatross 自身库的可执行区间从插桩范围排除（引擎生存需要——分发子树被翻译会在
  带 npth 类自建信号链的 app 上把故障信号转成静默死/ANR）。所以**不要期望从框架库内部收到
  事件**；`clearExclusions()` 会把这层防线一并清掉（自担风险）。目标函数如果就定义在
  Albatross 自身库里（罕见），事件同样会为空——换 hook/指令级方案。
- **信号处理器内的调用不会被自动 follow**（2026-10-06 起）：app 的信号处理器跑在 32KB 备用
  信号栈上，处理器内符号化/回溯调用命中被挂函数时引擎会跳过 follow（原生执行、无事件）——
  这是防备用栈炸穿的硬约束，不是"漏事件"的 bug。

C API 对应物（CModule/C 插件同样支持, 见下节）：`AlbStalkerSetTimeout(handle, ms)`、
`AlbStalkerSetMaxEvents(handle, n)`、`AlbStalkerGetStopReason(handle)`、
`AlbStalkerGetEventCount(handle)`，`ALB_STALKER_STOP_TIMEOUT/MAX_EVENTS` 是原因常量。

### 生命周期与约束

- **整进程同时只有一个 stalker 会话**（后配置者生效）。
- **followFunction 按线程配对（2026-10-05 起）**：配对状态与递归深度记在每个线程的 exec ctx 上，多线程同时进入目标函数 = 每个线程被独立 follow/追踪——**事件回调可能多线程并发，回调里读写共享状态要自己加锁**。配对态修复前的全局计数在多线程交错时会让 unfollow 被"代扣"、线程永久滞留追踪态。
- **超热函数可用（2026-10-05 起）**：FollowFunction 修掉了全局配对缺陷与"每次调用重建兆级上下文"的成本——超热目标（含分配器路径上的 libc 函数如 strlen）不再把进程拖到假死。注意：(1) **每线程独立配对**，多线程同时进目标函数 = 每线程独立追踪，事件回调并发需自行加锁；(2) **ctx 池化复用已全架构启用**（arm64 此前因"跳板把手代码被引擎翻译执行"偶发段错误而门控，2026-10-05 已修：框架自身生成代码登记 + 转移目标退回原生执行）；(3) 仍建议用 Exclude/Include 圈定追踪范围。
- 追踪结束取尾部事件：`Stalker.flushEvents()` **只封批、不等待投递线程**（事件由专用线程
  ≥2ms 轮询取走，桥侧缓冲分配失败还会静默丢事件）。unfollow 后立刻读 listener 攒的列表会
  偏少甚至为 0（2026-11-04 真机实测：同毫秒读到 0，1.7s 后同机同 dex 读到 8192 条）。
  正确做法：先轮询 `Stalker.getEventCount()` 至连续 3×200ms 不再增长，再读列表落盘。
  `getEventCount()` 是"引擎已生成"口径：比列表长度大是投递时滞；超时/上限的 STOPPED
  标记事件不计数，出现它时列表长度可能比计数大 1。
- 辅助 API：`setTrustThreshold`（自修改代码检测，默认 1）、`invalidate(addr)`（代码变了刷块缓存；**可在未被追踪的控制器线程/主线程调用**，对所有被追踪线程生效；在被追踪线程内调用只作用于该线程）、`garbageCollect()`。
- **callout 别放在被 hook 替换过的指令处**：函数首指令被拦截器 patch 后 stalker 从其后接管，永远编译不到首指令（demo 把 callout 放 inner 而非 target 的原因）。
- **多轮调用要每轮 putCallout**：每轮 unfollow 会销毁 ExecCtx、下轮重新编译，transformer 里不重新插 callout 就计数不到（demo 用例 6 注释）。
- `putCallout` **arm32 已支持**（2026-10-21 起；此前 JNI 桥残留「arm32 暂不支持」的拒绝，会抛 UnsupportedOperationException 把 transformer 在块中间打断，进而生成残块/栈漂移）。注意 arm32 上 `NativeCpuContext.getPC()` 是**剥位**地址（frida 语义，native C 用例同口径），要对照 `iterator.address()`（thumb 带位）请用 `address() & ~1`。

### 与 hookInstruction 组合的典型模式

分析某 so 的执行流（需要自己决定保留/丢弃指令、改寄存器或做事件聚合时）：`hookInstruction` 拦入口函数 → onEnter `followCurrentThread`（或 `followFunction` 直接给地址）→ transformer/callout 采集 → onLeave `unfollowCurrentThread` + `flushEvents` → 事件里按 `includeModule` 圈定的地址范围归并到符号（`DlInfo.enumerateFunctions` 建地址→符号表）。**只是要记录寄存器/访存字节时不要走这条**——直接用下一节的内置默认 trace（`AlbStalkerTraceStart/StartOffset`，或 `StartEx` 要 NDJSON/区间过滤）。

## 内置默认 native trace：免写 listener 的函数级追踪（RPC 直用）

**选它还是 transformer**（先看这张表，别默认写 transformer）：

| 需求 | 内置默认 trace | transformer + putCallout |
|---|---|---|
| 只读记录函数调用树：参数/返回值/EXEC 寄存器/访存字节 | ✅ 一次 Start，文本或 NDJSON | 不必 |
| 改寄存器/内存、按指令做自定义动作、按值决策 | ❌ 只读 | ✅ |
| 读指令没读写的 GPR（如入口处全量 GPR）、按地址读任意内存 | ❌ EXEC 只记 capstone 的读/写掩码（最多 8 个，超出标 truncated）；mem 只跟访存指令（≤64B） | ✅（`getRegister` 按名读 GPR；浮点/向量寄存器两边都不支持按名读） |
| 第 7+ 个参数 / 栈上参数 | ❌ CALL 只记前 6 个参数 GPR（x86 前 4 个，栈参不展开） | ✅ `getArgument(nth)` |
| 系统库 callee 内部的事件 | ❌ 默认被过滤；`StartEx` 用 `record_ranges` 包住系统库区间可覆盖 | ✅ |
| 只要一个函数、一次窗口、事后离线看 | ✅ | 过度设计 |

**适用场景**："追踪某个 native 函数，把运行过程记录下来"——不想写 transformer/eventListener
时，用内置的 C++ 默认 trace：CALL 打印参数寄存器 + SP/LR，RET 打印返回值，EXEC 按块编译期
capstone 解析的读/写寄存器打印对应值，**访存指令另打印读/写的数据字节（mem 行，默认开）**，
BLOCK 记块边界；**系统库（/system /apex /vendor /product /odm 与匿名映射）里的事件自动
过滤**，只留 app 自己的代码。追踪结束（超时/事件数上限/手动停）自动落盘到指定文件。

**热函数也追得动（2026-10-05 起）**：默认 trace 走 FollowFunction + exec ctx 池化 +
按线程配对，目标函数每秒数万次调用（含 libc 分配器路径上的 strlen/memcpy 等）不会再把
进程拖死；注意两点变化——(1) 多线程同时调用目标函数时每个线程都会被独立追踪，落盘记录
带 `[tid:depth]` 前缀可区分线程；(2) 框架自身库已从插桩范围排除，trace 里不会出现框架
分发噪声。

AppApi（app_client，进程内单会话）：

```python
# 追踪: lib 子串匹配 + 符号名解析, 或直接给地址; 返回 False = 解析失败/已有别的目标在追
app_client.trace_native_function("libapi.so", "Java_..._getInt", 0,
                                 timeout_ms=-1,   # -1 默认 60s 兜底, 0 不限
                                 max_events=0,    # 0 = 不限
                                 flags=0,         # bit0 = 只记录主线程;
                                                  # bit1 = 不记录访存字节(默认记录);
                                                  # bit2 = 延迟: 目标库还没加载时先登记,
                                                  #        加载后自动开始(等待期 pending)
                                 log_path="/data/data/<pkg>/files/native_trace.log")
app_client.stop_native_trace()                  # 手动停并落盘(含取消延迟登记)
app_client.native_trace_status()                # JSON: running/started/pending/state/target/
                                                # log_path/stop_reason/appended/dropped/
                                                # readable/ring_cells/mem_bytes/file_written
app_client.native_trace_dump(4096)              # 直接取格式化文本(max_bytes 截断)
```

落盘文本格式（每事件一行，符号 `模块名!符号+0x偏移` 由 dladdr 反查）：

```
[1205:2]   > libapi.so!getInt+0x0 (r0=0x3e8, sp=0x7fc3.., lr=libapi.so!caller+0x40)
[1205:2]     mov r0, r1 ; r0=0x3e8 r1=0x8      @ libapi.so!getInt+0x10
[1205:2]     ldr x2, [x1, #0x18] ; x1=0x7f9a.. @ libapi.so!getInt+0x14
[1205:2]       mem R 0x7f9a12c018 8B: ef cd ab 89 67 45 23 01
[1205:2]     str w0, [sp, #0xc] ; w0=0x3e8 sp=0x7fc3.. @ libapi.so!getInt+0x18
[1205:2]       mem W 0x7fc312340c 4B (w0): e8 03 00 00
[1205:2]   < libapi.so!getInt+0x20 (r0=0x3e9)
# stopped: timeout
```

**mem 行（访存字节）**：紧跟在对应 EXEC 行下，`mem <方向> 0x<地址> <字节数>B [(来源)]: <十六进制字节>`。

- 方向：`R` = 读到的内存数据（load/比较等读侧访问）；`W` = **写入的数据**（store，从源寄存器/
  立即数重建，括号里是来源如 `(x0)`/`(x0,x1)`/`(v0)`/`(imm)`）；`RW` = 读改写（原子/`add [mem]`），
  显示读侧内存快照；`W*` = 写入数据无法重建（x86 的向量寄存器不在上下文里、arm 多寄存器交错
  存储 `st2/st3/st4`），显示写前内存快照。
- 字节数 = 该次访问的宽度，上限 64（`st1` 四寄存器等超宽访问截断到前 64 字节）；尾部未映射时按
  实际读到的字节数打印并标 `(partial)`。宽度按架构取证：x86 用操作数 size；arm64/arm32 看助记符
  后缀（`strb`=1、`strh`=2）+ 数据寄存器宽度（`stp x0,x1`=16），向量看排列（`str q0`=16）。
- 读侧读的是**指令执行前**的访问地址内容（load 读到的就是这份数据）；访问地址算不出或读不到
  （未映射、fs/gs 段相对、`rep` 前缀串操作、`prfm`/`lea`/多字节 `nop` 这类假访存）时不打印该行。
- 代价与容量：默认开启时每条访存指令多一次安全读取，环形缓冲里的"有效指令数"约减半
  （默认 16384 条环）；不要这笔开销就传 `flags=0x2` 关闭（`native_trace_status` 的 `mem_bytes`
  可确认当前窗口的开关）。
- 目标函数由 JIT/AOT 之外的代码**自修改**（运行中 patch）时，缓存的操作数描述符可能与新指令
  不一致——默认 trace 面向固定原生函数，遇到自修改代码请把窗口缩小或关闭访存字节。

约束与语义：

- **lib+symbol 解析在 Android 16(API 36) 模拟器上可能失手**（进程内枚举只见系统库,
  见 troubleshooting 的环境类坑），此时先触发一次让目标自报地址再按 address 追踪
  （让目标 app 的 JNI 接口返回函数地址即可, 这也是冒烟脚本的做法）。
- **log_path 必须是目标进程可写的路径**：传 `/data/local/tmp/...` 这类 shell 目录会静默写不出
  （文件不生成、`file_written=false`），用 `/data/data/<pkg>/files/` 或 `/sdcard`，之后 root/pull 取回
  （2026-10-07 豆包实测案例）。
- **进程内单会话**：一次追一个函数；换目标返回 False，同目标重复调用 = 幂等/重开窗口
  （清空记录重新计数, 新参数以本次调用为准）。目标函数执行中不做 unhook（与 Java 桥
  "只 disarm 不 unhook"同口径）。会话槽与 native 面 `AlbStalkerTrace*` 共用，Java 与 CModule
  混用时互相可见。
- **延迟启动**（`flags` bit2 / native 面 `ALB_STALKER_TRACE_FLAG_DELAYED`）：目标 so 还没加载
  时先登记，库被 dlopen 加载后自动解析并开始（安装早于 dlopen 返回，首次调用即被记录）；
  等待无限期（可 `stop_native_trace` 取消），期间 `native_trace_status` 的 `pending=true`。
  库已加载且能解析时与不传本 flag 等价。**注意**：延迟登记要求库名（按名字等加载）、
  重复请求同目标只是改参数；等待中换目标依旧被拒。
- **环形缓冲**有上限（64 位默认 16384 条 ≈ 1.5MB）：满了覆盖最旧并计 `dropped`；
  EXEC 逐指令事件量很大，长函数优先配 `max_events` 或依赖超时窗口。
  `max_events`/超时按**引擎事件**计数（含被过滤的系统库事件），实际记录数看
  `native_trace_status` 的 `appended`。
- 落盘时机：手动 `stop_native_trace` 立即写；超时/上限自动停后在**下一次任意 trace RPC
  查询**时补写（`native_trace_status` 返回 `file_written` 判断）。文件没写完前
  `native_trace_dump` 也能直接拿文本。
- 超时/上限窗口语义与 Java 侧 Stalker 一致（见上一节"追踪窗口"）；引擎层事件结构对
  C API 透明追加（`AlbStalkerEvent.exec.regs`），老消费者不受影响。

### 异步执行与超时代答（trace_native_function 走 MSG_ASYNC_CALL）

`trace_native_function` 标了 `@AsyncRpc`（python 侧 `@rpc_api(is_async=True)`）：
调用经 `MSG_ASYNC_CALL` 把 arm 动作交给 agent 的**工作线程**执行——arm 卡死
（stalker 撞锁/超热目标）只占住工作线程，**循环线程与其它客户端照常**
（ping/其它 RPC 都活着），客户端由服务端超时代答逃生，不再需要杀进程：

- 服务端硬超时 60s（< 客户端默认 100s）代答 `RPC_JOB_TIMEOUT`；
- 工作线程被卡死 job 占住 90s 后，新异步投递回 `RPC_JOB_OVERLOAD`（显式拒绝）；
- 老 agent（无此骨架）回 NO_HANDLE，python 端自动降级同步重发——无需按版本分支。

**给新的高危 RPC 加异步**：Java 接口方法标 `@AsyncRpc`（qing.albatross.server）
+ python 方法 `@rpc_api(is_async=True)`。已覆盖高频异常方法集之外的按需追加；
普通/快速方法不要标（工作线程只有一两个，别浪费在快调用上）。


## 从 C / CModule 使用 stalker（`AlbStalker*` 公共 C API）

stalker 有完整的 C 接口（`albatross.h`），**C 插件**（`AlbatrossApi->stalker_*`）与 **CModule** 里编译的 C 代码可直接使用——回调全程无 JNI/Java 边界，事件处理开销低于 Java 层。C 侧可用符号已注册进 CModule 符号表，`#include <albatross.h>` 即见声明。

### API 速查

- 句柄：`AlbStalkerNew/Free`（`Free` 在仍有未回收上下文时返回非 0 拒绝）、`AlbStalkerTransformerNew/Free`（回调 NULL = 默认保留全部指令）、`AlbStalkerEventSinkNew/Free`（掩码 `ALB_STALKER_EVENT_CALL/RET/EXEC/BLOCK/COMPILE`）。
- 追踪：`AlbStalkerFollowCurrentThread`（调用点之后进入追踪；实现是**汇编尾跳**，不返回到它的调用者）、`AlbStalkerUnfollowCurrentThread`、`AlbStalkerFollowThread(tid)/UnfollowThread(tid)`（**推荐**；跨线程 ptrace 感染，返回 `ALB_STALKER_FOLLOW_*`：`OK`/`ERR_ARG`/`ERR_THREAD`/`ERR_BUSY`/`ERR_INJECT`/`ERR_NOMEM`；`AlbStalkerFollow(tid)/Unfollow(tid)` 是兼容别名）、`AlbStalkerFollowFunction(addr, flags, transformer, sink)`（hook 挂函数，进入 follow/退出 unfollow，按线程配对、递归安全；多线程同时进目标函数 = 每线程独立追踪，回调需自行保证线程安全；超热函数（数万次/秒）经 ctx 池化可承受；`flags` 传 `INSTRUMENT_NO_GUARD`）。
- 过滤：`AlbStalkerExcludeRange/ExcludeModule/ExcludeNamed` 与 `Include*` 对应物（含 `AlbStalkerIncludeRange`——区间白名单，与 Java 面 `Stalker.include` 同语义）、`Clear*`（表是会话级全局配置，用完清理）。
- transformer 回调内（`AlbStalkerTransformFunc(iterator, ud)`）：`AlbStalkerIteratorNext`（回吐 `{address, size, id}`，`id` 为 capstone opcode 如 `ARM64_INS_BL`/`X86_INS_CALL`）、`IteratorKeep`（不 keep 即跳过）、`IteratorPutCallout`（在当前位置插执行期回调）；**指令语义**：`AlbStalkerIteratorMnemonic/Operands`（capstone 文本，指针只在本次回调内、下一次 `IteratorNext` 前有效）、`AlbStalkerIteratorRegMask(&rd, &wr)`（读/写 GPR 掩码，槽位序与事件 `exec.regs` 一致：arm64 0-28=x0-x28/29=fp/30=lr/31=sp；arm 0-15；x64 rax..r15；x86 eax..edi）。
- callout 回调内（`AlbStalkerCalloutFunc(ctx, ud)`）：`AlbStalkerContextGetRegister/SetRegister(ctx, "x0", &v)`（按名，跨架构）、`AlbStalkerContextGetArgument/SetArgument(ctx, nth[, v])`（第 n 个函数参数读/写——写走各架构原生参数位置（x64=rdi/arm64=x0/i386=栈参），比按名写寄存器可移植；i386 参数走栈，按名写寄存器改不到参数）。
- 控制：`Get/SetTrustThreshold`、`AlbStalkerInvalidate(addr)`、`AlbStalkerGarbageCollect`。
- 追踪窗口：`AlbStalkerSetTimeout(handle, ms)`（0 = 不限, 不开新窗口就是默认 60s 兜底, 再调用=开新窗口）、
  `AlbStalkerSetMaxEvents(handle, n)`、`AlbStalkerGetStopReason(handle)`（`ALB_STALKER_STOP_*`）、
  `AlbStalkerGetEventCount(handle)`。触发后同样只解除武装不卸载 hook, 语义与 Java 层一致。

### CModule 里的最小 tracer

```java
CModule cm = CModule.compile(
    "#include <albatross.h>\n"
    + "extern int target_func(int x);\n"          // 注入符号(宿主函数)
    + "int alb_exec_count = 0, alb_call_count = 0;\n"
    + "static void on_event(const AlbStalkerEvent *e, void *ud) {\n"
    + "  if (e->type == ALB_STALKER_EVENT_EXEC) alb_exec_count++;\n"
    + "  else if (e->type == ALB_STALKER_EVENT_CALL) alb_call_count++;\n"
    + "}\n"
    + "int alb_trace(void) {\n"
    + "  AlbStalkerHandle *s = AlbStalkerNew();\n"
    + "  AlbStalkerEventSinkHandle *sink = AlbStalkerEventSinkNew(\n"
    + "      ALB_STALKER_EVENT_EXEC | ALB_STALKER_EVENT_CALL, on_event, 0);\n"
    + "  AlbStalkerFollowFunction(s, (void *) target_func, INSTRUMENT_NO_GUARD, 0, sink);\n"
    + "  int r = target_func(20);\n"               // 这段调用被追踪
    + "  AlbStalkerUnfollowFunction(s, (void *) target_func);\n"
    + "  AlbStalkerEventSinkFree(sink);\n"
    + "  while (AlbStalkerGarbageCollect(s)) {}\n"
    + "  AlbStalkerFree(s);\n"
    + "  return r;\n"
    + "}\n",
    symbols);
```

在 CModule 里定义回调（transformer/callout/事件）完全可行：回调是被普通间接调用执行的。

### 从 C / CModule 用内置默认 trace（`AlbStalkerTrace*`）

上一节"内置默认 native trace"的同一套能力在 native 面完整可用（`albatross.h` 的
`AlbStalkerTrace*`，Java 面 `AlbNative.stalkerTraceFunction` 与它是同一份实现、同一个会话槽）——
不想自己写 transformer/sink 聚合事件时，C/CModule 直接用这一族：

```c
#include <albatross.h>
char dump[8192];
/* 立即追踪（给地址），或按 lib 名子串+符号名解析；timeout<0 = 60s 兜底, 0 = 不限 */
/* log_path 必须是目标进程可写的路径；/data/local/tmp 是 shell 的，进程内写不出（静默不生成文件） */
if (AlbStalkerTraceStart("libtarget.so", "encrypt", 0, -1, 0, 0,
                         "/data/data/<target-pkg>/files/t.log") == 0) {
  trigger_the_target();                       /* 触发目标执行 */
  AlbStalkerTraceStop();                      /* 停窗口 + 落盘 */
}
AlbStalkerTraceDump(dump, sizeof(dump));      /* 文本（符号名/寄存器/访存字节） */
AlbStalkerTraceRelease();                     /* 目标已静止: 释放会话, 之后可换目标 */

/* 延迟追踪：目标 so 还没加载时先登记, 加载后自动开始（首次调用即被记录） */
AlbStalkerTraceStart("libtarget.so", "encrypt", 0, -1, 0,
                     ALB_STALKER_TRACE_FLAG_DELAYED, NULL);   /* 返回 1 = 已登记等待 */
```

- 返回码：`0` = 已开始；`1` = 已登记等待（延迟）；负值 = `ALB_STALKER_TRACE_ERR_ARG /
  _NOT_FOUND / _START / _BUSY(换目标) / _TRIGGER(环境装不上加载触发器) / _MEMORY`。
- 状态与查询：`AlbStalkerTraceState()`（`ALB_STALKER_TRACE_NONE/PENDING/RUNNING/STOPPED/FAILED`）、
  `AlbStalkerTraceGetStopReason()`（`ALB_STALKER_STOP_*`，无会话 -1）、
  `AlbStalkerTraceStatus(buf, size)`（JSON，含 `pending/state/lib/symbol`，延迟中用来诊断"在等谁"）、
  `AlbStalkerTraceDump(buf, size)`（文本）。两个缓冲输出都是 snprintf 口径：NUL 结尾、返回
  **应有长度**（>= size 表示被截断，换大缓冲重取）；`buf=NULL/size=0` 只取长度。
- 偏移模式：`AlbStalkerTraceStartOffset(lib, vaddr, ...)`（符号未导出、只有 IDA 里的 vaddr 时用；
  延迟等待同样支持）。
- 单会话与换目标：同目标重复 Start = 幂等/重开窗口；换目标 `ERR_BUSY`，`Release` 之后才能换
  （Java 面没有 Release，会一直保留到进程结束）。解析到但安装失败（如目标已被替换式 hook 占用）
  时状态为 `FAILED`，可直接再 Start 重试。
- CModule 里同样可直接调（符号表 + 内嵌 `albatross.h` 已就绪）。

### VM / 解释器分析：区间 trace + NDJSON（AI 分析 VM 的主路径）

分析 VMP / 脚本引擎 / 解释器时，目标常常是**一段代码**而不是入口明确的函数，而且只关心分派循环
（callee 的语义事件会把环冲掉）。用 `AlbStalkerTraceStartEx`（`albatross.h`）一次调用完成，
不必写 transformer/sink：

```c
#include <albatross.h>

/* 1) 目标：线程 tid 或函数地址；record_ranges 只收窄"记录"，不放宽/收紧插桩 */
AlbStalkerRange range = { vm_text_lo, vm_text_hi };     /* 例如 libxxx.so 的 vmtext 段 */
AlbStalkerTraceOptions opt;
memset(&opt, 0, sizeof(opt));                            /* 必须清零 + 设 size */
opt.size = sizeof(opt);
opt.thread_id = worker_tid;                              /* 或 opt.address = dispatch_loop */
opt.record_ranges = &range;
opt.record_range_count = 1;
opt.ring_cells = 65536;                                  /* 0=默认 16384；上限 1<<20 */
opt.flags = ALB_STALKER_TRACE_FLAG_MEM_BYTES_OFF;        /* 只要指令流可关掉访存捕获 */
opt.log_path = "/data/data/<pkg>/files/vm.ndjson";       /* 注意：必须是目标进程可写路径 */
opt.log_format = ALB_STALKER_TRACE_LOG_NDJSON;
if (AlbStalkerTraceStartEx(&opt) == 0) { trigger_vm(); }
AlbStalkerTraceStop();                                   /* 停窗 + 落盘 */
AlbStalkerTraceDumpNdjson(buf, sizeof(buf));             /* 或已经落盘的 ndjson 文件 */
AlbStalkerTraceRelease();                                /* 线程目标：目标已静止/已退出后再调 */
```

NDJSON 每行一个对象，字段名对齐 rwbp journal（同一套离线分析习惯）：
`i` 序号 / `t` tid / `k` (`call|ret|exec|block|mem|stopped`) / `pc` / `tg`（call 目标）/ `d` 深度 /
`loc`、`tgs`（符号化文本）/ `rm`（GPR 掩码）/ `r`（寄存器名→`0x..`）/ `insn`（EXEC 行自带
`mnemonic opstr`，分析端不用再带反汇编器）/ `m`（MEM：`ea/sz/dir/v/src`）/ `reason`。

- **`record_ranges` 是记录过滤，不是插桩过滤**：插桩范围仍由 `Exclude*/Include*` 决定；
  记录过滤只决定"哪些事件进环"，被追踪代码的执行路径完全不变（判据：追踪前后 VM 自证日志/结果一致）。
  给了 `record_ranges` 就**替换**默认的"非系统库 + 目标模块"策略；框架自身库仍永远剔除。
- **状态排障**（`AlbStalkerTraceStatus`）：`record_filtered` = 被记录过滤挡掉的事件数。三种"0 条记录"：
  ① `engine_events=0` 目标没执行/follow 没生效；② `engine_events>0 && appended=0 && record_filtered>0`
  区间没覆盖到；③ `dropped>0` 环太小。
- **不支持**：`ALB_STALKER_TRACE_FLAG_DELAYED`（延迟按库名等待，与线程/区间语义冲突）；
  以及"哪条线程进入区间就自动追"（引擎没有区间入口探针，线程目标只追跟随时刻已存在的线程）。
  `record_ranges` / `ring_cells` 建立会话时定死，换区间要 `Release` 后重开（同目标区间不同 → `ERR_BUSY`）。

### rwbp vs stalker 决策表

两者不是替代关系，是不同面。**不要用 rwbp 硬凑代码流**（热页有 5ms 盲窗、页粒度、只有命中点），
**也不要用 stalker 硬凑数据归属**（要翻译全部执行路径，热目标开销大）。

| 你要回答的问题 | 用哪个 | 理由 |
|---|---|---|
| 这块内存（解密输出/buffer/表项/字段）被谁读/写了？值是什么？ | **rwbp** | 零代码改动、页粒度命中自带 `pc/lr/sp/regs/value`，冷页可靠 |
| 目标在执行哪些指令？opcode 调用序列是什么？寄存器是什么？ | **stalker 区间 trace**（本节） | 控制面；`insn` + `regs` + `call/ret` 序列 |
| 某个函数被调用时的参数/返回值 | `hookInstruction` 或 `FollowFunction` + callout | 函数级，开销低 |
| 目标对我改过的代码做了完整性自检 | **rwbp 的 hide/modify 族**（无痕） | stalker 会重编译，原地址不执行 |
| 自检 + 还要看执行流 | 先用 rwbp 的 hide 族藏痕迹，再 stalker 追**最小范围** | 两者可同时用（rwbp 是内核页保护，stalker 是用户态重编译） |
| 热页（分配器/热点结构）数据归属 | **进程内轮询观察器**（`AlbatrossWatchMemory` 的页保护后端或自己轮询） | rwbp 在热页上几乎全盲（实测 ~99% 丢失） |

VM 分析的典型组合：**rwbp 盯解密/分发表所依赖的数据页 → stalker 区间 trace 看分派序列 → 两者用同一套
NDJSON 字段名离线对齐**。



- **事件/transformer/callout 回调都在被追踪线程同步执行**：只做轻量处理（计数、改寄存器），不要做重活、不要在回调里再调 stalker API（`AlbStalkerFollowCurrentThread` 是例外——它必须在目标线程调用）。
- **裸 follow 前必须先排除 JIT 代码缓存**：`AlbStalkerExcludeNamed(s, "jit-code-cache")`，否则重写执行必崩。
- **表在编译路径零分配**：跟踪范围用 Exclude/Include 限定，不要裸 follow 整个进程（内部映射表预留有限，超出会在编译路径扩容，存在与目标线程持分配器锁时的重入风险）。
- **代码空间耗尽会优雅降级（不是崩）**：stalker 的动态代码 slab 必须落在 exec ctx 附近（x86 rel32 的 ±2GB 窗口；arm64 快慢 slab 还受 B 指令 ±128MB 约束），
  地址空间太碎（厂商 ROM 的 PROT_NONE 保留区、16KB 页设备上的小空洞）时所有尺寸都分配失败 →
  **该线程退回原生执行**（不再产生事件），stderr / logcat 打一行
  `[albatross] stalker: out of code space near ctx=... this thread falls back to native execution`。
  看到这行说明"追到一半停了"是地址空间限制而非用例问题；缩小 follow 范围（Exclude/Include/excludeNamed）后重新 follow 会重新尝试。
- **transformer 回调提前 return 安全**：返回后框架自动补完剩余指令（对齐 frida 的 catch-up 语义）；不想保留某条指令就不 keep。
- **transformer 里看不到"调用目标"**：迭代器给的是当前指令（`{address, size, id}` + `Mnemonic/Operands/RegMask`），要判断"跳过哪个调用"按 id + 地址范围；调用目标只在事件流（`CALL.tg`）里。
- **生命周期**：先 `Unfollow*`（等 `GarbageCollect` 无残留）再 `Free` 句柄；`AlbStalkerFollowFunction` 挂的 hook 先 `UnfollowFunction`；CModule 里定义的回调在 `CModule.close()` 前必须结束追踪（代码页释放后回调悬空）。
- **FollowFunction 的指令地址属于 trampoline**：被 hook 函数的前几条指令在拦截器跳板里执行，transformer 遍历时看到的地址属于跳板而非原函数——精确按地址定位指令的场景改用 `FollowCurrentThread` 包装模式（直接在里面调目标函数）。
- **逐指令 emit 的事件回调成本高**：高频场景在 C 侧聚合（自维护计数/缓冲），或只订阅 CALL/RET。
- **一开追踪目标就不报/超时/重启**：先分诊（崩了 / 事件量拖死 / follow 没生效 / 反检测），四类处置相反；配方与判据见 `albatross-vm-analysis` skill 的「一开追踪，目标行为就变了」。

## 逐指令全流水的第二后端：AndroidPrybar（Unicorn VCPU，外挂，arm64）

stalker 在**真实 CPU** 上重编译插桩（轻、可长期开、事件级）；要"逐指令 + 寄存器/内存/外部调用全流水"，
或想把函数**抠出来单独跑**（乃至导出 Unidbg 中段 dump）时，用外挂路线：albatross 只负责把桥 so 送进目标进程，
桥内再加载 Prybar 的 `libtrace.so` 把函数放进 VCPU——不写进框架本体，**arm64 only**。

- 封装与桥构建脚本随框架开发仓提供（未含在本仓）；
- 用法、桥的 RPC 一览、四条硬约束（先 trace 再 hook、别拿 `get_backup` 当地址、读 api 表先 `AlbatrossApiCheck`、wrapper 槽在用时不换）、
  排障：**见 `prybar-trace.md`**。
