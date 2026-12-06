# 不写插件：agent 内置 RPC 直接分析/hook

app_agent 注入后自带一大批 RPC（`albatross.inject_client` / `app_client` 已声明），**不写任何插件**就能动态 hook 类/方法、dump 线程、重定向文件、枚举 native 函数、开 trace。探路阶段（还不知道该 hook 什么）先用它，确认目标后再固化成插件。

## 动态 hook 类与方法

```python
from albatross.inject_client import InsHookResult, MethodScope, ExecutionOption

# 1) 先找类、看方法（不用重启、不用重新注入）
app_client.find_class("com.target.app.MainActivity")            # application=True 从 app classloader 找
app_client.find_sub_class("com.target.app.BaseHandler")          # 找子类
app_client.get_class_methods("com.target.app.MainActivity", True)

# 2) hook 整个类（scope 位标志组合）
app_client.hook_class("com.alipay.xui.model.XUITextInfo", scope=MethodScope.Constructor)
app_client.hook_class("com.squareup.wire.Message", scope=MethodScope.Static | MethodScope.Instance)
res = app_client.unhook_class("com.alipay.xui.model.XUITextInfo", scope=MethodScope.Constructor)

# 3) hook 单个方法（num_args 区分重载；args 传参数签名精确匹配）
res = app_client.find_method("com.target.app.MainActivity", "photo_list", 1)   # 先确认存在
res = app_client.hook_method("com.target.app.MainActivity", "photo_list", 1)
assert res == InsHookResult.HOOK_SUCCESS
res = app_client.hook_method("com.target.app.MainActivity", "photo_list", 1)   # 幂等 → ALREADY_HOOK
app_client.unhook_method("com.target.app.MainActivity", "photo_list", 1)
```

- `InsHookResult`：`HOOK_SUCCESS=0`/`ALREADY_HOOK=1`/`CLASS_NOT_FIND=-1`/`METHOD_NOT_FIND=-2`/`HOOK_FAIL=-3`——**按返回值判定**，别只 try/except。
- `MethodScope`：`Static=1`/`Instance=2`/`Constructor=4`（可或组合）。
- `ExecutionOption`（`exec_mode` 参数）：`DO_NOTHING=0`（跟原状态）、`JIT_OSR/BASELINE/OPTIMIZED`、`DECOMPILE=INTERPRETER`、`RECOMPILE_*`、`DISABLE_AOT/DISABLE_JIT/AOT`、`NATIVE_CODE`——"hook 了没反应"时用 `INTERPRETER` 强制解释执行通常能解。
- `hook_method` 的观察窗口用 `min_dex_pc/max_dex_pc` 限定，`safe_string` 让参数安全转字符串（缺省走 `SafeToString` 深度截断）。
- **hook 到了输出在哪**：`hook_method` 内部就是 `Albatross.hookInstruction` + 一个内置 listener，命中记录以 `Enter:方法 参数 / Leave:方法:dexPc 返回值`（带 stack 与 smali）打进 Albatross 日志——即 logcat，或开了 `FLAG_LOG` 后落盘的 `files/log/`（见 troubleshooting.md 的取证一节）。要**结构化**的采集结果（攒起来按批次拉取）用下面的 `hook_events_*`（环形缓冲按游标拉 JSON），不用自己写观测插件。

## hook 命中记录（结构化取数，免写观测插件）

`hook_method`/`dyn_hook_method`/`hook_class`/`dyn_hook_class` 的内置命中回调
除了打 logcat，还会写进进程内环形缓冲；python 侧按游标拉 JSON 记录，不用再
为"挂一个方法、拉参数/返回值"写观测插件：

```python
client.hook_events_enable(4096)            # 开启并设容量（-1 关闭；换容量清空）
client.dyn_hook_method('com.x.Y', 'z', 1)
# ... 触发 ...
events, cursor = client.hook_events()      # 便捷迭代（也可直接 hook_events_pull）
for e in events:
    print(e['phase'], e['method'], e.get('args'), e.get('ret'))   # enter/leave
status = json.loads(client.hook_events_status())  # enabled/capacity/appended/dropped/...
client.hook_events_clear()
```

记录字段：`seq`（全局递增，游标单位）、`ts`、`tid`、`thread`、`kind`（ins/dyn）、
`phase`（enter/leave/pc）、`method`、`this`、`args`、`ret`。满容量覆盖最旧并计
`dropped`；`pull(cursor)` 首行 `#{...}` 是游标元信息（`skipped` = 有缺口）。
默认关闭零开销；高频命中场景注意 SafeToString 的拼接成本。

## 进程与线程观察

```python
app_client.dump_all_threads()                    # 全部线程名/状态/堆栈（排查"哪个线程在干活"）
device.client.get_java_processes_by_uid(uid)     # 该 uid 所有 java 进程 pid（多进程 app！）
device.list_opened_files_by_pid(pid)             # 进程打开的文件（找日志/配置/缓存路径）
```

## 文件与日志重定向

```python
# 把 app 读的某个文件重定向到我们指定的内容（实战里常用来改 boot_id 这类系统值）
client.redirect_path(uid, '/proc/sys/kernel/random/boot_id', '/data/local/tmp/boot_id_fake')
app_client.read_file('/proc/sys/kernel/random/boot_id')

app_client.redirect_app_log('app_self')      # 把 app 自己的日志并进来
app_client.finish_redirect_app_log()
app_client.flush_log()                       # 立即落盘（AppClient 已声明）
device.pull_file(f'/data/data/{pkg}/files/log/', 本地目录)   # 拉回分析；root 回退时本地多 pull/log/ 一层
app_client.se_logger(dir, base_name, clean_old)              # 已声明；clean_old 只清同名 base，
                                                             #   传唯一 baseName 可与历史日志隔离
```

## native 侧（不写插件）

```python
app_client.get_modules()                     # 已加载模块（路径/基址/偏移）
app_client.get_functions('libtarget.so')     # 导出函数 (name, addr, size)
app_client.watch_func('sym_name', addr)      # 打点关注某函数
app_client.dump_native_method()              # 导出 所有 JNI 方法签名:入口地址
app_client.watch_library_load(True)          # so 延迟加载回调
app_client.init_native_log()                 # native 调用日志落盘 files/native/
```

对应 Java 侧能力（hook native、stalker）见 `native-and-stalker.md`——那边是写插件时的用法，这里是 RPC 现成能力。

## 进程内跑 C 脚本（CModule RPC）

不用编 `.so`、不用写插件：让目标进程里的 tcc 现场编译并运行一段 C（`cmodule_*`，
CModule 本体与虚拟头见 `native-and-stalker.md`）。
脚本里可以直接调用**内置符号表内**的框架 API（`AlbDlopen/AlbDlsym/AlbGetModuleBase/AlbStalker*/AlbatrossHookFunc`…，全量清单用 `cmodule_capabilities` 查）与常见 libc 函数；**表外的框架导出**（新加进 `albatross.h` 还没进表的那种）用 `AlbDlopen(-1, "albatross_base", 0)`+`AlbDlsym` 运行时取地址（按 maps 路径子串找库、无类型检查；隐藏模式下 base 库路径被 KPM 藏掉会取不到）。也包括内置默认 trace 一族 `AlbStalkerTrace*`（Start/Stop/Release/State/Status/Dump，详见 `native-and-stalker.md` 的「从 C / CModule 用内置默认 trace」，支持 `ALB_STALKER_TRACE_FLAG_DELAYED` 等目标 so 加载）。

