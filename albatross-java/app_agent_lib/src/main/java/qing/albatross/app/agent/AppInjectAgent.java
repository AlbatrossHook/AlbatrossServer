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
package qing.albatross.app.agent;

import static qing.albatross.agent.Const.CLEANUP_LOG;
import static qing.albatross.agent.Const.DEX_ALREADY_LOAD;
import static qing.albatross.agent.Const.DEX_LOAD_FAIL;
import static qing.albatross.agent.Const.FLAG_LOG;
import static qing.albatross.agent.Const.REDIRECT_LOG;

import android.annotation.SuppressLint;
import android.app.Application;
import android.app.Instrumentation;
import android.content.Context;
import android.content.pm.ApplicationInfo;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.lang.reflect.Member;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.Map;

import qing.albatross.agent.AlbatrossPlugin;
import qing.albatross.agent.DynamicPluginManager;
import qing.albatross.agent.InjectAgentBase;
import qing.albatross.agent.PluginMessage;
import qing.albatross.annotation.ConstructorBackup;
import qing.albatross.annotation.ConstructorHook;
import qing.albatross.annotation.DefOption;
import qing.albatross.annotation.ExecutionOption;
import qing.albatross.annotation.FuzzyMatch;
import qing.albatross.annotation.MethodBackup;
import qing.albatross.annotation.MethodHook;
import qing.albatross.annotation.StaticMethodBackup;
import qing.albatross.annotation.StaticMethodHook;
import qing.albatross.annotation.TargetClass;
import qing.albatross.app.agent.thread.ThreadHook;
import qing.albatross.app.agent.thread.ThreadPoolExecutorH;
import qing.albatross.app.agent.thread.ThrowableH;
import qing.albatross.common.AppMetaInfo;
import qing.albatross.common.ThreadConfig;
import qing.albatross.core.Albatross;
import qing.albatross.core.InstructionListener;
import qing.albatross.core.InvocationContext;
import qing.albatross.exception.AlbatrossErr;
import qing.albatross.nativehook.AlbNative;
import qing.albatross.nativehook.SearchCallback;
import qing.albatross.reflection.ReflectUtils;
import qing.albatross.server.JsonFormatter;
import qing.albatross.server.UnixRpcServer;
import qing.albatross.tracker.DefaultSinker;
import qing.albatross.tracker.EmptySinker;
import qing.albatross.tracker.EventType;
import qing.albatross.tracker.KeyWordSinker;
import qing.albatross.tracker.OceanLogger;
import qing.albatross.tracker.OceanSinker;
import qing.albatross.tracker.OceanTracker;
import qing.albatross.tracker.StringSinker;

public class AppInjectAgent extends InjectAgentBase implements AppApi {

  /**
   * 装钩时的内联防护参数。
   * <p>
   * 阈值 32 = ART 的 kDefaultInlineMaxCodeUnits（小于它就是防护空洞）。
   * 调用方发现必须**异步**：launch/attach 期间这些 hook 装在主线程上，而"把 app 里所有含调用点
   * 的类加载起来 + decompile"在大 app（doubao）上是秒级×几十个靶，同步做会把 app agent 的
   * init RPC（10s）拖超时，表现为 launch 注入失败。装钩本身仍然同步生效（entry 已换、
   * 未来的内联已被 dontbother + TryBuildAndInline 钩子挡住），异步补的只是撤销**装钩前**
   * 已经存在的内联副本。
   * 大 dex 全扫会触发 inline hook 的扫描风暴，这里用类名直查跳过全扫。
   */
  private static void enableInlinePrevent() {
    Albatross.setInlineMaxCodeUnits(32);
    Albatross.setInlinePreventAsync(true);
  }


  public static AppInjectAgent v() {
    return SingletonHolder.instance;
  }

  private AppInjectAgent() {
  }


  @Override
  public native void onLibLoad(String lib, String threadName);

  @Override
  public boolean traceCall(boolean onlyMainThread) {
    return tryTrace(new DefaultSinker(onlyMainThread), onlyMainThread, EventType.CALL);
  }

  @Override
  public boolean traceReturn(boolean onlyMainThread, int externFlags) {
    return tryTrace(new DefaultSinker(onlyMainThread), onlyMainThread, EventType.RETURN | externFlags);
  }

  @Override
  public boolean stopTrace() {
    if (!onlyMainThread)
      return OceanTracker.stopTraceGlobal();
    else {
      if (sinker != null) {
        Boolean[] res = new Boolean[]{null};
        Albatross.getMainHandler().post(() -> {
          boolean result = OceanTracker.stopTraceMe();
          synchronized (res) {
            res[0] = result;
            res.notify();
          }
        });
        synchronized (res) {
          try {
            if (res[0] == null)
              res.wait(15000);
          } catch (InterruptedException ignore) {
          }
        }
        return res[0] != null ? res[0] : false;
      }
      return false;
    }
  }

  OceanSinker sinker;
  boolean onlyMainThread;

  @Override
  public boolean traceKeyword(String keyword, boolean mainThread) {
    return tryTrace(new KeyWordSinker(keyword), mainThread, EventType.CALL);
  }

  @Override
  public boolean changeTraceKeyword(String keyword) {
    if (sinker == null) {
      return false;
    }
    if (sinker instanceof KeyWordSinker keyWordSinker) {
      keyWordSinker.changeKeyWord(keyword);
    }
    return false;
  }

  private boolean tryTrace(OceanSinker sinker, boolean mainThread, int event) {
    if (!OceanTracker.init(0))
      return false;
    if (OceanTracker.isCurrentThreadTraced())
      return false;
    if (mainThread) {
      /* 没有 ActivityThread 的进程(load_jvm 之后的原生宿主/无 Activity 环境):
       * getMainHandler() 会 NPE, 也没有可投递的主线程 —— 主线程追踪不可用。 */
      if (Albatross.mainHandlerOrNull() == null)
        return false;
      Boolean[] result = new Boolean[]{null};
      Albatross.getMainHandler().post(() -> {
        if (OceanTracker.traceMe(sinker, event)) {
          synchronized (result) {
            result[0] = true;
            result.notify();
          }
          OceanTracker.syncTrace();
          this.sinker = sinker;
          onlyMainThread = true;
        } else {
          synchronized (result) {
            result[0] = false;
            result.notify();
          }
        }
      });
      synchronized (result) {
        if (result[0] == null) {
          try {
            result.wait(5000);
          } catch (InterruptedException ignore) {
          }
        }
      }
      return result[0] != null ? result[0] : false;
    } else {
      boolean result = OceanTracker.traceGlobal(sinker, event);
      if (result) {
        OceanTracker.syncTrace();
        this.sinker = sinker;
        onlyMainThread = false;
      }
      return result;
    }
  }

