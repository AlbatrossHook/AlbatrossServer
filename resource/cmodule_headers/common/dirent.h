/* Albatross CModule 内置 dirent.h —— 目录遍历最小集。
 * struct dirent 布局 = 内核 getdents64 = bionic/glibc(三种实现一致),
 * 两种构建模式下字段偏移相同。 */
#ifndef __ALB_CMODULE_DIRENT_H
#define __ALB_CMODULE_DIRENT_H

#include <stddef.h>

typedef struct dirent {
  unsigned long long d_ino;
  unsigned long long d_off;
  unsigned short d_reclen;
  unsigned char d_type;
  char d_name[256];
} dirent;

typedef struct DIR DIR;

#define DT_UNKNOWN 0
#define DT_FIFO 1
#define DT_CHR 2
#define DT_DIR 4
#define DT_BLK 6
#define DT_REG 8
#define DT_LNK 10
#define DT_SOCK 12

DIR *opendir(const char *path);
struct dirent *readdir(DIR *dir);
int closedir(DIR *dir);

#endif /* __ALB_CMODULE_DIRENT_H */
