/* ============================================================================
 * handler_probe.c —— 入口采样探针（CModule，可直接 albatross cmodule compile）
 *
 * 用途: 给**一组函数地址**（典型是 VM 的 opcode handler 表）批量挂 enter 监听，
 *       每次进入只采参数/寄存器，**不翻译函数体、不碰 JIT**。扰动比
 *       FollowFunction 小两个数量级：只改入口一条指令 + 一次回调。
 *
 * 为什么这能替代 trace: VMP 的 handler 形如 `i64 op_x(Vm *vm, arg1, arg2)`，
 * 入口参数就是这条 opcode 的操作数。把分发表整张挂上，得到的就是
 * "opcode + 操作数" 序列 —— 不需要看 handler 内部怎么算。
 *
 * 宿主侧用法（python）:
 *   h = client.cmodule_compile(src).handle
 *   client.cmodule_call(h, "alb_install")
 *   client.flush_api()
 *   client.alb_probe_start("0x7f10001234,0x7f10001280;2000;"
 *                          "/data/data/<pkg>/files/probe.ndjson")
 *   ... 触发目标 ...
 *   n = client.alb_probe_stop()
 *
 * 配置串: "<addr_hex>[,<addr_hex>...];<max_hits_per_addr>;<log_path>"
 *   max_hits 是每个地址的采样上限（默认 2000）—— 命中即停采，避免高频 handler
 *   把日志写爆/把目标拖慢；要长窗口就多跑几轮。
 *
 * 输出 NDJSON:
 *   {"i":序号,"t_ns":ns,"h":地址下标,"addr":"0x..","a0":..,"a1":..,"a2":..,
 *    "sp":..,"lr":"0x.."}
 *   lr 只有 arm64/arm 有意义（x86 返回 0）；它就是"哪个 dispatch 指令调过来的"。
 *
 * 注意:
 *  - 只 hook 成功才计入；`AlbMemoryReadable(addr, 4)` 为 0 的地址会失败，先把
 *    分发表读出来核对（`AlbMemoryRead(table, buf, n*8)`）。
 *  - 不要在回调里做重活（printf/大分配），这里只做 4 个参数读 + 一行缓冲写。
 * ========================================================================== */

#include <albatross.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <fcntl.h>
#include <time.h>

#define PROBE_MAX 64

typedef struct ProbeSlot {
  void *addr;
  long hook_id;
  unsigned long hits;
  unsigned long max_hits;
} ProbeSlot;

static ProbeSlot g_slot[PROBE_MAX];
static int g_slot_count;
static unsigned long g_seq;
static int g_fd = -1;
static char g_out[1 << 16];
static int g_out_len;

static void out_flush(void) {
  if (g_fd < 0 || g_out_len == 0)
    return;
  int off = 0;
  while (off < g_out_len) {
    long n = (long) write(g_fd, g_out + off, (unsigned long) (g_out_len - off));
    if (n <= 0)
      break;
    off += (int) n;
  }
  g_out_len = 0;
}

static void out_put(const char *s, int n) {
  if (g_out_len + n > (int) sizeof(g_out))
    out_flush();
  if (n > (int) sizeof(g_out))
    n = (int) sizeof(g_out);
  memcpy(g_out + g_out_len, s, (unsigned long) n);
  g_out_len += n;
}

static unsigned long now_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (unsigned long) ts.tv_sec * 1000000000UL + (unsigned long) ts.tv_nsec;
}

static void on_enter(InvocationContext *ctx, void *data) {
  ProbeSlot *slot = (ProbeSlot *) data;
  if (slot == 0 || g_fd < 0)
    return;
  if (slot->hits >= slot->max_hits)
    return; /* 命中上限后静默跳过(回调里不卸载 hook, 不安全) */
  slot->hits++;
  unsigned long lr = AlbatrossGetNamedRegValue(ctx, "lr");
  char line[256];
  int n = snprintf(line, sizeof(line),
      "{\"i\":%lu,\"t_ns\":%lu,\"h\":%d,\"addr\":\"0x%lx\","
      "\"a0\":%lu,\"a1\":%lu,\"a2\":%lu,\"sp\":%lu,\"lr\":\"0x%lx\"}\n",
      g_seq++, now_ns(), (int) (slot - g_slot), (unsigned long) slot->addr,
      AlbatrossGetNthArgument(ctx, 0), AlbatrossGetNthArgument(ctx, 1),
      AlbatrossGetNthArgument(ctx, 2), AlbatrossGetSP(ctx), lr);
  out_put(line, n);
  if (g_out_len > (int) sizeof(g_out) - 512)
    out_flush();
}

