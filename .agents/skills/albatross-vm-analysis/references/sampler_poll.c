/* ============================================================================
 * sampler_poll.c —— 零补丁轮询采样器（CModule，可直接 albatross cmodule compile）
 *
 * 用途: 观测一块或多块内存**随时间的变化**，不打任何补丁、不装 hook、不需要 KPM。
 * 适用: 热页取证（rwbp 在热页上几乎全盲）、目标有代码完整性自检（一 patch 就不
 *       干活）、没有 KPM 的设备/模拟器。
 *
 * 宿主侧用法（python，根服务已在跑）:
 *   h = client.cmodule_compile(open("sampler_poll.c").read()).handle
 *   r = client.cmodule_call(h, "alb_install")
 *   client.flush_api()                       # 之后 alb_sampler_* 才可见
 *   client.alb_sampler_start("0x7f12345000:4096,0x7f1234a000:64;"
 *                            "2000;/data/data/<pkg>/files/sample.ndjson")
 *   ... 触发目标（一次真实的编码/上报）...
 *   n = client.alb_sampler_stop()            # 返回累计"有变化"的 tick 数
 *
 * 配置串: "<addr_hex>:<size>[,<addr_hex>:<size>...];<interval_us>;<log_path>"
 *   interval_us 建议 500~2000（1kHz 量级）；目标写入是突发的，再快也要靠运气，
 *   缩短采样间隔不如多跑几轮 + 每次先归档。
 *
 * 输出 NDJSON（每行一个对象）:
 *   {"i":序号,"t_ns":单调时钟ns,"w":窗口下标,"off":偏移,"sz":变化字节数,
 *    "torn":0|1,"old":"变化前hex","v":"变化后hex"}
 *   torn=1 = 两次读不一致（目标正在写），这一条是可能撕裂的快照。
 *
 * 为什么不用 AlbMemoryRead: 它每次都是一次 process_vm_readv（arm64 实测
 * 64B≈3.0µs、4KB≈19µs），1kHz 采样就吃满；这里用 AlbMemoryWindow：Validate
 * 每个 tick 一次系统调用（逐页可读性认证），Read 是裸 memcpy（4KB≈0.6µs）。
 *
 * 安全口径: Validate 只能把"区间已失效"的风险压到大概率安全，**不能消除
 * TOCTOU** —— Validate 返回 1 之后、Read 的裸 memcpy 落地之前目标仍可能被
 * munmap/mprotect，裸读直接 SIGSEGV 把进程带走；"每次 Read 前都 Validate"
 * 堵不住同一个窗口（Validate 本身也是先于 Read 完成的）。所以本模板只应对
 * **自己保证不会被 unmap** 的区间（观测期间不会 dlclose 的模块代码/静态
 * 数据）；会消失的区间（随时 free/munmap 的堆、文件映射）改用 AlbMemoryRead
 * （地址非法返回 -1 而不是崩）。
 * ========================================================================== */

#include <albatross.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <fcntl.h>
#include <pthread.h>
#include <time.h>

#define SAMPLER_MAX_WINDOWS 8
#define SAMPLER_MAX_RANGES 8
#define SAMPLER_MAX_DUMP 128

typedef struct SampleWindow {
  AlbMemoryWindow *win;
  unsigned long size;
  unsigned char *cur;
  unsigned char *prev;
  unsigned char *tmp;
} SampleWindow;

static SampleWindow g_win[SAMPLER_MAX_WINDOWS];
static int g_win_count;
static int g_interval_us = 1000;
static volatile int g_run;
static pthread_t g_thread;
static int g_thread_started;
static unsigned long g_line_seq;
static unsigned long g_change_lines;
static unsigned long g_torn_lines;
static unsigned long g_invalid_lines;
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

static void out_str(const char *s) {
  out_put(s, (int) strlen(s));
}

static void out_hex(const unsigned char *p, int n) {
  static const char kHex[] = "0123456789abcdef";
  char buf[SAMPLER_MAX_DUMP * 2];
  if (n > SAMPLER_MAX_DUMP)
    n = SAMPLER_MAX_DUMP;
  for (int i = 0; i < n; i++) {
    buf[i * 2] = kHex[p[i] >> 4];
    buf[i * 2 + 1] = kHex[p[i] & 0xf];
  }
  out_put(buf, n * 2);
}

