---
name: albatross-vm-analysis
description: 分析 Android VM / VMP / 解释器的执行流（ART nterp、dex 字节码分派、脚本引擎、加固虚拟机、自研 opcode 循环）时使用（arm64 追踪太慢时先加 REPLAY 回放档 flag，指令流输出不变再提速 ~1.5x）：用 stalker 通用 trace 会话（AlbStalkerTraceStartEx，线程或函数目标 + record_ranges 记录过滤 / record_mem_ranges 数据断点(谁写了这块内存) + NDJSON）一次调用拿到 opcode 分派序列/指令文本/寄存器/调用顺序，落文件离线解析，不必手写 transformer，也不需要 rwbp 内核模块。含 rwbp（数据面：谁读写了这块内存；**进程内已注入/CModule 直接用 `AlbRwbpWatch*` 封装，跨进程走服务端 RPC**）与 stalker（控制面：执行了哪些指令）的分工决策表与组合配方、0 条记录三态排障、**一开追踪目标就不报/超时/重启的四类分诊与最小扰动配方**、CModule / CLI 调用方式、ring/区间/线程目标的边界与已踩过的坑。
---

# 用 Albatross 分析 Android VM / 解释器

目标是回答"这个 VM 执行了哪些 opcode、按什么顺序、寄存器/内存是什么"——**控制面**问题。
工具是 stalker 的**通用 trace 会话**（`AlbStalkerTraceStartEx`），一次调用 → 一份 NDJSON → 离线解析。
不需要写 transformer/event sink，不需要 rwbp 内核模块。

**同样适用于普通 native 函数**（不限 VM/解释器）：只读记录“某个函数执行了哪些指令、寄存器/访存字节是什么”时，先走内置 trace（`AlbStalkerTraceStart/StartOffset` / `StartEx`）；只有要改寄存器/内存、按值回调或读指令没读写的寄存器时才写 transformer。

## 先选对能力：rwbp 还是 stalker

| 你要回答的问题 | 用什么 | 为什么 |
|---|---|---|
| 这块内存（解密输出 / 字节码 buffer / 分发表项 / 字段）被谁读写了？值是什么？ | **rwbp**（**已在目标进程内（CModule/插件）用 `AlbRwbpWatch*`**；未注入/跨进程用服务端 RPC，见 README §8.5；内核模块需自行准备） | 数据面。零代码改动，页粒度命中自带 `pc/lr/sp/regs/value`；冷页可靠 |
| 目标执行了哪些指令？opcode 调用序列？寄存器是什么？ | **stalker 区间 trace**（本 skill） | 控制面。`insn` + `regs` + `call/ret` 序列 |
| 某个函数被调用时的参数/返回值/寄存器/访存字节（只读记录） | **内置默认 trace**（`AlbStalkerTraceStart/StartOffset`；要 NDJSON/区间过滤用 `StartEx`） | 函数级，一次调用，不必写 transformer |
| 目标会做代码完整性自检 | **rwbp 的 hide/modify 族**（无痕） | stalker 重编译代码，原地址不执行，自检会露 |
| 热页（分配器/热点结构）的数据归属 | **进程内轮询观察器**，不要 rwbp | rwbp 在热页上有 ~5ms 盲窗，实测 ~99% 丢失 |
| 自检 + 还要看执行流 | 先 rwbp 藏痕迹，再 stalker 追**最小范围** | 两者可同时用（内核页保护 vs 用户态重编译） |

**不要用 rwbp 凑代码流**（页粒度、只有命中点），**也不要指望 stalker 做数据归属**（要翻译整条执行路径）。
典型组合：**rwbp 盯解密/分发表依赖的数据页 → stalker 区间 trace 看分派序列 → 两边都用 NDJSON 字段名离线对齐**。