入口约定：**`usize alb_main(const char *arg, char *out, int out_size)`**（`entry` 省略时用
`alb_main`）——`arg` 是字符串入参（结构化数据传 JSON 文本，地址用 `strtoul` 解），返回值按
机器字读，文本结果写 `out` 回传（8KB 截断）。编译期参数走 `options`（`-DFOO=1`）。

方法一览：`cmodule_run`（编译→跑→释放，**默认带 30s 非合作式超时**）、
`cmodule_run_isolated`（fork 子进程试跑，崩溃/死循环/副作用都隔离，见「写崩了怎么办」）、
`cmodule_compile`/`cmodule_call`/`cmodule_call_v`/`cmodule_get_symbol`/`cmodule_free`
（常驻脚本）、`cmodule_set_timeout`（给常驻模块加非合作式超时）、
`cmodule_layout`/`list`/`source`/`symbols`/`capabilities`/`annotate`/`audit`/`cancel`/
`deadline`/`symbolize`（自省与调试）。

**崩溃与挂死默认兜底**：脚本触发 SIGSEGV/SIGBUS/SIGILL/SIGFPE/SIGABRT 时，`cmodule_run`/
`call`/`call_v` 返回 `error`（带信号名/故障地址/PC 符号化/寄存器现场）而不是打死目标进程；
`cmodule_run` 的 30s 超时会把死循环脚本中断成错误返回。边界与用法见「写崩了怎么办」。

模块生命周期回调（可选，对齐 frida CModule 的 `init`/`finalize`，名字带前缀避免误触发
脚本里恰好同名的函数）：

```c
int  alb_module_init(void);   /* 加载回调：编译/重定位成功后、句柄返回前调用；
                                 返回非 0 = 加载失败（cmodule_run/compile 报错并带上返回码） */
void alb_module_fini(void);   /* 卸载回调：引用计数归零、代码页释放前调用（在代码仍有效时执行） */
```

- 都**可选**，不定义就不调。`init` 里做注册/装 hook、`fini` 里卸 hook：这是下面「释放后
  代码页失效」红线的自动兜底——常驻脚本定义 `alb_module_fini` 之后，不必再依赖"最后一次
  `cmodule_free` 前先卸 hook"的调用方纪律（`cmodule_run` 运行后也会先调 `fini` 再释放）。
- **缓存语义**：相同 (源码, 选项, 注入符号) 的编译共享模块（引用计数），**缓存命中不重跑
  `alb_module_init`**——它是"按模块一次"而非"按 compile 一次"；`fini` 也只在最后一个引用
  释放时调用一次。
- **回调里不得再编译/释放模块**（`cmodule_compile`/`cmodule_free`）：编译锁非递归，回调
  就在锁内执行，重入即自死锁；也别在回调里长时间阻塞（会卡住其它脚本的编译）。
- `init` 返回非 0 时框架会**先调 `fini`** 回收 init 的半成品（典型：已装的 hook）再销毁
  模块，所以 `fini` 要按"init 可能只完成一半"写（例如先判空/标志位再卸 hook）。
- 宿主若想自己感知失败原因：`cmodule_run`/`cmodule_compile` 的 `error` 会形如
  `alb_module_init returned <code>`。
- **签名必须照上面写**（`init` 返回 `int`）：写成 `void alb_module_init(void)`（frida 的
  `init` 就是 void）时，调用后读到的是脏返回寄存器，可能被判成"加载失败"；这两个名字
  也别用在脚本自己的普通函数上（框架认名不认人）。

```python
# 一次性脚本：编译 → 调用入口 → 释放（不留引用）
r = app_client.cmodule_run('''
#include <albatross.h>
#include <stdio.h>
long alb_main(const char *arg, char *out, int out_size) {
  void *handle = AlbDlopen(-1, "libtarget.so", 0);   /* pid=-1 表示本进程 */
  snprintf(out, out_size, "base=%p", AlbGetModuleBase(handle));
  return 0;
}
''')
assert not r.error, r.error        # 编译失败/入口缺失都在这（tcc 错误文本）
print(r.output, r.value)           # 脚本写进 out 的文本 / 入口返回值

# 常驻脚本：编译保活 → 分次调用 → 自己释放
c = app_client.cmodule_compile(SRC)
app_client.cmodule_call(c.handle, "alb_install")            # 入口约定同 run
addr = app_client.cmodule_get_symbol(c.handle, "alb_main")  # 符号地址（0 = 不存在）
app_client.cmodule_free(c.handle)
```

- `cmodule_run` 只有 `arg` 一个字符串入参，要传结构化参数就在脚本里用 `strtoul/atoi`
  自己解（例：`arg = "0x%x" % addr`）。
- **免 include 有原型，未声明函数直接报错**：编译入口在用户源码前强制预置一份
  `cmodule_prelude.h`（引入全部内置头），`malloc/strtoul/dlopen` 等不写 `#include`
  也返回完整 64 位值；预置头没覆盖的符号判编译失败（`-Werror=implicit-function-declaration`，
  错误信息点名符号）——旧版隐式声明会按 C89 推成 `int func()`，指针/64 位返回值被
  静默截断（hook 挂垃圾地址、监视未映射页那类事故）。确要旧行为可在
  options 传 `-Wno-error=implicit-function-declaration`。
