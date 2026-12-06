# 注入与 RPC 驱动（python 侧）

宿主侧已 pip 全局安装 `albatross-server`（Python 包 + `albatross` CLI）。**`import albatross` 直接可用，不需要 `PYTHONPATH`，也不需要 `ALBATROSS_CONFIG`**——默认配置在 `~/.albatross/albatross_config.toml`。

## 环境准备

```bash
albatross doctor     # package/config/payload/adb/build tools/device lock；有错先修
```

```python
import albatross
print(albatross.__file__)   # 应为 site-packages/albatross；若是旧部署副本，pip 重装
```

连接的是 albatross_server（设备上的 root 常驻服务，`adb` + forward 链路都由库管）。多设备时 `albatross.get_device(DEVICE_ID)` 必须带序列号。

> 只有在**改 albatross python 客户端本身**时才把本仓的 `albatross-python/` 放进 `sys.path`。
> 正常使用别这么做：会盖掉全局包，服务端新 RPC 方法在旧客户端 `allow_apis` 里缺失时 `hasattr` 为 False
> （2026-10-07 实测 `trace_java_method` 即此因）。

## 最快闭环（CLI，不写 python）

```bash
albatross build-plugin <源码目录> -o /tmp/x.dex      # 打印 plugin class 并写 /tmp/x.dex.json
albatross inject <pkg> --plugin /tmp/x.dex --mode launch -s <serial>   # 类名从 sidecar 自动读
# 或更短：直接给源码目录（自动编译+缓存+识别类+注入）
albatross inject <pkg> --plugin <源码目录> --mode launch -s <serial>
albatross rpc <pkg> -s <serial> -c 'info' -c '<控制台命令>'   # 已注入进程；-i 进交互控制台
```

`build-plugin` 自动识别入口类（class 扫描 + manifest）；`inject` 只在 sidecar 有**恰好一个**入口类时自动用，
多个/没有就要求 `--plugin-class a.b.X`（`--dry-run` 会先校验 dex 里有没有该类，输出 `"class_check": "found"`）。
`inject --plugin <源码目录|.java>` 会先编译并按内容指纹缓存（`--rebuild`/`--no-cache` 控制），
编译后同样自动识别类；Python 侧 `device.attach(pkg, "<源码目录>")` 等价。
`--json` 输出 JSON Lines；脚本化/复杂编排再用下面的 python API。设备占用：单会话无需处理；
多会话并发用同一台设备时 CLI 的 `--lock` 可选启用设备锁——wheel 不打包锁脚本，需要时设
`ALBATROSS_DEVICE_LOCK=<锁脚本路径>`（`doctor` 的 `lock` 行会显示）。

## 注入模式选择

| | attach | launch / launch_fast |
|---|---|---|
| 前提 | app **已在运行** | app 未启动（库会 force-stop 再拉起） |
| 时机 | 晚：Application/早期逻辑已执行完，注入后立刻补调插件全部生命周期回调 | 早：**app 逻辑加载之前**注入，能 hook `Application.onCreate`/`attachBaseContext`/静态初始化/静态字段读取 |
| 适合 | 读状态、dump UI、动态控制、hook 后续才调用的方法 | 伪装类功能（设备指纹、属性、权限）、防检测、必须赶在 app 前生效的 hook |
| 失败模式 | 进程里已加载过同路径 dex → 跳过不重载 | 需要重启 app（会丢前台状态） |

判断口诀：**hook 的目标方法在"注入时刻之后"还会不会被执行？** 会 → attach 够用；只在启动早期执行（或值已被缓存）→ 必须 launch。

## attach 模式

```python
device = albatross.get_device(DEVICE_ID)
PLUGIN_DEX = ".../xxx-debug.apk"
PLUGIN_CLASS = "qing.albatross.plugin.xxx.XxxPlugin"

# 方式一：先注册插件（推 dex 到设备 + 登记到 manager），再按包/ pid 注入
plugin = device.register_plugin(PLUGIN_DEX, PLUGIN_CLASS)
device.attach_with_plugin_ids(pkg, [plugin])        # 包名或 pid；返回 [(pid, plugin)]

# 方式二：一步到位（推 dex + 注入 + load_plugin），不依赖 manager 规则
device.attach(pkg, PLUGIN_DEX, PLUGIN_CLASS, plugin_params="...", plugin_flags=0)
```

### 只注入 app_agent（不写插件，调试用）

调试时经常只要 agent 自带的 RPC（`AppApi`：类/方法/字段枚举、动态 hook、trace、cmodule…），不需要插件 dex：`plugin_dex`/`plugin_class` 传 `None` 即可。

```python
device.attach(pkg, None, None)      # 或 device.attach(pid, None, None)
device.launch(pkg, None, None)      # 冷启动同理（system_server 拦截链路不变）
```

