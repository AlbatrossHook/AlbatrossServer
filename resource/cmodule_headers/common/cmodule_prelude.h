/* Albatross CModule 自动预置头 —— AlbatrossCompileCModule 在用户源码之前
 * 自动编译本头, 用户 C 代码无需任何 #include 即可获得全部内置声明。
 *
 * 背景: tcc 按 C89 把未声明函数隐式声明为 int func(), 指针/64 位返回值
 * 被静默截断(实测 strtoul/malloc 返回截成 32 位, hook 挂到垃圾地址、
 * 监视未映射页)。本头消除常用面的隐式声明; 未覆盖到的符号由默认选项
 * -Werror=implicit-function-declaration 直接判编译失败, 错误信息点名符号。
 *
 * 注意: 用户源码若 #define 与本头同名不同值的宏会得到重定义告警(非错误);
 * 与内置原型冲突的自带声明会判编译失败(这类源码本就是错的)。
 */
#ifndef __ALB_CMODULE_PRELUDE_H
#define __ALB_CMODULE_PRELUDE_H

#include <cmodule.h>      /* albatross.h + stddef/stdint/string/stdlib/stdio */
#include <stdbool.h>
#include <inttypes.h>
#include <dlfcn.h>
#include <unistd.h>
#include <pthread.h>
#include <math.h>
#include <errno.h>
#include <time.h>
#include <fcntl.h>
#include <dirent.h>
#include <signal.h>
#include <sys/types.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/epoll.h>
#include <sys/wait.h>
#include <sys/syscall.h>
#include <sys/prctl.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <android/log.h>

/* ---- 脚本自检宏(建议入口/长脚本开头先用它把"会崩"的输入挡掉) ----
 * ALB_CHECK(out, out_size, 条件, "原因"): 条件不成立时把原因(带源码行)写进入口
 * 的 out 并 return -1 —— 客户端 cmodule_run/cmodule_call 的 output 里能直接看到,
 * 比裸指针解引用崩进程/静默跑错好定位。等价写法也可以自己 if + snprintf + return。
 * 只能用在"返回整数"的函数里(入口/普通导出函数), 不要放进 void 函数或 hook 回调。
 * 配套的"地址先验后用": AlbMemoryReadable/AlbMemoryWritable 探测, 或直接用
 * AlbMemoryRead/AlbMemoryWrite(process_vm_* 封装, 地址非法返回 -1 而不崩)。 */
#define ALB_CHECK(out, out_size, cond, msg) \
  do { \
    if (!(cond)) { \
      snprintf((out), (out_size), "%s:%d: check failed: %s: %s", \
          __FILE__, __LINE__, #cond, (msg)); \
      return -1; \
    } \
  } while (0)

#endif /* __ALB_CMODULE_PRELUDE_H */
