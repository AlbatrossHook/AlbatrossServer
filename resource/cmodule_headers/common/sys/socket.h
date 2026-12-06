/* Albatross CModule 内置 sys/socket.h —— socket 族最小集（AF_UNIX/AF_INET
 * 常用面）。nolibc 构建由框架 net.c/socket.cpp 自实现（直连 syscall），
 * libc 构建绑平台实现；两种模式的原型/结构布局一致。
 *
 * 结构体与常量按内核 ABI；socklen_t/sa_family_t 与 bionic/glibc 同宽。 */
#ifndef __ALB_CMODULE_SYS_SOCKET_H
#define __ALB_CMODULE_SYS_SOCKET_H

#include <stddef.h>
#include <sys/types.h>

typedef unsigned int socklen_t;
typedef unsigned short sa_family_t;

struct sockaddr {
  sa_family_t sa_family;
  char sa_data[14];
};

/* 地址族：Android/Linux 上 AF_* = PF_*，取常用面 */
#define AF_UNSPEC 0
#define AF_UNIX 1
#define AF_LOCAL 1
#define AF_INET 2
#define AF_INET6 10

/* 套接字类型 */
#define SOCK_STREAM 1
#define SOCK_DGRAM 2
#define SOCK_RAW 3
#define SOCK_RDM 4
#define SOCK_SEQPACKET 5
#define SOCK_CLOEXEC 02000000
#define SOCK_NONBLOCK 04000

/* setsockopt 层级与常用选项（值各架构一致） */
#define SOL_SOCKET 1
#define SO_REUSEADDR 2
#define SO_TYPE 3
#define SO_ERROR 4
#define SO_DONTROUTE 5
#define SO_BROADCAST 6
#define SO_SNDBUF 7
#define SO_RCVBUF 8
#define SO_KEEPALIVE 9
#define SO_OOBINLINE 10
#define SO_LINGER 13
#define SO_REUSEPORT 15
#define SO_RCVTIMEO 20
#define SO_SNDTIMEO 21

/* send/recv 标志 */
#define MSG_OOB 0x1
#define MSG_PEEK 0x2
#define MSG_DONTWAIT 0x40
#define MSG_NOSIGNAL 0x4000

int socket(int domain, int type, int protocol);
int socketpair(int domain, int type, int protocol, int sv[2]);
int bind(int fd, const struct sockaddr *addr, socklen_t len);
int listen(int fd, int backlog);
int accept(int fd, struct sockaddr *addr, socklen_t *len);
int connect(int fd, const struct sockaddr *addr, socklen_t len);
ssize_t send(int fd, const void *buf, size_t len, int flags);
ssize_t recv(int fd, void *buf, size_t len, int flags);
ssize_t sendto(int fd, const void *buf, size_t len, int flags,
    const struct sockaddr *dst, socklen_t dst_len);
ssize_t recvfrom(int fd, void *buf, size_t len, int flags,
    struct sockaddr *src, socklen_t *src_len);
int setsockopt(int fd, int level, int optname, const void *optval, socklen_t optlen);

#endif /* __ALB_CMODULE_SYS_SOCKET_H */
