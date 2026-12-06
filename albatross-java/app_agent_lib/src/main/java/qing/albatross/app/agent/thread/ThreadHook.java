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
package qing.albatross.app.agent.thread;


import java.util.Objects;

import qing.albatross.agent.PluginMessage;
import qing.albatross.annotation.ExecutionOption;
import qing.albatross.annotation.MethodBackup;
import qing.albatross.annotation.MethodHook;
import qing.albatross.annotation.StaticMethodBackup;
import qing.albatross.annotation.TargetClass;
import qing.albatross.app.agent.UncaughtHandlerCapture;
import qing.albatross.core.Albatross;
import qing.albatross.reflection.FieldDef;
import qing.albatross.common.ThreadConfig;


@TargetClass(value = Thread.class, targetExec = ExecutionOption.DO_NOTHING, hookerExec = ExecutionOption.DO_NOTHING)
public class ThreadHook {

  /* 默认未捕获异常处理器的 app 可见影子值。
   *
   * 背景：agent 用 AppInjectAgent.CrashHandler 顶掉了进程的默认 handler，set 钩子又把 app
   * 自己的注册吞掉（不让 app 的上报 handler 接管崩溃）。如果不补 get 钩子：
   *   - app 设完 handler 再 get 回来的还是旧值（或 null），立刻能看出 set 没生效；
   *   - get 返回 ours 时类名落在框架命名空间下（canonical 是 qing.albatross.*）就是注入证据。
   * 所以 get 必须返回"没有我们时 app 会看到的值"：
   *   - app 自己设过 → 它设的那个（引用原样返回，含 null）；
   *   - 没设过     → 装钩/注入前的默认 handler（平台 RuntimeInit 的 handler；attach 时 app
   *                  在注入前自己注册过，就是那个）。
   *
   * 唯一例外是崩溃派发链路：AOSP libcore 的 java.lang.ThreadGroup.uncaughtException()
   * （根 group）用静态 getter 取默认 handler。这一路必须拿到真实安装的 handler（agent 的
   * CrashHandler），否则异常会交给 app 的 handler（上报）且系统崩溃记录整链都不跑。
   * 判据是调用方类为 ThreadGroup 或其子类（见 getDefaultUncaughtExceptionHandler$Hook）。 */

  /** app 自己设过的 handler（引用原样返回；null 也是有效值，靠 appDefaultHandlerSet 区分）。 */
  private static volatile Thread.UncaughtExceptionHandler appDefaultHandler;
  private static volatile boolean appDefaultHandlerSet;

  /** app 没设过时 get 返回的默认 handler：装钩前/注入前的真实 handler。 */
  private static volatile Thread.UncaughtExceptionHandler initialDefaultHandler;
  private static volatile boolean initialDefaultHandlerSet;

  /** 框架自己安装真实 handler 时的旁路标记（见 installDefaultHandler）。 */
  private static final ThreadLocal<Boolean> installingRealHandler = new ThreadLocal<>();

  /**
   * 诊断：崩溃派发链路（ThreadGroup 及子类调用方）经过 get 钩子的次数。
   * <p>
   * 某设备/构建上一直为 0 说明 {@code ThreadGroup.uncaughtException()} 里那次 get 被内联成了
   * 字段读（钩子不参与，崩溃派发直接用真实字段，本来就安全）；非 0 说明确实经过钩子，
   * ThreadGroup 分支是挡住 app 影子值的唯一防线。测试用它区分两条路径，别删。
   */
  public static long groupDispatchHookCount;

  /**
   * agent 注入与每次 reset 时喂入"app 视角的默认 handler"：注入前进程里的真实 handler
   * （平台 handler，或 app 在注入前自己注册的）。只影响 app 调 get 的返回值，
   * 不改变真实安装的 handler（那个走 {@link #installDefaultHandler}）。
   */
  public static void setInitialDefaultHandler(Thread.UncaughtExceptionHandler handler) {
    initialDefaultHandler = handler;
    initialDefaultHandlerSet = true;
  }

  /**
   * 框架自己安装默认 handler（AppInjectAgent.CrashHandler）。
   * <p>
   * 装钩后直接调 {@code Thread.setDefaultUncaughtExceptionHandler} 会被本类的 set 钩子当成
   * app 的注册吞掉（还会污染 app 可见的影子值）。这里用线程本地标记走旁路：钩子看到标记就
   * 调 backup 真正写 Thread 的静态字段；没装钩时这一调用直接落到原方法，同样生效。
   */
  public static void installDefaultHandler(Thread.UncaughtExceptionHandler handler) {
    installingRealHandler.set(Boolean.TRUE);
    try {
      Thread.setDefaultUncaughtExceptionHandler(handler);
    } finally {
      installingRealHandler.remove();
    }
  }

