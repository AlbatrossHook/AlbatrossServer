---
name: albatross-cli
description: 操作/驱动 Albatross Android 框架的 albatross CLI（宿主机侧，写插件见 albatross-app-plugin）：inject 注入 app_agent/插件（attach/launch、launch 可按进程名/组件类型过滤 --processes/--component-types、--plugin 直接收 Java 源码目录自动编译、--reload 同 dex 重载（改代码用 --restart）、按次注入重设命名空间 --namespace/--random-namespace、namespace 子命令查/切设备默认命名空间、多进程 --process/--first/--list-processes）、rpc 连已注入进程（-c 批量/-i 控制台/--subscribe 广播/--inject-if-needed 补注入/reconnect）、build-plugin 编译插件 dex（自动识别入口类+sidecar、默认内容指纹缓存、--no-cache 关闭）、cmodule lint/compile 写 CModule 脚本的两道自检闸门（离线 clang + 设备端 tcc 真编译）、doctor/resources 自检、config、completion、plugin/repo 插件仓库、build-info 构建溯源（wheel 基于哪三个 git 提交）。机器接口：--json 输出 JSON Lines（connect/rpc/broadcast/exit/error 事件，stdout 可按行解析，请求日志在 stderr）、退出码 0/1/2/3/4/6 语义、--lock 设备锁（多会话占用）、--transcript/--events 落盘、控制台空行不退出且 quit/exit/Ctrl-D 打印带 pid 的重连命令。当用户要"注入/hook 某个 app 跑 RPC、连已注入进程、解析 albatross json 输出、排查 inject/rpc 失败、切换/查看设备默认命名空间、多进程选择、设备占用锁、看这个 wheel 是哪个 commit 构建的"时使用。
---

# Albatross CLI 操作手册

面向**操作框架**的 AI：注入、RPC 驱动、机器可读输出、多进程、设备锁、插件仓库。
**写插件本身（hook 类、注解、manifest）见 `albatross-app-plugin` skill**；本 skill 只讲"怎么用命令把事情做完"。

## 命令地图

| 命令 | 干什么 | 典型用法 |
|---|---|---|
| `albatross doctor [--json] [--devices]` | 自检安装：payload/配置/adb/设备/工具链/溯源 | 任何操作前先跑一次；JSON 里有 `provenance`（构建溯源）与 `toolchain` |
| `albatross build-info [--json]` | 这个 wheel 基于哪三个 git 提交 + payload 哈希 | 排障/报 issue 时附上 |
| `albatross resources [DIR] [--json]` | 校验资源目录（ABI/agent dex/agent-only 能力） | CI 里检查候选资源 |
| `albatross inject <pkg> [选项]` | 注入 app_agent（可带插件）并进控制台 | 见下「注入」 |
| `albatross rpc <pkg> [选项]` | 连**已注入**进程跑命令/控制台 | 见下「RPC 与控制台」 |
| `albatross namespace show\|set\|random\|reset\|cache` | 查看/切换设备上那份 agent dex 的命名空间（= 下次注入的默认值）；`cache list\|clear` 自省/清理主机侧重建缓存（纯主机侧，不需要设备；被设备记录钉住的条目不参与修剪，clear 要显式 `--target`/`--all`） | `show --package <pkg>` 还会列出运行中进程**实际**加载的命名空间（进程内 RPC，需刷过 payload 的新 lib；旧 lib 回退到设备记录）；`show` 在设备 dex 与主机重建不一致 / 配置-载荷不一致时**退出码 1**（可脚本化，`doctor` 同样报 FAIL）；`set` 只改设备内容+记录，不动运行中的进程（换活进程用 `--restart`） |
| `albatross namespace map [--namespace NS] [--encode\|--decode CLASS] [--json]` | **主机侧**打印/反查确定性类名映射（不需要设备） | 分析堆栈/日志时把随机类名还原成 canonical：`--decode zz1.qq2.d6gpia.T4c5cb40c5`（接受 dotted/slash/`L...;`；带包名必须精确命中，只有裸简单名才跨包候选/ambiguous）；`--namespace` 省略时用 payload 命名空间，分析设备上的进程要显式传查到的值；反查/正向都只覆盖框架类，插件 own 类查不到——判据见 `albatross-app-plugin` skill 的 `references/troubleshooting.md` §5.1。**安装的 wheel 较旧时没有 `namespace` 子命令**（`build-info` 核对），仓库树内可直接 `PYTHONPATH=albatross-python python3 -m albatross namespace map ...`，或先升级 wheel |
| `albatross build-plugin <src> [-o X.dex]` | Java 源码/目录 → 裸 dex（javac+d8，识别入口类，写 `<output>.json` sidecar） | `--json` 机器可读；默认内容指纹缓存（`--no-cache`/`--rebuild` 关闭/强制）；发布命名空间用 `--namespace PKG`（源码仍写 `qing.albatross`，编译前自动改写框架子包） |
| `albatross cmodule lint FILE...` | **上设备前第一道闸门**：主机侧 clang 按目标架构对 CModule 脚本做语法/类型检查（虚拟头随 wheel 打包，不需要设备） | 见下「CModule 自检（cmodule）」；`--arch`/`--api`/`--strict`/`--analyze` |
| `albatross cmodule compile FILE\|-` | **第二道闸门**：设备根服务 fork 子进程用 tcc 真编译（不注入任何 app），兜住 lint 查不出的符号可解析性 | `-s <serial>`；`--options`；超时/崩溃都只是失败结果，不影响根服务 |
| `albatross unpack-resources DIR` | 把 wheel 内置载荷导出成目录 | 离线检查/自定义资源起点 |
| `albatross config show\|set` | 看/改客户端配置（lib_name 等） | `config set lib_name random` 做反检测部署 |
| `albatross completion bash\|zsh` | shell 补全脚本 | `eval "$(albatross completion bash)"` |
| `albatross plugin publish\|list\|info\|install\|uninstall` | 插件仓库本地侧 | `inject --plugin <name>[@ver]` 按名字注入 |
| `albatross repo add\|list\|remove\|refresh` | 静态插件仓库（index.json + bundle） | Manager 消费同一份仓库 |