**已经在目标进程里（CModule / 插件 / 注入的 C 代码）时，设点和取事件走 `AlbRwbpWatch*`，不要裸调 `prctl(PR_RWBP_*)`，也不要靠 `dmesg` 收命中**：这一族已在 CModule 内置面（v1 七件 + v2 四件 + journal 三件）。**封装层只做**记录尺寸/ABI 归一（v1/v2 探测：模块 `rec_size` 与本地头不一致时退回 368B 前缀，不会静默错位；AArch32 帧的 SP/LR 归一）和 `pid_filter=getpid()`；**下列职责在消费端/调用方**，`AlbRwbpWatchDrainV2` 不会替你做：`kind=3 PAGE_OPEN` 过滤（DrainV2 原样返回，需按 `kind` 过滤）、写事件 `data` 回填错峰（写事件的 `data` 是内核在单步后回填的，DrainV2 不等回填，自建 drainer 需错峰如 `sleep(50ms)` 再 drain；直接用 `AlbRwbpWatchJournalStart` 已内置该错峰）、TBI untag（`AlbRwbpWatchAdd` 不剥标签；`AlbatrossWatchMemory` 在 arm64 上自己剥，模块 ≥0.4.27 在内核地址边界自己归一）。详见 `albatross.h` 中 `AlbRwbpWatch*` 注释。裸 `prctl` 易踩 ABI 坑：`PR_RWBP_TRACE_ENABLE2` 的 arg3 必须等于 `sizeof(struct rwbp_trace_cfg_v2)`（32 字节），传 0 或 12 字节直接失败；`pid_filter=0` 在非特权 app 里会被内核拒绝（`-EACCES`）；`AlbRwbpWatchAdd(0, …)` 的 `tid=0` 是**当前进程**（按 mm 生效、所有线程），不是当前线程。要落盘直接用 `AlbRwbpWatchJournalStart`（NDJSON + 周期台账）。完整用法见 `albatross-app-plugin` 的 `references/native-and-stalker.md`「rwbp 内核模块」；dmesg 的 `HIT/REGS` 需要模块以 `verbose` 加载、有速率限制且会滚动覆盖，只作现场诊断。

## 最短路径（CModule，一次调用）

```c
#include <albatross.h>

/* 1) 记录区间：只想看分派循环就选 VM 代码段，不要整个 lib */
AlbStalkerRange range = { vm_text_lo, vm_text_hi };

/* 2) 选项：必须 memset + 设 size（实现按 size 只读你声明过的字段） */
AlbStalkerTraceOptions opt;
memset(&opt, 0, sizeof(opt));
opt.size = sizeof(opt);
opt.thread_id = worker_tid;                           /* 或 opt.address = dispatch_loop; */
opt.record_ranges = &range;                           /* 记录过滤（不动插桩范围） */
opt.record_range_count = 1;
opt.ring_cells = 65536;                               /* 0=默认 16384；上限 1<<20 */
opt.flags = ALB_STALKER_TRACE_FLAG_MEM_BYTES_OFF;     /* 只要指令流就关访存捕获;
                                                        追踪太慢再加 FLAG_REPLAY(回放档),
                                                        但两者不能同时开(见「提速档位」) */
opt.log_path = "/data/data/<pkg>/files/vm.ndjson";    /* 必须是目标进程可写路径 */
opt.log_format = ALB_STALKER_TRACE_LOG_NDJSON;

int rc = AlbStalkerTraceStartEx(&opt);                /* 0=已开始; 负=错误码 */
/* 3) 触发 VM 执行 */
AlbStalkerTraceStop();                                /* 停窗 + 落盘 */
char *buf = malloc(8 << 20);
AlbStalkerTraceDumpNdjson(buf, 8 << 20);              /* 或直接 pull 落盘文件 */
AlbStalkerTraceRelease();                             /* 目标已静止/已退出后再调 */
```

写 CModule 前先跑两道闸门（上设备前的推荐工作流）：`albatross cmodule lint FILE`（离线），有设备再
`albatross cmodule compile FILE -s SERIAL`（根服务里真编译，不注入 app）。

不确定能不能用 CModule（比如只想临时看一眼）时走 CLI：
`albatross inject <pkg> --plugin <源码目录>` 注入插件，用 `albatross rpc` 调插件里注册的方法；
插件里同样调 `AlbStalkerTraceStartEx`。

## 读 NDJSON

每行一个对象，字段名对齐 rwbp journal（同一套离线分析习惯）：

| 字段 | 含义 |
|---|---|
| `i` / `t` | 全局序号 / 线程 tid |
| `k` | `call` / `ret` / `exec` / `block` / `mem` / `stopped` |
| `pc` | 记录地址（call=调用点，ret=返回点，exec=指令地址，block=块起点） |
| `tg` / `tgs` | call 目标地址 / 符号化文本 |
| `d` | 调用深度 |
| `loc` | `pc` 的符号化文本（`lib!sym+0x..`） |
| `rm` / `r` | GPR 读/写掩码 / 寄存器名→`0x..`（只含掩码里的寄存器） |
| `insn` | EXEC 行自带 `mnemonic opstr`（不用再带反汇编器） |
| `m` | MEM 行：`ea`（有效地址）/`sz`/`dir`(`R|W|RW|W*`)/`v`（字节 hex）/`src`（写入来源） |
| `reason` | stopped 行：`manual|timeout|max_events|none` |

