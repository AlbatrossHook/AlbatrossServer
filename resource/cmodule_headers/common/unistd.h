/* Albatross CModule 内置 unistd.h 最小集。 */
#ifndef __ALB_CMODULE_UNISTD_H
#define __ALB_CMODULE_UNISTD_H

#include <stddef.h>
#include <sys/types.h>

/* 值为 glibc 约定; nolibc 的 sysconf 同时兼容 bionic 的 39/97 */
#define _SC_PAGESIZE 30
#define _SC_NPROCESSORS_ONLN 84

long sysconf(int name);
ssize_t read(int fd, void *buf, size_t count);
ssize_t write(int fd, const void *buf, size_t count);
int close(int fd);
int unlink(const char *path);
int access(const char *path, int mode);
char *getcwd(char *buf, size_t size);
off_t lseek(int fd, off_t offset, int whence);
unsigned int sleep(unsigned int seconds);
int usleep(unsigned int usec);
pid_t getpid(void);
pid_t gettid(void);

/* 低位 fd 与文件系统 */
ssize_t readlink(const char *path, char *buf, size_t bufsiz);
ssize_t pread(int fd, void *buf, size_t count, off_t offset);
ssize_t pread64(int fd, void *buf, size_t count, long long offset);
int pipe(int pipefd[2]);
int pipe2(int pipefd[2], int flags);
int dup2(int oldfd, int newfd);
int faccessat(int dirfd, const char *path, int mode, int flags);

/* 原始系统调用(号表见 <sys/syscall.h>) */
long syscall(long number, ...);

#define R_OK 4
#define W_OK 2
#define X_OK 1
#define F_OK 0

#endif /* __ALB_CMODULE_UNISTD_H */
