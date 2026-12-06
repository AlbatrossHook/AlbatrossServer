# Java 方法级 trace（OceanTracker）

追踪 Java 代码的执行流：方法调用/返回（含参数与返回值）、逐指令 exec/block、字段读写。实现在 ocean 模块的 `qing.albatross.tracker.OceanTracker`（ins-hook 全量挂方法；插件里直接用 Java API 需 `compileOnly(project(":ocean"))`——运行期类由 app_agent 提供；走 RPC 则完全不用写 Java）。两条用法路径，蓝本：`app_agent_lib` 的 `AppInjectAgent.java`（RPC 的 Java 实现就是 OceanTracker 的标准调用姿势）、AlbatrossAndroid demo 的 `OceanTraceTest.java`（Java API 可运行示例：自定义 sinker、traceMe/traceGlobal、各种 EventType）。

## 路径一：RPC 调用（agent 内置，无需写插件）

`AppClient`（`albatross.app_client`）覆盖了 trace 的全部 RPC——只要 app_agent 注入成功就能用，与插件无关；表末两个例外（`flush_log`/`se_logger`）需要补声明，见告警：

| python 方法 | Java 侧 (AppApi) | 说明 |
|---|---|---|
| `set_trace_scope(TraceScope...)` | `setTraceScope(int)` | 追踪范围（位标志，见下表） |
| `add_not_trace_package(pkg前缀)` | `addNotTracePackage` | 排除包前缀（框架自身 `qing.albatross.` 默认已排除） |
| `trace_call(only_main_thread)` | `traceCall` | 追方法调用（DefaultSinker） |
| `trace_return(only_main_thread, extra_flags=0)` | `traceReturn` | 追方法返回值；`extra_flags` 可叠加 EventType（如 `TraceScope.CALL_ENTER` 连进入事件一起收） |
| `trace_keyword(keyword, main_thread)` / `trace_string(...)` | `traceKeyword/traceString` | 关键词/字符串过滤的调用追踪 |
| `change_trace_keyword(keyword)` | `changeTraceKeyword` | 追踪中换关键词 |
| `stop_trace()` | `stopTrace` | 停止（主线程/全局各自停） |
| `trace_count()` | `traceCount` | 已收到的事件数 |
| `set_trace_timeout(ms)` | `setTraceTimeout` | **追踪窗口**: 到点自动停; 0 = 不限时; 不设 = 默认 60000 兜底; 追踪中调用=从现在起重新计时 |
| `set_trace_max_events(n)` | `setTraceMaxEvents` | 事件数上限: 抓到 n 条即停(与超时并列的第二个停止条件); 0 = 不限 |
| `trace_status()` | `traceStatus` | 状态 JSON: `{"running":...,"mode":"main/global","stop_reason":0/1/2,"stop_reason_name":"none/timeout/max_events","timeout_ms":...,"max_events":...,"elapsed_ms":...,"events":...,"log_blocked":...,"log_blocked_ms":...,"log_dropped":...,"log_pending":...}`（有文件日志时才有后四项：`log_blocked>0`=写线程曾跟不上、事件被背压；`log_dropped>0`=写线程停摆后发生退化丢弃） |
| `trace_java_method(cls, m, num_args, args, events=0, timeout_ms=-1, max_events=0)` | `traceJavaMethod` | **按方法 trace**：动态 hook 目标方法，每次调用期间 trace 方法体内调用流、退出即 untrace（见"按方法 trace"一节）|
| `untrace_java_method(cls, m, num_args, args)` | `untraceJavaMethod` | 卸载按方法 trace（只摘本特征那层 hook）|
| `java_method_trace_status()` | `javaMethodTraceStatus` | 按方法 trace 状态 JSON（targets/invocations/live/window_events…）|
| `redirect_app_log('app_self')` / `finish_redirect_app_log()` | `redirectAppLog/finishRedirectAppLog` | 把 app 自身 logcat 并进 trace 日志（见"输出去哪"） |
| `flush_log` / `se_logger(dir, base, clean_old)` | `flushLog` / `seLogger` | 落盘冲刷 / 自定义落盘（已在 `AppClient` 声明；`set_logger` 是陈旧死声明，2026-10-06 已从客户端删除）|

