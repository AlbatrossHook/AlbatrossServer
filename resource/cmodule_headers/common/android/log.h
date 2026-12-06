/* Albatross CModule 内置 android/log.h —— logcat 输出。 */
#ifndef __ALB_CMODULE_ANDROID_LOG_H
#define __ALB_CMODULE_ANDROID_LOG_H

#include <stdarg.h>

#if defined(__ANDROID__)

typedef enum android_LogPriority {
  ANDROID_LOG_UNKNOWN = 0,
  ANDROID_LOG_DEFAULT,
  ANDROID_LOG_VERBOSE,
  ANDROID_LOG_DEBUG,
  ANDROID_LOG_INFO,
  ANDROID_LOG_WARN,
  ANDROID_LOG_ERROR,
  ANDROID_LOG_FATAL,
  ANDROID_LOG_SILENT
} android_LogPriority;

int __android_log_print(int prio, const char *tag, const char *fmt, ...);
int __android_log_vprint(int prio, const char *tag, const char *fmt, va_list ap);
int __android_log_write(int prio, const char *tag, const char *text);

#endif /* __ANDROID__ */

#endif /* __ALB_CMODULE_ANDROID_LOG_H */