- **符号解析链——先分清跑在哪种构建里**：解析顺序 = 注入符号表 → 框架 API → 内置
  libc 表 → `dlsym(RTLD_DEFAULT)` 兜底（**仅 libc 构建**）。注入 app 进程的都是 libc
  构建：预置头声明过的函数，静态表没有的会自动经 dlsym 兜底——进程全局可见的符号
  （libc/libm/系统库）基本都能直接调，**`sin/cos/pow/exp/log` 等 math 在 libc 构建下
  无需内置**。nolibc 构建（静态 server 等）没有 dlsym 兜底，内置表（下述清单）就是
  全部：内存/字符串全家（含 `memchr/strcasecmp/strtok_r/strsep/strspn/strcspn/
  strpbrk/strndup/strerror`）、数值转换（`atoi~strtold/abs~llabs`）、排序随机
  （`qsort/bsearch/rand/srand`）、格式化与文件流（`printf/snprintf/sscanf/fopen/fclose/
  fread/fwrite/fgets/fputs/fgetc/fputc/fseek/ftell/rewind/feof/ferror/fflush/getline/
  fdopen/stdin/stdout/stderr`）、fd 与进程（`open/read/write/close/lseek/access/unlink/
  getcwd/sleep/usleep/getpid/gettid/getenv/sysconf/pipe/pipe2/dup2/fcntl/faccessat/
  readlink/pread/waitpid/raise/prctl`）、时间（`time/clock_gettime/gettimeofday/
  nanosleep`，`struct timespec/timeval` 布局与 bionic/glibc 一致）、目录
  （`opendir/readdir/closedir`，`struct dirent` = 内核 getdents64 布局）、mmap 三件、
  `pthread_create/join/self/detach/exit` **与线程私有数据四件（`pthread_key_create/
  key_delete/getspecific/setspecific`）**、`dlopen/dlsym/dlclose/dlerror`、信号
  （`kill/signal`，sigaction 因参数是框架内部布局未提供）、**跨进程读写
  `process_vm_readv/process_vm_writev`**（`sys/uio.h` 的 `struct iovec`，直连 syscall
  两构建同实现——读自身 `pid=getpid()` 免 ptrace，是脚本取其他线程内存的正路）、
  math 九件（`sqrt/fabs/floor/ceil/round/trunc/fmod/fmin/fmax`）。
  **2026-10-13 扩容（A 档）新增**：
  - **`syscall(number, ...)` + 按架构 syscall 号表**（`<sys/syscall.h>` 的 `__NR_*` 来自
    内嵌 `bits/syscall.h`，与框架自身 syscall 包装同源）——长尾系统调用
    （`memfd_create/getrandom/madvise/tgkill/ioctl/sched_*`…）不用逐个内置；
    nolibc 构建绑框架 `syscall_impl.S`（含 errno 转换），libc 构建绑平台符号。
    注意只绕过用户态 libc 层（对在 libc 符号上装钩的场景有意义），不绕 seccomp/内核策略；
  - **stat 族与 chmod**：`stat/fstat/fstatat/chmod`，`struct stat` 按内核写入口径
    （32 位是 stat64 布局，不是 glibc 旧布局），两种构建绑同一框架实现 → 布局只有一份；
    `lstat` 语义用 `fstatat(AT_FDCWD, path, &st, AT_SYMLINK_NOFOLLOW)`；
  - **socket 族**（`sys/socket.h`/`sys/un.h`/`netinet/in.h`/`arpa/inet.h`）：
    `socket/socketpair/bind/listen/accept/connect/send/recv/sendto/recvfrom/setsockopt`
    + `hton/ntoh 四件/inet_addr/inet_aton`——本地与抽象 unix socket、IPv4 TCP/UDP；
  - **epoll**（`sys/epoll.h`）：`epoll_create1/epoll_ctl/epoll_wait`；
  - **prctl**（`sys/prctl.h`：线程名、`PR_SET_VMA_ANON_NAME`、dumpable）。
  nolibc 专属边界：**printf 家族不支持 `%f/%e/%g`**（内核 vsprintf 移植——遇浮点转换
  输出 `{flt}` 占位并正常消费参数、后续转换不错位，不再静默截断；浮点输出请转整数或
  乘 10^n 用 %d 打）；math 仅上述九件；`vprintf` 没有。**`localtime` 在 nolibc 是空壳桩
  （返回全零 struct tm），未进表**——要人类可读时间用 `clock_gettime` 自己格式化，或
  在 libc 构建里 `AlbDlopen`+`AlbDlsym` 取平台 `localtime_r`；`gmtime/strftime/getauxval`
  同样未提供。
  通用边界（两种构建一样）：调试输出别指望 stdout（多被重定向 /dev/null），用
  `AlbLog`/`__android_log_print`。（历史上 arm32 脚本的 double 值错已在 2026-10-07 修复
  ——tcc float ABI 改回 softfp 对齐 bionic，arm32 脚本可正常用 double。）

- **框架 API 面（表 `albatross_symbols`，全量用 `cmodule_capabilities` 查）**：hook/事务/
  stalker 全族、延迟 hook 族、内置默认 trace、RPC 注册、CModule 自省与内存探测，以及
  **rwbp 内核断点全族 19 个**（2026-10-15 起入表）——`AlbRwbpWatchSupported/Add/Del/Enable/
  Drain/Status/Stop`、v2 `SupportsV2/EnableV2/DrainV2/StatusV2`、`JournalStart/Stop/Status`、
  `Probe/GuardReset/GuardGet/GuardStartSampling/GuardStopSampling`。脚本内**免 root、
  一步 prctl 生效**；模块不在位时 `Supported()=0`、其余返负 errno（先探测再设点）；
  事件通道是**模块级单会话**（Enable 会停掉既有会话），取完事件 `Stop`+`Del` 收尾。
  **分工**：值级监听（只想看值变）用 `AlbatrossWatchMemory`（后端自动：arm64+模块在位
  走 rwbp，否则用户态页保护/解释器）；**取证级**（命中现场 pc/lr/regs、seq 缺口与 dropped、
  v2 落地字节、盲窗 guard/probe、journal 落盘）才用裸 rwbp 族——monitor 抽象里取不到这些；
  同一页不要同时挂 monitor 与裸 rwbp 规则。
- **预置头没声明的函数：不要裸写调用**（`-Werror=implicit-function-declaration` 判编译
  失败，错误信息点名符号）——在脚本里用 `AlbDlopen`+`AlbDlsym` 运行时取地址、函数指针
  自带 typedef（框架自解析 ELF，两种构建都可用；app 自己的 so 是 RTLD_LOCAL 加载的，
  dlsym 兜底看不见，也得走这条路）：
  ```c
  void *h = AlbDlopen(-1, "libm.so", 0);   /* pid=-1 表示本进程, 按 maps 路径子串匹配 */
  double (*m_log2)(double) = (double (*)(double)) AlbDlsym(h, "log2");
  long v = m_log2 ? (long) m_log2(1024.0) : -1;
  ```
- **`AlbDlopen` 是按 `/proc/self/maps` 的路径做子串匹配**：给裸库名（`"libtarget.so"`）
  或 map 里出现的真实路径；给符号链接路径（如 APEX 时代的 `/system/lib64/libc.so`）扫不到，
  返回 NULL。取不到时先 `adb shell cat /proc/<pid>/maps | grep xxx` 确认实际路径
  （反检测/KPM 隐藏开启时，被藏的库在 maps 里查不到属预期——别据此判"库没加载"，
  优先地址直传；判注入成败走 RPC，见「反检测与注入 flags」的「隐藏开启后如何判断注入成功」）。
- **符号必须非 static**：入口、`cmodule_get_symbol`/`cmodule_call` 的目标都要有外部链接
  （文件内 `static` 的取不到——tcc 的符号哈希只收录非 STB_LOCAL 符号，表现为返回 0 /
  "entry symbol not found"）。
- **红线（释放后代码页失效）**：`cmodule_run` 运行后**一定释放**——脚本里装过 hook、
  注册过 RPC、或导出函数之后还要调用的，必须改用 `cmodule_compile` 保活，用
  `cmodule_call` 调用、`cmodule_free` 释放（释放前先卸载脚本装的 hook，或在脚本里定义
  `alb_module_fini` 让框架在真正销毁前自动调用，见上）。
- **代码页形态（反检测）**：编译产物落在独立映射里，编译完成后**可读可执行、不可写**
  （r-x，rodata 只读、data 可写），不再出现 RWX 页。命名跟随注入 flags：反检测/
  `INJECT_MEMFD` 开启时代码页是 `/memfd:jit-zygote-cache (deleted)`（与 ART JIT 缓存
  同形态），默认匿名模式是 `[anon:vdso]`（可被 KPM 按名隐藏）——排查 maps 时别把这
  两种当成可疑注入痕迹；脚本**不能自我修改代码**（自修改/self-modifying 在收紧后必然
  段错误，本来就属未定义行为）。
- **要任意类型签名的参数**：让脚本注册自己的 RPC 方法，Python 侧**不需要写声明**——
  服务端在 `MSG_APIS v2` 里已下发 `"ret+args"` 签名，客户端按签名自动编码参数、
  解码返回值。注册完记得 `flush_api()`（或调用时传 `refresh=True`）：

