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

import qing.albatross.core.Albatross;
import qing.albatross.server.UnixRpcInstance;

public abstract class AlbatrossPlugin {

  /** plugin_lib 的 api 表入口符号；入口签名与 load_lib 的 entry 相同
   *  （int entry(const AlbatrossApi *api, void *server)）。自定义入口名的插件在
   *  构造器里改这个字段即可。 */
  public static final String DEFAULT_NATIVE_ENTRY_SYMBOL = "albatross_plugin_entry";

  protected String params;
  protected int flags;
  protected String libName;
  protected boolean enable;
  /** 插件 native so 的完整路径。DynamicPluginManager 会填（plugin_lib 原样路径）；
   *  自定义加载链路可手工设置。为空时用 "lib" + libName + ".so" 按 maps 子串查找。 */
  public String libPath;
  /** 分发 api 表时查找的入口符号；见 {@link #DEFAULT_NATIVE_ENTRY_SYMBOL}。 */
  public String nativeEntrySymbol = DEFAULT_NATIVE_ENTRY_SYMBOL;


  public boolean hasFlags(int flags) {
    return (this.flags & flags) != 0;
  }

  public AlbatrossPlugin(String libName, String params, int flags) {
    this.params = params;
    this.flags = flags;
    this.libName = libName;
  }

  public String pluginName() {
    return this.getClass().getName();
  }

  public void loadLibrary(String libName) {
//    System.loadLibrary(libName); //The plugin only needs to remove the comments
    throw new RuntimeException("Plugins containing the so library must implement the loadLibrary method");
  }

  /**
   * 插件 so 的实际加载入口。
   *
   * <p>零 ClassLoader 装载（Route A）下没有"插件自己的 loader"，也就没有它那条
   * librarySearchPath —— {@code System.loadLibrary(短名)} 只会去 app loader 的
   * native 目录里找，找不到插件 so。所以默认按绝对路径 {@code System.load(libPath)}；
   * 插件自己覆写了 {@link #loadLibrary(String)} 的（例如测试夹具用
   * {@code System.loadLibrary} 从 APK 的 nativeLibraryDir 取）继续尊重覆写。
   *
   * <p>没有改成"把 libDir 塞进目标 loader 的 nativeLibraryDirectories"：
   * {@code DexPathList.toString()} 会打印 nativeLibraryDirectories，那等于把插件 so
   * 的目录写进被检测方 dump 的那一行。
   */
  private void loadPluginLibrary(String libName) {
    if (!overridesLoadLibrary() && libPath != null && libPath.length() > 0) {
      System.load(libPath);
      return;
    }
    loadLibrary(libName);
  }

  private boolean loadLibraryOverridden;
  private boolean loadLibraryOverrideChecked;

  private boolean overridesLoadLibrary() {
    if (!loadLibraryOverrideChecked) {
      loadLibraryOverrideChecked = true;
      try {
        loadLibraryOverridden = getClass().getMethod("loadLibrary", String.class)
            .getDeclaringClass() != AlbatrossPlugin.class;
      } catch (Throwable t) {
        loadLibraryOverridden = false;
      }
    }
    return loadLibraryOverridden;
  }


  public boolean load(UnixRpcInstance agent) {
    try {
      if (libName != null) {
        loadPluginLibrary(libName);
        if (!dispatchNativeEntry())
          return false;
      }
      this.enable = true;
      return parseParams(params, flags);
    } catch (Throwable e) {
      this.enable = false;
      Albatross.log("plugin load err", e);
      return false;
    }
  }

  /**
   * System.loadLibrary 成功后把 AlbatrossApi 表交给插件 so。入口签名与 load_lib 的
   * entry 一致：{@code int entry(const AlbatrossApi *api, void *server)}。
   *
   * <p>框架按“已加载副本”解析（不二次 dlopen）：注入链路里部署库名随机，插件 so 又
   * 加载在 app 的 classloader namespace，按名字 dlopen/链接都不可靠。入口不存在 =
   * 纯 Java 插件 / 只用 JNI 的 so，合法；没找到已加载副本也只告警放行；只有 entry
   * 明确拒绝（返回非 0，例如 AlbatrossApiCheck 判定宿主库太旧）才让插件加载失败，
   * 避免“Java 部分装上了、native 部分没装上”的半残状态。
   */
  private boolean dispatchNativeEntry() {
    String path = libPath != null ? libPath : "lib" + libName + ".so";
    int result;
    try {
      result = Albatross.dispatchPluginEntry(path, nativeEntrySymbol);
    } catch (UnsatisfiedLinkError | NoSuchMethodError e) {
      /* 版本错位（新 agent dex + 旧部署库 / 旧的 framework 类副本）：对端还没有
       * dispatchPluginEntry。按“这个能力不存在”处理，插件照常加载——不能因为新增
       * 能力把老组合一锅端。 */
      Albatross.log("plugin native entry dispatch unavailable (old native lib?): " + path);
      return true;
    }
    if (result == Albatross.PLUGIN_ENTRY_OK)
      return true;
    if (result > 0) {
      Albatross.log("plugin native entry not dispatched(" + result + "): " + path
          + " symbol=" + nativeEntrySymbol + " (no loaded native lib? pure java plugin?)");
      return true;
    }
    this.enable = false;
    Albatross.log("plugin native entry rejected(" + (-result) + "): " + path
        + " symbol=" + nativeEntrySymbol + " (host api version/struct_size mismatch?)");
    return false;
  }

