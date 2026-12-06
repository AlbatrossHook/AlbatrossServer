/* Albatross CModule 内置 pthread.h 最小集。
 * 线程属性(pthread_attr_t)不透明, 一律传 NULL; 互斥锁请用
 * stdatomic.h 的原子操作或自旋实现, 各平台 pthread_mutex_t 布局不同。 */
#ifndef __ALB_CMODULE_PTHREAD_H
#define __ALB_CMODULE_PTHREAD_H

/* Linux 上 bionic 与 glibc 的 pthread_t 均为 unsigned long */
typedef unsigned long pthread_t;
/* bionic 与框架 nolibc 实现的 pthread_key_t 都是 4 字节 int
 * (glibc 为 unsigned int, 同宽同 ABI) */
typedef int pthread_key_t;

int pthread_create(pthread_t *thread, void *attr,
    void *(*start_routine)(void *), void *arg);
pthread_t pthread_self(void);
int pthread_join(pthread_t thread, void **retval);
int pthread_detach(pthread_t thread);
void pthread_exit(void *retval);

/* 线程私有数据(键在进程内唯一, 析构函数可传 NULL) */
int pthread_key_create(pthread_key_t *key, void (*destructor)(void *));
int pthread_key_delete(pthread_key_t key);
int pthread_setspecific(pthread_key_t key, const void *value);
void *pthread_getspecific(pthread_key_t key);

#endif /* __ALB_CMODULE_PTHREAD_H */