- 设备端 `AppInjectAgent.loadLibrary` 在 `pluginDexPath == null` 时跳过插件加载直接返回成功；注入后照旧用 `client.get_address(pid)` + `AppClient` 走 RPC。
- 重复 attach 返回 `DEX_ALREADY_LOAD`（agent 已在该进程，不会重复加载 dex），与插件模式同属成功。
- `launch_fast` 依赖插件 id 挂 uid 规则，仍需要插件；只注入 agent 的冷启动用 `launch(pkg)`（或 `stop_app`/`start_app` 后 `attach(pkg)`）。

坑：

- **同路径 dex 不重载**：进程里已加载过这个插件路径时再注入会被跳过。要么重启目标进程，要么拷一份唯一名字的 dex 再注入（如 `/tmp/xxx-run-<时间戳>.apk`）。
- **manager 规则占地址**：对 `com.android.phone` 这类进程，`attach_with_plugin_ids`（按包注册规则）会让设备侧 manager 的规则插件先占掉 `get_address(pid)` 的地址，导致连不到自己的插件——这种场景只用 `device.attach(pkg, dex, class)`（plain）。
- **注入偶尔失败**（app 没起干净/缓存）：重试 2-3 次，每次 `stop_app` + `start_app` + sleep 几秒。

### `attach` 的返回值语义（实测，别自己猜）

| 场景 | 返回 | 说明 |
|---|---|---|
| 干净进程（`stop_app` + `start_app` 之后） | `[pid]` | `inject_albatross` = SUCCESS + `load_plugin` = DEX_LOAD_SUCCESS |
| 同一进程重复 attach（同 dex 路径、**同内容**） | `[pid]` | `ALREADY` + `DEX_ALREADY_LOAD`，**不算失败**；插件类不重载，但新传的 `plugin_params/flags` 会经 `onConfigChange` 生效。**要换代码只能 `--restart`**（零 ClassLoader 装载下同 loader 内类不可重定义，见下节）；返回值里 `report['already_loaded']` 会列出这些 pid，`report['failures']` 里有 `DEX_NEED_RESTART` 就是内容变了 |
| app 没在运行 | **`[]`** | 返回前打一条 error 日志，点名"uid 有值但没有运行中的 java 进程"（或"包未安装 / uid 解析失败"） |
| 注入/加载失败（注入被拒、dex 推不上去、插件初始化失败、`launch_fast` 规则没挂上…） | **`[]`** / `False` | 每个 pid 一条失败记录：卡在哪一步 + 设备端返回码名 + 处置提示，不再吞掉 |

**`[]` 的含义仍是"没有任何进程成功"**，但新版本客户端不再是黑盒：

- **失败会进日志**：全失败 `logger.error`、部分进程失败 `logger.warning`，每条 = 阶段 + 返回码 + 处置，例如
  `attach com.foo: 全部失败:` 下 `  - pid=42 load_plugin -> DEX_CLASS_NO_FIND(5) (a.b.C); dex 里没有这个插件类,检查 plugin_class 全名`。
  阶段名：`process`（没有可注入的进程：没起 / 包名错）、`inject_albatross`、`load_plugin` / `load_plugin_by_id`、
  `add_plugin_rule`、`init_plugin_env`、`args`。
- **要程序化处理就传 `raise_on_fail=True`**（`attach` / `attach_with_plugin_ids` / `attach_with_plugins` / `launch_fast` /
  `launch_with_plugins` 都支持）：全失败时抛 `albatross.exceptions.AttachFailed`，`e.failures` 是与日志同源的
  结构化列表（`{'pid','stage','result','detail','hint'}`），可直接断言/上报；**部分成功不抛**（成功的照旧在返回值里）。
  默认 `False`，返回值与老代码完全兼容。
- 实测四种档位：干净进程 `[pid]`、重复 attach `[pid]`、未运行 `[]`、死 pid `[]`（`attach(999999, …)` →
  `inject_albatross -> PROCESS_DEAD(-4)`，0.5s 返回，不会挂住）。
- 老办法仍然有效：分步调 `client.inject_albatross(pid, ...)` → `client.load_plugin(pid, agent_dex, ...)`，
  一步一个返回码（`InjectResult` / `DexLoadResult`）。
- **根服务重启后不用重新注入**：目标进程里的 agent 还活着时，设备端会按 pid 派生的会合点重新认领它
  （`inject_albatross` 返回 `ALREADY`，`is_injected` / `get_address` / `load_dex` 也能直接用）。2026-10-21 起
  身份不再看线程名——worker attach JVM 后 comm 已被 ART 改成 `Thread-N`/`main`，所以 JVM 进程不会再被误判
  "没注入"而重复注入。排查这类问题看 server 日志的 `reattach by unix socket (worker tid=...)`。
- **agent 每进程只初始化一次**：对已初始化进程再次 `load_dex`（尤其换了 dex 路径/构建）现在返回
  `DEX_ALREADY_LOAD`，**不会**热替换 agent；升级 lib/dex 必须重启目标进程。CLI 在 system_server 侧
  按 **agent 版本**决定是否重启：向运行中的 agent 要 `get_version`，只有 `running < deployed` 才重启
  （版本相同、只是改了注释/日志/内部实现时不重启；忘了 +1 `SystemServerInjectAgent.AGENT_VERSION`
  会让新代码不生效，可临时用
  `ALBATROSS_SYSTEM_AGENT_RESTART=always` 回退到"有变化就重启"）。
  （旧实现会换掉 Java RPC 方法表，第一条旧 RPC 就 SIGSEGV。）

