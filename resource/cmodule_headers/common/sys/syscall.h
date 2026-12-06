/* Albatross CModule 内置 sys/syscall.h —— 原始系统调用入口。
 *
 * 号表来自构建期按目标架构内嵌的 bits/syscall.h（__NR_* 命名，Linux
 * 惯例）；脚本写法：syscall(__NR_gettid)。
 * syscall 只绕过用户态 libc 层（对在 libc 符号上装钩的场景有意义），
 * 不绕 seccomp/内核策略。 */
#ifndef __ALB_CMODULE_SYS_SYSCALL_H
#define __ALB_CMODULE_SYS_SYSCALL_H

#include <bits/syscall.h>

long syscall(long number, ...);

#endif /* __ALB_CMODULE_SYS_SYSCALL_H */
