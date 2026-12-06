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
package qing.albatross.agent;

import static qing.albatross.agent.Const.DEX_ALREADY_LOAD;
import static qing.albatross.agent.Const.DEX_INIT_FAIL;

import java.lang.reflect.Constructor;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;

import android.os.Build;
import dalvik.system.DexClassLoader;
import dalvik.system.PathClassLoader;
import qing.albatross.core.Albatross;

public class DynamicPluginManager {

  Map<String, AlbatrossPlugin> pluginCache;
  /**
   * 零 ClassLoader 装载（Route A）：插件类被 define 进 agent 所在的**既有** loader，
   * 不再「一个插件一个 DexClassLoader」。这里记「dex 路径 → 该 dex 定义过的类」，
   * 供卸载时**按类**卸钩 —— 同一 loader 上还有框架自己的 hooker，不能用
   * Albatross.unloadDex(loader) 一把卸掉。
   *
   * <p>零 ClassLoader 装载：插件/框架 dex 直接进既有 ClassLoader，不新建 loader。
   */
  Map<String, List<Class<?>>> definedClassesCache;
  /**
   * 只在 legacy 模式（``FLAG_LEGACY_DEX_LOADER``，A/B 与回退用）下非空的
   * 「插件 dex → 旧式 DexClassLoader」表。零 loader 模式下插件类 define 进既有
   * loader，不需要也没有这个东西；卸载时 legacy 走 unloadDex(loader)，零 loader
   * 走按类卸钩。
   */
  Map<String, ClassLoader> legacyLoaderCache;
  /**
   * legacy 模式下每个 dex 路径第一次创建 DexClassLoader 时用的 libDir。
   * 同一个 dex 的多个插件 entry 复用同一个 loader（类身份一致），后续 entry
   * 带不同的 libDir 时只告警——插件 so 的默认加载方式是 System.load(绝对路径)，
   * 不依赖 loader 的 librarySearchPath（见 AlbatrossPlugin.loadPluginLibrary）。
   */
  Map<String, String> legacyLoaderLibDir;


  private DynamicPluginManager() {
    // LinkedHashMap：unloadPluginDex 要按**加载逆序**回调插件 unload()，
    // 插入序就是加载序（remove 之后再 add 会排到队尾，符合“最后加载的最先卸载”）。
    pluginCache = new LinkedHashMap<>();
    definedClassesCache = new HashMap<>();
    legacyLoaderCache = new HashMap<>();
    legacyLoaderLibDir = new HashMap<>();
  }

  public static DynamicPluginManager getInstance() {
    return Holder.INSTANCE;
  }

  public int getPluginSize() {
    return pluginCache.size();
  }

  private static class Holder {
    static final DynamicPluginManager INSTANCE = new DynamicPluginManager();
  }


  public Map<String, AlbatrossPlugin> getPluginCache() {
    return pluginCache;
  }

  /** 按 dex 路径 + 主类名取已缓存插件（不存在返回 null）。 */
  public AlbatrossPlugin getPlugin(String pluginDexPath, String pluginClassName) {
    if (pluginDexPath == null || pluginClassName == null)
      return null;
    return pluginCache.get(generatePluginKey(pluginDexPath, pluginClassName));
  }


  /**
   * 插件缓存键 = dex 路径 + NUL + 类名。
   *
   * <p>用 NUL 而不是直接拼接，是为了让 {@link #unloadPluginDex(String)} 能按
   * **精确 dex 路径**筛出同一 dex 的所有 entry：旧的 {@code path + className}
   * 配合 {@code startsWith(path)} 会把 {@code .../a.dex} 和 {@code .../a.dex2}
   * 的插件混在一起卸掉。
   */
  private String generatePluginKey(String dexPath, String className) {
    return dexPath + '\u0000' + className;
  }

  /** key 是否属于这个 dex 路径（精确匹配，不是字符串前缀）。 */
  private static boolean pluginKeyMatchesDex(String key, String dexPath) {
    return key.length() > dexPath.length()
        && key.charAt(dexPath.length()) == '\u0000'
        && key.startsWith(dexPath);
  }