### 改完插件怎么让它生效（零 ClassLoader 装载下只有 `--restart` 能换代码）

**从 Route A（零 ClassLoader 装载）起，进程内换插件代码不再可能**：插件类是按拓扑序
`define` 进目标进程**既有的** loader 的（app 进程默认 system CL；system_server 仍走独立
loader），同一 loader 内同名类不可重定义（ART 直接返回旧 `Class`），两个不同 dex 之间
也不允许同名类（会静默串包，native 侧定义前查重并整份拒绝）。所以：

| 场景 | 结果 |
|---|---|
| 插件 dex **内容没变**，`--reload` | 成功：卸钩 + 重新 new 一个插件实例（同一个 `Class`） |
| 插件 dex **内容变了**，`--reload` | `DEX_NEED_RESTART(22)`，明确失败并提示改用 `--restart` |
| 插件 dex 内容变了，**不带** `--reload` 注入 | 同样 `DEX_NEED_RESTART`（绝不"报成功、跑旧代码"） |
| 重启进程后再注入 | 新代码生效（这就是现在的"重载"） |

```bash
# 改完插件源码（或重打 dex）后：先重启目标进程再注入
albatross inject <包名> --plugin <源码目录|dex> --restart -s <serial>
# 只换参数/flags（dex 没变）时 --reload 仍然可用
albatross inject <包名> --plugin <源码目录|dex> --reload -s <serial>
```

> 为什么不做"类名加盐"式的真热重载：那要每次 reload 重写 dex 的类名（string pool 变长重建 +
> 全索引修正），而且旧版本类永久驻留。属于另一个量级的工程，当前方案不做。

```python
report = {}
device.attach(PKG, PLUGIN_DEX, PLUGIN_CLASS, reload=True, report=report)
# report: {'reloaded': [pid], 'already_loaded': [...], 'dex_changed': bool, 'agent_stale': [...]}
```

语义：

- `reload=True` = `register_plugin`（拿设备侧 plugin id，路径与常规注入一致）→ agent-only
  `load_plugin`（`plugin_dex=None`，避免插件 `load()` 在旧实例上先跑一遍）→
  `unload_plugin_dex` → `load_plugin_by_id`。Java 注解 hook 由
  `Albatross.unloadClasses(该 dex 定义过的类)` 复原（**不是** `unloadDex(loader)`：loader 与
  框架共用，按 loader 卸会把框架自己的 hooker 一起卸掉），插件 RPC API 重注册后打到新实例
  （native 侧同名重注册会原地刷新分发槽、cmd 不变）。只有 `DEX_LOAD_SUCCESS` 才算成功；
  `DEX_NEED_RESTART` / `DEX_ALREADY_LOAD` 都算失败。
- 不加 `--reload` 时行为不变，但命中 ALREADY 的 pid 会进 `report['already_loaded']`，CLI 打
  stderr 告警（"进程里还是旧代码，用 --reload 或 --restart"）——看到这条别当成功。
- **`--reload` 换不了 agent**：`app_agent.dex` / `libalbatross_base.so` 变了只能 `--restart`
  （进程内换 agent 会让 RPC 命令表悬空）。`report['agent_stale']` 是 maps 里出现 `(deleted)` 的
  弱信号（反检测/rwbp 隐藏映射时读不到，别当"没变化"的证据）。
- **`--reload` 也不撤**插件自己装的动态 hook / native hook / PLT / syscall / rwbp / CModule，
  以及 `System.loadLibrary` 加载的 so（so 根本卸不掉，改了 `plugin_lib` 只能重启）。需要撤销的
  在 `AlbatrossPlugin.unload()` 里自己做（基类实现只是 `disable()`）。
- **插件用 `@Broadcast` 时**：重载会重新注册广播，服务端给同名广播分配**新的 cmd**（last-wins），
  已经连着的老订阅者还按旧 cmd 找名字，会收到 `get broadcast N no handler register!` 并回
  NO_HANDLER——之后**收不到这个插件的广播**（连接不会被断开，只是这个名字的帧认不出来）。
  补救是让订阅方**重连订阅**（用新的 client 重新 `create_subscriber()`）。
  ⚠ 不要在订阅连接上调 `flush_api()`：那个 socket 归订阅线程独占，和它并发读会抢帧
  （实测报 `Socket closed`）；`flush_api()` 只用于普通客户端连接。
- 设备端 dex 文件名变了（basename 不同）不算 reload，会变成第二个插件实例——reload 只卸
  「当前设备路径上的那份 dex」。反过来：源码目录编译产物的 basename 通常是 `src.dex`，
  同一进程里**多个源码插件会共用这个设备路径**（相当于同一个插件槽，卸载会互相带走）；
  要并存就用 `albatross build-plugin <src> -o /tmp/a.dex` 显式命名后再 `inject --plugin /tmp/a.dex`。