> **声明状态**：`flush_log`/`se_logger` 曾经在设备 API 表里有、而 `AppClient` 类里没有 `@rpc_api` 声明
> （客户端只为声明过的方法生成 `call_<name>` 通道，直接调会报莫名的
> `'super' object has no attribute '__getattr__'`）。2026-10-06 起二者已补进 `AppClient`，同时删掉了
> 陈旧死声明 `set_logger`（真名是三参 `se_logger`）。若手上的 python 客户端更旧，按下面的子类方式补声明：
>
> ```python
> from albatross.app_client import AppClient
> from albatross.rpc_client import rpc_api, void
>
> class MyClient(AppClient):
>   @rpc_api
>   def flush_log(self) -> void: ...                                    # AppApi.flushLog()
>   @rpc_api
>   def se_logger(self, log_dir: str, log_file_name: str, clean_old: bool) -> void: ...  # AppApi.seLogger
> ```
>
> 之后用 `MyClient(port)` 代替 `AppClient(port)`；其余 trace 方法（含 `redirect_app_log`）都已声明可直接调。

三个现成配方（按"要追哪一层"选，`trace_client`/`trace_client_sys`/`trace_client_all` 的套路）：

```python
from albatross.app_client import TraceScope

# 1) 只追 app 自己代码（最常用）：排除干扰包 + 返回值 + 调用进入
app_client.set_trace_scope(TraceScope.kApplication | TraceScope.kPackageFilter | TraceScope.kEntryOnly)
for pkg in ['kotlin.jvm.internal.', 'kotlin.text.', 'okio.', 'androidx.']:   # 排除清单是实测调出来的
  app_client.add_not_trace_package(pkg)
app_client.trace_return(False, TraceScope.CALL_ENTER)

# 2) 追平台框架代码：kEntryOnly | kPlatform
app_client.set_trace_scope(TraceScope.kEntryOnly | TraceScope.kPlatform)
app_client.trace_return(False)

# 3) 追 app + JDK：kApplication | kJdk
app_client.set_trace_scope(TraceScope.kApplication | TraceScope.kJdk)
app_client.trace_return(False)
```

收尾：`stop_trace()` → `trace_count()` 看量 → `flush_log()` → `close()`。

### TraceScope / EventType 位值

| TraceScope（python 与 `OceanTracker` 常量一致） | 值 | | EventType | 值 |
|---|---|---|---|---|
| `kJdk` | 1 | | `EXEC` | 1 |
| `kPlatform` | 2 | | `CALL` | 2 |
| `kApplication` | 4 | | `BLOCK` | 8 |
| `kPackageFilter` | 8 | | `RETURN` | 0x10 |
| `kEntryOnly` | 0x10 | | `FILE_READ`(字段读) | 0x20 |
| `CALL_ENTER` | 0x100 | | `FIELD_WRITE` | 0x40 |
| | | | `DUMP` | 0x80 |

### 定时追踪（AI 推荐用法）

**默认 60s 兜底**：不设置时窗口 60s —— 忘关也不会一直追。长追踪（例如边操作边观察几分钟）
要显式 `set_trace_timeout(0)`。

```python
app_client.set_trace_scope(TraceScope.kApplication)
app_client.set_trace_timeout(5000)        # 或 0 = 不限时; -1 = 恢复默认兜底
app_client.set_trace_max_events(0)        # 需要"只抓前 N 条"时设 N
app_client.trace_call(True)               # 或 trace_return(...)/trace_keyword(...)
# ... 触发目标行为（UI 操作、广播、调 RPC）...
import time, json
for _ in range(20):                       # 轮询到窗口结束
  status = json.loads(app_client.trace_status())
  if status['stop_reason'] != 0 or not status['running']:
    break
  time.sleep(0.5)
print(status)                             # stop_reason=1(timeout) / 2(max_events)
app_client.flush_log(); ...               # 拉日志（见下）
```