常用离线处理（宿主机上）：

```bash
# opcode handler 调用序列
python3 -c 'import json,sys
for l in open("vm.ndjson"):
    o=json.loads(l)
    if o["k"]=="call": print(o["tgs"] or o["tg"])'

# 某地址附近的指令流
python3 -c 'import json,sys
for l in open("vm.ndjson"):
    o=json.loads(l)
    if o["k"]=="exec" and 0x7000 <= int(o["pc"],16) < 0x7100: print(o["pc"], o["insn"])'
```

## 关键心智模型

**记录过滤 ≠ 插桩过滤**：

| | 入口 | 决定什么 | 影响执行吗 |
|---|---|---|---|
| 插桩过滤 | `AlbStalkerExcludeRange/IncludeRange/ExcludeModule/IncludeModule/ExcludeNamed/IncludeNamed` | 哪些代码**被翻译执行** | 是 |
| 记录过滤（pc） | `AlbStalkerTraceOptions::record_ranges` | 哪些 pc 的事件**写进环** | **否（语义完全保真）** |
| 记录过滤（EA） | `record_mem_ranges` + `record_mem_drop_other` | 哪些**访问目标内存**的访存对写进环 | 否 |

追 libart 一个函数时插桩范围必然包含整个 libart（否则 callee 看不见），把 `record_ranges` 收窄到分派
循环后，记录量从"整个调用树"降到"一个循环"。给了 `record_ranges` 就替换默认的"非系统库 + 目标模块"
策略；框架自身库仍永远剔除。

### 数据断点: `record_mem_ranges`（谁写了这块内存）

VMP/解释器分析里最常见的第二个问题不是"执行了什么"，而是**"谁写了这块内存"**（staging 缓冲、
record 构造、解密输出）。事件率 1M/s 时 1M cells 只够 0.96 秒 —— 加大环/降采样/提速都治不了覆盖率。

```c
AlbStalkerRange watch = {staging_lo, staging_lo + 2048};   /* [start, end) */
opt.record_mem_ranges = &watch;
opt.record_mem_range_count = 1;
opt.record_mem_drop_other = 1;   /* 数据断点语义: 只留命中区间的访存对(EXEC+MEM) */
```

- 环里只剩"EA 落在这些区间的访存对"（记录带 EA + 数据 + 全 GPR），**采集窗口从秒级拉到分钟级**。
- `record_mem_drop_other = 1`：非访存 EXEC / BLOCK 等控制记录也丢（只要"谁碰了这块内存"）；
  `0`：只丢未命中的访存对，控制流记录保留。
- 与 `record_ranges` 正交（可叠加：pc 收窄 + EA 收窄）。
- 与 rwbp 的分工：**rwbp 是硬件断点（内核态，精确但受反作弊/时序限制）；本功能是纯软件过滤
  （无反作弊风险、能拿完整记录内容，但要求"访问该内存的指令在插桩范围内"）**。
- 记录生成成本不变（只是不占环）；`max_events`/`engine_events` 按过滤后的条数计。

## 0 条记录三态排障（`AlbStalkerTraceStatus`）

| 状态 JSON | 含义 | 处置 |
|---|---|---|
| `engine_events = 0` | 目标没执行，或 follow 没生效 | 线程目标确认 tid 选对；函数目标确认目标真被调用 |
| `engine_events > 0 && appended = 0 && record_filtered > 0` | 执行了，但 `record_ranges` 没覆盖到 | 打印实际 pc 与区间对比（区间是 `[start, end)`，不是长度） |
| `appended > 0 && dropped > 0` | 环溢出 | 加大 `ring_cells`（上限 1<<20 ≈ 96MB）、缩 `record_ranges`/`record_mem_ranges`、或缩短窗口 |
| 用了 `record_mem_ranges` 但 `appended = 0` | 该内存**没有被插桩范围内的指令访问**（访问者在 excluded 区/JIT/系统库） | 放开插桩范围，或改用 rwbp / dump JIT 可执行区 |

## 更常见的失败：一开追踪，目标行为就变了

对抗目标（VMP / 风控 SDK）上，"追不到"往往是**追了之后目标不干活了**——上报的请求不再出现、业务超时、进程重启。
这时**先分诊，别继续调 API**：四类原因的处置完全相反。