- 自检姿势：给插件加一个返回版本号/源码特征的便宜 RPC —— v1 注入 → 不改 dex 再 `--reload`
  （成功、同一 pid、RPC 仍是 v1）→ 改代码后 `--reload`（断言报 `DEX_NEED_RESTART`）→
  `--restart` 注入（断言新版本号）——这几个断言把"注入成功但代码没换"的老坑钉死。

### 可直接跑的最小流程（照抄）

```python
import time
import albatross
from albatross.app_client import AppClient
from albatross.rpc_client import rpc_api
from albatross.rpc_common import void          # 无返回值必须写 void,见下

PKG = 'qing.albatross.demo64'                  # 任意目标 app；这里用 AlbatrossAndroid demo（github.com/AlbatrossHook/AlbatrossAndroid）
# 插件可直接用本仓打好的 resource/plugins/plugin_demo.dex，或自己编：
#   albatross build-plugin <AlbatrossServer 仓>/albatross-java/plugin_demo/src/main/java -o /tmp/plugin_demo.dex
PLUGIN_DEX = '/tmp/plugin_demo.dex'            # CLI 产物;也可用 xxx-debug.apk
PLUGIN_CLASS = 'qing.albatross.plugin.app.DemoPlugin'

class DemoClient(AppClient):                   # 插件 Api 的镜像声明(python 侧只负责编解码)
  @rpc_api
  def toast_msg(self, msg: str) -> void: ...

device = albatross.get_device('<serial>')      # 多设备必须带序列号
device.stop_app(PKG); time.sleep(1)            # attach 的两条前提:进程在跑、且是"干净"的
device.start_app(PKG); time.sleep(4)

ok = device.attach(PKG, PLUGIN_DEX, PLUGIN_CLASS, plugin_params='my-params', raise_on_fail=True)
# 全失败会直接抛 AttachFailed(每条 failures 给出 pid/阶段/返回码/处置提示),不用自己看返回值猜;
# 部分成功不抛(成功的 pid 在返回值里)。不想抛就省掉 raise_on_fail(默认 False,失败看 logger.error 汇总)

pid = device.client.get_java_processes_by_uid(device.get_package_uid(PKG))[0]
port = device.get_forward_port('localabstract:' + device.client.get_address(pid))
app = DemoClient(port, name='my-client', timeout=60)
app.toast_msg('injected ok')                   # 唯一判据:真调一次便宜 API 正常返回
                                               # (void 方法=不抛异常/不超时即可;有返回 String/int 的方法更硬)
app.close()
```

`@rpc_api` 注解规则（写错在**类定义时**就炸，不是调用时）：

- **没有返回值写 `-> void`**（`from albatross.rpc_common import void`）；写 `-> None` 会直接
  `TypeError: issubclass() arg 1 must be a class`（annotation 里 `None` 是对象不是类型）。
- `int` → 4 字节(`I`)，`long` → 8 字节(`J`)（`from albatross.rpc_common import long`），`str/bytes/dict/list` 按名写；
  **参数类型要与插件 Api 的 Java 签名一致**，不匹配不会在校验期报错，而是调用时语义错位。
- 方法名 camelCase ↔ snake_case 自动转换；`@Broadcast` 方法要在 `RpcMeta` 子类里声明（见本文末"收插件广播"）。

## launch 模式

```python
# 方式一：经 system_server 拦截冷启动（需要 device.system_server_client 可用）
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS)
# 内部: init_intercept → force_stop → set_intercept_app(pkg) → 冷启动时进程创建即注入(FLAG_INJECT)
# 之后 app 崩溃重启/被杀再拉起，system_server 回调会自动补注入（process_launch_callback）

# 方式二：注册 uid 插件规则 + 重启 app（不走拦截，轻量）
device.launch_fast(pkg, PLUGIN_DEX, PLUGIN_CLASS)
# 内部: register_plugin → add_plugin_rule(plugin_id, uid) → stop_app → start_app
```

`launch_fast` 的规则存在设备侧 manager 里，app 重启都会带上插件；调试完记得清理（`device.remove_plugin(plugin)` / `clear_plugins()`），否则下一轮测试的"基线"就被污染了。

### launch 二级过滤（进程名 / 组件类型）

默认 launch 是对 **uid** 生效：该 uid 的所有进程、所有启动原因都会被注入。只想注入部分进程、
或只在用户打开 app（Activity 拉起）时注入，用 `processes` / `component_types` 收窄（需要较新核心包）：

```python
from albatross.launch_filter import ComponentType

device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS, processes='main')                  # 只注入主进程
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS, processes=':remote')               # 只注入 :remote
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS, processes='!*:push')               # 除 push 外的进程
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS, component_types=ComponentType.ACTIVITY)  # 只在 Activity 拉起时注入
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS,
  component_types=[ComponentType.ACTIVITY, ComponentType.SERVICE.exclude()])    # 含 activity、排除 service
device.launch_fast(pkg, PLUGIN_DEX, PLUGIN_CLASS, processes='main')             # 插件规则同样支持
device.launch(pkg, processes='main')                                            # agent-only 也支持
```