- **到点自动停**：停止由事件回调触发，所以"界面上没有任何动静"时窗口不会立即结束——`trace_status()`
  这个查询会补停（记原因并请求停止），拿状态就以它为准。
- **停止原因**：`stop_reason` 0=没自动停（手动 stop_trace 或还在跑）/ 1=超时 / 2=事件数上限。
  手动 `stop_trace()` 不写停止原因。
- **窗口是进程级的**：一次只有一个窗口配置；`set_trace_timeout` 在追踪中调用=从现在起按新值重开窗口。
- Java API 直用（插件路径）等价物：`OceanTracker.traceMe/traceGlobal(sinker, event, timeoutMs)`、
  `OceanTracker.setTraceTimeout/ setTraceMaxEvents / traceStatus / getStopReason`；
  `unshell()`（dump 模式）显式用不限时窗口。

### 输出去哪

三种内置 sinker 每个匹配事件输出一行，统一经 `OceanLogger`/`PluginMessage` 可插拔通道（2026-10-05 起 keyword/string 也走此通道，与 call/return 一致；**更早的框架版本里 KeyWordSinker/StringSinker 写死 logcat、永不落盘**——keyword 模式文件空但 logcat tag=Albatross 有行，就是旧部署，升级 agent 即可）。**实测行形态**（行内时间前缀 `[HH:MM:SS.mmm]` 由日志层统一加；方括号内是 `线程名:tid`，来自 `ThreadConfig.myId()`；`DefaultSinker` 与 `KeyWordSinker`/`StringSinker` 格式相同，后两者在 sinker 内按参数是否含关键词过滤）：

- **return 行**（`trace_return` 模式的全部输出，主线程方括号为 `[main]`）：
  `[HH:MM:SS.mmm] [线程名:tid]:声明返回类型 类.方法(声明参数) 返回值 [参数]`；void 方法没有独立返回值字段；
  实例方法参数第一项是接收者 `this`。记录头正则 `^\[\d{2}:\d{2}:\d{2}\.\d{3}\] \[[^]]+\]:`。
- **call 行**（`trace_call` 与 keyword/string 模式输出）：行首两空格 × 调用深度缩进 +
  `[HH:MM:SS.mmm] [线程名:tid:depth]:方法描述 参数`（主线程为 `[depth]:`），没有返回值字段。
  正则要放宽前导空白：`^\s*\[\d{2}:\d{2}:\d{2}\.\d{3}\] `。
- 文件首行是启动头 `=== 日志启动时间: <日期 时分秒.毫秒> 进程PID: <pid> ===`——行内时间没有日期，
  日期与进程归属从这里补；启动头不匹配记录头正则，逐行解析时自然排除。

落盘与取回：

- 注入带 `FLAG_LOG` 时写 app 私有目录 `files/log/`：默认 baseName `<注入名>_albatross_<进程名>`，
  文件按天滚动 + 2 MiB 分卷，命名 `<base>_<yyyy-MM-dd>.log` / `<base>_<date>.1`、`.2`…。写走后台线程
  批量刷（空闲 500ms/批，有积压时单批最多 1024 条）；`flush_log` 会等队列排空（最多 3s）再返回，
  所以收尾顺序是 stop → `flush_log()` → pull（写线程收尾仍有毫秒级延迟，pull 前稍等更稳）；
  `device.pull_file(f'/data/data/{pkg}/files/log/', 本地目录)` 直拉被拒时驱动自动走 root
  （cp 到 `/data/local/tmp/pull/` 再拉），**本地会多出 `pull/log/` 一层目录**——别把嵌套层当成"没日志"。
