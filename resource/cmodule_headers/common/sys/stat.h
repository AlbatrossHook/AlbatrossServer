/* Albatross CModule 内置 sys/stat.h —— stat 族最小集。
 *
 * 布局 = 内核实际写入的内存布局（与框架 _q_libc_stat/_q_libc_fstat/
 * _q_libc_fstatat 使用的 __kernel_stat 一一对应，见 src/stddef/stat.h）：
 * - 64 位：内核 struct stat；
 * - 32 位（arm/i386）：内核 stat64（64 位 st_size/st_blocks/st_ino +
 *   32 位时间字段）。
 * 不要用 glibc 旧式 32 位布局读这里的结构——st_size 会读成 0，坑见
 * doc/pitfalls/pitfall-nolibc-struct-layout-20261003.md。
 *
 * 表里绑框架实现（nolibc 与 libc 构建同一实现），所以脚本侧只有一份
 * 布局；lstat 语义用 fstatat(AT_FDCWD, path, &st, AT_SYMLINK_NOFOLLOW)。 */
#ifndef __ALB_CMODULE_SYS_STAT_H
#define __ALB_CMODULE_SYS_STAT_H

#include <sys/types.h>
#include <time.h>

#if defined(__x86_64__)
struct stat {
  unsigned long st_dev;
  unsigned long st_ino;
  unsigned long st_nlink;
  unsigned int st_mode;
  unsigned int st_uid;
  unsigned int st_gid;
  unsigned int __pad0;
  unsigned long st_rdev;
  long st_size;
  long st_blksize;
  long st_blocks;
  struct timespec st_atim;
  struct timespec st_mtim;
  struct timespec st_ctim;
  long __unused[3];
};
#elif defined(__aarch64__)
struct stat {
  unsigned long st_dev;
  unsigned long st_ino;
  unsigned int st_mode;
  unsigned int st_nlink;
  unsigned int st_uid;
  unsigned int st_gid;
  unsigned long st_rdev;
  unsigned long __pad;
  long st_size;
  int st_blksize;
  int __pad2;
  long st_blocks;
  struct timespec st_atim;
  struct timespec st_mtim;
  struct timespec st_ctim;
  unsigned int __unused4;
  unsigned int __unused5;
};
#elif defined(__arm__) || defined(__i386__)
struct stat {
  unsigned long long st_dev;
  unsigned char __pad0[4];
  unsigned long __st_ino;
  unsigned int st_mode;
  unsigned int st_nlink;
  unsigned long st_uid;
  unsigned long st_gid;
  unsigned long long st_rdev;
  unsigned char __pad3[4];
  long long st_size;
  unsigned long st_blksize;
  unsigned long long st_blocks;
  struct timespec st_atim;
  struct timespec st_mtim;
  struct timespec st_ctim;
  unsigned long long st_ino;
};
#else
#error "cmodule sys/stat.h: 未知架构"
#endif

/* glibc/bionic 同款便利宏（st_atime 等按 POSIX 是成员名，此处按宏提供） */
#define st_atime st_atim.tv_sec
#define st_mtime st_mtim.tv_sec
#define st_ctime st_ctim.tv_sec

/* 文件类型与权限位（Linux 通用值，各架构一致） */
#define S_IFMT 0170000
#define S_IFSOCK 0140000
#define S_IFLNK 0120000
#define S_IFREG 0100000
#define S_IFBLK 0060000
#define S_IFDIR 0040000
#define S_IFCHR 0020000
#define S_IFIFO 0010000
#define S_ISUID 0004000
#define S_ISGID 0002000
#define S_ISVTX 0001000
#define S_IRWXU 00700
#define S_IRUSR 00400
#define S_IWUSR 00200
#define S_IXUSR 00100
#define S_IRWXG 00070
#define S_IRGRP 00040
#define S_IWGRP 00020
#define S_IXGRP 00010
#define S_IRWXO 00007
#define S_IROTH 00004
#define S_IWOTH 00002
#define S_IXOTH 00001

#define S_ISREG(m) (((m) & S_IFMT) == S_IFREG)
#define S_ISDIR(m) (((m) & S_IFMT) == S_IFDIR)
#define S_ISCHR(m) (((m) & S_IFMT) == S_IFCHR)
#define S_ISBLK(m) (((m) & S_IFMT) == S_IFBLK)
#define S_ISFIFO(m) (((m) & S_IFMT) == S_IFIFO)
#define S_ISLNK(m) (((m) & S_IFMT) == S_IFLNK)
#define S_ISSOCK(m) (((m) & S_IFMT) == S_IFSOCK)

int stat(const char *path, struct stat *buf);
int fstat(int fd, struct stat *buf);
int fstatat(int dirfd, const char *path, struct stat *buf, int flags);
int chmod(const char *path, mode_t mode);

#endif /* __ALB_CMODULE_SYS_STAT_H */
