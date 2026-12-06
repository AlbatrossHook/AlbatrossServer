/* Albatross CModule 内置 sys/epoll.h —— epoll 最小集。
 *
 * struct epoll_event 的 packed 属性按内核/bionic 约定：只有 x86_64 需要
 * （内核 EPOLL_PACKED 仅对 __x86_64__ 生效），其它架构 u64 自然对齐到 8。
 * 布局错了 epoll_wait 会读到错位的 data。 */
#ifndef __ALB_CMODULE_SYS_EPOLL_H
#define __ALB_CMODULE_SYS_EPOLL_H

#include <stdint.h>

typedef union epoll_data {
  void *ptr;
  int fd;
  uint32_t u32;
  uint64_t u64;
} epoll_data_t;

struct epoll_event {
  uint32_t events;
  epoll_data_t data;
}
#if defined(__x86_64__)
__attribute__((__packed__))
#endif
;

#define EPOLLIN 0x001
#define EPOLLPRI 0x002
#define EPOLLOUT 0x004
#define EPOLLERR 0x008
#define EPOLLHUP 0x010
#define EPOLLNVAL 0x020
#define EPOLLRDNORM 0x040
#define EPOLLRDBAND 0x080
#define EPOLLWRNORM 0x100
#define EPOLLWRBAND 0x200
#define EPOLLMSG 0x400
#define EPOLLRDHUP 0x2000
#define EPOLLEXCLUSIVE (1U << 28)
#define EPOLLWAKEUP (1U << 29)
#define EPOLLONESHOT (1U << 30)
#define EPOLLET (1U << 31)

#define EPOLL_CTL_ADD 1
#define EPOLL_CTL_DEL 2
#define EPOLL_CTL_MOD 3

#define EPOLL_CLOEXEC 02000000

int epoll_create1(int flags);
int epoll_create(int size);
int epoll_ctl(int epfd, int op, int fd, struct epoll_event *event);
int epoll_wait(int epfd, struct epoll_event *events, int maxevents, int timeout);

#endif /* __ALB_CMODULE_SYS_EPOLL_H */