- **追踪事件行不丢队列**：`OceanLogger` 在 `FLAG_LOG` 下接的是 `PluginMessage.traceLog`（无损队列），
  日志队列满时阻塞被追踪线程等写线程排空，而不是丢行（普通 `Albatross.log`/插件日志仍是 best-effort）。
  热点线程被阻塞期间追踪会变慢（窗口超时按墙钟算，可能提前结束），但不会出现
  `Log queue full; dropping messages`。写线程连续 10s 无法落盘（磁盘满/IO 挂死）时才退化为丢弃并告警，
  避免把被追踪线程永久卡死（日志实现内部有 `getBlockedCount()/getDroppedCount()` 计数，Java 侧排障可读）。
- `se_logger(dir, base_name, clean_old)` 自定义落盘：`dir` 传空串 = 默认目录；`clean_old` **只清理同名
  baseName 的旧文件**。想让自己的 run 与设备上历史日志隔离（pull 会拉回整个目录），给每 run 传唯一
  baseName（如 `jtrace-<时间戳>`）即可，不会误删别人的日志。
- 不带 FLAG_LOG 时 `OceanLogger.log` 的替换目标是 `Albatross.log`（进 logcat，tag=Albatross）；
  `redirect_app_log('app_self')` 把 app 自身 logcat 也并进来。
- **⚠ attach 场景建议一律显式带 FLAG_LOG**（`attach_with_plugins(..., init_flags=0x83000)`，即
  FLAG_LOG|CALL_CHAIN|INIT_RPC，与 launch 内部默认一致）：2026-10-07 豆包（larus.nova 14.6.0）实测，
  无 FLAG_LOG 的 attach 下 `logcat -s Albatross` **取不到按方法 trace 的窗口行**（目标方法确实执行了；
  疑被 app 自带日志框架改道），带 FLAG_LOG + `se_logger` 后同场景 12s 窗口正常落盘 24 万行。
- 拉完日志用 `device.stop_app(pkg)` 结束（日志文件句柄在 app 进程里）。
- **`trace_count`/`events` 计的是被追踪的调用数（keyword 过滤前），不是落盘行数**——事件数多不等于有匹配行；app 启动后安静窗口内 app-scope keyword 零匹配是常态，判据要用 platform scope 或参数里必然出现的串。

## 按方法 trace：hook 后按调用 arm / 退出 disarm（`trace_java_method`）

「只追某一个方法、在它的每次调用里干了什么」：动态 hook 目标方法 → **进入时**对该线程 arm 一轮 Java
方法级 trace、**方法退出即** disarm（与 native 的 `trace_native_function` 同构：enter→follow arm /
leave→disarm）。递归/多线程按调用配对（只有最外层 arm/stop）；`timeout_ms`/`max_events` 只作
**单次调用**的兜底上限。python 侧全程一条链：

```python
from albatross.app_client import EventType

# 目标解析口径同 find_method/dyn_hook_method: 类名 + 方法名 + 参数个数 + 签名子串
rc = app_client.trace_java_method('com.target.Foo', 'bar', 1, 'int',
                                  int(EventType.CALL), -1, 0)
# rc: 0 成功 / 1 同目标已安装(参数已更新, 下次调用生效) / -1 类找不到 / -2 方法找不到(含构造器) / -3 安装失败

# ... 触发目标方法被调用(UI 操作 / 广播 / 别的 RPC) ...

import json
print(json.loads(app_client.java_method_trace_status()))
# {"count":1,"targets":[{"target":"int com.target.Foo.bar(int)","events":2,"timeout_ms":-1,
#   "max_events":0,"invocations":3,"live":0,"cancelled":false,"removed":false}],
#  "trace_running":false,"stop_reason":0,"stop_reason_name":"none","window_events":137,...}

app_client.flush_log()                                  # 落盘冲刷后 pull(见"输出去哪")
app_client.untrace_java_method('com.target.Foo', 'bar', 1, 'int')   # True=摘掉了; 重复调用 False
```

要点：

- **产物走既有日志通道**：事件行与 `trace_call` 同格式（缩进 + `[时间] [线程:tid:depth]:方法 参数`），
  落盘/取回同"输出去哪"（`se_logger` + `flush_log` + pull；注入带 `FLAG_LOG` 时在 `files/log/`）。
