/* Albatross CModule 内置 sys/time.h —— gettimeofday 最小集。 */
#ifndef __ALB_CMODULE_SYS_TIME_H
#define __ALB_CMODULE_SYS_TIME_H

struct timeval {
  long tv_sec;   /* 32 位上为 long(4 字节), 与内核 timeval 一致 */
  long tv_usec;
};

struct timezone {
  int tz_minuteswest;
  int tz_dsttime;
};

int gettimeofday(struct timeval *tv, void *tz);

#endif /* __ALB_CMODULE_SYS_TIME_H */