| 症状 | 一条判据 | 处置 |
|---|---|---|
| 进程消失/重启 | trace 前后 `pidof <pkg>` 对比 + `logcat -b crash` / `/data/anr` / `/data/tombstones` | 多半跟了 JIT/ART 生成代码没排除：裸 follow 必须 `ExcludeNamed("jit-code-cache")` |
| 进程在、业务不工作 | `engine_events`/`appended`/`dropped` | `appended` 巨大 = 事件量拖慢：关 `MEM_BYTES_OFF`、缩 `record_ranges`、`ring_cells=4096`、`timeout_ms=1000`、掩码只留 `CALL|RET` |
| 进程在、事件数为 0 | `engine_events == 0` | follow 没生效（tid/目标函数没进） |
| **反检测**：业务成功率与"是否 trace"强相关，且无崩溃无超时 | 开/关两组各跑 N 次比成功率 | stalker 的结构性弱点（重编译后在别处执行、时序变化），**调引擎救不了**：转静态定位 + 定点验证（改一个值看输出），数据面只留 rwbp |

**最小扰动配方**（先证明"trace 能活着"，再谈分析）：

```c
opt.address = dispatch_loop;                        /* 谁进这个函数追谁；不要 follow 整条线程 */
opt.record_ranges = &dispatch_range;                /* 只记分派区间 */
opt.flags = ALB_STALKER_TRACE_FLAG_MEM_BYTES_OFF;   /* 先关最贵的捕获 */
opt.event_mask = ALB_STALKER_EVENT_CALL | ALB_STALKER_EVENT_RET;
opt.ring_cells = 4096;                              /* 宁可丢，别拖死 */
opt.timeout_ms = 1000;                              /* 短窗口 × N 次 > 一次长窗口 */
```

- **`record_ranges` 不降低插桩成本**，只降 sink 开销；要降插桩必须收窄 follow 面
  （`FollowFunction(分派)` 或 arm64 的 `IncludeRange`；arm32 过滤表不生效）。
- **第一次拿到 `engine_events>0 && appended>0` 就 `adb pull` 归档**——重跑会覆盖，
  这类目标一天可能只给一次机会。
- 记录**没有时间戳**，与 rwbp journal 只能按窗口/顺序近似对齐（要精确对齐得先加时间戳，尚未实现）。

## 提速档位：REPLAY 回放档（arm64）

同一套 `AlbStalkerTraceStart/StartOffset/StartEx`，flags 里 `| ALB_STALKER_TRACE_FLAG_REPLAY (0x8)` 即切换到
**记录-回放档**：运行期只记最小充分统计量（块入口寄存器快照 + 访存日志 + 分支结局），`Dump/DumpFd`
/落盘时由离线回放器逐条重放合成完整事件流——**文本输出与默认档逐字节一致**；NDJSON 由同一份合成流
逐条格式化（字段/格式同默认档，`i` 是合成流序号）。

- **什么时候用**：分派循环热（千万级指令）、默认档把目标拖到超时/被反检测盯上、或窗口内事件量撑爆 ring。
  真机实测（arm64，ALU/访存混合负载）：对原生执行的 slowdown 从默认档 ~125-230x 降到 **~65-155x**（约再快 1.5x；
  与既有优化叠加后较未优化基线累计 ~20-35 倍）。
- **输出不变**：每条指令的 `exec` 行、寄存器值、访存字节、`call/ret/block` 都由回放器合成，
  文本字段与格式和默认档完全一致（有逐字节等价回归用例常驻守护）。
- **白名单与降级**：回放器覆盖常见数据处理/访存/分支指令（约 50 类）；块内遇到白名单外指令
  （`bl/blr/ret/svc`、SIMD、独占访问等）时该指令起自动切回逐指令记录，**流自描述、无静默缺口**——
  调用密集的代码提升趋近 0，纯 ALU 分派循环提升最大。
- **边界**：仅 arm64；**不能与 `MEM_BYTES_OFF` 组合**——离线合成需要每条访存指令的 EA/数据，
  同时给这两个 flag 时 `Start/StartEx` 直接返回 `ALB_STALKER_TRACE_ERR_ARG`（早期版本是静默导出
  空文本/没有 exec 行的 NDJSON，现已拒绝）；`trace_mode` 随会话走（重开窗口时记得带上同一 flag）；
  `ALBATROSS_FAST_EXEC_RECORDS=0` 是两个档位共用的逃生口（诊断用）。

## 配方模板（可直接 `albatross cmodule compile`）

