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

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * launch 注入的二级过滤：uid 命中之后，再按 (包名, 进程名, 组件类型) 收窄。
 *
 * <p>只影响 launch 拦截（{@code ActivityManagerServiceH.interceptCheck}），不参与定位伪装等
 * 其它按 uid 判断的路径。过滤项按 (uid, pkg) 存：同一 uid 下多个 item 是 OR；item 内
 * pkg/进程/类型是 AND；pkg 为 null 的 item 对该 uid 的所有包生效。同一 (uid,pkg) 后写覆盖先写。
 *
 * <p><b>组件类型是「进程创建原因」</b>（attachApplicationLocked 时的 HostingRecord type），
 * 不是每次组件启动：被过滤掉的进程之后被 Activity 在同一进程里启动不会再有 launch 事件。
 * {@code restart}（崩溃/被系统拉起）无法还原原始原因，按「类型未知」处理——只按 pkg/进程名判。
 * 类型为 null（老 ROM / 厂商布局）时类型过滤整体不生效（fail-open，兼容性底线）。
 *
 * <p>纯 Java、无 Android 依赖，方便 JVM 单测（system_agent/src/test）。
 */
public final class LaunchFilter {

  private static final int MAX_SPEC_LENGTH = 512;
  private static final int MAX_TOKENS = 32;
  private static final String[] EMPTY = new String[0];

  private static final Object LOCK = new Object();
  /** 写时复制：读侧无锁，写侧在 LOCK 内替换整张表。 */
  private static volatile Map<Integer, List<Item>> filters = Collections.emptyMap();

  private LaunchFilter() {
  }

  /**
   * 设置/移除一个 (uid, pkg) 过滤项。
   *
   * <p>processes 与 types 都为空表示「移除」：pkg 为 null 时移除该 uid 的全部过滤项，
   * 否则只移除该 pkg 的过滤项。非法规格返回 false（调用方/客户端应已先校验）。
   */
  public static boolean update(int uid, String pkg, String processes, String types) {
    Item compiled;
    try {
      compiled = compile(pkg, processes, types);
    } catch (IllegalArgumentException e) {
      return false;
    }
    synchronized (LOCK) {
      Map<Integer, List<Item>> copy = new HashMap<>(filters);
      List<Item> items = copy.get(uid);
      List<Item> next = new ArrayList<>(items == null ? 1 : items.size() + 1);
      if (items != null) {
        for (Item item : items) {
          if (compiled == null) {
            /* 删除：pkg == null 删整个 uid（一项都不留），否则只删同 pkg 的 item */
            if (pkg != null && !samePkg(item.pkg, pkg))
              next.add(item);
          } else if (!samePkg(item.pkg, pkg)) {
            next.add(item);
          }
        }
      }
      if (compiled != null)
        next.add(compiled);
      if (next.isEmpty())
        copy.remove(uid);
      else
        copy.put(uid, Collections.unmodifiableList(next));
      filters = copy;
    }
    return true;
  }

  /** 移除一个过滤项（语义同 {@link #update(int, String, String, String)} 的空规格）。 */
  public static void remove(int uid, String pkg) {
    update(uid, pkg, null, null);
  }

  public static void removeUid(int uid) {
    synchronized (LOCK) {
      if (!filters.containsKey(uid))
        return;
      Map<Integer, List<Item>> copy = new HashMap<>(filters);
      copy.remove(uid);
      filters = copy;
    }
  }

  public static void clearAll() {
    synchronized (LOCK) {
      if (!filters.isEmpty())
        filters = Collections.emptyMap();
    }
  }

  /** 该 uid 是否配置了过滤项（诊断/测试用）。 */
  public static boolean hasFilter(int uid) {
    return filters.containsKey(uid);
  }