## 注入（inject）

```bash
albatross inject qing.albatross -s <serial>              # attach + 交互控制台（仅 app_agent）
albatross inject qing.albatross --mode launch            # 经 system_server 冷启动 + 控制台
albatross inject qing.albatross --plugin ./myplugin      # 源码目录：自动编译+识别类+缓存+注入
albatross inject qing.albatross --plugin P.dex --plugin-class a.b.C
albatross inject qing.albatross --plugin P.dex --reload  # 同 dex 重载（内容未变时卸钩重连；改完代码用 --restart）
albatross inject qing.albatross --plugin P.dex --restart # 改完插件代码 / 换命名空间 / 刷 agent 后重启注入
albatross inject qing.albatross --process search --first # 多进程选择
albatross inject qing.albatross --json -c 'ping' --no-interactive  # 脚本化
albatross inject qing.albatross --plugin P.dex --namespace kq7m.zz9pr2   # 本次注入换命名空间
albatross inject qing.albatross --random-namespace --plugin P.dex        # 每次注入随机
```

要点：

- **`--plugin` 直接收 Java 源码目录/`.java`**：自动 javac+d8、按继承链识别 `AlbatrossPlugin` 子类
  （歧义时用 `--plugin-class`；它只选入口类，改了类名不会重编），按内容指纹缓存在
  `~/.cache/albatross/plugin-dex`（`--rebuild`/`--no-cache` 控制；自动保留最近 5 份，
  `ALBATROSS_PLUGIN_CACHE_KEEP`/`_MIN_AGE` 可调，`ALBATROSS_PLUGIN_CACHE` 改目录）。
  识别出的类写进 `<output>.json` sidecar（UTF-8，中文不转义），预编译 dex 注入时自动读它。
- **改完插件代码重新 `inject` 同 pid 换不了类**：零 ClassLoader 装载下插件类 define 进既有 loader，
  同一路径再次 `inject` 返回 `DEX_ALREADY_LOAD`；加 `--reload` 只在 dex 内容**没变**时可用（卸钩 + 重新 new 实例），
  **dex 内容变了会明确报 `DEX_NEED_RESTART (22)`**——改完插件代码（或 agent dex / base lib 改动）一律用 `--restart`。
- **按次注入命名空间（B 档）**：`--namespace PKG` / `--random-namespace [--namespace-seed S]`
  在推送前把 **app agent dex + 插件 dex** 在主机侧真重写（表重排 + 全引用重映射）到该
  命名空间，同一份已编译产物可每次换名；不传时沿用**设备上记录**的命名空间，再回退
  resource 命名空间。`system_server.dex` 不在范围（常驻单例，换名要重启）。边界：
  同一个进程只能一个命名空间 —— 换名注入已注入进程会 fail-closed（用 `--restart`），
  `--reload` 不接受换名；带 `--plugin-lib` 的插件自动保留插件自身类名（JNI 导出不失配）。
  **插件源码编译仍按 resource 命名空间**（`--namespace` 只作用在推送前的 dex 重建，不像
  `build-plugin --namespace` 那样改 javac 目标）；**切回用过的命名空间直接命中内容寻址缓存
  （约 20ms）**，不重新重建。查"某进程实际是哪个命名空间"用 `albatross namespace show -s <serial>
  --package <pkg>`（进程内 `get_agent_namespace` RPC，比设备记录可靠）；主机侧重写实现见
  `albatross-python/albatross/dex_namespace.py`（只改 dex 表与引用，不重新编译）。