`references/` 下三个自包含 CModule 源文件（都自带 `alb_install` 注册 RPC）：先用
`albatross cmodule lint FILE --arch <arch>` 过离线语法闸门，再 `albatross cmodule compile FILE -s <serial>`
真编译，最后宿主侧 `cmodule_call(h,"alb_install")` → `flush_api()` → 调具体方法。

| 文件 | 解决什么 | 关键前提 |
|---|---|---|
| `sampler_poll.c` | **零补丁**轮询采样 + 变化检测（热页/不能 patch/无 KPM 时唯一可用） | 需要 `AlbMemoryWindow`（较新 API；设备上核心包偏旧时会在编译期报 `';' expected`，刷新 resource/ 并重新部署，见 README §3.2） |
| `handler_probe.c` | 按地址批量挂**入口采样** → opcode+操作数序列，不翻译函数体 | 只用既有 `AlbatrossHookInstrument` |
| `syscall_payload.c` | 捕获 `write/writev/sendto` 的载荷（fd/长度/段号） | 只用既有 `AlbSyscallHook*`；不覆盖 sendmsg/io_uring |

硬数字（arm64 真机实测，正是"必须用窗口而不是 AlbMemoryRead"的理由）：
`process_vm_readv` 64B ≈ **3.0µs**、4KB ≈ **19µs**；窗口 Read（裸 memcpy）4KB ≈ **0.6µs**。
采样循环里每个 tick 先 `Validate`（≈一次系统调用）再 `Read`；Validate 失败后 Read 安全返回 -1。
**但 Validate 不能消除 TOCTOU**：Validate 返回 1 之后、Read 的裸 memcpy 落地之前目标仍可能被
munmap/mprotect，裸读直接 SIGSEGV 把进程带走——"每次 Read 前都 Validate"同样堵不住这个窗口。
所以窗口只对**自己保证不会被 unmap** 的区间用（本模块/框架的代码与静态数据，且不 dlclose）；
会消失的区间（目标随时 free/munmap 的堆、文件映射）改用 `AlbMemoryRead`（地址非法返回 -1 而不是崩）。

## 边界（别踩）

- **没有"哪条线程进入区间就自动追"**：引擎没有区间入口探针。线程目标只追跟随时刻已存在的那条线程；
  其它线程进区间要么逐个 `AlbStalkerFollowThread`，要么从触发点 `AlbStalkerFollowCurrentThread`。
- **`ALB_STALKER_TRACE_FLAG_DELAYED` 与 `StartEx` 不兼容**（延迟按库名等待，与线程/区间语义冲突）；
  需要延迟就用原 `AlbStalkerTraceStart`（没有区间/线程参数）。
- **`record_ranges` / `ring_cells` 建立会话时定死**：换区间要 `Release` 后重开（同目标区间不同 → `ERR_BUSY`）。
- **`Release` 契约**：目标已静止或已退出后再调（线程目标下 Stop/Release 只置 UNFOLLOW_PENDING，
  目标到下一个块边界才真正退出插桩）。
- **裸 follow 必须先 `AlbStalkerExcludeNamed(s, "jit-code-cache")`**（JIT 代码缓存被 ART 持续失效回收，
  重写执行必崩）；区间 trace 走的是 FollowFunction/FollowThread，不受这条影响。
- **裸 follow 看不到解释执行的 Java 方法体**：`Albatross.init` 后 ART 的 `DoCall` 分发被框架接管且自排除，
  经分发执行的被调方整段原生跑。要追 Java 方法体用 OceanTracker（方法级）或直接追 nterp/libart 的 native 代码。
- **事件回调（transformer/callout/sink）都在被追踪线程同步执行**：用区间 trace 时不用管；自己写 sink 时
  只能做轻量处理，不能在里面调 stalker API。

## 参考实现与回归

- 框架内部回归用例（区间 trace + NDJSON 与小型字节码 VM 自证日志逐项对照、C API 与独立 capstone
  回读对照等）未随开源仓发布。
- 开源读者的参考：README §8 的配方（§8.1 Java 方法级 trace、§8.3 native trace、§8.4 CModule、
  §8.5 内存监听）。
- rwbp 数据面：rwbp 内核模块需自行准备；客户端 API（`rwbp_watch_add` / `rwbp_watch_drain2` /
  `parse_rwbp_watch_drain2`）见 README §8.5。

## 参考文件

- `references/README.md` —— 三个配方模板的先决条件、宿主侧调用套路、输出格式与踩过的坑。
- `references/sampler_poll.c` / `references/handler_probe.c` / `references/syscall_payload.c`
  —— 可直接编译的 CModule 源文件（见上表）。