  /**
   * 当前 launch 是否通过过滤。没有该 uid 的过滤项时恒为 true。
   *
   * <p>pkg/processName 为 null 时按「未知」fail-open（ProcessRecord 正常不会给 null，
   * 但厂商布局异常时不至于把注入全掐掉）。
   */
  public static boolean matches(int uid, String pkg, String processName, String componentType) {
    List<Item> items = filters.get(uid);
    if (items == null || items.isEmpty())
      return true;
    for (Item item : items) {
      if (item.matches(pkg, processName, componentType))
        return true;
    }
    return false;
  }

  /** 不可变快照（诊断 RPC 用）。 */
  public static Map<Integer, List<Item>> snapshot() {
    return filters;
  }

  private static boolean samePkg(String a, String b) {
    return a == null ? b == null : a.equals(b);
  }

  private static Item compile(String pkg, String processes, String types) {
    Tokens proc = parse(processes, true);
    Tokens type = parse(types, false);
    if (proc.isEmpty() && type.isEmpty())
      return null;
    return new Item(pkg, nullToEmpty(processes), nullToEmpty(types),
        proc.includes, proc.excludes, type.includes, type.excludes);
  }

  private static String nullToEmpty(String s) {
    return s == null ? "" : s;
  }

  /**
   * 解析逗号分隔的规格。token 前导 {@code !} 表示排除；允许 {@code *}/{@code ?} glob。
   * 拒绝空 token、裸 {@code !}、内嵌空白/引号/反斜杠与不允许的字符——规格会被原样
   * 回显到诊断 JSON，限死字符集后不需要额外转义。
   */
  private static Tokens parse(String spec, boolean process) {
    if (spec == null)
      return new Tokens(EMPTY, EMPTY);
    if (spec.length() > MAX_SPEC_LENGTH)
      throw new IllegalArgumentException("spec too long");
    String trimmed = spec.trim();
    if (trimmed.isEmpty())
      return new Tokens(EMPTY, EMPTY);
    String[] parts = trimmed.split(",", -1);
    if (parts.length > MAX_TOKENS)
      throw new IllegalArgumentException("too many tokens");
    List<String> includes = new ArrayList<>(parts.length);
    List<String> excludes = new ArrayList<>(0);
    for (String raw : parts) {
      String token = raw.trim();
      if (token.isEmpty())
        throw new IllegalArgumentException("empty token");
      boolean exclude = token.charAt(0) == '!';
      if (exclude)
        token = token.substring(1).trim();
      if (token.isEmpty())
        throw new IllegalArgumentException("empty token");
      checkChars(token, process);
      token = process ? token.toLowerCase(Locale.ROOT) : normalizeType(token);
      (exclude ? excludes : includes).add(token);
    }
    return new Tokens(includes.toArray(new String[0]), excludes.toArray(new String[0]));
  }

  private static void checkChars(String token, boolean process) {
    for (int i = 0; i < token.length(); i++) {
      char c = token.charAt(i);
      boolean ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')
          || c == '.' || c == ':' || c == '_' || c == '-' || c == '*' || c == '?';
      /* 组件类型允许写 HostingRecord 原文（如 content provider），进程名不允许空白 */
      if (!ok && !process && c == ' ')
        ok = true;
      if (!ok)
        throw new IllegalArgumentException("bad char in token");
    }
  }

  private static String normalizeType(String s) {
    StringBuilder builder = new StringBuilder(s.length());
    for (int i = 0; i < s.length(); i++) {
      char c = s.charAt(i);
      if (c == '_' || c == ' ')
        builder.append('-');
      else
        builder.append(Character.toLowerCase(c));
    }
    return builder.toString();
  }

  /** HostingRecord type → 用户可写的分类；未知/空串归 other（原始串本身也参与比较）。 */
  static String typeCategory(String normalizedType) {
    switch (normalizedType) {
      case "activity":
      case "top-activity":
      case "next-activity":
      case "next-top-activity":
        return "activity";
      case "content-provider":
        return "provider";
      case "service":
      case "broadcast":
      case "restart":
      case "system":
      case "backup":
      case "added-application":
      case "link-fail":
      case "on-hold":
        return normalizedType;
      default:
        return "other";
    }
  }

