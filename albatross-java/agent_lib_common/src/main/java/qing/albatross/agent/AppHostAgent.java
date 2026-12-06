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

import android.app.Application;
import android.content.Context;

import qing.albatross.common.AppMetaInfo;
import qing.albatross.core.Albatross;
import qing.albatross.server.UnixRpcInstance;

/**
 * host-mode（宿主 App 进程里跑 guest App，例如免 root 多开容器）的自举入口。
 *
 * <p>{@link qing.albatross.app.agent.AppInjectAgent} 是 injector 语义：createServer、
 * 覆盖崩溃处理器、按宿主 Application 自动驱动插件回调，直接拿来用会在宿主进程里做出
 * 一堆不该做的事。host-mode 走这里：
 *
 * <pre>
 * AppHostAgent.init(host, flags, guestPkg, guestVersionCode, guestSignature);
 * AlbatrossPlugin plugin = AppHostAgent.loadPlugin(dex, lib, cls, params, flags);
 * // 容器自己在 guest Application 的各个生命周期点调用：
 * AppHostAgent.driveCallbacks(plugin, guestLoader, guestAppClass, guestContext, guestApp);
 * </pre>
 *
 * <p>本类只做"宿主进程内自举 + 显式驱动"，不改 {@code AppInjectAgent} 的 patch/launch/attach
 * 语义，也不要求 root/injector。
 */
public final class AppHostAgent {

  private AppHostAgent() {
  }

  private static volatile boolean pluginMethodRegistered;

  /**
   * 插件 {@code load(UnixRpcInstance)} 用的 owner：host-mode 默认没有 RPC server，
   * {@code registerApi} 在 servers 为空时本来就是空操作（与 injector 没有可用
   * default server 时的行为一致），但插件实现里会直接解引用 agent，所以不能传 null。
   */
  private static final UnixRpcInstance PLUGIN_AGENT = new UnixRpcInstance() {
    @Override
    protected Class<?> getApi() {
      return AppHostAgent.class;
    }
  };

  /** 常用入口：库名固定为 {@code albatross_base}。 */
  public static boolean init(Context host, int initFlags, String guestPkg,
                             long guestVersionCode, String guestSignature) {
    return init(host, "albatross_base", initFlags, guestPkg, guestVersionCode, guestSignature);
  }

  /**
   * 在宿主 App 进程里初始化 Albatross，并把"身份"设成 guest。
   *
   * <ul>
   *   <li>{@code Albatross.loadLibrary(library, initFlags)}（首次加载时自动带
   *       init flags 走 System.loadLibrary + init）；</li>
   *   <li>{@code PluginMessage.registerPluginMethod()}：让插件的 log/send 可用；</li>
   *   <li>{@code AppMetaInfo.setGuest(...)} + {@code setCurrentPackageNameOverride(...)}：
   *       hooker 注解的版本判断、插件里读 packageName/signature 的地方看到 guest。</li>
   * </ul>
   *
   * <p>不安装崩溃处理器（宿主进程的崩溃行为保持不变），不创建 RPC server，不按宿主
   * Application 自动驱动插件回调。可重复调用（第二次只做身份更新）。
   *
   * @param host           宿主 Context（仅用于日志；不属于 guest 身份）
   * @param library        要加载的 Albatross base 库名（默认 {@code albatross_base}）
   * @param initFlags      {@code Albatross.FLAG_*} 组合
   * @param guestPkg       guest 包名；null/空串表示不覆盖身份（仍按宿主）
   * @return Albatross 初始化是否成功
   */
  public static synchronized boolean init(Context host, String library, int initFlags,
                                          String guestPkg, long guestVersionCode,
                                          String guestSignature) {
    if (library == null || library.isEmpty())
      library = "albatross_base";
    if (!Albatross.loadLibrary(library, initFlags)) {
      Albatross.log("AppHostAgent init: Albatross.loadLibrary(" + library + ") fail");
      return false;
    }
    if (!pluginMethodRegistered) {
      try {
        PluginMessage.registerPluginMethod();
        pluginMethodRegistered = true;
      } catch (Throwable e) {
        Albatross.log("AppHostAgent init: registerPluginMethod fail", e);
      }
    }
    if (guestPkg != null && !guestPkg.isEmpty()) {
      AppMetaInfo.setGuest(guestPkg, guestVersionCode, guestSignature);
      Albatross.setCurrentPackageNameOverride(guestPkg);
    }
    String hostPkg = null;
    if (host != null) {
      try {
        hostPkg = host.getPackageName();
      } catch (Throwable ignore) {
      }
    }
    Albatross.log("AppHostAgent init: host=" + hostPkg + ", guest=" + guestPkg
        + ", flags=0x" + Integer.toHexString(initFlags));
    return true;
  }

