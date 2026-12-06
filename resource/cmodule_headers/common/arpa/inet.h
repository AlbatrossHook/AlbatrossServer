/* Albatross CModule 内置 arpa/inet.h —— IPv4 文本地址转换最小集
 * （inet_addr/inet_aton；inet_pton/inet_ntop/inet_ntoa 未提供）。 */
#ifndef __ALB_CMODULE_ARPA_INET_H
#define __ALB_CMODULE_ARPA_INET_H

#include <netinet/in.h>

in_addr_t inet_addr(const char *cp);
int inet_aton(const char *cp, struct in_addr *inp);

#endif /* __ALB_CMODULE_ARPA_INET_H */