- `component_types` 优先用 `albatross.launch_filter.ComponentType` 枚举（`ACTIVITY`/`SERVICE`/
  `BROADCAST`/`PROVIDER`/`RESTART`/`SYSTEM`/`BACKUP`/`ADDED_APPLICATION`/`LINK_FAIL`/`ON_HOLD`/
  `OTHER`/`ANY`，拼错在属性访问期就报错）；字符串写法仍兼容，排除项用 `ComponentType.X.exclude()`
  或 `'!service'`。

- `processes`：逗号分隔。`main` = 主进程（进程名 == 包名）；`:remote`/`remote` = 冒号后最后一段；
  完整名或 `*`/`?` glob；`!token` 排除（优先于包含）；只有排除项时默认全过。
- `component_types`：`activity`（含 top-activity/next-*）、`service`、`broadcast`、`provider`
  （`content provider`）、`restart`、`system`、`backup`、`other`、`*`，也可写 HostingRecord 原始串；
  `!token` 排除。Python 侧用 `ComponentType` 枚举（见上）避免拼错。
- **组件类型是「进程创建原因」**：被过滤掉的进程之后被 Activity 在同一进程里启动不会补注入，
  要等进程重建才重新过滤。`restart`（崩溃重启）跳过类型判，只看进程名/包名。
- 过滤按 `(uid, 包名)` 存、被该 uid 的所有注入规则共享；共享 uid（如 uid 1000 的多个系统 app）
  可以对不同包配不同过滤；同一包后写覆盖先写。
- 旧核心包（没有 `set_intercept_filter` / `add_plugin_rule_ex`）会明确报错，不会静默按 uid 全量注入；
  先升级客户端 payload（刷新 `resource/`）并让新 agent 生效（版本门控会软重启一次 system_server）。
- CLI 同样支持：`albatross inject <pkg> --mode launch --processes main --component-types activity`。

## 按次注入命名空间（B 档）

构建期命名空间（`build-plugin --namespace` / 改名 resource）把包前缀烧死在载荷里；**按次注入**
则在推送前把 `app_agent.dex` + 插件 dex 在主机侧重写，同一份产物可每次换名（不重编译）：

```python
device.attach(pkg, PLUGIN_DEX, PLUGIN_CLASS, namespace="kq7m.zz9pr2")   # 只影响本次注入
device.launch(pkg, PLUGIN_DEX, PLUGIN_CLASS, namespace="kq7m.zz9pr2")
device.launch_fast(pkg, PLUGIN_DEX, PLUGIN_CLASS, namespace="kq7m.zz9pr2")
device.register_plugin(PLUGIN_DEX, PLUGIN_CLASS, namespace="kq7m.zz9pr2")
device.current_agent_namespace()     # 设备上那份 agent dex 当前属于哪个命名空间
device.get_agent_namespace(pid)      # 该进程**实际加载**的命名空间（进程内 RPC；未注入/老 agent -> None）
device.agent_namespace_status(pkg)   # 记录 + 设备/主机 md5 + 各运行中进程的命名空间
device.set_agent_namespace(ns)       # 重建+推送并记录（不动运行中进程；下次注入生效）
```

CLI 等价物：`albatross inject <pkg> --namespace <ns>` / `--random-namespace [--namespace-seed S]`。

语义与边界：

- 不传 `namespace=` 时用**设备上记录的**命名空间（`device_config['data']['agent_namespace']`），
  再回退 resource 自带命名空间；`--reload` / `rpc --inject-if-needed` 因此自动与设备对齐。
- 只覆盖 **app agent + 插件 dex**；`system_server.dex` 是常驻单例，不在按次范围。
- **同一个进程只能有一个框架命名空间**：换名注入已注入进程会 fail-closed（抛
  `PluginInjectionError`，提示 `--restart`）；`--reload` 不接受换名。换名就要 `--restart`/冷启动。
  判定用的是进程内 `get_agent_namespace` RPC（不是设备记录）：别的客户端/Manager 注入过的
  进程也能判准；老 agent 没有该 handler 时退回"设备记录 + `is_injected`"。
- 插件入口类名入参仍写 canonical，框架按同一规则映射（`qing.albatross.plugin.app.DemoPlugin`
  → `<ns>.<6 字符包段>.<6 字符包段>.<10 字符类名>`，canonical 包下的包段与类名都会变）。
- 映射后 stack trace 里的框架帧/插件帧都是随机类名（**方法名、字段名、native 符号不变**）：
  先用 `albatross namespace show --package <pkg>` 确认进程实际命名空间，再
  `albatross namespace map --decode <FQCN>` 反查；插件 own 类不在反查表里，按源码对齐。
  判据与边界见 `troubleshooting.md` §5.1。