```c
/* 脚本：注册 alb_script_double(ARG_INT) -> ARG_INT */
static int alb_script_double(int v) { return v * 2; }
long alb_install(const char *arg, char *out, int out_size) {
  static const ArgType args[] = {ARG_INT};
  return AlbatrossRegisterRpcServer(AlbatrossGetRpcServer(),
      (void *) alb_script_double, args, 1, ARG_INT, "alb_script_double", 0);
}
```
```python
from albatross.app_client import AppClient

client = AppClient(port, None, f"{pkg}:{pid}")
h = client.cmodule_compile(SRC).handle      # 保活，别用 cmodule_run
client.cmodule_call(h, "alb_install")      # 脚本把方法注册进 server
client.flush_api()                         # 重新拉方法表，名字才可见
assert client.call_dynamic("alb_script_double", 21) == 42   # 显式动态调用
assert client.alb_script_double(21) == 42                   # 属性访问自动绑定
# 之后停用前：先卸 hook，再 client.cmodule_free(h)
```

- 动态调用只支持**位置参数**（签名不带参数名），个数/类型必须与签名一致，否则在
  发包前抛 `RpcCallException`；`raw=True` 返回原始 payload，`timeout`/`silence`/`hint`
  与普通 RPC 相同。
- **void 返回也可以动态调用**：按签名首字符 `V` 判定，与声明式 void 一致——只发包、
  不等响应，`call_dynamic` 返回 `None`（Java `callDynamic` 返回 `null`）。服务端对
  void 不回帧；旧服务端多回的空响应按孤儿帧丢弃。
- 服务端没下发签名（老服务端/固定 handler 未登记 sign）时，可传
  `signature="ret+args"`（如 `"II"` = int f(int)）；否则请照旧写声明子类：
  ```python
  from albatross.rpc_client import rpc_api

  class ScriptApi(AppClient):
    @rpc_api
    def alb_script_double(self, v: int) -> int: ...
  ```
  声明子类的另一个用途是静态类型检查、以及 `socket.socket` 这类传输层注入参数。

- **Java 侧（插件/agent 进程内）同样不用写接口声明**：`UnixRpcClient.callDynamic(name, args...)`
  按服务端签名调用（`DynamicRpcCodec` 编解码），运行期新注册的方法先 `refreshApis()`：
  ```java
  Object v = client.callDynamic("alb_script_double", 21);       // Integer 42
  client.refreshApis();                                         // 运行期注册后
  Object x = client.callDynamicWithSignature("foo", "II", 1);   // 老服务端/无 sign 时
  ```
  限制与 python 相同：位置参数、非 void 返回；失败抛 `RpcCallException`（`code` 对齐
  服务端 result）。

- `AlbatrossGetRpcServer()` 是 C 侧新增的出口（`albatross.h`）：注入进程里返回
  注入侧 server，其它场景返回 NULL。插件/agent 有自己的 entry `server` 参数，不需要它。

### CModule 自省与调试（脚本崩了怎么归因、接手怎么盘点）

脚本触发的致命信号（SIGSEGV/SIGBUS/SIGILL/SIGFPE/SIGABRT）与死循环现在**默认被框架兜住**
（守卫 + 非合作超时，见下节「写崩了怎么办」）：`cmodule_run/call/call_v` 会返回 `error`
（带信号名/故障地址/PC 符号化/寄存器现场）而不是打死目标 app；脚本自建线程里的崩溃、
以及守卫边界外的场景仍会崩，那时的 PC 落在一段无名 code page（memfd/匿名）——用下面这套
把 PC 对回脚本符号；写脚本前也先查能力清单，别试错。

```python
# 编译/释放台账同时打到 logcat（tag AlbatrossCModule）：
#   compile cmodule#3 handle=0x7f.. src=8f3a1c2e refs=1 cached=1 range=0x7f..+0x3000
#     sym alb_main +0x0 / sym alb_probe +0x40 ...
# 事后 adb logcat -s AlbatrossCModule:I 就能把 tombstone 的 PC 对上符号。
client.cmodule_layout(h)        # 同一份台账（头部+区间+全量符号表）随取随看
client.cmodule_symbolize(pc)    # 地址 → "cmodule#3 alb_probe+0x2c"（不在任何模块内会说明）
client.cmodule_list()           # 进程里存活的所有脚本：句柄/源码哈希/引用数/备注
client.cmodule_source(h)        # 源码回读（别人装的脚本也能读懂）
client.cmodule_symbols(h)       # 导出符号表（"name +0x偏移"，tcc 内部段边界符号已滤）
client.cmodule_capabilities()   # 内置面清单：libc/nolibc + 有没有 dlsym 兜底、入口约定、
                                # 虚拟头、框架 API 名、内置 libc 名（未定义符号报错时的
                                # error 文本里也会附 [hint] 给出两条正确解法）
client.cmodule_annotate(h, "ai: 探目标 app 的 ssl_pinning")   # 多会话互相识别
client.cmodule_audit(h)         # 释放前查引用：mask=0 干净；1=hook 回调、2=延迟钩、4=RPC
                                # （cmodule_free 时也会自动审计，有残留就打 warn 一行）
client.cmodule_cancel(h)        # 合作式取消：脚本里靠 AlbatrossCModuleCheckpoint() 感知
client.cmodule_deadline(h, 30000)   # 软死线（毫秒，<=0 清除，合作式）
client.cmodule_set_timeout(h, 10000)  # 非合作式超时（毫秒，<=0 关）：在之后每次
                                # cmodule_call/call_v 到点强制中断（脚本死循环不再打挂端点）；
                                # cmodule_run 已默认带 30s，常驻模块要防挂才需要显式开
client.cmodule_call_v(h, "alb_probe_v", "0x1234,4096 7", out_size=65536)
#   ← argv 形态入口（多参数/大输出）：
#     long alb_probe_v(const unsigned long *argv, int argc, char *out, int out_size)
#   args 是整数表（逗号/空白分隔，0x/负号可用，≤16 个）；out_size 默认 8KB、上限 256KB。
#   cmodule_run/call/call_v 的结果都带 out_len 与 truncated —— truncated=True 说明
#   out 被写满，改 out_size 放大再调，别再靠"看起来没截断"猜。
```

**脚本侧三件套（长任务/危险地址自检/自家人认自家门）**：

```c
/* 长循环里调；0=继续，1=被 cmodule_cancel 取消，2=超过 cmodule_deadline。合作式：
 * 脚本不调检查点，宿主取消不了它。 */
for (long i = 0; i < ...; i++) {
  if (AlbatrossCModuleCheckpoint() != 0) break;   /* 尽快收尾再返回 */
  ...
}
/* 算出来的地址先验后用（装钩/读写内存前自检，免 ptrace）：可读先走
 * process_vm_readv 逐页认证（快，真机 ~0.3µs），答不上来才退回查
 * /proc/self/maps；可写只能查 maps 的 w 位（没有"只验证不落笔"的写类
 * 系统调用）。跨相邻同权限映射的区间也算通过 */
if (!AlbMemoryReadable((void *) addr, len)) return -1;
if (!AlbMemoryWritable((void *) addr, len)) return -1;
/* 回调/backtrace 里拿到的 PC 归因到脚本符号 */
char line[128];
if (AlbatrossCModuleSymbolize((void *) pc, line, sizeof(line))) AlbLog("t", "%s", line);
```