  /**
   * app 自己注册 handler：只记影子值，不真正安装（避免 app 的上报 handler 接管崩溃）。
   * <p>
   * **平台自己的安装（{@code RuntimeInit.commonInit()}）例外：必须真的装进去。**
   * 平台 handler 被当成"app 的注册"吞掉有两个后果（2026-11-12 审核 P1）：
   * <ol>
   *   <li>真实字段永久停在我们的 CrashHandler 上，崩溃时没有白名单对象可回调，只能
   *       sleep + exit —— FATAL EXCEPTION / dropbox {@code data_app_crash} 整链消失；</li>
   *   <li>{@code AppInjectAgent.captureOriginalUncaughtHandler()} 读真实字段，永远读不到
   *       平台 handler（它只在影子值里），{@code originalUncaughtHandler} 一直是 null。</li>
   * </ol>
   * 判据用"平台 handler 白名单 + boot classpath"（{@link UncaughtHandlerCapture#isPlatformHandler}），
   * 不看调用方：app 仿冒的同名类在自己的 loader 里，loader 判据即排除；取不到调用方
   * 也不影响这条判断。平台装上后我们会在下一次 {@code resetExceptionHandler} 采纳它，
   * 并用 CrashHandler 重新顶上去（本地崩溃日志照旧）。
   * <p>
   * 影子值仍然记它：app 调 get 应该看到平台 handler（与"我们没来过"一致）。
   */
  @MethodHook(isStatic = true)
  public static void setDefaultUncaughtExceptionHandler$Hook(Thread.UncaughtExceptionHandler eh) {
    if (installingRealHandler.get() != null) {
      installRealHandler(eh);
      return;
    }
    appDefaultHandler = eh;
    appDefaultHandlerSet = true;
    if (UncaughtHandlerCapture.isPlatformHandler(eh)) {
      if (installRealHandler(eh))
        Albatross.log("install platform default handler: " + eh.getClass().getName());
      return;
    }
    Albatross.log("setDefaultUncaughtExceptionHandler:" + (eh != null ? eh.getClass().getName() : "null"), new Exception("uncaughtException"));
  }

  @StaticMethodBackup
  static native void setDefaultUncaughtExceptionHandler$Backup(Thread.UncaughtExceptionHandler eh);

  /** 真实安装在 Thread 静态字段里的 handler（不看 app 可见的影子值）。 */
  @StaticMethodBackup
  static native Thread.UncaughtExceptionHandler getDefaultUncaughtExceptionHandler$Backup();

  /** get/set 钩子是否已装。没装钩时 backup 是未绑定的 native 桩（调用即崩），
   *  读真身必须走原方法。由装钩方（{@code AppInjectAgent.ensureThreadHook}）置位；
   *  demo/单测里直接 {@code Albatross.hookClass(ThreadHook.class)} 的地方也要调
   *  {@link #markHooked()}，否则 {@link #realDefaultHandler()} 会走被钩过的 getter 拿到
   *  影子值（2026-11-12 审核 P1 的第 1 条形态）。 */
  private static volatile boolean hooked;

  /**
   * backup native 是否不可用：hookClass 只部分成功 / CLASS_ALREADY_HOOK 但 native 侧没有
   * 对应实现时会出现。调用未绑定的 native 桩会抛 {@link UnsatisfiedLinkError}（LinkageError），
   * 在 Android 上直接打死进程（线上出现过
   * {@code ThreadHook.getDefaultUncaughtExceptionHandler$Backup} 现场）。
   * <p>
   * 一旦置位，所有 backup 调用都退到 app 可见影子值，绝不再碰 native 桩。
   */
  private static volatile boolean backupUnavailable;

  /**
   * 探测 get backup 是否真的可调用。未绑定时 ART 抛 UnsatisfiedLinkError（LinkageError），
   * 可以捕获；已绑定时调用只是读 Thread 的静态字段，无副作用。
   * <p>
   * 装钩方必须在 {@link #markHooked()} 之前确认它；否则"钩子装上了但 backup 没绑"会被
   * 当成可用，第一个 get 就 ULE。
   */
  public static boolean backupReady() {
    try {
      getDefaultUncaughtExceptionHandler$Backup();
      backupUnavailable = false;
      return true;
    } catch (LinkageError e) {
      backupUnavailable = true;
      Albatross.log("ThreadHook backup not bound; backup calls disabled", e);
      return false;
    }
  }

  /**
   * 装钩成功且 backup 可调用才置位；返回 false 表示 backup 未绑定，不能走真实字段。
   * <p>
   * 先清掉上次的失败标记再探测：重新装钩（例如补绑了 backup）后允许恢复。
   */
  public static boolean markHooked() {
    backupUnavailable = false;
    if (!backupReady()) {
      hooked = false;   /* 探测失败时不能留下"已装"状态，否则 backup 路径会被再次选中 */
      return false;
    }
    hooked = true;
    return true;
  }