- 带 `plugin_lib`/`--plugin-lib` 的插件走**保守模式**：只改对框架类的引用，插件自身类名（含
  点号形态与 `Java_*` JNI 前缀）保持原名。
- 缓存按内容寻址：**切回用过的命名空间直接命中（约 20ms）**，不重新重建。
- 机制见 `albatross-python/albatross/dex_namespace.py`（主机侧真 dex 重写：表重排 + 全引用重映射；
  不重新编译）。

## 多进程 app：每个进程都要注入

真实 app 几乎都跑多个进程（`:push`、`:remote`、`:sandbox`…），**插件只注入到主进程 = 功能在子进程里失效**。要点：

```python
client = device.client
uid = device.get_package_uid(pkg)
pids = client.get_java_processes_by_uid(uid)    # 返回该 uid 的全部 java 进程 pid —— 不止一个
for pid in pids:
    device.attach_with_plugin_ids(pid, [plugin])   # 传 pid 或 pid 列表，逐个注入
```

按包名注入（`attach_with_plugin_ids(pkg, ...)`）内部就是对所有 pid 循环，但**新拉起的进程不会自动补注**。要覆盖启动期就创建的进程，用「launch 拦截 + 启动回调」：

```python
def on_process_launch(uid, pid, process_info):
    """uid 下每个新进程创建时回调（含 app 被杀后重启、崩溃重启）
    process_info 非空 = 进程刚创建、插件可能还没就绪 → 延迟重试（常用做法：延迟几秒重入）"""
    address = client.get_address(pid)
    if not address:
        return                       # 拿不到插件地址就下次再来
    port = device.get_forward_port('localabstract:' + address)
    app_client = MyApiClient(port, name=f'{pkg}:{pid}')
    app_client.init()
    ...                              # 建好通道后按需开 trace / 调插件 API

client.register_launch_callback(uid, on_process_launch)
for pid in client.get_java_processes_by_uid(uid):     # 已存在的进程先手工补一遍
    on_process_launch(uid, int(pid), None)
```

- **回调签名是 `(uid, pid, process_info)`**（`AlbatrossClient.invoke_callbacks` 的实际调用；别照抄 `device.on_launch_process` 的 6 参版本，那是订阅处理器的内部形态）。**回调里抛异常会被自动注销**——真实逻辑要自己 try/except 兜住。
- `device.launch(...)` / `launch_fast(...)` **本身就会把插件规则挂到 uid 上**，之后 system_server 侧进程一创建就自动注入并触发回调——所以 launch 模式天然覆盖多进程；attach 模式要自己循环 pid 或挂回调。
- 收尾：`client.unregister_launch_callback(uid, cb)` + 对每个 client `close()` + `device.remove_forward_port(port)`。

### CLI 的多进程选择（AlbatrossServer 4.1.0+）

`albatross inject/rpc` 的 attach 会注入包内全部 Java 进程，但控制台只能连一个，所以 CLI 有一套
选择规则（源码 `albatross-python/albatross/processes.py`）：

```bash
albatross rpc <pkg> --list-processes --json      # 候选：pid/name/comm/address/injected
albatross rpc <pkg> --process search             # 完整名、: 后短名、pid、#N、唯一子串
albatross rpc <pkg> --first                      # 明确选第一个（脚本化）
albatross inject <pkg> --process <pid|name>      # attach 只注入选中的 pid
```

- 默认优先**主进程**（完整名或 comm 等于包名）；唯一进程直接用；多个且无主进程时 CLI 返回
  `ambiguous_process`（退出码 2）并列出候选，不会静默挑第一个；TTY 且要进控制台时会提示选择。
- 进程名取 `/proc/<pid>/cmdline`（`uid_processes` 的 comm 被内核截到 15 字符，包名长时无法区分
  `pkg` 与 `pkg:remote`）；`--process search` 先匹配 `:` 后短名，再匹配子串。
- 控制台内可用 `processes`（`pids` 别名）查看候选、`connect <pid|#N|name>` 切到另一个进程；
  `info`/`connect` 事件带 `serial/pid/process/comm`。
- 交互控制台里空行只重新显示提示符（不会误退出）；`quit`/`exit`/Ctrl-D 退出时打印
  `detached from <target>:<pid>` 和可直接复制的
  `albatross rpc <target> --pid <pid> -s <serial>` 重连命令（`--json` 为带 `reattach` 的
  `exit` 事件）。
- `--inject-if-needed` 只注入选中的进程；`--lock` 启用可选的设备锁（多会话占用）——
  wheel 不打包该脚本，需要时设 `ALBATROSS_DEVICE_LOCK=<锁脚本路径>`（`doctor` 的 `lock` 行会报）；
  `--keep-forward` 退出后保留 adb forward 供下一次复用。

## 建 RPC 通道

注入成功后插件在进程里监听 unix socket，地址用 `client.get_address(pid)` 查：

