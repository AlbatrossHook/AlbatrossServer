# 逐指令 trace：AndroidPrybar（Unicorn VCPU，外挂式，arm64）

> **定位**：本篇是 prybar 路线的机制/RPC/排障知识。python 封装（`PrybarSession`）与桥构建脚本随框架开发仓提供、**未含在本仓**；桥源码（`prybar_bridge.cpp` 模板）也随开发仓分发——拿到封装与模板后按本篇操作即可；没有封装时，下文的 `pb_*` RPC 一览足够你用 `app_client` 直接驱动，或照「用法二」自己写桥。

需要"**逐指令 + 寄存器/内存/外部调用全流水**"，或者把一个 native 函数**抠出来单独跑**（乃至导出 Unidbg 中段 dump）时用这条路。
它不写进框架本体：albatross 只负责把桥 so 送进目标进程，桥内再加载 Prybar 的 `libtrace.so` 把函数放进 VCPU 执行。

| | stalker（框架内置，见本目录 native-and-stalker.md） | AndroidPrybar（本文） |
|---|---|---|
| 执行位置 | 真实 CPU（JIT 重编译插桩） | Unicorn VCPU（解释执行，函数被搬进模拟器） |
| 粒度 | 事件：call/ret/exec/block/compile | **逐指令**：寄存器、访存、标志位、SVC、外部调用 |
| 开销 | 轻，可长期开 | 重（参考 ~50–100x），适合单函数/短窗口 |
| 架构 | arm64/arm32/x86 | **只有 arm64**（预编译产物只有 `libs/prebuilt/arm64-v8a/libtrace.so`） |
| 组合 | 常态化跑，找"哪个函数" | 命中后切过来出逐指令流水；或导出 dump 去 Unidbg 重放 |

## 前置条件

- 设备端 `albatross_server` 在跑（root / Magisk 模块），目标 app 可注入；
- 目标进程是 **arm64**（32 位进程用不了）；
- 宿主机已装 `albatross-server`（`import albatross` 直接可用）；prybar 封装（`PrybarSession`）随框架开发仓提供，拿到后把封装目录加进 `sys.path`；
- 桥 so 要先自行构建（NDK；链接时带 `-static-libstdc++`）。桥**不要动态依赖 `libc++_shared.so`**，否则 `load_lib` 直接 `LOAD_LIB_OPEN_ERR`。

自检四段（封装的 `run_prybar_test.py` 就是按这个顺序跑的）：桥内自测（VCPU 结果 == 原生结果）→ hook 前干净 trace → 替换式验证 → 聚焦过滤。

## 用法一：`PrybarSession`（推荐，不碰 C++）

```python
import sys; sys.path.insert(0, '<封装目录>')
from prybar_client import PrybarSession

with PrybarSession('<serial>', 'qing.albatross.demo64') as pb:   # 不传 device 则用唯一在线设备
    pb.load_bridge()                                        # 载桥(entry 里自动 dlopen libtrace)
    pb.self_test()                                          # 桥内自测:VCPU 结果 == 原生结果(期望 945)
    # 1) 目标函数:包装 → 调用一次 → 自动拉回并解码
    #    lib 写裸名时自动解析成目标 app 自己的库(app 的 so 不在按名搜索路径里,必须转绝对路径);
    #    系统库名(如 libc.so)原样交给 linker,也可以直接给绝对路径
    r = pb.trace_symbol('libapi.so', 'cmodule_target_double', call_arg=21)
    print(r.return_value, len(r.files))                     # 42, 1
    for line in r.files[0].lines()[:5]: print(line)         # 逐指令文本
    # 2) 替换式:app 自己调用也进 VCPU,按原地址调用验证
    pb.hook_symbol(lib, 'cmodule_target_double')
    print(pb.call_original('cmodule_target_double', 21))    # 42
    pb.unhook()
    # 3) 聚焦:不跟进系统库,只留目标自己的指令流
    pb.set_jump_filter('libc.so,libart.so,libm.so', external=False)
    pb.target_info()                                        # 目标/备份/是否已 hook
```

要点：`trace_symbol(..., call_arg=)` 只覆盖"整数参数、调一次"；**签名复杂的目标改用用法二**（在桥里加一行包装）。
`TraceResult.files[*].text` 已是解码后的逐指令文本；`.name` 形如 `<so>+0x偏移_tid<N>_<seq>.lz4`，偏移可直接对 IDA。

### 卡死兜底（引擎没有超时接口）

Prybar 的引擎接口（vcpu 只暴露 `vc_emu_stop`/`vc_set_until`）**没有超时能力**，而 `pb_trace_call`
跑在 agent 的单线程 RPC 循环上：目标函数在 VCPU 里不返回时，该进程的所有 RPC 都不再响应，
桥里缓冲的 trace 也没机会 `freeTrace` 落盘。所以超时只能在客户端兜底：