- **Manager 核心包的 `manager_namespace` 是另一条路（C 档）**：canonical Manager +
  核心包 `namespace.json`，Manager 连上根服务后调 `prepare_core`，由**根服务在设备上**
  改写 agent/system/plugin dex；不经过 CLI 的 B 档（CLI 的 `--namespace` 仍是主机侧
  推送前重建）。同一个进程只能一个命名空间，两者不要混用。
- **多进程**：attach 会注入包内全部 Java 进程，控制台只连一个。默认优先主进程（名字==包名）；
  多候选且无主进程时报 `ambiguous_process`（退出码 2）列候选；`--process <pid|#N|名字|子串>`
  精确选，`--first` 取第一个。进程名取 `/proc/<pid>/cmdline`（comm 被内核截 15 字符不可靠）。
- **launch 模式**需要 system_server 侧 agent 就绪（首次会推送并可能软重启 system_server）；
  `--activity` 只在 agent-only launch 下有效。
- **launch 二级过滤**：`--processes`（`main` / `:remote` / 完整名或 `*?` glob / `!排除`）与
  `--component-types`（`activity/service/broadcast/provider/restart/...`，`!` 排除）只在
  `--mode launch` 下有效，按 (uid, 包) 收窄注入范围；组件类型是**进程创建原因**（不是每次
  组件启动），被过滤的进程之后被 Activity 启动不会补注入，`restart` 跳过类型判。旧核心包
  会明确报 `SET_FILTER_ERR`，不会静默按 uid 全量注入。
  ```bash
  albatross inject <pkg> --mode launch --processes main
  albatross inject <pkg> --mode launch --component-types activity,service
  albatross inject <pkg> --mode launch --processes '!<pkg>:push'
  ```
- `--json` 时注入结果压成一行 JSON，随后控制台事件逐行输出，stdout 始终可按行解析。

## RPC 与控制台（rpc）

```bash
albatross rpc qing.albatross -s <serial>                 # 连已注入进程，进交互控制台
albatross rpc qing.albatross --json -c 'ping' -c 'methods'          # 批量命令 + JSONL
albatross rpc qing.albatross --inject-if-needed          # 未注入先补注入 app_agent
albatross rpc qing.albatross --subscribe -c 'listen 10'  # 广播事件流
albatross rpc qing.albatross --list-processes --json     # 多进程候选
printf 'ping\nrpc getuid\n' | albatross rpc qing.albatross          # 管道批量
```

- 无 `-c` 且 stdin 是终端 → 交互控制台；`-i` 强制、`--no-interactive` 关闭（只连接报告，做健康检查）。
- 控制台命令：`methods`/`describe <m>`/`ping`/`refresh`（运行期新注册 RPC 后重拉）/`rpc [--args JSON] <m>`
  （直接写方法名也行）/`subscribe`/`listen`/`processes`/`connect <pid|#N|name>`/`reconnect`/`info`/
  `verbose on|off`/`quit`。参数按服务端签名转换：`42`、`true`、`1.5`、字符串、`'{"k":1}'`、`hex:0102ff`。
- **空行只重新显示提示符，不会退出**；`quit`/`exit`/Ctrl-D 退出时打印
  `reconnect with: albatross rpc <target> --pid <pid> -s <serial>`，复制即重连。
- 断线自动重连：只读方法（`get_*`/`is_*`/`list_*`/`ping` 等）默认自动重连重试一次；
  有副作用的要 `--retry-unsafe`（可能已执行过一次）。app 重启后用控制台 `reconnect` 重发现。

## 机器接口（--json / 退出码）

- `--json`：stdout 只输出 JSON Lines（`connect`/`rpc`/`broadcast`/`reconnect`/`exit`/`error` 事件），
  客户端请求日志转到 stderr；`--fail-fast` 遇错停；`--timing` 附加往返耗时。
- **退出码**：`0` 成功；`1` 运行失败；`2` 用法错误或多进程歧义；`3` 设备忙（被锁占用）；
  `4` 无进程或未注入；`6` 设备离线。脚本按退出码分支，不要解析人类文本。
- 完整事件字段、transcript/events 落盘、锁语义见 `references/machine-interface.md`。

