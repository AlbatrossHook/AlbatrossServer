/* Albatross CModule 内置 dlfcn.h 最小集。
 * 符号解析: libc 模式经 dlsym(RTLD_DEFAULT) 兜底; nolibc/静态构建没有
 * 动态链接器, dlopen/dlsym 不可用(链接期报未定义符号), 请改用
 * albatross.h 的 AlbDlopen/AlbDlsym。 */
#ifndef __ALB_CMODULE_DLFCN_H
#define __ALB_CMODULE_DLFCN_H

#define RTLD_LAZY 0x1
#define RTLD_NOW 0x2
#define RTLD_NOLOAD 0x4
#define RTLD_GLOBAL 0x100
#define RTLD_LOCAL 0
#define RTLD_DEFAULT ((void *) 0)
#define RTLD_NEXT ((void *) -1)

void *dlopen(const char *filename, int flags);
void *dlsym(void *handle, const char *symbol);
int dlclose(void *handle);
char *dlerror(void);

#endif /* __ALB_CMODULE_DLFCN_H */
