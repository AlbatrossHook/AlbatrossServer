/* Albatross CModule 内置 sys/mman.h —— 内存映射最小集(Linux 常量)。 */
#ifndef __ALB_CMODULE_SYS_MMAN_H
#define __ALB_CMODULE_SYS_MMAN_H

#include <stddef.h>

#define PROT_NONE 0
#define PROT_READ 1
#define PROT_WRITE 2
#define PROT_EXEC 4

#define MAP_SHARED 0x01
#define MAP_PRIVATE 0x02
#define MAP_FIXED 0x10
#define MAP_ANONYMOUS 0x20
#define MAP_ANON MAP_ANONYMOUS

#define MAP_FAILED ((void *) -1)

void *mmap(void *addr, size_t length, int prot, int flags, int fd, long offset);
int mprotect(void *addr, size_t length, int prot);
int munmap(void *addr, size_t length);

#endif /* __ALB_CMODULE_SYS_MMAN_H */