  public boolean modifyPluginConfig(AlbatrossPlugin plugin, String config, int flags) {
    if (plugin != null) {
      if (flags != plugin.flags || !Objects.equals(config, plugin.params)) {
        plugin.onConfigChange(config, flags);
        return true;
      }
    }
    return false;
  }

  public boolean unloadPlugin(String pluginDexPath, String pluginClassName) {
    String pluginKey = generatePluginKey(pluginDexPath, pluginClassName);
    AlbatrossPlugin plugin = pluginCache.get(pluginKey);
    if (plugin != null) {
      plugin.unload();
      return true;
    }
    return false;
  }

  public boolean disablePlugin(String pluginDexPath, String pluginClassName) {
    String pluginKey = generatePluginKey(pluginDexPath, pluginClassName);
    AlbatrossPlugin plugin = pluginCache.get(pluginKey);
    if (plugin != null) {
      plugin.disable();
      return true;
    }
    return false;
  }

  /**
   * 卸载一个插件 dex：卸插件实例 + 卸「这个 dex 定义过的类」上的注解钩子。
   *
   * <p>零 loader 下所有插件与框架共用同一个 app loader，所以**不能**再按 loader
   * 卸（Albatross.unloadDex(loader) 会把框架自己的 hooker 一起卸掉）；改为只碰
   * 这个 dex 定义过的类。
   *
   * <p>类本身无法卸载（同一 loader 内同名类不可重定义），所以「同内容重新加载」
   * 会得到同一个 Class、重新 new 一个实例即可；**内容变了必须重启进程** ——
   * native 侧对同路径不同内容返回 DEX_NEED_RESTART。
   */
  public boolean unloadPluginDex(String pluginDexPath) {
    if (pluginDexPath == null || pluginDexPath.isEmpty())
      return false;
    /* 快照：plugin.unload() 是插件代码，可能反过来调用 removePlugin / 往缓存里加
     * 东西；不能边遍历 pluginCache 边回调（ConcurrentModificationException），
     * 也不能因为一个插件抛异常就跳过其余插件。
     *
     * 同一个 dex 路径可以承载多个插件 entry（“单 dex 多插件”）：这里按**精确
     * path** 把整包 entry 都收进来，逆序（最后加载的最先）逐个回调 unload()。 */
    Map<String, AlbatrossPlugin> matched = new LinkedHashMap<>();
    for (Map.Entry<String, AlbatrossPlugin> entry : pluginCache.entrySet()) {
      if (pluginKeyMatchesDex(entry.getKey(), pluginDexPath))
        matched.put(entry.getKey(), entry.getValue());
    }
    List<String> matchedKeys = new ArrayList<>(matched.keySet());
    int callbackFailed = 0;
    for (int i = matchedKeys.size() - 1; i >= 0; i--) {
      String key = matchedKeys.get(i);
      AlbatrossPlugin plugin = matched.get(key);
      /* 兄弟插件的 unload() 可能已经把别人摘掉（removePlugin 内部已调用过
       * unload()）：跳过，避免对同一个实例重复回调。 */
      if (pluginCache.get(key) != plugin)
        continue;
      try {
        plugin.unload();
      } catch (Throwable e) {
        callbackFailed++;
        Albatross.log("plugin unload err: " + plugin.pluginName(), e);
      }
    }
    /* 即使某个插件的 unload() 失败，也要把实例摘掉并继续做类级卸钩：单 dex
     * 多插件的契约是“整包卸载”，不能因为一个插件异常留下半包状态。 */
    for (String key : matchedKeys) {
      if (pluginCache.get(key) == matched.get(key))
        pluginCache.remove(key);
    }
    ClassLoader legacyLoader = legacyLoaderCache.remove(pluginDexPath);
    legacyLoaderLibDir.remove(pluginDexPath);
    int hookedClasses = 0;
    if (legacyLoader != null) {
      // legacy 模式：插件有自己的 loader，按 loader 卸与旧行为一致
      Albatross.unloadDex(legacyLoader);
    } else {
      Class<?>[] classes = definedClassesOf(pluginDexPath);
      hookedClasses = classes.length;
      if (classes.length > 0)
        Albatross.unloadClasses(java.util.Arrays.asList(classes));
    }
    boolean unloaded = !matched.isEmpty() || legacyLoader != null || hookedClasses > 0;
    if (!unloaded)
      Albatross.log("unloadPluginDex: nothing loaded for " + pluginDexPath);
    if (callbackFailed > 0)
      Albatross.log("unloadPluginDex: " + callbackFailed + " plugin unload callback(s) failed: "
          + pluginDexPath);
    return unloaded;
  }