```python
from prybar_client import PrybarTraceHang

try:
  # 客户端超时(毫秒): 目标跑超就抛 PrybarTraceHang, 不再傻等
  pb.trace_symbol('libapi.so', 'slow_func', call_arg=20000000, call_timeout_ms=1000)
except PrybarTraceHang as e:
  print(e)              # 写明: 进程 RPC 已被占用, 本次数据无法取回
  pb.recover()          # force-stop 目标 + 拉起 + 重新注入装桥
  pb.trace_symbol(...)  # 恢复后照常继续
```

- 超时后脚本会**先探活**（`pb_status`，给 3s+ 耐心）：探得通说明目标只是跑得比预算久——抛
  `PrybarTraceTimeout`，会话仍可用（这次数据同样取不回来，换更小规模/更大预算重跑即可，**不需要**
  restart）；探不通才抛 `PrybarTraceHang` 并把会话**标记为卡死**（后续调用立即失败，`recover()` 复位）。
- 两种结局那次的数据都**一定取不回来**（没到 `freeTrace`）；`recover()` 只保证链路可用。
- 想避免撞上：给 `call_arg` 传能在一两秒内跑完的规模（VCPU 比原生慢 ~50-100x）。

## 用法二：改桥（模板路线）

桥模板（`prybar_bridge.cpp`）就是给人改的：换目标签名、加过滤、按块/按事件记流水、自定义输出都由它承载。

1. 加函数 + 注册 RPC（两行）：

```c
static long pb_my_thing(const char *lib, const char *sym, long a0, long a1) { ... }
/* entry 里 */
api->register_api(server, (void *) pb_my_thing, a_str_str_long_long, 4, ARG_LONG, "pb_my_thing", 0);
```

2. python 侧声明同名方法即可调用（`@rpc_api` 负责编码，ArgType↔注解对照见封装源码里的类定义）。
3. 重新构建桥；**同一进程里同路径 so 不会重载**，重新注入前先 `stop_app`（`PrybarSession` 默认会重启 app）。

VCPU 侧可用旋钮（AndroidPrybar 的 `include/vcpu.h`，桥已封装常用的两个）：
`vc_hook_add`（CODE/BLOCK/MEM/SVC 等 hook）、`vc_set_event_mask` + `set_cpu_event_callback`（语义化事件，含"外部跳转"）、
`vc_single_step` / `vc_set_until`（断点）、`trace_read/trace_write`（访存过滤）、`vc_disasm`、`vc_context_save`（快照）、
`vc_set_auto_trace_threads`（追踪目标函数内部新建的线程）、`trace_unidbg_dump`（导出 Unidbg dump 包，可同时带逐指令 trace）。

边界说明：桥只导出 `albatross_prybar_entry`，能力经 agent 的 RPC（`pb_*`）暴露，**推荐由宿主机 python 驱动**（封装已给）。
"在插件里用 Java 侧驱动"没有内置示例——那条路要自己走 `AlbNative` 的 dlopen/dynamicCall + agent RPC，属自定义集成。

## 桥的 RPC 一览（宿主机按名直调）

| RPC | 参数 → 返回 | 作用 |
|---|---|---|
| `pb_status` / `pb_target_info` | () → str | 状态；目标地址 / origin / backup / 是否已 hook |
| `pb_load` / `pb_set_path` | () / (s) → int | 加载 / 换路径重载 libtrace |
| `pb_self_test` | (s outdir) → int | 桥内纯计算函数进 VCPU 与原生比对（一致才非负） |
| `pb_trace_symbol` | (s lib, s sym, s outdir) → int | 包装目标并保留 wrapper；已 hook 时返回 -33 |
| `pb_trace_call` | (s sym, J arg) → J | 调一次上次包装的 wrapper（触发 trace 落盘） |
| `pb_trace_release` | () → int | `freeTrace`：把缓冲刷盘并释放（**不调不出文件**） |
| `pb_hook_traced` / `pb_unhook_traced` | (sss) / () → int | wrapper 挂到目标地址（替换）/ 还原 |
| `pb_call_original` | (s sym, J arg) → J | 按原地址调用（验证替换生效） |
| `pb_trace_address` | (J addr, J arg, s outdir) → J | 直接按地址包装并调用 |
| `pb_set_jump_filter` | (s skip_names, J external) → int | 聚焦：不跟进这些 so；external=0 全部跳出宿主 |

## 四条硬约束（都是实测踩出来的）

