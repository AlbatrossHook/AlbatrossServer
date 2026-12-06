/* Albatross CModule 内置 time.h —— 时间获取最小集。
 * nolibc 构建由框架自实现(clock_gettime/time/gettimeofday/nanosleep 直连
 * syscall); libc 模式经 dlsym 解析。localtime/gmtime/mktime 未提供。 */
#ifndef __ALB_CMODULE_TIME_H
#define __ALB_CMODULE_TIME_H

#include <stddef.h>

#ifndef __ALB_CMODULE_TIME_T
#define __ALB_CMODULE_TIME_T
/* LP64 取 long long(与 bionic/glibc 的 long 同为 8 字节); 32 位必须取 long
 * (4 字节)——内核/bionic 的 32 位 timespec 是 {long,long} 8 字节, 用 long long
 * 会把 struct timespec 撑成 16 字节, tv_nsec 落在 syscall 未写的区域 */
#if defined(__LP64__)
typedef long long time_t;
#else
typedef long time_t;
#endif
#endif

struct timespec {
  time_t tv_sec;
  long tv_nsec;
};

#define CLOCKS_PER_SEC 1000000

#define CLOCK_REALTIME 0
#define CLOCK_MONOTONIC 1
#define CLOCK_PROCESS_CPUTIME_ID 2
#define CLOCK_THREAD_CPUTIME_ID 3
#define CLOCK_MONOTONIC_RAW 4
#define CLOCK_REALTIME_COARSE 5
#define CLOCK_MONOTONIC_COARSE 6
#define CLOCK_BOOTTIME 7

time_t time(time_t *tloc);
int clock_gettime(int clock_id, struct timespec *tp);
int nanosleep(const struct timespec *req, struct timespec *rem);

#endif /* __ALB_CMODULE_TIME_H */