  /**
   * 加载一个插件 dex 并启用它（{@code appendPlugin} + {@code plugin.load}）。
   *
   * <p>与 {@code AppInjectAgent.appendPlugin} 不同：**不**自动调用四个
   * {@code xxxCall} 回调，guest Application/Context 由容器通过
   * {@link #driveCallbacks} 显式驱动。
   *
   * @param dexPath    插件 dex/apk/jar 路径
   * @param libPath    插件 native 库路径（可 null；.so 由 DexClassLoader 的 librarySearchPath 找到）
   * @param className  插件主类名
   * @param params     字符串参数
   * @param flags      {@code AlbatrossPlugin} 的 flags
   * @return 成功返回插件实例；失败/null dex 返回 null（不抛异常）
   */
  public static AlbatrossPlugin loadPlugin(String dexPath, String libPath, String className,
                                           String params, int flags) {
    if (dexPath == null || dexPath.isEmpty() || className == null || className.isEmpty()) {
      Albatross.log("AppHostAgent.loadPlugin: empty dex/class");
      return null;
    }
    DynamicPluginManager manager = DynamicPluginManager.getInstance();
    int[] reason = new int[1];
    AlbatrossPlugin plugin = manager.appendPlugin(dexPath, libPath, className, params, flags, reason);
    if (plugin == null) {
      if (reason[0] == Const.DEX_ALREADY_LOAD) {
        // appendPlugin 已把缓存里的实例 enable 并按需更新参数，直接返回，避免再次
        // 调 load()（插件重写的 load 可能会重复注册 RPC/API）。
        plugin = manager.getPlugin(dexPath, className);
        if (plugin != null) {
          Albatross.log("AppHostAgent.loadPlugin: already loaded " + className);
          return plugin;
        }
      }
      Albatross.log("AppHostAgent.loadPlugin fail: reason=" + reason[0] + ", class=" + className);
      return null;
    }
    if (!plugin.load(PLUGIN_AGENT)) {
      Albatross.log("AppHostAgent.loadPlugin: plugin.load fail " + className);
      return null;
    }
    return plugin;
  }

  /**
   * 按 injector 的顺序驱动四个插件回调（每个 {@code xxxCall} 自己保证只生效一次）。
   *
   * <p>容器在 guest App 的对应时点调用：newApplication 之前、afterNewApplication、
   * 以及 guest {@code Application.onCreate} 前后。参数可以是 guest 的 ClassLoader /
   * Context / Application；宿主的不会被自动传入。
   */
  public static void driveCallbacks(AlbatrossPlugin plugin, ClassLoader guestLoader,
                                    String guestAppClass, Context guestContext,
                                    Application guestApplication) {
    if (plugin == null || !plugin.isEnable())
      return;
    plugin.beforeNewApplicationCall(guestLoader, guestAppClass, guestContext);
    plugin.afterNewApplicationCall(guestApplication);
    plugin.beforeApplicationCreateCall(guestApplication);
    plugin.afterApplicationCreateCall(guestApplication);
  }

  /** 只更新 guest 身份（不触发插件回调）；等价于 {@code AppMetaInfo.setGuest}。 */
  public static void setGuestMeta(String pkg, long versionCode, String signature) {
    AppMetaInfo.setGuest(pkg, versionCode, signature);
  }

  /** 清掉 guest 身份（AppMetaInfo 与 packageName override）。 */
  public static void clearGuestMeta() {
    AppMetaInfo.clearGuest();
    Albatross.setCurrentPackageNameOverride(null);
  }

  /** 插件 load() 用的 owner（没有 server 时 registerApi 为空操作）。 */
  static UnixRpcInstance pluginAgent() {
    return PLUGIN_AGENT;
  }
}
