/*
 * Copyright 2025 QingWan (qingwanmail@foxmail.com)
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
package qing.albatross.android.system_server;

/**
 * shared uid（uid <= SYSTEM_UID）的 intercept 条件串工具。
 *
 * <p>条件串是 ':' 分隔的包 token（如 {@code ":com.a:com.b"}），{@code NO_FILTER} 是
 * 单独的词条 {@code ":A"}。所有判断/追加/删除都必须按**精确 token**：包名互为前缀
 * （{@code com.foo} / {@code com.foobar}）时，子串 {@code contains}/{@code replace}
 * 会误命中，甚至把别人的 token 截断（{@code ":com.foobar".replace(":com.foo", "")}
 * 得到 {@code ":bar"}）。
 *
 * <p>纯 Java、无 Android 依赖，便于 JVM 单测。
 */
public final class PackageTokens {
  public static final String SPLIT = ":";

  private PackageTokens() {
  }

  /** 条件串里是否有该包的精确 token（{@code com.foo} 不会命中 {@code com.foobar}）。 */
  public static boolean has(String condition, String pkg) {
    if (condition == null || pkg == null || pkg.isEmpty())
      return false;
    String token = SPLIT + pkg;
    int idx = condition.indexOf(token);
    while (idx >= 0) {
      int end = idx + token.length();
      if (end == condition.length() || condition.charAt(end) == ':')
        return true;
      idx = condition.indexOf(token, idx + 1);
    }
    return false;
  }

  /** 没有则追加 {@code ":pkg"}；已存在时原样返回（同一引用，调用方可据此判变化）。 */
  public static String add(String condition, String pkg) {
    if (pkg == null || pkg.isEmpty())
      return condition;
    if (condition == null || condition.isEmpty())
      return SPLIT + pkg;
    if (has(condition, pkg))
      return condition;
    return condition + SPLIT + pkg;
  }

  /** 删除该包的精确 token；不存在时原样返回（同一引用）。 */
  public static String remove(String condition, String pkg) {
    if (condition == null || pkg == null || pkg.isEmpty())
      return condition;
    String token = SPLIT + pkg;
    StringBuilder builder = null;
    int start = 0;
    int idx = condition.indexOf(token);
    while (idx >= 0) {
      int end = idx + token.length();
      if (end == condition.length() || condition.charAt(end) == ':') {
        if (builder == null)
          builder = new StringBuilder(condition.length());
        builder.append(condition, start, idx);
        start = end;
        idx = condition.indexOf(token, end);
      } else {
        idx = condition.indexOf(token, idx + 1);
      }
    }
    if (builder == null)
      return condition;
    builder.append(condition, start, condition.length());
    return builder.toString();
  }
}
