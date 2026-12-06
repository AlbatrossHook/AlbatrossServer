/* Albatross CModule 内置 sys/uio.h —— 跨进程读写(Linux 扩展)。
 * process_vm_readv/writev 框架两种构建都提供(直连 syscall), 读写自身进程
 * (pid = getpid()) 免 ptrace, 是脚本跨线程/跨进程取内存的正路。 */
#ifndef __ALB_CMODULE_SYS_UIO_H
#define __ALB_CMODULE_SYS_UIO_H

#include <sys/types.h>

struct iovec {
  void *iov_base;   /* 本地/远端缓冲地址 */
  size_t iov_len;   /* 缓冲长度 */
};

ssize_t process_vm_readv(pid_t pid,
    const struct iovec *local_iov, unsigned long liovcnt,
    const struct iovec *remote_iov, unsigned long riovcnt,
    unsigned long flags);
ssize_t process_vm_writev(pid_t pid,
    const struct iovec *local_iov, unsigned long liovcnt,
    const struct iovec *remote_iov, unsigned long riovcnt,
    unsigned long flags);

#endif /* __ALB_CMODULE_SYS_UIO_H */