- **事件集**：`events=0` 默认 `CALL|RETURN`；`EXEC(1)`/`DUMP(0x80)` **不支持、会被屏蔽**——`EXEC` 对应的
  `kDexPcMoved` 监听器增删在 ART 34+ 要停世界遍历所有线程栈，不能出现在方法执行路径上。要 PC 级轨迹用
  Prybar/stalker（`references/prybar-trace.md`、`native-and-stalker.md`）。
- **窗口内容含 dyn hook 调用路径**：arm 点在 trampoline 回调里、原方法体走 `invokeOriginal` 的反射备份
  路径，所以窗口头部有 `MethodCallHook.invokeOriginalMethod`/`Method.invoke` 一类行、尾部有 disarm 链。
  实测一次 50 次叶子调用的窗口 = 134 事件（框架/反射/装箱 ~83 + 目标自身调用树 ~51；目标方法**自己**的
  entry 行也在窗口里）。默认 sinker 已滤掉 `qing.albatross.core.*` 与 `java.lang.reflect.*`；要更干净用
  Java API `JavaMethodTrace.setSinkerFactory(...)` 换自己的 sinker（只留关心的行）。
- **窗口是进程级共享**：并发调用/嵌套共享事件计数与 `timeout`/`max_events`；`syncTrace` 的解释器强制
  是持久的（停止不还原，目标进程内匹配 scope 的 app 类方法保持解释执行——与全量 trace 同语义）。
- **`syncTrace` 的解释器强制会被 ART 改回去**（32 位实测）：入口从 `art_quick_to_interpreter_bridge` 被写回
  **nterp 入口**后，该方法的调用不再经过 `interpreter::Execute`，纯 `CALL` 事件**静默断流**（症状：事件数远少于
  预期、`stop_reason` 该超时/该达上限却一直是 0）。全量顺序跑、进程里别处做过 deopt 时窗口打开几毫秒就会发生；
  单跑一个类/64 位不复现。长循环窗口要**按批重新 `syncTrace()`**（蓝本 AlbatrossAndroid demo 的
  `OceanTraceTest.spinTraced`），否则一次 `syncTrace` + 长循环会丢掉绝大部分事件。
- **卸载语义**：`untrace_java_method` 只摘本特征那一层动态 hook 回调（同方法上别的 `dyn_hook_method` /
  `dyn_hook_method_return` 层不受影响）；有在途调用时延后到该调用退出再摘，所以卸载后立刻再触发可能还
  看到少量记录。**不要**用 `dyn_unhook_method` 卸载它：那是整链摘除，且不会停已 arm 的窗口。
- **限制**：native / abstract / 构造器不支持（动态 hook 同口径）；追踪本身要先把 app 类方法拉回解释器
  （安装时 `syncTrace`），对目标进程有一次性开销。

## 路径二：Java API 自写（插件里精确控制）

```java
import qing.albatross.tracker.*;

if (!OceanTracker.init(0)) return;                     // 注册桥接，幂等
OceanTracker.setTraceScope(OceanTracker.kApplication | OceanTracker.kPackageFilter);
OceanTracker.addWhitePackage("kotlin.");               // "不追踪"的包前缀（命名反直觉：white = 不 trace）
OceanTracker.addWhiteClass(SomeClass.class);           // 类级排除

OceanSinker sinker = new DefaultSinker(false);         // false = 全线程; true = 仅主线程
boolean ok = OceanTracker.traceGlobal(sinker, EventType.CALL | EventType.RETURN);
// 只追当前线程用 traceMe(sinker, event) —— RPC 实现里 mainThread=true 时要 post 到主线程再调
OceanTracker.syncTrace();                              // 立即同步配置
...
OceanTracker.stopTraceGlobal();                        // 或 stopTraceMe()
```

自定义 sinker——继承 `OceanSinker`，按需覆写（`call` 是抽象方法必须实现）：