  @Override
  public boolean traceString(String keyword, boolean mainThread) {
    return tryTrace(new StringSinker(keyword), mainThread, EventType.CALL);
  }

  @Override
  public boolean traceTest(boolean mainThread) {
    return tryTrace(new EmptySinker(), mainThread, EventType.CALL);
  }

  @Override
  public int traceCount() {
    if (sinker == null)
      return 0;
    return sinker.callCount;
  }

  @Override
  public void setTraceScope(int traceScope) {
    if (OceanTracker.init(0))
      OceanTracker.setTraceScope(traceScope);
  }

  @Override
  public void setTraceTimeout(int timeoutMs) {
    // 追踪窗口配置是进程级的, 任意线程可调; 追踪进行中调用从现在起重新计时
    OceanTracker.setTraceTimeout(timeoutMs);
  }

  @Override
  public void setTraceMaxEvents(int maxEvents) {
    OceanTracker.setTraceMaxEvents(maxEvents);
  }

  @Override
  public String traceStatus() {
    boolean running = OceanTracker.isTraceRunning();
    int reason = OceanTracker.getStopReason();
    /*
     * 窗口已过但目标线程空闲、事件回调还没触发时在这里补停:
     * 主线程追踪要在主线程上停(与 stopTrace 同一路径), 全局追踪任意线程可停。
     */
    if (running && OceanTracker.windowStopReason(-1) != OceanTracker.REASON_NONE) {
      reason = OceanTracker.windowStopReason(-1);
      OceanTracker.noteStopReason(reason);
      /*
       * 只投递停止请求不等待: 主线程可能正忙于被追踪的代码, 别把 RPC 线程卡住。
       * 没有 ActivityThread(原生宿主)时没有可投递的主线程, 只能就地停(同
       * OceanTracker.requestStop 的降级路径)。
       */
      if (!onlyMainThread)
        OceanTracker.stopTraceGlobal();
      else if (Albatross.mainHandlerOrNull() != null)
        Albatross.getMainHandler().post(OceanTracker::stopTraceMe);
      else
        OceanTracker.stopTraceMe();
      running = OceanTracker.isTraceRunning();
    }
    /* events 用窗口计数(所有事件类型); sinker.callCount 只计 CALL/RETURN,
     * 配了 exec/block/字段事件时会少报。sinker 计数另有 traceCount() RPC。 */
    int events = OceanTracker.getWindowEventCount();
    StringBuilder sb = new StringBuilder(160);
    sb.append("{\"running\":").append(running)
        .append(",\"mode\":\"").append(onlyMainThread ? "main" : "global").append('"')
        .append(",\"stop_reason\":").append(reason)
        .append(",\"stop_reason_name\":\"").append(OceanTracker.stopReasonName(reason)).append('"')
        .append(",\"timeout_ms\":").append(OceanTracker.getTraceTimeout())
        .append(",\"max_events\":").append(OceanTracker.getTraceMaxEvents())
        .append(",\"elapsed_ms\":").append(OceanTracker.getWindowElapsedMs())
        .append(",\"events\":").append(events);
    /* 追踪输出队列状态：blocked>0 = 写线程跟不上（事件被背压），
     * dropped>0 = 写线程停摆后发生退化丢弃。排查"日志丢没丢"直接看这两个数。 */
    long[] logStats = PluginMessage.logQueueStats();
    if (logStats != null) {
      sb.append(",\"log_blocked\":").append(logStats[0])
          .append(",\"log_blocked_ms\":").append(logStats[1])
          .append(",\"log_dropped\":").append(logStats[2])
          .append(",\"log_pending\":").append(logStats[3]);
    }
    sb.append('}');
    return sb.toString();
  }

  @Override
  public int traceJavaMethod(String className, String methodName, int numArgs, String args,
                             int events, int timeoutMs, int maxEvents) {
    return JavaMethodTrace.install(className, methodName, numArgs, args, events, timeoutMs, maxEvents);
  }

  @Override
  public boolean untraceJavaMethod(String className, String methodName, int numArgs, String args) {
    return JavaMethodTrace.untrace(className, methodName, numArgs, args);
  }

  @Override
  public String javaMethodTraceStatus() {
    return JavaMethodTrace.status();
  }

  @Override
  public boolean addNotTracePackage(String pkg) {
    return OceanTracker.addWhitePackage(pkg);
  }


  @Override
  public void seLogger(String logDir, String baseName, boolean cleanOld) {
    PluginMessage.setLogger(logDir, baseName, cleanOld);
  }

  @Override
  public void flushLog() {
    PluginMessage.flushLog();
  }

  @Override
  public boolean redirectAppLog(String fileName) {
    return PluginMessage.redirectLog(fileName);
  }

  @Override
  public boolean finishRedirectAppLog() {
    if (PluginMessage.cancelRedirectLog()) {
      PluginMessage.log("rollingLogger finish app log mark");
      Albatross.log("Albatross.log finish app log mark");
      return true;
    }
    return false;
  }

  @Override
  public String getModules(boolean includeSys) {
    List<Object> list = new ArrayList<>();
    AlbNative.enumerateModules((path, addr, offset, idx) -> {
      if (!includeSys) {
        if (!path.startsWith("/data/"))
          return true;
      }
      list.add(new Object[]{path, addr, offset});
      return true;
    });
    return JsonFormatter.fmt(list);
  }


  @Override
  public void watchFunc(String symbol, long address) {
    AlbNative.watchFunc(symbol, address);
  }