static unsigned long now_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (unsigned long) ts.tv_sec * 1000000000UL + (unsigned long) ts.tv_nsec;
}

/* 极简解析: 0x 开头按 16 进制, 否则 10 进制; 返回结束位置 */
static const char *parse_num(const char *p, unsigned long *out) {
  unsigned long v = 0;
  int base = 10;
  if (p[0] == '0' && (p[1] == 'x' || p[1] == 'X')) {
    base = 16;
    p += 2;
  }
  int n = 0;
  for (;;) {
    char c = *p;
    int d;
    if (c >= '0' && c <= '9')
      d = c - '0';
    else if (base == 16 && c >= 'a' && c <= 'f')
      d = c - 'a' + 10;
    else if (base == 16 && c >= 'A' && c <= 'F')
      d = c - 'A' + 10;
    else
      break;
    v = v * (unsigned long) base + (unsigned long) d;
    p++;
    n++;
  }
  if (n == 0)
    return 0;
  *out = v;
  return p;
}

static void sampler_reset(void) {
  for (int i = 0; i < g_win_count; i++) {
    if (g_win[i].win)
      AlbMemoryWindowClose(g_win[i].win);
    free(g_win[i].cur);
    free(g_win[i].prev);
    free(g_win[i].tmp);
  }
  memset(g_win, 0, sizeof(g_win));
  g_win_count = 0;
  if (g_fd >= 0) {
    close(g_fd);
    g_fd = -1;
  }
}

static void *sampler_thread(void *arg) {
  (void) arg;
  while (g_run) {
    for (int w = 0; w < g_win_count && g_run; w++) {
      SampleWindow *s = &g_win[w];
      /* Validate ≈一次系统调用：失效后下面的 Read 安全返回 -1。它只能把
       * "已 unmap 还去读"压到大概率不发生，不能消除 TOCTOU（返回 1 之后
       * memcpy 之前仍可能 munmap ⇒ 裸读 SIGSEGV）—— 所以调用方必须只对
       * 自己保证不会被 unmap 的区间开窗口（见文件头安全口径）。 */
      if (!AlbMemoryWindowValidate(s->win)) {
        g_invalid_lines++;
        continue;
      }
      /* 读两遍: 目标正在写时两次不一致, 标记 torn 而不是当成"变化" */
      long a = AlbMemoryWindowRead(s->win, 0, s->cur, s->size);
      long b = AlbMemoryWindowRead(s->win, 0, s->tmp, s->size);
      if (a != (long) s->size || b != (long) s->size)
        continue;
      int torn = memcmp(s->cur, s->tmp, s->size) != 0;
      if (memcmp(s->cur, s->prev, s->size) == 0)
        continue; /* 与上一轮相同 */
      /* 找连续变化段, 每行最多 SAMPLER_MAX_RANGES 段 */
      int ranges = 0;
      for (unsigned long i = 0; i < s->size && ranges < SAMPLER_MAX_RANGES;) {
        if (s->cur[i] == s->prev[i]) {
          i++;
          continue;
        }
        unsigned long start = i;
        while (i < s->size && s->cur[i] != s->prev[i] && i - start < SAMPLER_MAX_DUMP)
          i++;
        char head[160];
        int hl = snprintf(head, sizeof(head),
            "{\"i\":%lu,\"t_ns\":%lu,\"w\":%d,\"off\":%lu,\"sz\":%lu,\"torn\":%d,\"old\":\"",
            g_line_seq++, now_ns(), w, start, i - start, torn);
        out_put(head, hl);
        out_hex(s->prev + start, (int) (i - start));
        out_str("\",\"v\":\"");
        out_hex(s->cur + start, (int) (i - start));
        out_str("\"}\n");
        ranges++;
      }
      if (ranges != 0) {
        g_change_lines++;
        if (torn)
          g_torn_lines++;
        memcpy(s->prev, s->cur, s->size);
        out_flush(); /* 每个 tick 至多一次 write, 便于"拿到就走" */
      }
    }
    if (g_interval_us > 0) {
      struct timespec req;
      req.tv_sec = g_interval_us / 1000000;
      req.tv_nsec = (long) (g_interval_us % 1000000) * 1000L;
      nanosleep(&req, 0);
    }
  }
  out_flush();
  return 0;
}