  public boolean beforeApplicationCreateCall;

  public final boolean beforeApplicationCreateCall(Application application) {
    if (!enable)
      return false;
    if (!beforeApplicationCreateCall) {
      beforeApplicationCreateCall = true;
      Albatross.log("call plugin " + pluginName() + " beforeApplicationCreate");
      try {
        beforeApplicationCreate(application);
      } catch (Throwable e) {
        Albatross.log("call plugin " + pluginName() + " beforeApplicationCreate err", e);
      }
      return true;
    } else {
      Albatross.log("skip call plugin " + pluginName() + " beforeApplicationCreate");
      return false;
    }
  }

  public void beforeApplicationCreate(Application application) {
  }

  public boolean beforeMakeApplicationCall;

  public void beforeMakeApplication() {
  }

  public boolean beforeNewApplicationCall;

  public final synchronized boolean beforeNewApplicationCall(ClassLoader cl, String className, Context context) {
    if (!enable)
      return false;
    if (!beforeNewApplicationCall) {
      beforeNewApplicationCall = true;
      Albatross.log("call plugin " + pluginName() + " beforeNewApplication");
      try {
        beforeNewApplication(cl, className, context);
      } catch (Throwable e) {
        Albatross.log("call plugin " + pluginName() + " beforeNewApplication err", e);
      }
      return true;
    } else {
      Albatross.log("skip call plugin " + pluginName() + " beforeNewApplication");
    }
    return false;
  }

  public void beforeNewApplication(ClassLoader cl, String className, Context context) {

  }

  public boolean afterNewApplicationCall;

  public final boolean afterNewApplicationCall(Application application) {
    if (!enable)
      return false;
    synchronized (this) {
      if (!afterNewApplicationCall) {
        afterNewApplicationCall = true;
      } else {
        Albatross.log("skip call plugin " + pluginName() + " afterNewApplication");
        return false;
      }
    }
    Albatross.log("call plugin " + pluginName() + " afterNewApplication");
    try {
      afterNewApplication(application);
    } catch (Throwable e) {
      Albatross.log("call plugin " + pluginName() + " afterNewApplication err", e);
    }
    return true;
  }

  public void afterNewApplication(Application application) {

  }

  public boolean parseParams(String params, int flags) {
    return true;
  }

  public void onAttachSystem(Application application) {
  }

  public void onConfigChange(String config, int flags) {
    this.params = config;
    this.flags = flags;
    if (this.enable)
      parseParams(config, flags);
  }

  public void unload() {
    disable();
  }

  public void disable() {
    this.enable = false;
    Albatross.log("plugin " + this.pluginName() + " disable");
    parseParams(null, 0);
  }

  public void enable() {
    this.enable = true;
    parseParams(params, flags);
  }

  public boolean isEnable() {
    return this.enable;
  }


  public boolean afterApplicationCreateCall;

  public final synchronized boolean afterApplicationCreateCall(Application application) {
    if (!enable)
      return false;
    if (!afterApplicationCreateCall) {
      afterApplicationCreateCall = true;
      Albatross.log("call plugin " + pluginName() + " afterApplicationCreate");
      try {
        afterApplicationCreate(application);
      } catch (Throwable e) {
        Albatross.log("call plugin " + pluginName() + " afterApplicationCreate err", e);
      }
      return true;
    } else {
      Albatross.log("skip call plugin " + pluginName() + " afterApplicationCreate");
    }
    return false;
  }

  public void afterApplicationCreate(Application application) {
  }


  // native avoid inline
  public native void send(String msg);

  //native avoid inline
  public native void send(String msg, Throwable tr);

  public native void log(String msg);

  public int getFlags() {
    return flags;
  }
}