## CModule 自检（cmodule）

**写 CModule 脚本的硬性工作流是两道闸门**，AI 不跑闸门直接上设备试错是本 skill 要消灭的失败模式：

```bash
albatross cmodule lint probe.c                        # ① 离线：clang 语法/类型（不需要设备）
albatross cmodule lint --arch arm --strict probe.c     #    交叉到 32 位；--analyze 带静态分析
albatross cmodule compile probe.c -s <serial>         # ② 设备：根服务 fork tcc 真编译（不注入 app）
cat probe.c | albatross cmodule compile - -s <serial> #    从 stdin 读
```

- **① 查什么**：隐式声明、指针与整数互转、返回类型判错——诊断比设备端 tcc 细。虚拟头随 wheel
  打包（`albatross/_cmodule_headers/`），所以离线可用；`--arch` 覆盖 arm64/arm/i386/x86_64
  （默认 arm64；32 位设备用 `arm` 或 `i386`——取值是 `arm`，写 `arm32` 会被 argparse 当用法错误拒掉）。
- **② 为什么还要跑**：符号可解析性只有真 tcc 知道（nolibc 构建**没有 dlsym 兜底**，注入符号也不
  参与），内置面用 `cmodule_capabilities` 查。根服务版本过旧会明确提示先部署新 resource。
- **两根手指的不同**：`cmodule compile` 的 `handle` 只存在于编译子进程，**不能**当常驻句柄；
  要常驻用目标进程内的 `cmodule_compile`（注入后经 RPC）。
- **退出码**：`0` 通过、`1` 脚本不通过、`2` 本地环境不满足（缺 clang / 缺虚拟头）
  或用法错误（非法 `--arch` 等）。注意两处不对称：`cmodule compile` 的**源文件不存在**是 `2`，
  而 `cmodule lint` 的源文件不存在只是报告里一条 `returncode:66` 的失败、退出码仍为 `1`。所以只改
  编排脚本时，`2` 要读成"这台机器（或这条命令）跑不了"，不是"脚本写错了"。
- `--json`：**lint 的成功和"脚本不通过"都是报告本体** `{ok,arch,api,clang,files[]}`（`files[]` 每项
  `name/ok/returncode/diagnostics`），compile 是 `{ok,handle,error}`——这两种都**没有** `command`
  信封。只有连接/RPC 异常（以及 argparse 的用法错误）才走带 `command` 的
  `{ok:false,command,error}`（异常带 `code`/`detail` 时多这两个键；compile 填 `cmodule-compile`，
  用法错误填 `cmodule lint`）。lint 的环境问题是
  `{ok:false,error,environment:true}`（没有 `command`/`code`）；compile 的源文件不存在只有 stderr
  文本、**stdout 完全没有 JSON**。字段与"哪些情况没有 JSON"见 `references/machine-interface.md`。

## 设备占用（多会话，可选）

单会话使用无需理会本节；只有多会话（人或多个 AI 并行共用一台设备）才需要设备锁。CLI 加
`--lock` 后在跑之前经 `script/device_lock.sh` 占用设备（心跳保活、退出自动释放）。该脚本
**不在 wheel 里**，是自备的可选脚本，按 `ALBATROSS_DEVICE_LOCK` 环境变量 → cwd 逐级向上的
`script/device_lock.sh` → `PATH` 顺序查找；找不到报 `device_lock_missing`（退出码 2），
`doctor` 的 `lock` 行会给出同样的提示。没有锁脚本就不加 `--lock`，其余命令行为完全不变。
手工 adb 序列如自备了锁脚本，可按其约定占用（如
`script/device_lock.sh acquire <serial> --purpose "..." --expect 30m`，完事 `release`）；
没有则跳过本节。
被占时报 `device_busy`（退出码 3，stderr 附锁脚本的输出：持有人/已用/预计剩余等）。
`--keep-forward` 退出后保留 adb forward 供下次复用。

## 排障顺序

1. `albatross doctor --json` —— payload/配置/adb/设备/工具链/溯源一次看全；
2. `albatross resources --json` —— 资源目录与 agent-only 能力；
3. 注入失败看 stderr 的 `failures` 列表（JSON `error` 事件带 `code`/`processes`）；
4. 还不行 → `albatross-app-plugin` skill 的 `references/troubleshooting.md`。

## 与其它 skill 的分工

- **写插件**（hook 类/注解/manifest/构建三路对比）→ `albatross-app-plugin`；
  本 skill 的 `build-plugin`/`inject --plugin` 只讲命令行行为。
- python API 直连（不经 CLI）→ `albatross-app-plugin` 的 `references/inject-and-rpc.md`。