/* RPC: 启动采样。返回窗口数(>0)或负数错误 */
static int alb_sampler_start(const char *conf) {
  if (g_run)
    return -100;
  g_line_seq = 0;
  g_change_lines = 0;
  g_torn_lines = 0;
  g_invalid_lines = 0;
  if (conf == 0)
    return -1;
  const char *p = conf;
  /* 第一段: 窗口列表 */
  while (*p != '\0' && *p != ';') {
    unsigned long addr = 0, size = 0;
    p = parse_num(p, &addr);
    if (p == 0 || *p != ':')
      return -2;
    p++;
    p = parse_num(p, &size);
    if (p == 0 || size == 0 || size > (1UL << 20))
      return -3;
    if (g_win_count >= SAMPLER_MAX_WINDOWS)
      return -4;
    SampleWindow *s = &g_win[g_win_count];
    s->win = AlbMemoryWindowOpen((void *) addr, size);
    if (s->win == 0)
      return -5; /* 区间不可读: 地址错/没映射/权限不对 */
    s->size = size;
    s->cur = (unsigned char *) malloc(size);
    s->prev = (unsigned char *) malloc(size);
    s->tmp = (unsigned char *) malloc(size);
    if (!s->cur || !s->prev || !s->tmp)
      return -6;
    memcpy(s->prev, (void *) addr, size); /* 首次快照 */
    g_win_count++;
    if (*p == ',') {
      p++;
      continue;
    }
    break;
  }
  if (g_win_count == 0)
    return -7;
  if (*p != ';')
    return -8;
  p++;
  unsigned long interval = 0;
  p = parse_num(p, &interval);
  if (p == 0 || interval > 1000000UL)
    return -9;
  g_interval_us = (int) interval;
  if (*p != ';')
    return -10;
  p++;
  if (*p == '\0')
    return -11;
  g_fd = open(p, O_WRONLY | O_CREAT | O_TRUNC, 0644);
  if (g_fd < 0)
    return -12;
  g_run = 1;
  if (pthread_create(&g_thread, 0, sampler_thread, 0) != 0) {
    g_run = 0;
    return -13;
  }
  g_thread_started = 1;
  return g_win_count;
}

/* RPC: 停止采样, 返回累计"有变化"的 tick 数(一个 tick 可能写多行: 每个
 * 连续变化段一行, 上限 SAMPLER_MAX_RANGES) */
static int alb_sampler_stop(void) {
  if (!g_run && !g_thread_started) {
    sampler_reset();
    return (int) g_change_lines;
  }
  g_run = 0;
  if (g_thread_started) {
    pthread_join(g_thread, 0);
    g_thread_started = 0;
  }
  out_flush();
  sampler_reset();
  return (int) g_change_lines;
}

/* RPC: 状态 = 变化 tick 数(低 16 位) / torn / 失效 tick */
static int alb_sampler_status(void) {
  return (int) (g_change_lines & 0xffff) | ((int) (g_torn_lines & 0xff) << 16) |
         ((int) (g_invalid_lines & 0xff) << 24);
}

long alb_install(const char *arg, char *out, int out_size) {
  (void) arg;
  void *server = AlbatrossGetRpcServer();
  if (server == 0) {
    snprintf(out, out_size, "no server");
    return -1;
  }
  static const ArgType start_args[] = {ARG_STR};
  int r1 = AlbatrossRegisterRpcServer(server, (void *) alb_sampler_start,
      start_args, 1, ARG_INT, "alb_sampler_start", 0);
  int r2 = AlbatrossRegisterRpcServer(server, (void *) alb_sampler_stop, 0, 0,
      ARG_INT, "alb_sampler_stop", 0);
  int r3 = AlbatrossRegisterRpcServer(server, (void *) alb_sampler_status, 0, 0,
      ARG_INT, "alb_sampler_status", 0);
  snprintf(out, out_size, "register=%d,%d,%d", r1, r2, r3);
  return r1 == 1 && r2 == 1 && r3 == 1 ? 1 : -2;
}
