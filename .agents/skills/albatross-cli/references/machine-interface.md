# 机器接口细节（--json / 退出码 / transcript / 锁）

给要**解析 albatross 输出的脚本/AI**用的契约细节。来源以代码为准：
`albatross-python/albatross/cli.py`、`rpc_console.py`、`plugin_inject.py`。

## 退出码（所有子命令统一）

| 码 | 含义 | 典型场景 |
|---|---|---|
| 0 | 成功 | 注入成功、命令全过、校验通过 |
| 1 | 运行失败 | 注入失败、RPC 出错、`--fail-fast` 命中、资源校验不过 |
| 2 | 用法错误 / 多进程歧义 | 参数冲突、`ambiguous_process`（错误里带候选列表） |
| 3 | 设备忙 / 锁丢失 | `--lock` 时设备被其它会话占用（`device_busy`，stderr 附锁脚本输出）；`device_lock_lost`（心跳失败，别再当"未注入"） |
| 4 | 无进程或未注入 | `rpc` 目标没进程、进程在但没 agent 且没带 `--inject-if-needed` |
| 6 | 设备离线 | serial 不在线 |

> `cmodule lint` / `cmodule compile` 另用 **2** 表示"本地环境不满足"（找不到 clang、找不到
> 虚拟头）或用法错误（非法 `--arch`、参数冲突）。两处不对称要记清：
> `cmodule compile` 的**源文件不存在**返回 2 且 stdout 没有 JSON；`cmodule lint` 的源文件不存在
> 只是报告里一条 `returncode:66` 的失败、退出码 **1**。环境问题带 `--json` 时是
> `{"ok":false,"error":...,"environment":true}`（注意**没有** `command`/`code`），所以脚本要么按
> `environment:true` 区分，要么把 2 一律读成"这台机器上跑不了这条命令"。

脚本只看退出码分支；人类可读文本的措辞会变，不要 grep 它。

## --json 事件流

`--json` 下 **stdout 只输出 JSON Lines，每行一个事件**；客户端的请求/响应日志（verbose 级）
全部转到 stderr。交互模式下提示符也走 stderr，所以 stdout 可以直接 `| jq` / 按行 `json.loads`。

| 事件 command | 何时发 | 关键字段 |
|---|---|---|
| `connect` | 连上 app RPC 端点 | `serial/target/pid/process/comm/address/port/methods` |
| `inject` | inject 注入完成（控制台运行时压成一行） | `ok/pids/target/device/mode/processes`（`processes` 是 attach 的候选进程列表）；launch 模式另有 `launch_processes/launch_component_types`（过滤规格，null=不限制）；`--dry-run` 计划同形并带 `dry_run:true` |
| `rpc` | 每条 RPC 调用 | `method/ok/ms/value`（`--timing` 影响的是人类模式） |
| `broadcast` | 订阅到一条 app 广播 | `name/args/ts` |
| `reconnect` | 控制台 reconnect 或断线自动重连 | `serial/pid/process/reason` |
| `exit` | 交互控制台退出 | `reason(quit/eof/error)/reattach`（含 pid/serial 的完整重连命令） |
| `error` | 任何失败 | `ok:false/error/code`；注入失败附 `failures`（逐 pid 的 stage/result/hint）；歧义附 `processes` |
| `cmodule-lint` | `cmodule lint --json` | 成功与"脚本不通过"都是**报告本体**：`ok/arch/api/clang/files[]`（`files[]` 每项只有 `name/ok/returncode/diagnostics`；源文件不存在记 `returncode:66`），**没有任何 `command` 信封**——按"有 `files`"识别。环境问题（缺 clang/虚拟头）是 `{ok:false,error,environment:true}`（**没有** `command`/`code`）。只有 argparse 用法错误才带 `command`：`{"ok":false,"command":"cmodule lint","code":"usage","error":...}` |
| `cmodule-compile` | `cmodule compile --json` | 成功与"编译不通过"都是 `ok/handle/error`（**没有 `command` 信封**）。只有连接/RPC 异常走 `_error_event`：`{"ok":false,"command":"cmodule-compile","error":...}`（异常带 `code`/`detail` 时才多这两个键；注意 command 用连字符，与 lint 的空格写法不同）。**源文件不存在时退出码 2、stdout 完全没有 JSON**（错误只在 stderr）。`handle` 只在编译子进程里有效，**不要**当常驻句柄（要常驻用目标进程内 `cmodule_compile`） |

`--fail-fast`：批处理遇到第一个错误即停（退出码 1）。`--timing`：人类模式在结果后加 `(x.x ms)`。

## 控制台退出与重连

- 空行/纯空白行：只重新显示提示符，**不退出**。
- `quit` / `exit` / Ctrl-D：正常退出；交互（TTY）下打印
  `detached from <target>:<pid>` + `reconnect with: albatross rpc <target> --pid <pid> -s <serial>`。
- `--json` 交互模式：退出补发 `{"command":"exit","reason":...,"reattach":"albatross rpc ..."}`。
- 非交互（`-c`/`--command-file`/管道 stdin）：不打退出提示，stdout 事件流干净。
- 断线自动重连：只对只读方法默认重试一次（`get_*`/`is_*`/`has_*`/`list_*`/`dump_*`/
  `describe_*`/`*_status`/`ping` 等）；有副作用的方法报错要求显式 `--retry-unsafe`
  （调用可能已执行过一次）。`--no-auto-reconnect` 关闭。

## transcript / events

- `--transcript FILE`：控制台 stdout+stderr 同步镜像到文件（默认覆盖，`--transcript-append` 追加）。
- `--events FILE`：广播事件落盘（含 `ts`），与 `--subscribe`/`listen` 配合。

## 设备锁（--lock，可选）

- `--lock` 让 CLI 在跑之前经 `script/device_lock.sh` 占用设备（心跳保活、退出自动释放）。
  这是可选的多会话保护：wheel 不打包该脚本，单会话无需理会（不加 `--lock` 没有任何锁行为）。
  锁脚本按 `ALBATROSS_DEVICE_LOCK` 环境变量 → cwd 逐级向上的 `script/device_lock.sh` →
  `PATH` 顺序查找；找不到报 `device_lock_missing`（退出码 2），`doctor` 的 `lock` 行会提示。
- 被占：退出码 3（`device_busy`），stderr 附锁脚本的输出（持有人、已用、预计剩余等，
  具体格式取决于锁脚本实现）。
- `--keep-forward`：退出不拆 adb forward（并把所有权交给调用方），下次连接复用；
  不加则退出时清理自己建的 forward。

## 构建溯源（build-info）

- `albatross/_build_info.json` 在 wheel 内，记录 server / albatross(native) /
  albatross-android 三个 commit（describe/branch/dirty）+ payload 文件 sha256 + 构建时间。
- `albatross build-info --json` 直接打印；`doctor --json` 在 `provenance` 字段；
  `resources --json` 在 resource 带清单时附 `provenance`（payload 侧的
  `resource/build_info.json`）。
- 源码 checkout（非 wheel）返回 `build info unavailable`，属预期；`--json` 此时输出
  `{"available": false, "reason": ...}`（有溯源时为 `available: true` + 原清单字段）。
