/* Albatross CModule 内置 fcntl.h —— open() 常用标志(Linux 通用值,
 * 各架构一致)。 */
#ifndef __ALB_CMODULE_FCNTL_H
#define __ALB_CMODULE_FCNTL_H

#include <stddef.h>

#ifndef __ALB_CMODULE_MODE_T
#define __ALB_CMODULE_MODE_T
typedef unsigned int mode_t;
#endif

#define O_RDONLY 0
#define O_WRONLY 1
#define O_RDWR 2
#define O_ACCMODE 3

#define O_CREAT 0100
#define O_EXCL 0200
#define O_NOCTTY 0400
#define O_TRUNC 01000
#define O_APPEND 02000
#define O_NONBLOCK 04000
#define O_DIRECTORY 040000
#define O_NOFOLLOW 0400000
#define O_CLOEXEC 02000000

/* fcntl 命令与 fd 标志(Linux 通用值) */
#define F_DUPFD 0
#define F_GETFD 1
#define F_SETFD 2
#define F_GETFL 3
#define F_SETFL 4
#define F_DUPFD_CLOEXEC 1030
#define FD_CLOEXEC 1

/* 路径解析标志(faccessat/fstatat 等使用) */
#define AT_FDCWD (-100)
#define AT_SYMLINK_NOFOLLOW 0x100
#define AT_REMOVEDIR 0x200
#define AT_SYMLINK_FOLLOW 0x400
#define AT_EMPTY_PATH 0x1000

int open(const char *path, int flags, ...);
int close(int fd);
int fcntl(int fd, int cmd, ...);

#endif /* __ALB_CMODULE_FCNTL_H */