```java
class MySinker extends OceanSinker {
  @Override
  public void call(MethodCallContext context, Member member) {
    if (!member.getDeclaringClass().getName().startsWith("com.target.")) {
      context.bypass();          // 跳过这个方法（本次调用不再产生后续事件）
      return;
    }
    StringBuilder sb = ThreadConfig.stringBuilder();
    for (int i = 0; i < context.depth; i++) sb.append("  ");   // depth = 调用深度（缩进用）
    sb.append(member);
    context.appendArguments(sb, 6000, 30, false);   // 参数格式化（DefaultSinker 同款，截断保护）
    OceanLogger.log(sb.toString());                 // 或自己 send() 给宿主机
  }
  @Override
  public void ret(MethodReturnContext ctx, Member m, int dexPc, Object returnValue) { ... }
  // 可选: exec/block/fieldRead/fieldWritten/onUnTrace
}
```

`MethodCallContext` 能力与现状：`depth`（调用深度）、`bypass()`（跳过该方法，已验证可用）、`appendArguments(sb, maxLen, maxCount, isCtor)`（参数序列化）；**`returnWithResult`/`returnLong`/`returnDouble`/`returnInt`/`skipCall` 是空实现（静默无效果），`returnChar/Short/Byte/Float` 声明 native 但未注册（会抛 UnsatisfiedLinkError）——整组"追踪中伪造返回值/跳过调用"能力未接线**，别用它改返回值，用镜像类 hook 或动态 hook（`CallFrame.setResult`）。

其它 Java API：`getTraceCount()`、`isCurrentThreadTraced()`、`dumpMethod(Member)`/`dumpClass(Class)`（dump smali）、`decompileAll(scope)`、`setDumpConfig(output)`+`finishDump()`（配合 `unshell` RPC 做全量 dump）。

正确姿势照抄 `AppInjectAgent.tryTrace`（RPC 的实现）：

- `traceMe` 涉及主线程时 `Albatross.getMainHandler().post(...)` 包住、结果用 wait/notify 同步返回；
- 开启后立刻 `OceanTracker.syncTrace()`；
- 当前线程已在追踪中（`isCurrentThreadTraced()`）时 `traceMe/traceGlobal` 直接返回 false，别重复开。

## 单方法观察（不必全量 trace）

只想看某个方法的进出和参数，用指令级单点 hook（BaseClient 级 RPC，`albatross.inject_client`）：

```python
app_client.find_method("com.target.app.MainActivity", "photo_list", 1)      # 先确认方法存在（返回重载列表）
res = app_client.hook_method("com.target.app.MainActivity", "photo_list", 1)   # InsHookResult.HOOK_SUCCESS
res2 = app_client.hook_method(...)                                            # 重复 hook → ALREADY_HOOK
app_client.unhook_method("com.target.app.MainActivity", "photo_list", 1)    # 幂等，成功 True
# hook_method 可选: args(参数签名区分重载)、min_dex_pc/max_dex_pc(指令窗口)、safe_string(参数安全转字符串)
```

要看这个方法**这一次调用里自己运行期间调了谁、传了什么参数**（跨整个调用树、不止进出两个点），用上面
的「按方法 trace」（`trace_java_method`）：每次调用开一轮窗口、退出即停；两者可以叠加（同方法上动态
hook 与 INS hook 是两套机制）。

Java 侧对应 `Albatross.hookInstruction(member, dexPc, InstructionListener)`：`onEnter(method, self, dexPc, invocationContext)`/`onReturn(method, ret, dexPc, ctx)`，`InvocationContext.getParamObject(i, clz)`/`setParamObject(i, val)` 读写参数（agent 自己就用它拦 `Instrumentation.newApplication`，见 AppInjectAgent.hookInstrumentation）。

## 坑