```python
from albatross.app_client import AppClient        # 基类
from albatross.rpc_client import rpc_api

class MyApiClient(AppClient):
  # 把插件 Api 接口的方法在这里声明出来（snake_case），即可直接调用
  @rpc_api
  def location_audit(self, probe: bool) -> str: ...

  @rpc_api
  def init(self) -> bool: ...

device = albatross.get_device(DEVICE_ID)
plugin = device.register_plugin(PLUGIN_DEX, PLUGIN_CLASS)
uid = device.get_package_uid(pkg)
device.stop_app(pkg); device.start_app(pkg); time.sleep(2)
device.attach_with_plugin_ids(pkg, [plugin]); time.sleep(6)

client = device.client
pid = client.get_java_processes_by_uid(uid)[0]     # 多进程 app 会返回多个
port = device.get_forward_port("localabstract:" + client.get_address(pid))
app_client = MyApiClient(port, name="%s:%d" % (pkg, pid), timeout=30)
print(app_client.init())
```

**验证注入成功**：真调一次便宜的插件 API（返回 String 的都行）。不要靠客户端侧 API 表判断——python 客户端的表是空的，拿它判断会把好连接判死（实测踩过）。连到非插件 socket 时 API 表同样为空，所以"调得通"才是唯一标准。连接级探针可用 `client.ping()`（回声）或 `client.try_connect()`（内部 ping，返回 bool）；**开了反检测/KPM 隐藏（`FLAG_ANTI_DETECTION`/`InjectFlag.MEMFD`/`support_extend_kpm`）时同样只认这条判据，不要换用 `/proc/<pid>/maps`**——隐藏生效后 maps 里查不到 albatross 痕迹是预期，不是注入失败，判据链见 `runtime-rpc.md` 的「隐藏开启后如何判断注入成功」。

收尾：`app_client.close()` + `device.remove_forward_port(port)`。

## 收插件广播（@Broadcast 方法）

广播要**单独开一条订阅连接**收（主连接只做请求/响应），类要带 `metaclass=RpcMeta`：

```python
from albatross.rpc_client import RpcMeta, broadcast_api

class MyApiClient(AppClient, metaclass=RpcMeta):     # 少了 metaclass，@broadcast_api 不生效
  @broadcast_api
  def activity_show(self, activity_name: str, aid: int) -> void: ...   # 名字 snake_case

def on_activity(activity_name, aid):
    print('activity show:', activity_name, aid)

subscriber = app_client.create_subscriber()                       # 开订阅连接（内部已 subscribe）
subscriber.register_broadcast_handler(subscriber.activity_show, on_activity)
```

机制（`RpcMeta` + `register_broadcast_handler`）：`@broadcast_api` 方法在类上会**同时变成同名字符串**，所以 `subscriber.activity_show` 传进去的是 `'activity_show'`，等价于 `register_broadcast_handler('activity_show', on_activity)`——它做的事是 `setattr(subscriber, 'handle_activity_show', on_activity)`，框架收到广播后调它。不注册时用方法自身的默认实现。

`create_subscriber()` 返回一条独立连接，收尾要一并 `close()`（`subscriber.join_subscribe(10)` 可等待订阅线程退出）。

### 广播自动发现（漏声明不再断连）

服务端注册的广播在 `MSG_APIS` 里带参数类型下发（v2），客户端**没声明**的广播会
自动合成解析器：收到时按类型解出参数、打一行日志、并按"无 handler"应答
（带返回值的广播跳过本订阅者，不会把默认回包乱解析交回插件）——漏一条
`@Broadcast` 声明不再 AttributeError 断连。三种用法：

```python
# 1) 事后挂 handler（漏声明的广播也能挂，参数按服务端下发的类型解析）
subscriber.register_broadcast_handler('activity_show',
    lambda name, aid: print('show', name, aid))
# 2) 类型表：client.broadcast_types['launch_process'] == 'IIssj'
# 3) 无 handler 的广播也收（默认只打日志），订阅循环不炸
```

带返回值的广播（`@Broadcast` 声明了非 void 返回）在漏声明时同样可用：自动合成的
回包打包器按服务端下发的**返回类型**把 handler 的返回值打包回去（返回 `int` 的广播
handler 里 `return count * 2`，服务端 `broadcastWithResult` 就能收到 2×）；不挂
handler 仍按"无 handler"跳过本订阅者。

## 武装记录与重放（进程重启自动恢复现场）

cmodule/hook/trace 这类**改变目标进程状态**的 RPC（`@rpc_api(arm=True)` 的方法）
在 `start_arm_recording()` 开启后会按序记进 `arm_script`；目标进程死亡重启
（launch 模式自动补注入 / 手动重 attach）后，新 client 绑同一份脚本即可按序
重放，现场（cmodule 句柄、hook、trace 窗口）自动恢复：

```python
# 第一轮：记录
server.bind_arm_script(uid, client)            # 或 server.arm_scripts.setdefault(uid, [])
client.start_arm_recording()
client.trace_native_function('libc.so', 'fopen', 0, -1, 0, 0, log_path)
client.dyn_hook_method('com.x.Y', 'z', 1)
client.stop_arm_recording()

# 进程死亡重启、重注入后（第二个 client）：
device.replay_arm_scripts(uid, client2)        # 绑定 + 立即按序重放（单条失败记日志继续）
# 之后 client2 掉线重连（reconnect）时也会自动重放同一份脚本
```

