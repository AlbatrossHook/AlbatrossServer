/* Albatross CModule 内置 signal.h —— 信号最小集。
 * sigaction 未提供: 其参数结构是框架内部布局, 脚本侧无法安全构造;
 * 需要高级信号处理时用 AlbDlopen/AlbDlsym 取系统 sigaction。 */
#ifndef __ALB_CMODULE_SIGNAL_H
#define __ALB_CMODULE_SIGNAL_H

#include <sys/types.h>

typedef int sig_atomic_t;

#define SIGHUP 1
#define SIGINT 2
#define SIGQUIT 3
#define SIGILL 4
#define SIGTRAP 5
#define SIGABRT 6
#define SIGBUS 7
#define SIGFPE 8
#define SIGKILL 9
#define SIGUSR1 10
#define SIGSEGV 11
#define SIGUSR2 12
#define SIGPIPE 13
#define SIGALRM 14
#define SIGTERM 15
#define SIGCHLD 17
#define SIGCONT 18
#define SIGSTOP 19
#define SIGTSTP 20
#define SIGTTIN 21
#define SIGTTOU 22
#define SIGWINCH 28
#define SIGSYS 31

#define SIG_DFL ((void *) 0)
#define SIG_IGN ((void *) 1)

int kill(pid_t pid, int sig);
int raise(int sig);
void (*signal(int sig, void (*handler)(int)))(int);

#endif /* __ALB_CMODULE_SIGNAL_H */