1. **先 trace 再 hook**：已 hook 的地址上 trace 只看到入口跳转补丁（`mov x16,#..; br x16`）；
   而且此时**不能**再 `pb_trace_symbol`——会把正在使用的 VM 句柄释放掉，下一次调用直接崩进程（桥返回 `-33` 拦下）。
2. **别拿 `get_backup()` / `hook_func` 的 `origin` 当 trace 入口或函数指针**：arm64 上是编码句柄
   （实测 `0x8010`，数值落在 vDSO 段），丢进 VCPU 会跑飞。`pb_target_info` 只把它原样打出来供比对。
3. **读 api 表前先校验**：entry 开头 `AlbatrossApiCheck(api, ALBATROSS_API_TABLE_VERSION)`（非 0 直接 return，
   宿主机日志里会看到原因），尾部字段用 `ALBATROSS_API_HAS_FIELD` 守卫；**日志直接走 `__android_log_print`**。
   设备上部署的库可能比你手里的头文件旧，越界读会拿到垃圾指针。

4. **桥只有一个 wrapper 槽位，hook 在用时不换 wrapper**：`g_hooked` 期间再 `pb_trace_symbol`
   一律拒绝（`-33`）——释放会把挂在目标上的 VM 句柄拆掉，之后任何调用都跳进已释放的映射。
   顺序纪律：`hook_symbol` → 调用 → `unhook` → （可选）`release`；换目标前先 `unhook`/`release`。
   （重复 trace 同一目标"先放旧再建新"的释放顺序由桥内部处理，实测过同地址复用导致的
   SIGSEGV `pb_trace_call+40`，回归姿势：`trace 同一目标两次 → 再调用`。）

## 产物与解读

- trace 是 **LZ4**、按 tid/调用序分文件（`<so>+0x偏移_tid<N>_<seq>.lz4`）；解码用 Prybar 自带的
  `trace_receiver.py decode <file>.lz4`（封装已自动做）。
- 每行形如：`libapi.so+0x62a8 0x7d816c62a8: lsl w0, w8, #1 w8=0x15 => w0=0x2a`
  （`模块+偏移 / 地址 / 反汇编 / 读到的寄存器 => 写回`；访存标 `mem_r/mem_w[地址 归属]`，外部调用标 `[CALL] 符号(...)`，
  SVC 标 `[SVC #n] 调用名(...)`；归属直接给 `so+偏移:ro/code/rw` 或 `[anon:stack_and_tls:TID]`/堆/BSS）。
- 逐指令流水很长，给 AI/人看调用关系时先用 Prybar 自带的 `build_calltree.py <文件|目录>` 压成调用树/调用图。

## 排障

| 症状 | 原因 | 处置 |
|---|---|---|
| `load_lib` 返回 `LOAD_LIB_OPEN_ERR` | 桥 so 动态依赖了 `libc++_shared.so`（目标进程命名空间里没有） | 重新构建，链接带 `-static-libstdc++` |
| `LOAD_LIB_INIT_ERR` | entry 拒绝：宿主库比桥旧（`ALB_API_ERR_STRUCT_SIZE`）或版本低 | 刷新部署（用当前构建产物更新 resource/ 或重装 release 包），重连后客户端会推送新库；日志里有具体原因 |
| 注入后崩 / 行为与源码不符 | 客户端推的是 **resource 里的旧 lib/agent dex** | 同上先刷新部署；客户端推送前会告警 + 备份（`ALBATROSS_LIB_DOWNGRADE=refuse` 可拒绝） |
| 没生成 `.lz4` 文件 | 没调 `freeTrace`（trace 是缓冲的） | 用封装（自动 release）或显式 `pb_trace_release` |
| trace 里全是系统库指令 | 默认会跟进外部调用 | `pb_set_jump_filter("libc.so,libart.so", external=False)` 聚焦 |
| 通篇只有 `mov x16...; br x16` | trace 的地址已被 hook | 先 trace 再 hook（见硬约束 1） |
| 原地址被 hook 后调用没进 VM | 换过 wrapper/释放过句柄 | 只经 `pb_hook_traced` / `pb_unhook_traced` 管理生命周期；钩子在用时不重装 trace |
| `pb_trace_call` 之后所有 RPC 都不响应 | 目标在 VCPU 里跑太久（单线程 RPC 被占） | 客户端用 `call_timeout_ms` 兜底：探活失败 → `PrybarTraceHang` + `recover()` 重启 app；探活成功 → `PrybarTraceTimeout`（会话可用，重跑即可）。引擎无超时接口，无法在引擎内叫停 |

相关：与 stalker 的分工见本目录 `native-and-stalker.md`；注入/建连细节见 `inject-and-rpc.md`；不写插件时的内置 RPC 见 `runtime-rpc.md`。
