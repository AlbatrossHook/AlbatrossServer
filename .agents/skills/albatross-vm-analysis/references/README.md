# VM 分析配方模板（可直接 `albatross cmodule compile`）

三个自包含的 CModule 源文件，每个都自带 RPC 注册（`alb_install`）。它们补的是**能力组合**
而不是新机制 —— 只有 `sampler_poll.c` 用到较新引入的 `AlbMemoryWindow`。

| 文件 | 解决什么 | 何时用 |
|---|---|---|
| `sampler_poll.c` | **零补丁**轮询采样 + 变化检测（NDJSON） | 热页取证（rwbp 在热页上几乎全盲）、目标有代码完整性自检（一 patch 就不干活）、没有 KPM 的设备 |
| `handler_probe.c` | 按地址批量挂**入口采样**，得到 opcode+操作数序列 | 知道分发表/handler 地址，想拿"执行了哪些 opcode、参数是什么"，但**不能承受 trace 的开销** |
| `syscall_payload.c` | 捕获 `write/writev/sendto` 发出去的字节（带 fd/长度/段号） | 数据不是以用户态 store 落到你盯的页上（内核拷贝/page cache/管道），但发送 syscall 一定可见 |

## 先决条件

- 设备上有运行中的 albatross 根服务（`albatross doctor` 能连上）。
- `sampler_poll.c` 用到 `AlbMemoryWindow`（较新的 API）。**设备上运行的核心包还是旧库时，
  它会在编译期报 `';' expected (got 'AlbMemoryWindow')`** —— 刷新 `resource/` 并重新部署
  （见 README §3.2），或临时把 `AlbMemoryWindow*` 换成 `AlbMemoryRead`（慢 300×，只适合低频）。
- 另外两个模板只用既有 API（`AlbatrossHookInstrument` / `AlbSyscallHook*` / `AlbMemoryRead`），
  旧库也能编译通过。

## 宿主侧统一套路（python）

```python
src = open("sampler_poll.c").read()
h = client.cmodule_compile(src).handle        # 编译并常驻
client.cmodule_call(h, "alb_install")          # 注册 RPC（参数是 CModule 入口约定）
client.flush_api()                             # 不 flush 看不到 alb_sampler_*
print(client.alb_sampler_start("0x7f...:4096;2000;/data/data/<pkg>/files/s.ndjson"))
... 触发目标一次真实动作 ...
print(client.alb_sampler_stop())
```

CLI 也能编译自检（不进 app，只验证 tcc 能不能编）：

```bash
albatross cmodule compile sampler_poll.c -s <serial>
```

离线第一道闸门（不碰设备）：`albatross cmodule lint --arch arm64 sampler_poll.c`。

## 输出统一是 NDJSON

一行一个对象，字段名和 `AlbStalkerTrace*` 的 NDJSON 对齐（`t_ns` / 时间序 / hex 载荷），
可以直接和 trace 会话的输出放一起看：

```bash
python3 - <<'EOF'
import json
for line in open("s.ndjson"):
    o = json.loads(line)
    print(o.get("t_ns"), o.get("off"), o.get("v", "")[:32])
EOF
```

## 坑（都是踩过的）

- **采样器一定要用 `AlbMemoryWindow`**：`AlbMemoryRead` 每次一次 `process_vm_readv`
  （arm64 实测 64B≈3.0µs、4KB≈19µs），1kHz 采样就吃满 CPU；窗口的 Read 是裸 memcpy（4KB≈0.6µs）。
- **每个 tick 先 `Validate`**：目标把区间 munmap 掉之后，裸读会把进程带走；`Validate` 失败后
  `Read` 会安全返回 -1。Validate 与 Read 之间的竞态仍在（微秒级窗口）。
- **一致性**：目标在写时单次读可能撕裂。模板读两遍比对并打 `torn`；要严格一致就连续读到两次相同为止。
- **入口探针要在回调里克制**：只读参数/寄存器 + 写缓冲，不要 printf、不要大分配。
- **syscall 载荷不覆盖 `sendmsg`**（虚拟头没有 `struct msghdr`，布局随指针宽度变）和 **io_uring**
  （没有 per-write syscall）；这两种用 `sampler_poll.c` 看缓冲区。
- **配置串里的地址必须是可读的**：`AlbMemoryWindowOpen` / `AlbMemoryReadable` 失败会直接返回负数错误码，
  先 `AlbMemoryRead` 把分发表读出来核对再填。