  @Override
  public boolean traceNativeFunction(String libName, String symbol, long address,
      int timeoutMs, int maxEvents, int flags, String logPath) {
    String path = logPath;
    if (path == null) {
      // 默认落盘到应用 files/native 下, 时间戳命名防覆盖
      path = new File(nativeLogDir(),
          "native_trace_" + new SimpleDateFormat("yyyyMMdd_HHmmss_SSS", Locale.US).format(new Date())
              + ".log").getAbsolutePath();
    }
    return AlbNative.stalkerTraceFunction(libName, symbol, address, timeoutMs, maxEvents, flags, path);
  }

  @Override
  public boolean stopNativeTrace() {
    return AlbNative.stalkerTraceStop();
  }

  @Override
  public String nativeTraceStatus() {
    return AlbNative.stalkerTraceStatus();
  }

  @Override
  public String nativeTraceDump(int maxBytes) {
    return AlbNative.stalkerTraceDump(maxBytes);
  }

  /**
   * native 日志/trace 落盘目录: 应用 files/native(无 Application 时按包名兜底)
   */
  private static File nativeLogDir() {
    Application application = Albatross.currentApplication();
    File logDir;
    if (application == null) {
      String packageName = AppMetaInfo.packageName;
      logDir = new File("/data/data/" + packageName + "/files/native");
    } else {
      logDir = new File(application.getFilesDir(), "native");
    }
    if (!logDir.exists()) {
      logDir.mkdirs();
    }
    return logDir;
  }