  /**
   * 读真实字段；backup 不可用时退到 app 可见影子值（app 设过 → 它设的；否则注入前的值）。
   * 绝不再调未绑定的 backup —— 那个 ULE 会打死进程。
   */
  private static Thread.UncaughtExceptionHandler backupOrDefault() {
    if (!backupUnavailable) {
      try {
        return getDefaultUncaughtExceptionHandler$Backup();
      } catch (LinkageError e) {
        backupUnavailable = true;
        Albatross.log("ThreadHook get-backup failed at runtime; use shadow value", e);
      }
    }
    if (appDefaultHandlerSet)
      return appDefaultHandler;
    return initialDefaultHandlerSet ? initialDefaultHandler : null;
  }

  /** 真实安装 handler；backup 不可用时只记日志并返回 false，绝不让 set 路径也 ULE。 */
  private static boolean installRealHandler(Thread.UncaughtExceptionHandler eh) {
    if (backupUnavailable)
      return false;
    try {
      setDefaultUncaughtExceptionHandler$Backup(eh);
      return true;
    } catch (LinkageError e) {
      backupUnavailable = true;
      Albatross.log("ThreadHook set-backup unavailable; real handler not installed", e);
      return false;
    }
  }

  /**
   * 读 Thread 静态字段里**真实安装**的 handler（与 app 可见影子值无关）。
   * <p>
   * agent 记录"被我们覆盖前的 handler"必须用这个：走 {@code Thread.getDefaultUncaughtExceptionHandler()}
   * 会经过本类的 get 钩子，拿到的是影子值——一旦影子值被冻结成 null（注入早于平台
   * handler 安装），平台 handler 就永远记不下来，崩溃时 FATAL/dropbox 整链消失
   * 。
   */
  public static Thread.UncaughtExceptionHandler realDefaultHandler() {
    if (!hooked)
      return Thread.getDefaultUncaughtExceptionHandler();
    return backupOrDefault();
  }

  /**
   * app 调 get 时返回"没有我们时它会看到的 handler"；崩溃派发链路（ThreadGroup 与子类）
   * 返回真实 handler，让 agent 的 CrashHandler 能接管异常。
   */
  @MethodHook(isStatic = true)
  public static Thread.UncaughtExceptionHandler getDefaultUncaughtExceptionHandler$Hook() {
    Class<?> caller = null;
    try {
      caller = Albatross.getCallerClass();
    } catch (Throwable ignore) {
      // 取不到调用方时按 app 可见性优先（get 的语义是给 app 看的）
    }
    if (caller != null && ThreadGroup.class.isAssignableFrom(caller)) {
      // AOSP ThreadGroup.uncaughtException() 用这个静态 getter 派发崩溃，必须给真实 handler；
      // 影子值被冻结成 null 时会丢真实 handler，必须走 backup 读真值
      groupDispatchHookCount++;
      return backupOrDefault();
    }
    if (appDefaultHandlerSet)
      return appDefaultHandler;
    if (!initialDefaultHandlerSet) {
      /* app 第一次 get，且 agent 没喂过值（demo/embedded 等没有 agent 的场景）：此刻真实字段
       * 还没被 app 改过（set 都被本类钩子吞掉），就是装钩前的值。backup 一定已绑定——本方法
       * 能被执行就说明装钩成功了，直接调原方法会递归。 */
      initialDefaultHandler = backupOrDefault();
      initialDefaultHandlerSet = true;
    }
    return initialDefaultHandler;
  }

  static FieldDef<Runnable> target;


  public static boolean watchThread = false;

  @MethodBackup(triggerFieldName = "watchThread")
  public synchronized static native void start$Backup(Thread thread);

  @MethodHook(triggerFieldName = "watchThread")
  public static void start(Thread t) {
    Runnable runnable = target.get(t);
    String threadClass = Objects.requireNonNullElse(runnable, t).getClass().getName();
    if (threadClass.startsWith("java.util.concurrent.ThreadPoolExecutor$")) {
//      Albatross.log("thread pool create:" + t);
      start$Backup(t);
      return;
    }
    PluginMessage.log("thread create:" + threadClass + "|" + t + " from " + Albatross.getCallerClass().getName());
    start$Backup(t);
    Albatross.getMainHandler().postDelayed(() -> {
      int tid = Albatross.getThreadTid(t);
      if (!ThreadConfig.canTraceThread(tid)) {
        return;
      }
      StringBuilder builder = new StringBuilder();
      builder.append("TID: ").append(tid).append(" | 名称: ").append(t.getName()).append(" | 状态: ").append(t.getState()).append("\n");
      builder.append("    守护线程: ").append(t.isDaemon());
      builder.append("    优先级: ").append(t.getPriority());
      builder.append("    class: ").append(threadClass);
      if (t.isAlive()) {
        StackTraceElement[] stack = t.getStackTrace();
        if (stack != null && stack.length > 0) {
          builder.append("\n    堆栈:\n");
          int max = Math.min(15, stack.length);
          for (int i = 0; i < max; i++) {
            builder.append("      ").append(stack[i]).append("\n");
          }
        }
      }
      PluginMessage.log(builder.toString());
    }, 1500);
  }
}