### 写崩了怎么办：守卫 / 超时 / 隔离试跑 / 上设备前自检

**四条防线，按"写脚本的顺序"用**：

1. **上设备前先编译自检（硬性流程，两道闸门）**：

   **① 离线 lint（不需要设备，最便宜）**——`albatross cmodule lint`（wheel 自带虚拟头）把
   tcc 的**同一套虚拟头**交给 clang 按目标架构做语法/类型检查（隐式声明/指针与整数互转/
   返回类型都判错，诊断质量远好于 tcc）：

   ```bash
   albatross cmodule lint probe.c --arch arm64          # 默认 arm64
   albatross cmodule lint probe.c --arch arm            # 32 位设备按 arm 查(指针宽度不同)
   cat probe.c | albatross cmodule lint -               # stdin 也行(Java 字符串先抽出源码)
   albatross cmodule lint probe.c --json                # AI/脚本消费结构化诊断
   ```

   只查语法/类型；**符号能不能解析**（未定义符号）还是 tcc 链接期的事——下一道闸门兜。

   **② 设备端真编译（抓未解析符号，不注入任何 app）**——`albatross cmodule compile` 让
   **根服务 fork 子进程**拿 tcc 真编译（compile+relocate，不跑 init），编译器被打崩只死
   子进程：

   ```bash
   albatross cmodule compile probe.c -s emulator-5554   # handle>0=通过, 失败打完整 tcc 错误
   cat probe.c | albatross cmodule compile - -s <serial> --json
   ```

   三个语义差异（宁严勿松）：nolibc 根服务**没有 dlsym 兜底**，只靠 dlsym 才能解析的符号
   在这里判"未定义"；注入符号表（Java `Map<String,Long>` 那类）不参与；64 位设备上根服务
   是 arm64，**32 位目标脚本仍要 `--arch arm/i386` lint** 或目标进程内验证。老根服务不认识
   该命令会提示"根服务版本过旧，先部署新 resource/"。内置面清单用 `cmodule_capabilities`
   查；要连注入符号一起验才走目标进程内 `cmodule_compile`（客户端已注入时）。

2. **脚本里用安全带 API**（把"崩"降级成"返回错误"）：

   ```c
   /* 算出来的地址先验后用；或直接改用 AlbMemoryRead/AlbMemoryWrite ——
    * 它们走 process_vm_*，地址非法返回 -1 而不产生信号（实测单次百纳秒级，
    * 适合探针/补丁这类低频访问；hook 热路径仍用裸指针） */
   int v;
   if (AlbMemoryRead((void *) addr, &v, sizeof(v)) != (long) sizeof(v)) return -1;
   /* 入口自检宏：条件不成立把原因(带源码行)写进 out 并 return -1 */
   ALB_CHECK(out, out_size, handle != 0, "dlopen 失败");
   /* 长循环仍建议带合作式检查点（超时兜底是 best-effort，能自己收尾更好） */
   if (AlbatrossCModuleCheckpoint() != 0) break;
   ```

3. **运行期兜底（默认已开）**：`cmodule_run` 带 **30s 非合作式超时**；脚本触发
   SIGSEGV 一类信号时调用返回 `error`，形状：

   ```
   cmodule#3 脚本触发 SIGSEGV: 非法内存访问(空指针/未映射/越界/写只读页) (故障地址 0x0)
     pc=cmodule#3 alb_probe+0x1c
     regs: x0=0x0 x1=0x7f.. x2=0x10 x3=0x0 sp=0x7ff.. lr=0x7f..
     [hint] 地址先验后用 ... 模块已标记 faulted 并从编译缓存剔除, 重新编译即得干净实例。
   ```
   故障后该模块**已从编译缓存剔除**（同源码重编译拿到新实例），台账头部出现
   `faults=1(last=SIGSEGV)`。常驻模块要防死循环：`cmodule_set_timeout(h, ms)` 后再
   `cmodule_call/call_v`。（边界：只有"被调用的那条线程"能被救；脚本自己
   `pthread_create` 的线程崩照旧杀进程。）

4. **危险脚本先"隔离试跑"（确定性兜底）**：`cmodule_run_isolated` 在 **fork 出来的子进程**里
   跑 `init → 入口 → fini`，父进程带超时（默认 30s、上限 60s）收尸：崩溃=父进程不受影响且
   `error` 带现场；死循环=到点 SIGKILL、`timed_out=True`；**副作用不出子进程**（脚本装 hook/
   改内存不会对目标进程生效）。

   ```python
   r = app_client.cmodule_run_isolated(SRC, arg="0x1234", timeout_ms=20000)
   if r.error:                  # 崩溃/超时/编译失败都在这；r.output 保留崩溃前的输出
     print(r.error, r.term_signal, r.timed_out)
   # 试跑通过、且确实要改状态（装 hook/注册 RPC）→ 再走进程内：
   h = app_client.cmodule_compile(SRC).handle
   app_client.cmodule_set_timeout(h, 15000)
   app_client.cmodule_call(h, "alb_install")
   ```

   **选择标准**：查内存/验逻辑/试算 = 隔离；装 hook/注册 RPC/改目标内存/调 Java（`AlbJavaCall`/`AlbJavaHook*`） = `cmodule_compile` +
   `cmodule_call`（或 `cmodule_run`；进程内，有守卫且与 `AlbJavaCall` 联动防跨 ART 栈帧 longjmp）。隔离模式下脚本只应做"读/算"——父进程
   其它线程持有的锁不在子进程里复现，调框架 API 可能等锁到超时（表现为 `timed_out`，重试即可），且 `AlbJavaCall`/`AlbJavaHook*`
   在 fork 子进程内会直接 fail-closed 返回 `ERR_FORKED`（-7 / -11）。

## 注入 vendor 原生守护进程（qcrild/qcrilNrd 等，无 Java VM）

高通平台的 RIL 守护进程（`qcrild` / `qcrilNrd` 等，字段 `u:r:rild:s0`；老平台是 `rild`
进程里加载的 so）是纯 native、不归 zygote 管，**不走 attach/launch 那套**（不需要包名/dex）——
和 system_server 一样按 pid `inject_albatross` 注 `libalbatross_base.so` 进进程、起 unix RPC 服务：

```python
client.patch_selinux()                    # 基础补丁（幂等）
# 目标专属权限动态补——框架不硬编码
client.add_selinux_rule('rild', 'rild', 'process', 'execmem')                  # payload 可执行页
client.add_selinux_rule('domain', 'dalvikcache_data_file', 'dir', 'search')    # 部署 so 的目录遍历
client.add_selinux_rule('domain', 'shell_data_file', 'dir', 'search')
client.add_selinux_rule('adbd', 'domain', 'unix_stream_socket',
                        'connectto,read,write,getattr,getopt')                 # adb forward 连目标 socket
client.inject_albatross(pid)              # pid 按 ps 拿——get_process_pid 对这类进程不适用（见下）
port = device.get_forward_port('localabstract:' + client.get_address(pid))
app = AppClient(port, name=f'qcrilNrd:{pid}')
print(app.ping())                         # 唯一判据：真回一个响应
```

要点：