已覆盖的武装方法：`cmodule_compile/run/call`、`hook_method`、`hook_class`、
`dyn_hook_method(_return/_class)`、`hook_events_enable`、`watch_func`、
`trace_call/return/keyword/string`、`trace_native_function`、
`set_trace_scope/timeout/max_events`、`watch_library_load`、`add_not_trace_package`。
卸载类方法（unhook/dyn_unhook）不记；一次性测试触发器（`trace_test`）有意不记
（重放只会干扰真实武装）。写进**插件**的武装（`load()`/`beforeApplicationCreate`
里装的 hook）随插件生命周期自动重放，不需要记录器。

两个语义边界要知道：`record_arm` 记录的是参数的**引用**——传了可变对象
（list/dict）事后被改，重放的是改后的值（要定格就传不可变值或拷贝）；
"成功"判定是 RPC 未抛异常，业务失败码（如方法不存在返回的负值）也会进脚本
（重放时同样会失败/被跳过，一般无害，但别指望它当校验器）。

## system_server 通道与扩展 RPC

`device.system_server_client` 属性会自动注入 system_agent 并返回 `SystemServerClient`。system_agent 内置了一堆系统级 RPC（`start_activity`、`force_stop_app`、`set_intercept_app`、`init_intercept`…，见 `albatross/system_server_client.py`）。要调 system_agent 里新加的 RPC，在 python 侧子类声明后挂上去：

```python
from albatross.system_server_client import SystemServerClient
from albatross.rpc_client import rpc_api

class SystemExtendClient(SystemServerClient):
  @rpc_api
  def change_location(self, latitude: float, longitude: float, global_flag: bool) -> bool: ...

device = albatross.get_device(DEVICE_ID)
device.system_client_class_impl = SystemExtendClient   # 必须在首次访问 system_server_client 之前设
sys_client = device.system_server_client
```

## 常用 device/client 方法速查

| 方法 | 用途 |
|---|---|
| `device.register_plugin(dex, class, params, flags)` | 推 dex + 登记 manager，返回 Plugin（有 plugin_id） |
| `device.attach(pkg_or_pid, dex, class, ...)` | 一步注入（不登记规则）；失败原因看日志，`raise_on_fail=True` 时抛 `AttachFailed` |
| `device.attach_with_plugin_ids(pkg, [plugin])` | 按 plugin_id 注入（先 register_plugin） |
| `device.launch(pkg, dex, class)` / `launch_fast(...)` | 冷启动早期注入（`launch_fast` 规则没挂上会记日志并返回 `False`） |
| `device.attach_with_plugins(pid, [plugin], init_flags, extra_info)` | 多插件一次注入，可传 init flags |
| `device.add_plugin_rule(plugin, pkg)` | 给 uid 加持久插件规则 |
| `device.remove_plugin(plugin)` / `clear_plugins()` | 清理规则 |
| `device.load_system_plugin(dex, class, ...)` | 加载 system_server 插件（见 system-server.md） |
| `device.start_app/stop_app(pkg)` | 启停 app（stop_app 是 am force-stop 级别） |
| `device.get_package_uid(pkg)` | 包名 → uid |
| `device.client.get_process_pid(name)` | 进程名 → pid（多进程/系统进程用它；comm 被改名的 vendor 守护进程拿不到，按 ps） |
| `device.client.add_selinux_rule(src, tgt, klass, perm)` | 动态追加 SELinux allow 规则（注入 vendor 守护进程等目标专属权限，见 `runtime-rpc.md`） |
| `device.client.get_java_processes_by_uid(uid)` | uid → 全部 java 进程 pid |
| `device.client.get_address(pid)` | 进程的插件 RPC unix 地址 |
| `device.get_forward_port("localabstract:" + addr)` | adb forward，返回本地端口 |
| `device.root_shell(cmd)` | root shell（pm grant/revoke 等） |
| `device.system_server_client` | SystemServerClient（自动注入 system_agent） |
| `device.wake_up()` | 亮屏解锁 |
| `albatross.destroy()` | 收尾释放 |

## 驱动脚本套路

1. `get_device` → `wake_up` → 需要扩展 RPC 就先设 `system_client_class_impl`。
2. `register_plugin` 拿 plugin 句柄。
3. 准备目标 app：授权（`root_shell("pm grant ...")`）、`stop_app`+`start_app`、注入、sleep、建 RPC。
4. **先读基线再篡改**：注入后先调一次插件的 audit/dump API 记录现状，再通过 RPC 改规则，再读一次对照——这是验证 hook 生效的标准手法。
5. 判定失败项计数、异常逐段 catch（一段失败不拖垮整轮）、`finally` 里关 client/forward/清规则。
6. `albatross.destroy()` 后 `sys.exit(失败数)`。
