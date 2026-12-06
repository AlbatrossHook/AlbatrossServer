/* ============================================================================
 * syscall_payload.c —— syscall 载荷捕获（CModule，可直接 albatross cmodule compile）
 *
 * 用途: 把进程**发出去的字节**带现场落盘：hook `write/writev/sendto/sendmsg`
 *       的 syscall 站点，在进入内核前把缓冲区内容抄下来。用于回答
 *       "这个加密记录最终是从哪条路径、哪个 fd、什么内容发出去的"。
 *
 * 为什么需要它: 当数据不是以"用户态 store"落到你盯的页上（vmsplice/splice/
 * io_uring 的内核拷贝、page cache 共享等），rwbp 的写监听会零命中；但**发起
 * 发送的那条 syscall 一定在用户态可见**，缓冲区指针也一定可读。
 *
 * 宿主侧用法（python）:
 *   h = client.cmodule_compile(src).handle
 *   client.cmodule_call(h, "alb_install")
 *   client.flush_api()
 *   n = client.alb_sysw_start("4096;200;/data/data/<pkg>/files/send.ndjson")
 *   ... 触发一次上报 ...
 *   m = client.alb_sysw_stop()
 *
 * 配置串: "<max_bytes>;<max_events>;<log_path>"
 *   max_bytes  每条记录最多抄多少字节（默认 4096，上限 16384）
 *   max_events 总事件上限（默认 200）—— 达到后回调静默跳过
 *
 * 输出 NDJSON:
 *   {"i":序号,"t_ns":ns,"nr":系统调用号,"fd":..,"len":声明长度,"n":实际抄到,
 *    "trunc":0|1,"seg":段号,"v":"hex"}
 *   writev/sendmsg 的每一段单独一行, seg 从 0 开始。
 *
 * 注意:
 *  - 只 hook 静态能确定 syscall 号的站点（ALB_SYSCALL_SCAN_KNOWN_ONLY）；
 *    io_uring 的写入没有 per-write syscall（只有 io_uring_enter），抓不到 ——
 *    那种情况用轮询采样器(sampler_poll.c)看缓冲区。
 *  - **不覆盖 sendmsg**: CModule 虚拟头没有 `struct msghdr`, 而它的布局随指针
 *    宽度变化。需要时把 msghdr 的 name/namelen/iov/iovlen 按偏移手写展开(64 位:
 *    0/8/16/24; 32 位: 0/4/8/12), 或直接用 sampler_poll.c。
 *  - `send()` 不是独立系统调用(libc 走 sendto), 所以 sendto 分支能覆盖它。
 * ========================================================================== */

#include <albatross.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <fcntl.h>
#include <time.h>
#include <sys/uio.h>

static int g_fd = -1;
static unsigned long g_max_bytes = 4096;
static unsigned long g_max_events = 200;
static unsigned long g_events;
static unsigned long g_seq;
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

static void out_str(const char *s) {
  out_put(s, (int) strlen(s));
}

static void out_hex(const unsigned char *p, int n) {
  static const char kHex[] = "0123456789abcdef";
  char buf[1024];
  int off = 0;
  while (off < n) {
    int chunk = n - off > 512 ? 512 : n - off;
    for (int i = 0; i < chunk; i++) {
      buf[i * 2] = kHex[p[off + i] >> 4];
      buf[i * 2 + 1] = kHex[p[off + i] & 0xf];
    }
    out_put(buf, chunk * 2);
    off += chunk;
  }
}

static unsigned long now_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (unsigned long) ts.tv_sec * 1000000000UL + (unsigned long) ts.tv_nsec;
}

/* 抄一段用户缓冲区: 用 AlbMemoryRead 而不是裸指针 —— 长度来自目标, 可能跨界 */
static void dump_segment(unsigned long nr, long fd, const void *buf, long len,
                         int seg) {
  if (buf == 0 || len <= 0)
    return;
  unsigned long want = (unsigned long) len;
  int trunc = 0;
  if (want > g_max_bytes) {
    want = g_max_bytes;
    trunc = 1;
  }
  unsigned char tmp[16384];
  if (want > sizeof(tmp)) {
    want = sizeof(tmp);
    trunc = 1;
  }
  long got = AlbMemoryRead((void *) buf, tmp, want);
  if (got <= 0)
    return;
  char head[192];
  int hl = snprintf(head, sizeof(head),
      "{\"i\":%lu,\"t_ns\":%lu,\"nr\":%lu,\"fd\":%ld,\"len\":%ld,\"n\":%ld,"
      "\"trunc\":%d,\"seg\":%d,\"v\":\"",
      g_seq++, now_ns(), nr, fd, len, got, trunc, seg);
  out_put(head, hl);
  out_hex(tmp, (int) got);
  out_str("\"}\n");
}