- **`add_selinux_rule(source, target, klass, perm)`**：向当前策略在线追加 allow 规则，
  立即生效、重启前一直有效；返回成功 ensure 的权限条数（>0，含原本已存在），负值为错误码
  （-1 参数 / -2 读策略 / -4 写回 / -6/-7/-8 名字不存在）。source/target 用已存在的类型或
  属性名（`domain`/`adbd`/`rild`…），target 支持 `"$self"`；perm 逗号分隔（如 `"read,write"`）。
  ⚠ 前置的 `patch_selinux()` 仍要先调（它加的是通用规则并给部署文件打 `albatross_file` 标签）。
- **按症状取舍要加哪些规则**：注入 FAIL 先看 server 日志 `/data/local/tmp/albatross.log`——
  `injector: entry fail code=1 dlerror="...not found"` 多半是部署根目录缺 `dir search`
  （**不是 namespace**：bionic 对 open 的 EPERM 也报 not found，厂商策略还常 dontaudit
  无 avc）；payload 页被拒是目标域缺 `execmem`；注入成功但 forward 一连即断（python
  "Socket closed"）是 adbd 缺对目标域的 `connectto`。
- **`get_process_pid` 对这类进程基本拿不到**：它们的 `comm` 常被改名（qcrilNrd 主线程是
  `main`）、`cmdline` 是绝对路径（不被该接口匹配）——用 `ps -A | grep` 取 pid 直接传。
- Java 面不可用是预期（`load_dex`/Java hook 返回 `DEX_NO_JVM`），native RPC
  （get_modules / cmodule_run / trace_native_function 等）正常；确需 Java 面再 `load_jvm`
  （在 radio 守护进程里建 JVM 属高风险，非必要别做）。
- **装 native hook 要先开 W^X 模式**：这类进程的 minijail seccomp 白名单禁 RWX
  （`mprotect: arg2 in ~PROT_EXEC || arg2 in ~PROT_WRITE`），interceptor 默认的"翻目标页权限"会
  SIGSYS → libminijail 直接 **abort 整个守护进程**（能带崩设备重启）。注入时带 `INJECT_WXORX`
  flag（python 侧 `InjectFlag.WXORX`，例：`client.inject_albatross(pid, InjectFlag.KEEP | InjectFlag.UNIX | InjectFlag.WXORX)`），
  或注入后在进程内先调 `AlbatrossSetWxorxMode(1)`（CModule 脚本里同样可调），再装 hook：
  该模式下代码写走免翻转后端（`/proc/self/mem`，不发 mprotect）、目标入口只写单字补丁。
  ⚠ 开关必须**显式打开**，别指望自动探测（"试一次 mprotect(RWX)"在这些进程里＝立刻 abort）；
  Java hook 不适用（无 VM）。
- 注入态是**进程内**的：qcrild 被 init 重启后注入即丢（launch 自动补注入只覆盖 app uid 进程），
  脚本要感知 pid 变化重注。
- ⚠ **换库验收要先等"全新实例"**：对已注入过的 pid 再调 `inject_albatross` 会返回
  `InjectResult.ALREADY`——**不会重新注入**，进程里跑的还是上次加载的那份库（旧构建）。所以
  升级/修完框架后做验收，必须换一个没注入过的 pid（例如 `kill -9 $(pidof qcrilNrd)` 让 init
  重启出干净实例，再按新 pid 注入）；否则会把"旧库的旧行为"当成"新库没修好"（2026-10-10
  W^X 验收时踩过：两个 pid 都是 ALREADY，装钩照旧 SIGSYS 打死）。
  **插件 dex 同样受零 ClassLoader 装载约束**：同一 loader 内同名类不可重定义，
  改完插件代码必须重启进程（`inject --restart` / `device.restart_and_attach(...)`）；
  `--reload` 仅在 dex 内容未变时可用（卸钩并重新 new 实例，内容变更会返回 `DEX_NEED_RESTART`），见
  `inject-and-rpc.md` 的「改完插件怎么让它生效」。

## agent 只初始化一次（重复 load_dex）

`load_dex` 对一个已经初始化过 agent 的进程会返回 `DEX_ALREADY_LOAD`（21），**不会**热替换
agent：第二次 `loadLibrary` 会走 `getDefaultUnixServer` 换掉 Java RPC 方法表，旧命令索引悬空，
第一条旧 RPC 就能把目标进程打死（system_server 实测 SIGSEGV）。升级 agent lib/dex 请重启目标
进程；CLI/Manager 在 system_server 侧会按实际映射的 lib/dex 判断 stale，必要时先重启
system_server 再加载。

## 无 Java VM 的进程：先加载 JVM（load_jvm）

目标进程是**纯原生进程**（没有 Java VM，`load_dex`/Java hook 都会返回 `DEX_NO_JVM`）时，
先让它在自己进程里把 JVM 建起来，之后 Java 插件/dex/hook 全部可用；已有 VM 的进程调用是
幂等的（返回 `JVM_ALREADY_LOADED`）。

```python
from albatross.inject_client import JvmFlag

# 前提：目标进程已经注入过 albatross（inject_albatross / launch 都行）
res = client.load_jvm(pid,
                      None,                       # libart 路径，None = 设备默认
                      "/data/local/tmp/app-debug.apk",  # JVM classpath（':' 分隔的 dex/apk/jar）
                      "/data/local/tmp/agent",          # -Djava.library.path（System.loadLibrary 用）
                      int(JvmFlag.INTERPRETER_ONLY))    # 见下表
assert res == 20  # JvmLoadResult.JVM_LOAD_SUCCESS；3 = 本来就有 VM

# 之后按常规流程加载 Java 插件/dex：
client.load_plugin(pid, app_agent_dex, agent_lib, albatross_class, agent_class, ...)
```

`JvmFlag`：

| flag | 含义 |
|---|---|
| `INTERPRETER_ONLY` | `-Xint`，只解释执行（确定、不依赖 JIT 初始化，推荐先用它） |
| `VERBOSE` | `-verbose:jni -verbose:gc` |
| `CHECK_JNI` | `-Xcheck:jni`（很慢，排查 JNI 越界用） |
| `DEBUG` | `-Xdebug -XjdwpProvider:internal`（JDWP 端口 12346） |
| `INIT_AGENT` | 顺带注册 `qing/albatross/core/Albatross` 的 native（classpath 里要有该类；等价 Activity 里的 `registerAlbatrossLib`） |

返回码（`JvmLoadResult`）：`20` 成功、`3` 已有 VM、`11` `BOOTCLASSPATH` 为空（进程没有继承
Android 启动环境）、`2` 当前构建不支持（nolibc/静态/非 Android）、其余为 libart 加载/创建失败。

版本支持（2026-10-04 实测，模拟器）：

| Android | 结果 |
|---|---|
| 10 / API 29 | 可用（ART 在 `runtime` APEX + 它的 `libsigchain.so` 是 dummy，框架在 `load_jvm` 里自行 patch） |
| 13 / API 33 | 可用（2026-10-04 修复；此前若该 libart 的可执行段 `p_vaddr != p_offset`，`AlbDlopen` 会静默退化成映像模式导致数据符号解析不到 → 建完 VM 后崩在 `android_init_native`） |
| 14/15（34/35） | 可用（真机 + 模拟器验证过） |
| 32 位 ABI | 未验证（dummy sigchain 的入口 patch 只有 x86_64/aarch64） |

约束与排查：