static const char *parse_hex(const char *p, unsigned long *out) {
  unsigned long v = 0;
  int n = 0;
  if (p[0] == '0' && (p[1] == 'x' || p[1] == 'X'))
    p += 2;
  for (;;) {
    char c = *p;
    int d;
    if (c >= '0' && c <= '9')
      d = c - '0';
    else if (c >= 'a' && c <= 'f')
      d = c - 'a' + 10;
    else if (c >= 'A' && c <= 'F')
      d = c - 'A' + 10;
    else
      break;
    v = (v << 4) | (unsigned long) d;
    p++;
    n++;
  }
  if (n == 0)
    return 0;
  *out = v;
  return p;
}

static const char *parse_dec(const char *p, unsigned long *out) {
  unsigned long v = 0;
  int n = 0;
  while (*p >= '0' && *p <= '9') {
    v = v * 10 + (unsigned long) (*p - '0');
    p++;
    n++;
  }
  if (n == 0)
    return 0;
  *out = v;
  return p;
}

static void probe_reset(void) {
  for (int i = 0; i < g_slot_count; i++) {
    if (g_slot[i].hook_id >= 0)
      AlbatrossUnHookInstrument(g_slot[i].addr, g_slot[i].hook_id);
  }
  memset(g_slot, 0, sizeof(g_slot));
  g_slot_count = 0;
  if (g_fd >= 0) {
    out_flush();
    close(g_fd);
    g_fd = -1;
  }
}

/* RPC: 装钩。返回成功安装数, 负数 = 错误 */
static int alb_probe_start(const char *conf) {
  if (g_slot_count != 0 || conf == 0)
    return -1;
  unsigned long max_hits = 2000;
  const char *p = conf;
  while (*p != '\0' && *p != ';' && g_slot_count < PROBE_MAX) {
    unsigned long addr = 0;
    p = parse_hex(p, &addr);
    if (p == 0 || addr == 0)
      return -2;
    if (AlbMemoryReadable((void *) addr, 4) != 1)
      return -3;
    ProbeSlot *slot = &g_slot[g_slot_count];
    slot->addr = (void *) addr;
    slot->max_hits = max_hits; /* 后续统一覆盖 */
    slot->hook_id = AlbatrossHookInstrument((void *) addr, on_enter, 0, 0, slot,
        INSTRUMENT_NO_GUARD);
    if (slot->hook_id < 0)
      return -4;
    g_slot_count++;
    if (*p == ',') {
      p++;
      continue;
    }
    break;
  }
  if (g_slot_count == 0)
    return -5;
  if (*p != ';')
    return -6;
  p++;
  p = parse_dec(p, &max_hits);
  if (p == 0)
    return -7;
  for (int i = 0; i < g_slot_count; i++)
    g_slot[i].max_hits = max_hits;
  if (*p != ';')
    return -8;
  p++;
  if (*p == '\0')
    return -9;
  g_fd = open(p, O_WRONLY | O_CREAT | O_TRUNC, 0644);
  if (g_fd < 0)
    return -10;
  g_seq = 0;
  return g_slot_count;
}

/* RPC: 卸载全部 + 落盘。返回累计命中数 */
static int alb_probe_stop(void) {
  unsigned long hits = 0;
  for (int i = 0; i < g_slot_count; i++)
    hits += g_slot[i].hits;
  probe_reset();
  return (int) hits;
}

/* RPC: 命中数(低 24 位) / 槽位数(高 8 位) */
static int alb_probe_status(void) {
  unsigned long hits = 0;
  for (int i = 0; i < g_slot_count; i++)
    hits += g_slot[i].hits;
  return (int) (hits & 0xffffff) | (g_slot_count << 24);
}

long alb_install(const char *arg, char *out, int out_size) {
  (void) arg;
  void *server = AlbatrossGetRpcServer();
  if (server == 0) {
    snprintf(out, out_size, "no server");
    return -1;
  }
  static const ArgType start_args[] = {ARG_STR};
  int r1 = AlbatrossRegisterRpcServer(server, (void *) alb_probe_start,
      start_args, 1, ARG_INT, "alb_probe_start", 0);
  int r2 = AlbatrossRegisterRpcServer(server, (void *) alb_probe_stop, 0, 0,
      ARG_INT, "alb_probe_stop", 0);
  int r3 = AlbatrossRegisterRpcServer(server, (void *) alb_probe_status, 0, 0,
      ARG_INT, "alb_probe_status", 0);
  snprintf(out, out_size, "register=%d,%d,%d", r1, r2, r3);
  return r1 == 1 && r2 == 1 && r3 == 1 ? 1 : -2;
}