  @Override
  public void initNativeLog() {
    final SimpleDateFormat DATE_FORMAT = new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.getDefault());
    String today = DATE_FORMAT.format(new Date());
    AlbNative.hookInit(new File(nativeLogDir(), today + ".txt").getAbsolutePath());
  }

  static SearchCallback loadCallback;

  @Override
  public void watchLibraryLoad(boolean on) {
    if (on) {
      if (loadCallback == null) {
        loadCallback = (libName, handler_ptr, flags, idx) -> {
          if (loadCallback == null)
            return false;
          onLibLoad(libName, ThreadConfig.myId());
          return true;
        };
        AlbNative.registerLibraryCallback(loadCallback, null);
      }
    } else {
      loadCallback = null;
    }
  }


  static class SingletonHolder {
    @SuppressLint("StaticFieldLeak")
    static AppInjectAgent instance = new AppInjectAgent();
  }


  /**
   * 将崩溃异常写入本地文件，所有日志统一放在同一个文件夹
   */
  private static void writeCrashLogToLocal(Context context, String threadName, Throwable throwable) {
    SimpleDateFormat sdf = new SimpleDateFormat("yyyyMMdd_HHmmss_SSS", Locale.US);
    String timeStr = sdf.format(new Date());

    // 统一崩溃日志根目录，不再按日期分分子文件夹
    File logDir;
    if (context != null)
      logDir = new File(context.getFilesDir(), "crash_logs");
    else if (AppMetaInfo.packageName != null) {
      logDir = new File("/data/data/" + AppMetaInfo.packageName + "/files/crash_logs");
    } else {
      Albatross.log("crash log create failed");
      return;
    }
    if (!logDir.exists()) {
      boolean mkdirSuccess = logDir.mkdirs();
      if (!mkdirSuccess) {
        Albatross.log("crash log directory create failed: " + logDir.getAbsolutePath());
        return;
      }
    }
    // 独立文件：crash_时间戳.log，每条崩溃单独一个文件
    File crashFile = new File(logDir, "crash_" + timeStr + ".log");
    // try-with-resources 自动关闭IO流
    try (FileOutputStream fos = new FileOutputStream(crashFile);
         OutputStreamWriter osw = new OutputStreamWriter(fos, StandardCharsets.UTF_8);
         PrintWriter printWriter = new PrintWriter(osw)) {
      printWriter.println("=============================================");
      printWriter.println("Crash Time: " + timeStr);
      printWriter.println("Crash Thread: " + threadName);
      printWriter.println("=============================================");
      throwable.printStackTrace(printWriter);
      printWriter.flush();

    } catch (Exception ioException) {
      Albatross.log("write crash log file failed", ioException);
    }
  }


  /* 平台白名单 handler 的定义与判据在 UncaughtHandlerCapture（纯逻辑、host JVM 可单测）：
   * ThreadHook 的 set 钩子也要用它来判断"这次 set 是平台自己在装 handler，必须真装"，
   * 单一真源避免两处漂移。这里保留同名包装让调用点/文档坐标不变。 */
  private static boolean isPlatformUncaughtHandler(Thread.UncaughtExceptionHandler handler) {
    return UncaughtHandlerCapture.isPlatformHandler(handler);
  }

  /* resetExceptionHandler() 在注入与 Application 创建各阶段会被调用多次，原 handler 只能
   * 记录"第一次覆盖前的平台 handler"：每次重抓会把上一次自己的 handler 记进来 ⇒ 崩溃时
   * 自调用（无限递归）。originalUncaughtHandler 非空即已抓到，之后不再改。 */
  private static final Object crashHandlerLock = new Object();
  private static volatile Thread.UncaughtExceptionHandler crashHandler;
  private static volatile Thread.UncaughtExceptionHandler originalUncaughtHandler;
  /* 注入前进程里的真实 default handler（平台 handler，或 app 在注入前自己注册的）。
   * 只用于让 app 调 Thread.getDefaultUncaughtExceptionHandler() 时看到"我们没来过"的值
   * （ThreadHook 的 get 影子值），**绝不调用它**。 */
  private static volatile Thread.UncaughtExceptionHandler preExistingUncaughtHandler;
  private static volatile boolean preExistingCaptured;
  /* 注入时被我们顶掉的非平台 handler（app 自己的上报 handler），只用于崩溃时打一行日志，
   * 永不调用。 */
  private static volatile String skippedAppHandlerName;

  /**
   * 记录被我们覆盖前的真实 handler（幂等，每次 reset 都可调用）：
   * <ul>
   *   <li>{@code preExistingUncaughtHandler}：第一次见到的**合格** handler（平台或 app 的），
   *       只用于 app 调 get 时的影子值，永不调用；</li>
   *   <li>{@code originalUncaughtHandler}：只收白名单里的平台类，崩溃时唯一允许回调的对象。
   *       当前是 app handler 就不记录（保持 null），崩溃时也就绝不会回调它。</li>
   * </ul>
   * 注入太早（系统 handler 还没装好，拿到 null）时下次 reset 会再试；已抓到就不再改。
   * 拿到 null 或我们自己的 CrashHandler 时**什么都不写**（尤其不能置 preExistingCaptured），
   * 否则会把"注入前 handler"冻死在坏值上，平台 handler 之后再也采纳不进来——崩溃时
   * FATAL/dropbox 整链消失（2026-11-12 审核 P1 第 2 条）。判断逻辑在
   * {@link UncaughtHandlerCapture#plan}（纯逻辑，host JVM 单测覆盖）。
   */
  private static void captureOriginalUncaughtHandler() {
    if (originalUncaughtHandler != null && preExistingCaptured)
      return;
    /* 必须读**真实字段**（ThreadHook.realDefaultHandler）：get 钩子装好后
     * Thread.getDefaultUncaughtExceptionHandler() 返回的是 app 可见影子值，影子值一旦被
     * 冻结成 null（注入早于平台 handler 安装），平台 handler 就永远记不下来——崩溃时
     * FATAL/dropbox 整链消失。 */
    Thread.UncaughtExceptionHandler current = ThreadHook.realDefaultHandler();
    UncaughtHandlerCapture.Plan plan = UncaughtHandlerCapture.plan(current,
        isPlatformUncaughtHandler(current), CrashHandler.class.getName(), preExistingCaptured,
        originalUncaughtHandler != null, skippedAppHandlerName);
    if (plan == null)
      return;
    if (plan.capturePreExisting) {
      preExistingCaptured = true;
      preExistingUncaughtHandler = plan.preExisting;
    }
    if (plan.original != null)
      originalUncaughtHandler = plan.original;
    if (plan.skippedAppHandlerName != null)
      skippedAppHandlerName = plan.skippedAppHandlerName;
  }

  /**
   * app 视角的默认 handler：注入前进程里的真实 handler（平台 handler，或 app 在注入前
   * 自己注册的那个）。app 后续的 set 由 ThreadHook 记影子值，优先级更高。
   */
  private static Thread.UncaughtExceptionHandler appVisibleDefaultHandler() {
    if (originalUncaughtHandler != null)
      return originalUncaughtHandler;
    return preExistingCaptured ? preExistingUncaughtHandler : null;
  }

  /* ThreadHook（get/set 影子值）必须在**装 CrashHandler 之前**装好：
   *   - launch 走 init()（setArgV0 的 requestWait，主线程、Application 创建之前）；
   *   - attach 没有 setArgV0/init 链，只能在这里装——否则 resetExceptionHandler() 真实装好
   *     CrashHandler 后，app 一次 Thread.getDefaultUncaughtExceptionHandler() 就拿到
   *     …AppInjectAgent$CrashHandler（类名即注入证据）。
   * **默认装，不跟 FLAG_ANTI_DETECTION**（2026-11-12 审核 P1 第 3 条）：
   *   - CrashHandler 是无条件安装的（落本地崩溃日志、崩溃时只回调平台白名单 handler 是
   *     框架的基本行为，与反检测无关），所以"app 不该看见我们"也必须无条件成立——否则
   *     默认部署（ANTI_DETECTION 关）下 get 直接返回 AppInjectAgent$CrashHandler；
   *   - set 影子值同时也是崩溃硬约定的一半：app 自己注册的 handler 只记不用，绝不能让它
   *     真的装进 Thread 字段——否则崩溃会先交给 app 的上报 handler，框架的崩溃处理和系统的
   *     FATAL/dropbox 都不跑。反检测只是顺带收益，不是这条的必要条件。
   * 平台自己的 handler 安装例外（见 ThreadHook.setDefaultUncaughtExceptionHandler$Hook）：
   * 它是白名单对象，必须真的装进字段，我们下一次 reset 再采纳并顶回来。
   * 幂等；失败只记日志，不阻断注入。 */
  private static volatile boolean threadHookReady;

  private static void ensureThreadHook(String where) {
    if (threadHookReady)
      return;
    try {
      int res = Albatross.hookClass(ThreadHook.class);
      /* res 是成功装上的钩子数：0 表示一个都没装（框架未 init 等），不能置 hooked ——
       * realDefaultHandler() 走 backup 时那是未绑定的 native 桩（调用即崩）。
       * CLASS_ALREADY_HOOK 也只说明"类之前装过/部分装过"，**不代表**这个实例的 backup
       * 已经绑定（线上出现过 ALREADY + backup 未绑，第一个 get 直接 ULE）。
       * 所以置位交给 ThreadHook.markHooked()：它会先探测 backup 真能调用，失败返回
       * false、hooked 保持 false，realDefaultHandler 走影子值而不是打死进程。 */
      boolean hooked = false;
      if (res > 0 || res == Albatross.CLASS_ALREADY_HOOK) {
        hooked = ThreadHook.markHooked();
        if (hooked) {
          threadHookReady = true;
        }
      }
      Albatross.log("hook ThreadHook(" + where + ") result:" + res
          + (res > 0 || res == Albatross.CLASS_ALREADY_HOOK
          ? (hooked ? " backup:ready" : " backup:UNBOUND, keep hooked=false") : ""));
    } catch (Throwable e) {
      Albatross.log("hook ThreadHook(" + where + ") fail", e);
    }
  }

  private static void resetExceptionHandler() {
    /* 影子值钩子要先于 CrashHandler 真实安装：attach 路径没有 init()，这里是唯一时机。 */
    ensureThreadHook("reset");
    // 每次进来都补抓一次（幂等）：注入早于系统 handler 安装时，后续 reset 还能拿到。
    captureOriginalUncaughtHandler();
    Thread.UncaughtExceptionHandler handler = crashHandler;
    if (handler == null) {
      synchronized (crashHandlerLock) {
        handler = crashHandler;
        if (handler == null) {
          handler = new CrashHandler();
          crashHandler = handler;
        }
      }
    }
    /* 先喂 app 可见的默认值（装钩前/注入前的 handler），再装真实 handler：顺序反了的话
     * ThreadHook 首次类初始化会把我们自己的 CrashHandler 当成"系统默认"记下来。 */
    ThreadHook.setInitialDefaultHandler(appVisibleDefaultHandler());
    /* 真实安装走 ThreadHook：装钩后直接调 Thread.setDefaultUncaughtExceptionHandler 会被
     * set 钩子当成 app 的注册吞掉。 */
    ThreadHook.installDefaultHandler(handler);
  }

  /**
   * 崩溃处理：① 先落本地 crash log（系统 handler 会直接杀进程，之后没机会写）
   * ② 只有原 handler 是白名单里的平台 handler 才交还给它，让 AndroidRuntime/AMS 正常
   * 记录 FATAL EXCEPTION 与 data_app_crash 并走系统崩溃流程（它自己会杀进程）；
   * app 注册的 handler 一律不调用（只打一行日志），避免把异常上报给 app。
   * ③ 拿不到平台 handler、或它异常返回（正常实现 finally 里 killProcess）时，用旧的
   * sleep + System.exit 兜底。
   * 每一步单独 try/catch：崩溃处理自己再抛异常会让进程以更难诊断的方式死掉。
   */
  private static final class CrashHandler implements Thread.UncaughtExceptionHandler {
    @Override
    public void uncaughtException(Thread t, Throwable e) {
      try {
        Context context = Albatross.currentApplication();
        writeCrashLogToLocal(context, t.getName(), e);
      } catch (Throwable ignored) {
      }
      try {
        Albatross.log("exception occur:" + t.getName(), e);
      } catch (Throwable ignored) {
      }
      Thread.UncaughtExceptionHandler original = originalUncaughtHandler;
      if (isPlatformUncaughtHandler(original)) {
        try {
          original.uncaughtException(t, e);
        } catch (Throwable ignored) {
          // 系统 handler 自身失败（如系统进程已死）：继续走兜底退出
        }
      } else {
        // 注入时默认 handler 是 app 自己的（正在被我们顶掉），绝不回调它；
        // 没有平台 handler 可用就只能走下面的 sleep + exit 兜底。
        try {
          Albatross.log("skip non-platform uncaught handler: "
              + (skippedAppHandlerName != null ? skippedAppHandlerName : "none")
              + " (thread " + t.getName() + ")");
        } catch (Throwable ignored) {
        }
      }
      try {
        Thread.sleep(1200);
      } catch (InterruptedException ex) {
        Thread.currentThread().interrupt();
      }
      System.exit(1);
    }
  }

  static void checkAppCreate() {
    Application application = Albatross.currentApplication();
    if (application != null) {
      InstrumentationConstructorHook.checkApplicationCreate();
    } else if (!isNewApplication) {
      Albatross.getMainHandler().postDelayed(AppInjectAgent::checkAppCreate, 1000);
    }
  }


  @TargetClass(className = "android.app.ContextImpl", targetExec = ExecutionOption.DO_NOTHING)
  static class ContextImpl {
    @StaticMethodBackup
    static native Context createAppContext(@FuzzyMatch Object mainThread, Albatross.LoadedApk packageInfo);

    static {
      int r = Albatross.hookClass();
      if (r == 0) {
        Albatross.log("hook ContextImpl fail");
      }
    }
  }

  static int initFlags;
  static Context fakeContext;
  static String injectStatus;

  static class LaterInjectPlugin {
    String pluginDexPath;
    String pluginLibrary;
    String className;
    String pluginParams;
    int pluginFlags;


    public LaterInjectPlugin(String pluginDexPath, String pluginLibrary, String className, String pluginParams, int pluginFlags) {
      this.pluginDexPath = pluginDexPath;
      this.pluginLibrary = pluginLibrary;
      this.className = className;
      this.pluginParams = pluginParams;
      this.pluginFlags = pluginFlags;
    }
  }

  /* launch 时 loadLibrary 只把插件入队，真正的构造/加载在 init()（setArgV0 的 requestWait
   * 里，主线程、Application 创建之前）做：把插件 dex 加载挪出注入窗口，避免拖长
   * "注入完成才 ack" 的等待（agent 侧 broadcast ack 只有 3s）。
   * 入队（注入 worker）与出队（主线程 init）跨线程：用 pluginLock 串行化 + volatile
   * 发布；agentInited 置位后再来的 loadLibrary 直接即时加载（见 loadLibrary 的注释）。 */
  private static final Object pluginLock = new Object();
  static volatile List<LaterInjectPlugin> laterInjectPlugins;
  static volatile boolean agentInited;

  public static boolean loadLibrary(String extraInfo, int loadFlags, String pluginDexPath, String pluginLibrary, String className, String pluginParams, int pluginFlags) {
    initFlags = loadFlags;
    ThreadConfig.notTraceMe();
    Albatross.initRpcClass(UnixRpcServer.class);
    AppInjectAgent injectEntry = AppInjectAgent.v();
    UnixRpcServer unixRpcServer = injectEntry.createServer(null, true);
    Application application = Albatross.currentApplication();

    if (application == null) {
      Instrumentation instrumentation = Albatross.currentInstrumentation();
      if (instrumentation != null) {
        injectStatus = "patch";
        Context context = instrumentation.getContext();
        if (context == null) {
          var thread = Albatross.ActivityThreadH.currentActivityThread();
          Object boundApplication = Albatross.ActivityThreadH.mBoundApplication.get(thread);
          ApplicationInfo appInfo = Albatross.AppBindData.appInfo.get(boundApplication);
          AppMetaInfo.packageName = appInfo.packageName;
          fakeContext = ContextImpl.createAppContext(thread, Albatross.AppBindData.info.get(boundApplication));
        }
        Albatross.getMainHandler().post(AppInjectAgent::checkAppCreate);
      } else {
        injectStatus = "launch";
      }
      if (extraInfo != null) {
        if (extraInfo.contains(":")) {
          try {
            String[] ss = extraInfo.split(":");
            AppMetaInfo.packageName = ss[0];
            AppMetaInfo.versionCode = Integer.parseInt(ss[1]);
          } catch (Exception e) {
            Albatross.log("parse app meta info fail", e);
          }
        } else {
          AppMetaInfo.signature = extraInfo;
        }
      }
    } else {
      injectStatus = "attach";
      enableInlinePrevent();
      Albatross.log("AppInjectAgent attach:" + Albatross.currentPackageName());
      if (extraInfo != null && !extraInfo.contains(":")) {
        AppMetaInfo.signature = extraInfo;
      }
    }
    resetExceptionHandler();
    if (unixRpcServer == null) {
      Albatross.log("create server fail");
      PluginMessage.registerPluginMethod();
      OceanLogger.registerLogger();
    } else {
      if ((loadFlags & FLAG_LOG) != 0) {
        try {
          PluginMessage.setMessageSender(injectEntry);
        } catch (Exception e) {
          throw new RuntimeException(e);
        }
        try {
          /* 追踪事件行走无损通道：队列满时阻塞写线程对应的生产者，不丢事件行。
           * 普通 Albatross.log/插件日志仍走 log() 的 best-effort 语义。 */
          OceanLogger.registerLogger(PluginMessage.class.getDeclaredMethod("traceLog", String.class));
        } catch (NoSuchMethodException e) {
          Albatross.log("registerLogger fail", e);
        }
      } else {
        PluginMessage.registerPluginMethod();
        OceanLogger.registerLogger();
      }
    }
    if (application != null) {
      appContextCreateInit(injectStatus, application);
    } else if (fakeContext != null) {
      appContextCreateInit(injectStatus, fakeContext);
    }
    Albatross.log("AppInjectAgent " + injectStatus + ":" + AppMetaInfo.packageName);
    if (pluginDexPath == null) {
      // 调试模式：只加载 app_agent(AppApi 的 RPC 已就绪)，不要求配置插件
      Albatross.log("no plugin, agent only");
      return true;
    }
    if ("launch".equals(injectStatus)) {
      synchronized (pluginLock) {
        if (!agentInited) {
          if (laterInjectPlugins == null) {
            laterInjectPlugins = new ArrayList<>();
          }
          laterInjectPlugins.add(new LaterInjectPlugin(pluginDexPath, pluginLibrary, className, pluginParams, pluginFlags));
          return true;
        }
      }
      /* init()（setArgV0 的 requestWait）已经跑过——比如插件晚于 init 才下发（二次
       * load_dex / 迟到的规则）。这时再入队没人消费，直接走即时加载路径。 */
      Albatross.log("agent already inited, load plugin immediately: " + pluginDexPath);
    }
    return appendPlugin(pluginDexPath, pluginLibrary, className, pluginParams, pluginFlags) == 0;
  }

  private static void initLog(String logName) {
    if ((initFlags & FLAG_LOG) != 0) {
      if ((initFlags & REDIRECT_LOG) != 0) {
        PluginMessage.redirectLog(logName + "_app");
      }
      PluginMessage.setLogger(null, logName + "_albatross_" + Albatross.currentProcessName(), (initFlags & CLEANUP_LOG) != 0);
      try {
        if (ThreadHook.watchThread) {
          Albatross.log("try hook thread");
//          int r = Albatross.hookClass(ThreadHook.class);
//          Albatross.log("hook thread result：" + r);
          Albatross.hookClass(ThreadPoolExecutorH.class);
        } else {
          Albatross.log("skip hook thread");
        }
      } catch (Throwable e) {
        Albatross.log("hook thread fail", e);
      }
    }
  }

  static boolean isCallContext;

  private static void appContextCreateInit(String logName, Context app) {
    if (isCallContext)
      return;
    isCallContext = true;
    resetExceptionHandler();
    AppMetaInfo.fetchFromContext(app);
    if ((initFlags & FLAG_LOG) == 0)
      return;
    if (logName != null)
      if (!PluginMessage.isLogInit())
        initLog(logName);
  }

  public static int appendPlugin(String pluginDexPath, String pluginLibrary, String className, String pluginParams, int pluginFlags) {
    DynamicPluginManager instance = DynamicPluginManager.getInstance();
    int[] reason = new int[1];
    AlbatrossPlugin plugin = instance.appendPlugin(pluginDexPath, pluginLibrary, className, pluginParams, pluginFlags, reason);
    if (plugin == null)
      return reason[0];
    Application application = Albatross.currentApplication();
    if (application != null) {
      if (plugin.load(AppInjectAgent.v())) {
        Class<? extends Application> applicationClass = application.getClass();
        /* patch/launch 窗口里 agent 还没来得及开异步调用方发现（enableInlinePrevent 在 attach
         * 与 Instrumentation 钩子里才有），而插件回调要装钩（hookClass），同步发现会持着插件锁
         * 把主线程拖成 ANR（实测过大 app 上 39.8s/168 万次命中）。
         * 这里只覆盖本线程：框架自己的 Instrumentation 装钩必须"装钩即完整"，不能跟着变异步。 */
        Albatross.runWithAsyncInlinePrevent(() -> {
          plugin.beforeNewApplicationCall(applicationClass.getClassLoader(), applicationClass.getName(), application.getBaseContext());
          plugin.afterNewApplicationCall(application);
          plugin.beforeApplicationCreateCall(application);
          plugin.afterApplicationCreateCall(application);
        });
      } else {
        instance.removePlugin(plugin);
        return DEX_LOAD_FAIL;
      }
    } else {
      Instrumentation instrumentation = Albatross.currentInstrumentation();
      if (instrumentation != null) {
        /**
         at xxxx.XxxxApplication.attachBaseContext(SourceFile:16777544)
         at android.app.Application.attach(Application.java:361)
         at android.app.Instrumentation.newApplication(Instrumentation.java:1302)
         at android.app.LoadedApk.makeApplicationInner(LoadedApk.java:1545)
         at android.app.LoadedApk.makeApplicationInner(LoadedApk.java:1463)
         at android.app.ActivityThread.handleBindApplication(ActivityThread.java:7539)
         at android.app.ActivityThread.-$$Nest$mhandleBindApplication(Unknown Source:0)
         at android.app.ActivityThread$H.handleMessage(ActivityThread.java:2428)
         */
        Context context = instrumentation.getContext();
        if (context == null) {
          context = fakeContext;
        }
        if (context == null) {
          var thread = Albatross.ActivityThreadH.currentActivityThread();
          Object boundApplication = Albatross.ActivityThreadH.mBoundApplication.get(thread);
          context = ContextImpl.createAppContext(thread, Albatross.AppBindData.info.get(boundApplication));
          fakeContext = context;
        }
        if (plugin.load(AppInjectAgent.v())) {
          /* 同上：patch 状态（Instrumentation 已建、Application 未建）是 ANR 的实际现场，
           * 那时 enableInlinePrevent 还没跑过。 */
          final Context pluginContext = context;
          Albatross.runWithAsyncInlinePrevent(() -> plugin.beforeNewApplicationCall(null, null, pluginContext));
        } else {
          instance.removePlugin(plugin);
          return DEX_LOAD_FAIL;
        }
      }
    }
    return 0;
  }

  public static boolean disablePlugin(String pluginDexPath, String pluginClassName) {
    return DynamicPluginManager.getInstance().disablePlugin(pluginDexPath, pluginClassName);
  }

  public static boolean unloadPluginDex(String pluginDexPath) {
    return DynamicPluginManager.getInstance().unloadPluginDex(pluginDexPath);
  }


  static boolean isApplicationOnCreateCalled = false;
  static boolean isNewApplication = false;


  @Override
  protected Class<?> getApi() {
    return AppApi.class;
  }


  @TargetClass(targetExec = ExecutionOption.DO_NOTHING, hookerExec = ExecutionOption.DO_NOTHING)
  static class InstrumentationHook {

    @MethodBackup(option = DefOption.VIRTUAL)
    private native static Application newApplication(Instrumentation instrumentation, ClassLoader cl, String className, Context context);

    @MethodHook(option = DefOption.VIRTUAL)
    public static Application newApplication$Hook(Instrumentation instrumentation, ClassLoader cl, String className, Context context) {
      if (!isNewApplication) {
        isNewApplication = true;
        enableInlinePrevent();
        appContextCreateInit(injectStatus, context);
        Albatross.log("begin call plugin beforeNewApplication");
        Map<String, AlbatrossPlugin> pluginTable = DynamicPluginManager.getInstance().getPluginCache();
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          try {
            plugin.beforeNewApplication(cl, className, context);
          } catch (Throwable e) {
            Albatross.log("call " + plugin.pluginName() + " beforeNewApplication err", e);
          }
        }
        Albatross.log("begin call app newApplication");
        Application application = newApplication(instrumentation, cl, className, context);
        Albatross.log("begin call plugin afterNewApplication");
        resetExceptionHandler();
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          try {
            plugin.afterNewApplication(application);
          } catch (Throwable e) {
            Albatross.log("call " + plugin.pluginName() + " afterNewApplication err", e);
          }
        }
        return application;
      }
      return newApplication(instrumentation, cl, className, context);
    }

    @MethodBackup(option = DefOption.VIRTUAL)
    static native void callApplicationOnCreate(Instrumentation instrumentation, Application app);

    @MethodHook(option = DefOption.VIRTUAL)
    static void callApplicationOnCreate$Hook(Instrumentation instrumentation, Application app) {
      if (!isApplicationOnCreateCalled) {
        isApplicationOnCreateCalled = true;
        Albatross.syncAppClassLoader();
        Albatross.log("begin call plugin beforeApplicationCreate");
        Map<String, AlbatrossPlugin> pluginTable = DynamicPluginManager.getInstance().getPluginCache();
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          plugin.beforeApplicationCreateCall(app);
        }
        Albatross.log("begin call app callApplicationOnCreate");
        callApplicationOnCreate(instrumentation, app);
        Albatross.syncAppClassLoader();
        resetExceptionHandler();
        Albatross.log("begin call plugin afterApplicationCreate");
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          plugin.afterApplicationCreateCall(app);
        }
      } else {
        callApplicationOnCreate(instrumentation, app);
      }
      resetExceptionHandler();
    }
  }

  @TargetClass(targetExec = ExecutionOption.DO_NOTHING, hookerExec = ExecutionOption.DO_NOTHING)
  static class InstrumentationConstructorHook {


    @StaticMethodHook(targetClass = Instrumentation.class)
    static native Application newApplication(Class<?> clazz, Context context);

    @StaticMethodHook(targetClass = Instrumentation.class)
    public static Application newApplication$Hook(Class<?> clazz, Context context) {
      if (!isNewApplication) {
        isNewApplication = true;
        appContextCreateInit("launch", context);
        Albatross.log("begin call plugin beforeNewApplication from class");
        enableInlinePrevent();
        Map<String, AlbatrossPlugin> pluginTable = DynamicPluginManager.getInstance().getPluginCache();
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          try {
            plugin.beforeNewApplication(clazz.getClassLoader(), clazz.getName(), context);
          } catch (Throwable e) {
            Albatross.log("call " + plugin.pluginName() + " beforeNewApplication err", e);
          }
        }
        Albatross.log("begin call app newApplication by class");
        Application application = newApplication(clazz, context);
        Albatross.log("begin call plugin afterNewApplication from class");
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          try {
            plugin.afterNewApplication(application);
          } catch (Throwable e) {
            Albatross.log("call " + plugin.pluginName() + " afterNewApplication err", e);
          }
        }
        return application;
      }
      return newApplication(clazz, context);
    }


    static void checkApplicationCreate() {
      if (!isNewApplication) {
        isNewApplication = true;//fakeContext=null;
        Application application1 = Albatross.currentApplication();
        Context context = application1.getBaseContext();
        appContextCreateInit("launch", context);
        Albatross.log("application create and  call plugin beforeNewApplication from " + injectStatus);
        enableInlinePrevent();
        Map<String, AlbatrossPlugin> pluginTable = DynamicPluginManager.getInstance().getPluginCache();
        Class<?> clazz = application1.getClass();
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          try {
            if (!plugin.beforeNewApplicationCall)
              plugin.beforeNewApplicationCall(clazz.getClassLoader(), clazz.getName(), context);
          } catch (Throwable e) {
            Albatross.log("call " + plugin.pluginName() + " beforeNewApplication err", e);
          }
        }
        Albatross.log("begin call plugin afterNewApplication from class");
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          try {
            if (!plugin.afterNewApplicationCall)
              plugin.afterNewApplicationCall(application1);
          } catch (Throwable e) {
            Albatross.log("call " + plugin.pluginName() + " afterNewApplication err", e);
          }
        }
      }
      if (!isApplicationOnCreateCalled) {
        isApplicationOnCreateCalled = true;
        Albatross.syncAppClassLoader();
        Application application = Albatross.currentApplication();
        Albatross.log("begin call plugin beforeApplicationCreate from init");
        Map<String, AlbatrossPlugin> pluginTable = DynamicPluginManager.getInstance().getPluginCache();
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          plugin.beforeApplicationCreateCall(application);
        }
        Albatross.log("begin call plugin afterApplicationCreate");
        for (AlbatrossPlugin plugin : pluginTable.values()) {
          plugin.afterApplicationCreateCall(application);
        }
      }
    }


    @ConstructorBackup
    static native void init$Backup(Instrumentation instrumentation);

    @ConstructorHook
    static void init(Instrumentation instrumentation) throws AlbatrossErr {
      if (Albatross.containsFlags(Albatross.FLAG_ANTI_DETECTION)) {
        Albatross.hookClass(ThrowableH.class);
      }
      int res = Albatross.hookObject(InstrumentationHook.class, instrumentation);
      init$Backup(instrumentation);
      if (res == Albatross.CLASS_ALREADY_HOOK) {
        Albatross.log("get new instrumentation:" + instrumentation.getClass().getName());
        Albatross.getMainHandler().postDelayed(InstrumentationConstructorHook::checkApplicationCreate, 1000);
      }
    }

  }

  public static void init() {
    Albatross.log("AppInjectAgent.init");
    /* launch 路径的装钩点（主线程、Application 创建之前）。attach 路径没有 init()，
     * 由 resetExceptionHandler 里的同一个 helper 兜住。默认装（不跟 ANTI_DETECTION），
     * 原因见 ensureThreadHook 的注释。 */
    ensureThreadHook("init");
    DynamicPluginManager instance = DynamicPluginManager.getInstance();
    List<LaterInjectPlugin> deferred;
    synchronized (pluginLock) {
      agentInited = true;
      deferred = laterInjectPlugins;
      laterInjectPlugins = null;
    }
    if (deferred != null) {
      int[] reason = new int[1];
      for (LaterInjectPlugin plugin : deferred) {
        reason[0] = 0;
        AlbatrossPlugin p = instance.appendPlugin(plugin.pluginDexPath, plugin.pluginLibrary, plugin.className, plugin.pluginParams, plugin.pluginFlags, reason);
        if (p == null) {
          /* DEX_ALREADY_LOAD 不是失败（同一 dex+类已在缓存里，之后由下面的循环统一 load），
           * 不能混在 "load fail" 里误导排障。 */
          if (reason[0] == DEX_ALREADY_LOAD)
            Albatross.log("plugin already loaded: " + plugin.pluginDexPath);
          else
            Albatross.log("plugin create fail(" + reason[0] + "): " + plugin.pluginDexPath);
        }
      }
      deferred.clear();
    }
    Map<String, AlbatrossPlugin> pluginTable = instance.getPluginCache();
    List<AlbatrossPlugin> failed = null;
    for (AlbatrossPlugin plugin : pluginTable.values()) {
      /* 插件在 Application 创建之前加载并可能装钩（launch --plugin 的 deferred 路径），
       * 这里同样不能做同步全 app 调用方发现 —— 主线程会停在 init 里几十秒。 */
      boolean[] loaded = new boolean[1];
      Albatross.runWithAsyncInlinePrevent(() -> {
        if (plugin.load(AppInjectAgent.v())) {
          loaded[0] = true;
          plugin.beforeMakeApplication();
        }
      });
      if (loaded[0])
        continue;
      /* load 失败的插件从列表里摘掉：留在缓存里会让后面的 beforeNewApplication /
       * beforeApplicationCreate 继续打到一个没初始化成功的插件上。 */
      Albatross.log("plugin load fail, remove: " + plugin.getClass());
      if (failed == null)
        failed = new ArrayList<>();
      failed.add(plugin);
    }
    if (failed != null) {
      for (AlbatrossPlugin plugin : failed)
        instance.removePlugin(plugin);
    }
    try {
      Albatross.hookClass(InstrumentationConstructorHook.class, Instrumentation.class);
    } catch (AlbatrossErr e) {
      throw new RuntimeException(e);
    }
  }

  public static String dumpJavaThreads() {
    StringBuilder stringBuilder = new StringBuilder(1024);
    // 获取所有线程及其堆栈
    Map<Thread, StackTraceElement[]> allThreads = Thread.getAllStackTraces();
    stringBuilder.append("========== 共 ").append(allThreads.size()).append(" 个线程 ==========\n");
    for (Map.Entry<Thread, StackTraceElement[]> entry : allThreads.entrySet()) {
      Thread thread = entry.getKey();
      StackTraceElement[] stackTrace = entry.getValue();
      // 打印线程基本信息
      stringBuilder.append("线程名称: ").append(thread.getName()).append("\n");
      stringBuilder.append("线程ID: ").append(thread.getId()).append("\n");
      stringBuilder.append("状态: ").append(thread.getState()).append("\n");
      stringBuilder.append("是否守护线程: ").append(thread.isDaemon()).append("\n");
      stringBuilder.append("优先级: ").append(thread.getPriority()).append("\n");
      // 可选：打印堆栈（建议仅在 DEBUG 模式下开启）
      stringBuilder.append("堆栈跟踪:\n");
      for (StackTraceElement ste : stackTrace) {
        stringBuilder.append("\tat ").append(ste.toString()).append("\n");
      }
      stringBuilder.append("----------------------------------------");
    }
    return stringBuilder.toString();
  }
  @Override
  public String getClassLoaderCensus() {
    return Albatross.classLoaderCensus();
  }

  @Override
  public String getAppVisibleUncaughtHandler() {
    /* 本方法不是 ThreadGroup 调用方 ⇒ get 钩子返回 app 可见影子值，正是 app 会看到的。
     * 没装 ThreadHook（未开 ANTI_DETECTION 或装钩失败）时就是真实字段。 */
    Thread.UncaughtExceptionHandler handler = Thread.getDefaultUncaughtExceptionHandler();
    return handler == null ? "null" : handler.getClass().getName();
  }

}