- 只支持 **Android + 动态链接（libc）构建**；nolibc/静态构建/宿主返回 `JVM_NOT_SUPPORT`；
- 进程必须继承 Android 启动环境（`BOOTCLASSPATH` 非空），否则直接返回 `JVM_NO_BOOTCLASSPATH`；
- userdebug 构建默认开 CheckJNI：对 null 对象的 JNI 调用会 abort（不是静默返回）；
- logcat tag `albatross` 里若出现 `libart has 2 instances`，说明 ART 的 APEX namespace
  没能复用同一份 libart，core native（`System.loadLibrary`/GC）会崩——这是框架已修的坑，
  复发时按这条线索排查（APEX namespace 复用 + sigchain 符号约定）；
- 创建 JVM 后进程的 `/proc/self/maps` 里会出现 ART 的 APEX 库映射，反检测场景注意；
- 建 VM 期间（`load_jvm` 内部）**不要**对 `/apex/**` 做 `access`/`open`/读文件——实测会让
  ART 家族库被加载两份、`Runtime::Init` 直接 abort；
  插件若在 `load_jvm` 前后有自定义的"探测/预热"逻辑，放到 VM 建好之后。

## 反检测与注入 flags（hook 真实 app 时）

实战配置（hook 有反检测的真实 app 时按需组合）：

```python
device.anti_detection = True              # 默认 True；影响 KPM 扩展与注入方式（demo/模拟器可关）
device.update_kill = False                # agent/库更新后不杀根 albatross_server 进程（调试期省事）
device.update_kill_system_server = False  # 关闭版本门控：不为 system_server agent 更新重启 system_server（默认开）
AlbatrossDevice.system_server_restart_policy = 'always'   # 或 env ALBATROSS_SYSTEM_AGENT_RESTART=always

# 注入方式/初始化行为（位标志）
device.add_init_flags(AlbatrossInitFlags.FLAG_NO_COMPILE)        # 不编译：保证 hook/trace 不被 JIT 绕过
device.add_init_flags(AlbatrossInitFlags.FLAG_ANTI_DETECTION)    # 反检测：隐藏痕迹（会关 debug_plugin）
device.add_inject_flags(InjectFlag.MEMFD)                        # agent 走 memfd 注入（不落盘 dex）

AlbatrossDevice.app_init_flags |= AlbatrossInitFlags.FLAG_LOG    # 打开日志（配合 pull_file 拿 app 日志）
```

> **system_server agent 更新默认按版本门控**：客户端先向跑着的 agent 要 `get_version`，与本地
> payload 里 `SystemServerInjectAgent.AGENT_VERSION_TAG`（`albatross-system-agent-v<N>`）比较，
> **只有运行版本 < 部署版本**才重启 system_server（Xiaomi/RedMi 是整机 reboot）。版本相同
> （只是改了注释/日志/内部实现）只推文件不重启，所以改 agent 时若忘了 +1 `AGENT_VERSION_TAG`，
> 新代码不会生效；需要时用
> `ALBATROSS_SYSTEM_AGENT_RESTART=always` 回到"有变化就重启"。想彻底关掉重启：环境变量
> `NOT_UPDATE_SYSTEM_SERVER=1` 或 `device.update_kill_system_server = False`。

> `add_init_flags`/`app_init_flags` 只对 `launch`/`launch_fast`/`attach_with_plugins`（`attach_with_plugin_ids` 走这条）生效；**plain `device.attach()` 的 `init_flags` 默认 `NONE`**，要带这些位就显式传 `init_flags=device.app_init_flags`（或 `| FLAG_...`），否则 `FLAG_LOG`/`FLAG_NO_COMPILE`/`FLAG_ANTI_DETECTION` 会被静默忽略。

| flag | 何时用 |
|---|---|
| `FLAG_NO_COMPILE` | trace/ins-hook 采样不全时（已 AOT 的方法会绕过） |
| `FLAG_ANTI_DETECTION` | 目标 app 有注入检测；注意它会关掉 debug 日志。① **类装载**：app 进程默认零 ClassLoader 装载（agent/插件 dex 的类按拓扑序 `define` 进一个**既有** loader —— 优先 system CL，不是 app 自己的 loader；**不新建 ClassLoader、不改 dexElements**，loader 表与未注入时逐字节一致）。system_server 仍用独立 loader。注意按名探测挡不住（**拿到 `ClassLoader.getSystemClassLoader()`** 的探针 `loadClass("框架类名")` 会命中；app 自己的 PathClassLoader 父是 BootClassLoader，`appLoader.loadClass` 反而不命中），靠随机命名空间兜。**flag 含两层：① 内存 dex 加载；② instrument hook 入口补丁的字节隐藏**（rwbp `PR_RWBP_ADD_MODIFY` 把被改写字节的"读"伺服回原始序言）。**②只在 rwbp KPM 在位时生效**——KPM 不在位时框架 `CodeSlice::check_support()` 探不到，flag 静默退化成只有①（症状：开了反检测，目标读补丁字节照样看得见）。判 KPM 在位：python 侧 `client.support_extend_kpm()` 返回 False 即不在位，或 `truncate <superkey> module list` 列出 `rwbp`；模块的准备见 `native-and-stalker.md` 的「rwbp 内核模块」节 |
| `InjectFlag.MEMFD` | 不希望在设备上留下 agent dex 文件 |
| `FLAG_LOG` / `REDIRECT_LOG` | 需要 app 日志与 Albatross 日志落盘分析 |
| `FLAG_CALL_CHAIN` | 需要调用链信息 |

字节隐藏（上面 ②）的**实测**（豆包 `libmetasec_ml.so+0x1A4140`，自校验读窗内的 instrument
钩；前提是 KPM 确认在位、部署库确实是修复版）：

- **开 flag：过得了**——独立复测里两轮分别存活 60s / 150s（站点命中 19 / 23 次，跨 30+ 个
  校验周期，无死亡）；
- **关 flag（同一份库与参数）：过不了**——装钩后 ~5s 被目标自校验打掉（`pc=0x4000` 自毁
  家族）。

即字节隐藏**确实挡掉了"读补丁字节"这条检测通道**。但两条保留意见：①这是**单目标单点**的
结论，别外推到"开了反检测就无痕"——同一站点在另一台设备的一轮里出现过"开 flag 仍 ~15s
被自毁"（该轮站点处于高频派发状态，归因未定），**长窗口是否也安全没有定论**；②需要长期
观测或目标另有执行/时序侧检测时，仍优先零字节写入手段（rwbp 硬件断点 / gdb hbreak）。
判定"隐藏到底有没有生效"别只看 flag：先按上表确认 KPM 在位，再比装钩后同站点的存活时长。

native hook 的跳板（trampoline）内存页已**地址随机化**（2026-10 起）：批次落在 32 位
区间内的随机位置（保证入口跳转不超过 `movz+movk+br` 三条指令），不再固定在极低地址——
`/proc/maps` 里不会再有"最低几页的固定匿名可执行映射"这种现成检测特征；行为对插件
透明，无需任何配置。

### 线程名与线程生命周期（反检测的一条硬约束）

`FLAG_ANTI_DETECTION` 只管"代码页字节 + 映射 + dex 加载"，**不管线程名**。目标 app 抓线程的成本极低：
Java 层 `Thread.getAllThreads()` / `getAllStackTraces()` 就能看到名字，native 层读
`/proc/self/task/<tid>/comm`。所以：

