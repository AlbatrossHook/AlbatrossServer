/* Albatross CModule 内置 sys/un.h —— AF_UNIX 地址结构。
 * 抽象命名空间（sun_path[0] == 0）与文件系统路径都走这里。 */
#ifndef __ALB_CMODULE_SYS_UN_H
#define __ALB_CMODULE_SYS_UN_H

#include <sys/socket.h>

struct sockaddr_un {
  sa_family_t sun_family;
  char sun_path[108];
};

#endif /* __ALB_CMODULE_SYS_UN_H */