static void on_syscall(AlbSyscallContext *ctx, void *data) {
  (void) data;
  if (g_fd < 0 || g_events >= g_max_events)
    return;
  unsigned long nr = AlbSyscallContextGetNumber(ctx);
  unsigned long a0 = AlbSyscallContextGetArgument(ctx, 0);
  unsigned long a1 = AlbSyscallContextGetArgument(ctx, 1);
  unsigned long a2 = AlbSyscallContextGetArgument(ctx, 2);
  g_events++;

  if (nr == __NR_write || nr == __NR_sendto) {
    /* write(fd, buf, len) / sendto(fd, buf, len, flags, addr, addrlen) */
    dump_segment(nr, (long) a0, (void *) a1, (long) a2, 0);
  } else if (nr == __NR_writev) {
    /* writev(fd, iov, iovcnt) */
    struct iovec iov;
    for (unsigned long i = 0; i < a2 && i < 16; i++) {
      if (AlbMemoryRead((void *) (a1 + i * sizeof(iov)), &iov, sizeof(iov)) !=
          (long) sizeof(iov))
        break;
      dump_segment(nr, (long) a0, iov.iov_base, (long) iov.iov_len, (int) i);
    }
  }
  if (g_out_len > (int) sizeof(g_out) - 1024)
    out_flush();
}

/* 扫描回调: 只给静态可确定号、且是我们关心的那几个 syscall 装钩 */
static int decide(const AlbSyscallSite *site, void *user_data) {
  (void) user_data;
  if (site == 0 || !site->resolved)
    return ALB_SYSCALL_SCAN_CONTINUE;
  long nr = site->number;
  if (nr == __NR_write || nr == __NR_writev || nr == __NR_sendto)
    return ALB_SYSCALL_SCAN_HOOK;
  return ALB_SYSCALL_SCAN_CONTINUE;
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

/* RPC: 装钩。返回成功安装的站点数, 负数 = 错误 */
static int alb_sysw_start(const char *conf) {
  if (g_fd >= 0 || conf == 0)
    return -1;
  const char *p = parse_dec(conf, &g_max_bytes);
  if (p == 0 || g_max_bytes == 0)
    return -2;
  if (g_max_bytes > 16384)
    g_max_bytes = 16384;
  if (*p != ';')
    return -3;
  p = parse_dec(p + 1, &g_max_events);
  if (p == 0 || g_max_events == 0)
    return -4;
  if (*p != ';')
    return -5;
  p++;
  if (*p == '\0')
    return -6;
  g_fd = open(p, O_WRONLY | O_CREAT | O_TRUNC, 0644);
  if (g_fd < 0)
    return -7;
  g_seq = 0;
  g_events = 0;

  AlbSyscallHookScanOptions opts;
  memset(&opts, 0, sizeof(opts));
  opts.struct_size = (unsigned int) sizeof(opts);
  opts.module_filter = 0; /* 全模块 */
  opts.scan_flags = ALB_SYSCALL_SCAN_KNOWN_ONLY;
  opts.decide = decide;
  opts.decide_user_data = 0;
  opts.on_enter = on_syscall;
  opts.on_leave = 0;
  opts.hook_user_data = 0;
  opts.hook_flags = 0;
  opts.out_hook_ids = 0;
  long installed = AlbSyscallHookScan(&opts);
  if (installed <= 0) {
    out_flush();
    close(g_fd);
    g_fd = -1;
    return installed < 0 ? (int) installed : -8;
  }
  return (int) installed;
}

/* RPC: 卸钩 + 落盘。返回发出的事件的 syscall 数 */
static int alb_sysw_stop(void) {
  AlbSyscallUnhookAll();
  out_flush();
  if (g_fd >= 0) {
    close(g_fd);
    g_fd = -1;
  }
  return (int) g_events;
}

long alb_install(const char *arg, char *out, int out_size) {
  (void) arg;
  void *server = AlbatrossGetRpcServer();
  if (server == 0) {
    snprintf(out, out_size, "no server");
    return -1;
  }
  static const ArgType start_args[] = {ARG_STR};
  int r1 = AlbatrossRegisterRpcServer(server, (void *) alb_sysw_start,
      start_args, 1, ARG_INT, "alb_sysw_start", 0);
  int r2 = AlbatrossRegisterRpcServer(server, (void *) alb_sysw_stop, 0, 0,
      ARG_INT, "alb_sysw_stop", 0);
  snprintf(out, out_size, "register=%d,%d", r1, r2);
  return r1 == 1 && r2 == 1 ? 1 : -2;
}