  /**
   * 该 dex 定义过的类（缓存；native 侧登记表是权威来源）。
   *
   * <p>只在**拿到权威清单**（native 调用成功）时才写缓存：调用本身失败（host/embedded
   * 没注册该方法、或 native 抛异常）时缓一个空表，会让之后每次 unloadPluginDex 都
   * "静默什么都没卸"——插件实例清了、注解 hook 却还挂着。
   */
  private Class<?>[] definedClassesOf(String pluginDexPath) {
    List<Class<?>> cached = definedClassesCache.get(pluginDexPath);
    if (cached != null)
      return cached.toArray(new Class<?>[0]);
    String[] names = null;
    boolean authoritative = false;
    try {
      names = Albatross.getDefinedDexClassNames(pluginDexPath);
      // 返回 null = 这个路径确实没登记（native 侧确定），同样可以缓存空表
      authoritative = true;
    } catch (Throwable ignore) {
      // host/embedded：native 方法未注册，没有登记表可查 —— 不缓存
    }
    ClassLoader loader = DynamicPluginManager.class.getClassLoader();
    List<Class<?>> classes = new ArrayList<>();
    if (names != null) {
      for (String name : names) {
        try {
          classes.add(Class.forName(name, false, loader));
        } catch (Throwable ignore) {
        }
      }
    }
    if (authoritative)
      definedClassesCache.put(pluginDexPath, classes);
    return classes.toArray(new Class<?>[0]);
  }


  public static boolean unload(String pluginDexPath, String pluginClassName) {
    return getInstance().unloadPlugin(pluginDexPath, pluginClassName);
  }

  /**
   * 把一个插件实例从缓存里摘掉（按实例找键，先 unload 再删）。
   * <p>
   * 给"append 成功但 load 失败"的插件用：留在缓存里会让后续 beforeNewApplication /
   * beforeApplicationCreate 等生命周期回调继续打到一个没初始化成功的插件上。
   * 调用方负责不在遍历 pluginCache 的过程中删（先收集再删）。
   */
  public boolean removePlugin(AlbatrossPlugin plugin) {
    if (plugin == null)
      return false;
    String pluginKey = null;
    for (Map.Entry<String, AlbatrossPlugin> entry : pluginCache.entrySet()) {
      if (entry.getValue() == plugin) {
        pluginKey = entry.getKey();
        break;
      }
    }
    if (pluginKey == null)
      return false;
    try {
      plugin.unload();
    } catch (Throwable e) {
      Albatross.log("plugin unload err: " + plugin.pluginName(), e);
    }
    pluginCache.remove(pluginKey);
    return true;
  }

  public static boolean disable(String pluginDexPath, String pluginClassName) {
    return getInstance().disablePlugin(pluginDexPath, pluginClassName);
  }