- **事件源与代价（API ≥ 34，重要）**：纯 `CALL`/`RETURN`/`BLOCK`/字段事件**不注册** ART 的
  dex-pc 事件流：入口事件由 ART 自己的 method-entry 通知派发（只挂监听器，不遍历线程栈、
  不反优化），长 trace / 后台常驻可以放心用。**显式 `EXEC`/`DUMP` 仍走 dex-pc**，而它的监听器
  增删在 ART 34+ 会让 ART 遍历**所有线程栈**并反优化在栈方法，卡在 JNI 的线程会留下**永久陈旧帧**，
  之后任何栈遍历都可能崩（`FindOatMethodFor` / 跳进已回收 jit-cache / 挂起）——行级追踪只在
  确有需要时用、进程崩过后要重启；`setprop debug.albatross.nodxpc 1` 可从注册掩码里剥掉 dex-pc
  （入口事件不可用、行级内容不可见）。

- **内置 sinker 依赖 logger 就绪**：`DefaultSinker`/`KeyWordSinker`/`StringSinker` 都经 `OceanLogger.log`（原生声明）输出, agent 启动时会
  把它 replace 成 `Albatross.log`（FLAG_LOG 下是 `PluginMessage.log` 落盘）；在非注入进程里直用 OceanTracker 要自己 `OceanLogger.registerLogger()`，
  否则事件回调抛 `UnsatisfiedLinkError` 把追踪顶停（表现为"刚开始就停、stop_reason=0"）。
- **主线程追踪的自动停止不阻塞**：窗口到期时主线程正忙, 停止请求会投递到主线程稍后执行（事件流已断）,
  所以 status 里短暂出现 `running=true, stop_reason=1` 是正常的。

- **性能**：全量 trace 开销大，`kJdk|kPlatform|kApplication` 全开日志会爆炸；先 `kApplication`+排除清单。排除清单（kotlin/okio/androidx）是实测调出来的，直接抄。
- **attach 追不到已执行过的**：trace 只覆盖开启之后的调用；要完整启动流用 launch 模式注入后在 `process_launch_callback` 里第一时间开 trace。注意脚本侧"force-stop → start → 检测到进程就 attach"**仍会漏最早一段**：推送 dex/插件要数秒，Application/Activity onCreate 可能已经跑完（实测 demo app 冷启动 ~0.8s 完成、注入 ~8s 才就绪）——对启动链路要求完整就走真 launch 回调，或接受"采到的是注入之后的运行"。
- **AOT 干扰**：注入时带 `AlbatrossInitFlags.FLAG_NO_COMPILE`（`AlbatrossDevice.app_init_flags |= ...`），避免已编译方法绕过解释器导致事件缺失。
- **白名单包过滤需要 scope 配合**：`addWhitePackage`/`removeWhitePackage` 只在 trace scope 含 `kPackageFilter` 时生效（`OceanTracker.init` 默认 `kAll = kJdk|kPlatform|kApplication` **不含**它）；不设 scope 直接加白名单是 no-op。参考 AlbatrossAndroid demo 的 `OceanTraceTest.whitePackage`。
- **同一目标同时只挂一个 hook**：已被 hook 的方法再 `replace`/`backupAndHook` 会失败（HOOK_ALREADY 返回 false 或 HOOK_FAIL 抛异常），单 replace-hook 的 `unhookMethod` 也可能返回 false——需要换注册目标时优先重建进程，不要在进程内反复 replace/unhook 同一方法（demo 的 `OceanTraceTest` 用"类入口 replace 一次、收尾 best-effort 恢复"的单生命周期规避）。
- **停止要等**：`stop_trace` 后日志 flush 需要一点时间再 pull；trace 与 app 生命周期耦合，收尾顺序 stop → flush → pull → stop_app。
- **字节系 app（豆包/头条族）停止沿有 GC 崩溃风险**：**历史缺陷已修**（旧版本框架上 trace 停止沿的派发重入会累积堆损坏）：勿在旧版本上高频 开→停→再开（实测第 6~16 轮崩溃）；升级到含修复的版本后循环开停已复验安全（25 轮）。
