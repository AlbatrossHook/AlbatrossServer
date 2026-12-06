/* Albatross CModule 内置 sys/types.h —— 基础类型, 各头按需自带防重定义
 * 守卫, 与本文件可同时/单独包含。 */
#ifndef __ALB_CMODULE_SYS_TYPES_H
#define __ALB_CMODULE_SYS_TYPES_H

#include <stddef.h>

/* off_t 取 long 与三方一致: bionic/glibc 的 off_t、本仓库 nolibc 实现的
 * isize 形参在两种位宽下都是 long; 用 64 位别名会在 32 位 ABI 上错位。
 * ssize_t 必须按位宽对齐 tcc 预置 stddef.h 的 ptrdiff_t(LP64=long/32 位=int),
 * 否则 32 位下判 "incompatible redefinition" */
#if defined(__LP64__)
typedef long ssize_t;
#else
typedef int ssize_t;
#endif
typedef long off_t;
typedef int pid_t;
typedef int uid_t;
typedef int gid_t;
#ifndef __ALB_CMODULE_MODE_T
#define __ALB_CMODULE_MODE_T
typedef unsigned int mode_t;
#endif

#endif /* __ALB_CMODULE_SYS_TYPES_H */