- **不要给线程起可辨识的名字**（`albatross-*` / `AlbatrossXxx` / `frida` / `xposed` 这类直接自报家门）。
  框架自己的线程要么不设名字（默认 `Thread-N`，和 ART 的命名混在一起），要么早就把 `set_thread_name`
  注释掉了（注入 worker 的 `alb_worker`）——**framework 侧已按这条清理**：内联防护的异步线程不设名字、
  队列排空 60s 后自行退出（下次入队再起，见 `Albatross.setInlinePreventAsync`），stalker 的投递线程
  也不设名字。
- **不要伪装成系统线程名**（`FinalizerWatchdogDaemon` 之类）：同名重复本身就是特征，比匿名更可疑。
- **别留常驻空闲线程**：长期存在的空闲线程（尤其带周期性唤醒的，可以采 `/proc/self/task/*/stat` 的
  上下文切换）是比名字更弱但更持久的信号。插件自己起的线程用完要退出，需要常驻就用超时 + 按需重启。
- 自查：注入后 `adb -s <serial> shell 'cat /proc/<pid>/task/*/comm'` 里不应出现任何带框架/工具字样的名字；
  Java 侧 `Thread.getAllThreads()` 同样对照一遍。

### 隐藏开启后如何判断注入成功（不要看 maps）

`FLAG_ANTI_DETECTION` / `InjectFlag.MEMFD` / 下小节的 KPM 内核级隐藏任一生效时，agent 的
so/dex 路径、`/memfd:albatross` 映射、vdso 匿名段在 `/proc/<pid>/maps`、smaps 与路径
syscall 里**本来就"不存在"**——`cat /proc/<pid>/maps | grep albatross` 查不到是**预期
行为，不是注入失败**。禁止拿 maps 里有没有 albatross 痕迹判断注入成败（必然假阴性；
KPM 隐藏还不可撤销，别指望"关掉隐藏再查"）。

唯一判据是 **RPC 通道建立 + 请求有响应**：

```python
address = device.client.get_address(pid)          # manager 内存实例表，不读 maps，隐藏不影响
port = device.get_forward_port('localabstract:' + address)
client = MyApiClient(port, name=f'{pkg}:{pid}')   # 构造即 connect+MSG_APIS 握手，连不上/无响应直接抛异常
client.ping()                                     # 回声探针；或 client.try_connect()（内部 ping，5s 超时，返回 bool）
client.toast_msg('injected ok')                   # 最硬判据：真调一次便宜的插件 API（MyApiClient 声明的方法）
```

辅助取证（都不读目标进程 maps）：`device.client.is_injected(pid)`（manager 实例表）；
设备侧 logcat tag `Albatross`（注意 `FLAG_ANTI_DETECTION` 会关 debug 日志，能看到的更少）。

### ClassLoader 表是否"干净"（零 loader 装载的判据）

Route A 之后注入**不新增任何 ClassLoader 对象**，所以 loader 表本身就是可观测判据（不需要
frida 去枚举）：

```python
census = client.get_class_loader_census()   # AppApi；每行 tag|class|identityHash|toString
```

三条断言：

1. 没有 `InMemoryDexClassLoader`；
2. 任何 loader 的 `toString()` 里都没有 agent dex 的设备路径（`framework-*.jar` 等）；
3. `agent` 行的 identityHash 与 `app` 行**不同** —— 我们的类不在 app 自己的 loader
   类表里（定义目标是既有 loader，默认 system CL；identityHash 而不是 toString：
   两个不同实例的 PathClassLoader 覆盖同一 apk 时 toString 完全一样）。

插件载入后同样适用（插件类与 agent 同一个 loader）。

### 更强一档：rwbp 内核模块（KPM）级隐藏与内存读写监听

上面这些都是用户态手段；要**无痕 hook / 更好的隐藏**（内核层面藏掉 maps/memfd/dex 痕迹、
smaps 脏页归零、文件重定向、代码已 patch 读回原样）或**内存读写监听**（内核读写断点，
敌对 app 上也安全），需要 **rwbp KPM 内核模块**——模块需自行准备并加载一次（ARM64 + APatch/
KernelPatch/KPatch-Next root；Magisk-only 装不了；**重启后不驻留要重装**；模块不在本仓发布，
准备方式见 `native-and-stalker.md` 的「rwbp 内核模块」节）。

装好后 python 侧的入口（能力详解与限制见 `native-and-stalker.md` 的「rwbp 内核模块」节）：

```python
client = device.client                    # 根服务客户端
client.support_extend_kpm()               # 模块在位则开启框架自身的内核级隐藏（不可撤销）；
                                         # 反检测注入流程（anti_detection，默认开）已自动调它
client.hide_path(path, uid=10000)         # 内核级路径隐藏（按 uid）
client.redirect_path(uid, src, dst)       # 内核级文件重定向（app 读到假内容）
client.rwbp_watch_add(tid, addr, size, 3) # 跨进程内存读写断点（命中带 pc/regs 现场）
```

**目标进程内**的设点不必走这里：CModule 脚本里直接调 `AlbRwbpWatch*` 全族即可（免 RPC、
免 root，同 uid 自监视；用法见上「进程内跑 C 脚本」的「框架 API 面」）——上面的 python 入口
是**跨进程**（需要 root）与设备级隐藏开关用的。

注意：`support_extend_kpm()` 返回 False = 模块未加载（常见于设备重启后），此时 API ≥29
反检测会退回 bind-mount 式隐藏，弱一档；判定模块在位别看 `/data/adb/kpm*` 目录。


注意：这些是**设备级/引擎级**开关（改 `device` 或 `AlbatrossDevice.app_init_flags`），影响之后所有注入；调完顺手还原，避免污染后续用例。

## 探路工作流（推荐顺序）

1. `device.dump_apk(pkg, app_dir)` 拉 APK + `get_package_version_code` 记版本；
2. 注入（attach 或 launch）→ 建 client → `app_client.init()`；
3. 先 `dump_all_threads` / `current_activity` 看现状；
4. `get_modules` + `get_functions` + `dump_native_method` 摸 native 侧面；
5. trace（`trace_return`）看 Java 调用流，或 `hook_method` 试单点；**定时追踪**用
   `set_trace_timeout(ms)`（0 = 不限，不设 = 60s 兜底）+ `set_trace_max_events(n)`，
   进度/停止原因查 `trace_status()`（JSON，见 `java-trace.md` 的定时追踪一节）；
   **单方法级追踪**（只看某个方法的每次调用里干了什么，退出即停）用
   `trace_java_method(cls, method, num_args, args, ...)` + `untrace_java_method(...)` +
   `java_method_trace_status()`（见 `java-trace.md` 的"按方法 trace"一节）；
   **native 函数级追踪**（免写 listener，记录 call/ret/exec + 寄存器并自动落盘）用
   `trace_native_function(lib, symbol, address, timeout_ms, max_events, flags, log_path)`，
   进度/落盘状态查 `native_trace_status()`，文本取 `native_trace_dump(n)` /
   `stop_native_trace()` 手动停（详见 `native-and-stalker.md` 的"内置默认 native trace"）；
6. 定位到目标后：用 `hook_class`/`hook_method` 快速验证可行性 → 需要长期/复杂逻辑时再写成插件（见 plugin-module.md）。