  /** 手写 glob（* 任意长、? 单字符），避免在 system_server 里跑 regex。输入已小写。 */
  static boolean globMatch(String pattern, String text) {
    int p = 0;
    int t = 0;
    int star = -1;
    int mark = 0;
    while (t < text.length()) {
      if (p < pattern.length() && (pattern.charAt(p) == '?' || pattern.charAt(p) == text.charAt(t))) {
        p++;
        t++;
      } else if (p < pattern.length() && pattern.charAt(p) == '*') {
        star = p++;
        mark = t;
      } else if (star >= 0) {
        p = star + 1;
        t = ++mark;
      } else {
        return false;
      }
    }
    while (p < pattern.length() && pattern.charAt(p) == '*')
      p++;
    return p == pattern.length();
  }

  private static final class Tokens {
    final String[] includes;
    final String[] excludes;

    Tokens(String[] includes, String[] excludes) {
      this.includes = includes;
      this.excludes = excludes;
    }

    boolean isEmpty() {
      return includes.length == 0 && excludes.length == 0;
    }
  }

  static final class Item {
    final String pkg;
    /** 原始规格（诊断回显用）。 */
    final String processes;
    final String types;
    final String[] processIncludes;
    final String[] processExcludes;
    final String[] typeIncludes;
    final String[] typeExcludes;

    Item(String pkg, String processes, String types,
        String[] processIncludes, String[] processExcludes,
        String[] typeIncludes, String[] typeExcludes) {
      this.pkg = pkg;
      this.processes = processes;
      this.types = types;
      this.processIncludes = processIncludes;
      this.processExcludes = processExcludes;
      this.typeIncludes = typeIncludes;
      this.typeExcludes = typeExcludes;
    }

    boolean matches(String pkg, String processName, String componentType) {
      if (this.pkg != null && !this.pkg.equals(pkg))
        return false;
      return processMatches(pkg, processName) && typeMatches(componentType);
    }

    private boolean processMatches(String pkg, String processName) {
      if (processName == null)
        return true;
      for (String exclude : processExcludes) {
        if (processTokenMatches(exclude, pkg, processName))
          return false;
      }
      if (processIncludes.length == 0)
        return true;
      for (String include : processIncludes) {
        if (processTokenMatches(include, pkg, processName))
          return true;
      }
      return false;
    }

    private static boolean processTokenMatches(String token, String pkg, String processName) {
      if ("*".equals(token) || "any".equals(token))
        return true;
      String name = processName.toLowerCase(Locale.ROOT);
      if ("main".equals(token)) {
        if (pkg != null)
          return processName.equals(pkg);
        return name.indexOf(':') < 0;
      }
      if (globMatch(token, name))
        return true;
      int idx = name.lastIndexOf(':');
      if (idx < 0)
        return false;
      String suffix = name.substring(idx + 1);
      String bare = token.charAt(0) == ':' ? token.substring(1) : token;
      return globMatch(bare, suffix);
    }

    private boolean typeMatches(String componentType) {
      /* 类型未知（老 ROM / sNullHostingRecord）时类型过滤不生效，避免静默停掉注入 */
      if (componentType == null)
        return true;
      String normalized = normalizeType(componentType);
      /* restart 无法还原原始启动原因：只按 pkg/进程名判，保证崩溃重启后仍注入 */
      if ("restart".equals(normalized))
        return true;
      String category = typeCategory(normalized);
      for (String exclude : typeExcludes) {
        if (typeTokenMatches(exclude, normalized, category))
          return false;
      }
      if (typeIncludes.length == 0)
        return true;
      for (String include : typeIncludes) {
        if (typeTokenMatches(include, normalized, category))
          return true;
      }
      return false;
    }

    private static boolean typeTokenMatches(String token, String normalized, String category) {
      if ("*".equals(token) || "any".equals(token))
        return true;
      return token.equals(normalized) || token.equals(category);
    }
  }
}