  /**
   * 加载并添加新插件
   *
   * @param pluginDexPath   插件dex文件路径
   * @param nativeLibPath   本地库路径(可选)
   * @param pluginClassName 插件主类名
   * @param arguments       字符串参数
   * @param flags           整型标志参数
   * @return 加载成功的插件实例，如果已存在或加载失败则返回null
   */
  /**
   * 取插件主类。
   *
   * <p>**先 define、再取类**：零 loader 下同名类一旦已经在 loader 里，`Class.forName`
   * 会直接命中旧 `Class` —— 内容变了也发现不了，就成了"报成功、跑旧代码"（注入主链路
   * 在 native `android_add_plugin` 已闭环，这里兜的是 embedded/host 等直连 DPM 的
   * 路径）。native define 有裸 dex 头指纹短路，重复 add 同一 dex 只是一次
   * open+read+stat，不重新 mmap/解压。
   *
   * <p>取类用 `Class.forName` 而不是 `loader.loadClass`：插件类是我们 define 进既有
   * loader 的（不在 dexElements 里），`ClassLoader.loadClass` 的 `findLoadedClass`
   * 要求类已 resolved（刚 define 的类可能还是 kLoaded）→ 会漏，然后 `findClass`
   * 只扫 dexElements → ClassNotFoundException。forName 走 `ClassLinker::FindClass`，
   * 命中类表后 `EnsureResolved`，是正确的入口（真机实测：OPPO A15 attach 上
   * loadClass 稳定 DEX_CLASS_NO_FIND）。
   */
  private Class<?> loadPluginClass(ClassLoader loader, String pluginDexPath,
                                   String pluginClassName, String libDir, int[] reason) {
    int rc = defineDex(pluginDexPath);
    if (rc == DEFINE_NEED_RESTART) {
      /* 同路径内容变了：类名已钉在旧 Class 上，进程内换不了代码。必须把 RPC 错误码
       * 也设成 NEED_RESTART（不是 DEX_INIT_FAIL），客户端才能给出"改用 --restart"
       * 的明确提示。 */
      reason[0] = Const.DEX_NEED_RESTART;
      Albatross.log("plugin dex content changed, in-process reload is impossible now: "
          + pluginDexPath + " (restart the process)");
      return null;
    }
    if (rc == DEFINE_LEGACY_MODE || rc == DEFINE_UNAVAILABLE) {
      // legacy（FLAG_LEGACY_DEX_LOADER）或没有 native zero-loader 链路
      // （host/embedded 老库、targetClassLoader 解析不到）：插件仍走独立 DexClassLoader。
      Albatross.log((rc == DEFINE_LEGACY_MODE ? "legacy dex loader mode: "
          : "native define unavailable, fallback DexClassLoader: ") + pluginDexPath);
      try {
        /* 同一个 dex 的多个插件 entry 必须复用**同一个** loader：
         *  - 每个 entry 都 new 一个 DexClassLoader 会各自定义一份同名类，插件之间的
         *    静态状态/类身份被拆开；
         *  - unloadPluginDex 按 path 只能拿到最后一个 loader，前面 loader 的钩子
         *    会残留在进程里。
         * 类本身定义一次后由 loader 的委托链解析，第二个 entry 直接 loadClass 即可。 */
        ClassLoader legacy = legacyLoaderCache.get(pluginDexPath);
        if (legacy == null) {
          // Android 8.0 (API 26) 及更低版本上 DexClassLoader 的 optimizedDirectory 传 null 会 NPE，
          // 用 PathClassLoader(dexPath, libDir, parent) 等价装载且不依赖可写 odex 目录。
          if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O_MR1) {
            legacy = new PathClassLoader(pluginDexPath, libDir, loader);
          } else {
            legacy = new DexClassLoader(pluginDexPath, null, libDir, loader);
          }
          legacyLoaderCache.put(pluginDexPath, legacy);
          legacyLoaderLibDir.put(pluginDexPath, libDir);
        } else if (!Objects.equals(legacyLoaderLibDir.get(pluginDexPath), libDir)) {
          /* 一个 DexClassLoader 只有一个 librarySearchPath；后续 entry 的 libDir
           * 不同时无法再补。默认的插件 so 加载走 System.load(绝对路径)，不依赖
           * 它；覆写了 loadLibrary(短名) 的插件要自己保证短名能在首个 libDir 找到。 */
          Albatross.log("legacy dex loader reused for " + pluginDexPath
              + " with a different libDir; plugin so should be loaded by absolute path");
        }
        return legacy.loadClass(pluginClassName);
      } catch (Throwable e) {
        reason[0] = DEX_INIT_FAIL;
        Albatross.log("DexClassLoader fallback failed: " + pluginDexPath, e);
        return null;
      }
    }
    if (rc < 0) {
      reason[0] = DEX_INIT_FAIL;
      Albatross.log("define plugin dex failed(" + rc + "): " + pluginDexPath);
      return null;
    }
    try {
      Class<?> pluginClass = Class.forName(pluginClassName, false, loader);
      /* 插件 dex 的 location 改名在 native define 里已完成（art::DexFile 那半）；
       * DexCache 镜像那半走 Java 反射补写（CheckJNI 下不能用裸指针写引用字段）。 */
      Albatross.syncDexCacheLocations();
      return pluginClass;
    } catch (Throwable e) {
      reason[0] = DEX_INIT_FAIL;
      Albatross.log("plugin class not found after define: " + pluginClassName + " from " + pluginDexPath, e);
      return null;
    }
  }

  /** native definePluginDex 的返回码：legacy 模式（该用 DexClassLoader） */
  private static final int DEFINE_LEGACY_MODE = -2;

  /** native definePluginDex 的返回码：没有 zero-loader 链路（老库 / 目标 loader 解析不到） */
  private static final int DEFINE_UNAVAILABLE = -3;

  /** native definePluginDex 的返回码：同路径内容变了，进程内换不了类 */
  private static final int DEFINE_NEED_RESTART = 2;

  /** 本地 define 插件 dex（native 优先；host/embedded 走 native 的懒解析路径）。 */
  private int defineDex(String pluginDexPath) {
    try {
      return Albatross.definePluginDex(pluginDexPath);
    } catch (UnsatisfiedLinkError | NoSuchMethodError e) {
      /* 老 native 库还没有 definePluginDex 这个 JNI（新 agent dex + 旧部署库），或
       * 老 framework 类副本里没有这个方法：按"这个能力不存在"处理，由调用方回退
       * DexClassLoader —— 不能因为新增能力把老组合一锅端（同 dispatchNativeEntry 的
       * 容忍策略）。 */
      Albatross.log("native definePluginDex unavailable (old native lib?): " + pluginDexPath);
      return DEFINE_UNAVAILABLE;
    } catch (Throwable t) {
      Albatross.log("definePluginDex failed: " + pluginDexPath, t);
      return -1;
    }
  }

  public AlbatrossPlugin appendPlugin(String pluginDexPath,
                                      String nativeLibPath,
                                      String pluginClassName,
                                      String arguments,
                                      int flags, int[] reason) {
    /* 没有 dex 就没有插件可加载：直接调用方（容器 host-mode、自定义 agent）传 null/空串时
     * 不再走到 loadClass/define 的 NPE，也不在缓存里留下 null 键。 */
    if (pluginDexPath == null || pluginDexPath.isEmpty()) {
      reason[0] = DEX_INIT_FAIL;
      return null;
    }
    String pluginKey = generatePluginKey(pluginDexPath, pluginClassName);
    AlbatrossPlugin plugin = pluginCache.get(pluginKey);
    if (plugin != null) {
      plugin.enable = true;
      modifyPluginConfig(plugin, arguments, flags);
      reason[0] = DEX_ALREADY_LOAD;
      return null;
    }
    String libDir;
    String libName;
    if (nativeLibPath == null || nativeLibPath.length() < 5) {
      libDir = null;
      libName = null;
    } else {
      int i = nativeLibPath.lastIndexOf('/');
      libDir = nativeLibPath.substring(0, i);
      libName = nativeLibPath.substring(i + 4, nativeLibPath.length() - 3);
    }
    ClassLoader hostLoader = DynamicPluginManager.class.getClassLoader();
    try {
      Class<AlbatrossPlugin> initClass = (Class<AlbatrossPlugin>) loadPluginClass(hostLoader,
          pluginDexPath, pluginClassName, libDir, reason);
      if (initClass == null)
        return null;
      Constructor<AlbatrossPlugin> constructor = initClass.getDeclaredConstructor(String.class, String.class, int.class);
      constructor.setAccessible(true);
      plugin = constructor.newInstance(libName, arguments, flags);
      /* 分发 AlbatrossApi 表时要用完整路径精确定位已加载副本（libName 是剥掉
       * lib 前缀/.so 后缀的短名，只作回退）。 */
      plugin.libPath = nativeLibPath;
      pluginCache.put(pluginKey, plugin);
      Albatross.log("create plugin " + plugin.pluginName() + " success");
      return plugin;
    } catch (Throwable e) {
      reason[0] = DEX_INIT_FAIL;
      Albatross.log("Failed to create plugin: " + pluginClassName + " from " + pluginDexPath, e);
    }
    return null;
  }


}
