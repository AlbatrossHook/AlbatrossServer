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

/**
 * 默认未捕获异常处理器的捕获策略（纯逻辑：只依赖 {@code java.lang}，host JVM 可单测）。
 *
 * <p>背景（2026-11-12 审核 P1）：agent 用 {@code AppInjectAgent.CrashHandler} 顶掉进程的
 * 默认 handler，并记录"被顶掉前的真实 handler"，分两个字段：
 * <ul>
 *   <li>{@code originalUncaughtHandler}：只接受**平台白名单** handler
 *       （{@code RuntimeInit$KillApplicationHandler} / {@code RuntimeInit$UncaughtHandler}），
 *       崩溃时**唯一**允许回调的对象；</li>
 *   <li>{@code preExistingUncaughtHandler}：注入前的真实 handler（平台的或 app 的），
 *       只用于 app 调 {@code Thread.getDefaultUncaughtExceptionHandler()} 时的影子值，
 *       永不调用。</li>
 * </ul>
 *
 * <p>两条硬约定决定这里的每一个判断：
 * <ol>
 *   <li>**绝不能调用 app 自己注册的 handler**（Bugly/Sentry/厂商 SDK）：非平台 handler
 *       只记类名打一行日志，然后 sleep + exit；</li>
 *   <li>读到 {@code null} 或我们自己的 CrashHandler 时**不能置"已捕获"**。置了就把
 *       "注入前 handler"永久冻结成坏值（null / 我们自己的类）：之后平台装好的 handler
 *       再也采纳不进来，崩溃时没有白名单对象可回调，FATAL/dropbox 整链消失
 *       （2026-11-12 审核 P1 的第 2 条）。必须等下一次 reset 拿到合格对象再记。</li>
 * </ol>
 *
 * <p>为什么放在纯逻辑类里而不是 {@code AppInjectAgent} 的私有方法里：
 * {@code AppInjectAgent} 的类初始化依赖 Android/框架类，host JVM 单测加载不了；
 * 这里的输入/输出只有 {@code Thread.UncaughtExceptionHandler}，可以脱离设备验证。
 */
public final class UncaughtHandlerCapture {

  private UncaughtHandlerCapture() {
  }

  /* 平台自己在 RuntimeInit.commonInit() 里安装的默认 handler：打印 FATAL EXCEPTION、
   * 经 AMS 记一条 dropbox data_app_crash、再杀进程。**只有它们允许被我们回调**——app
   * 在注入前注册的 handler（Bugly/Sentry/厂商 SDK 等）绝对不能调用，否则会把崩溃上报出去。
   * 类名按版本不同（按 AOSP 源码核实，frameworks/base 里只有 RuntimeInit.commonInit()
   * 这一个安装点，ActivityThread 不设默认 handler）：
   *   API 23/25  6.0.1/7.1.2  RuntimeInit.java:110/121 → RuntimeInit$UncaughtHandler
   *   API 29-37  10/13/14/15/17 树        → RuntimeInit$KillApplicationHandler
   *
   * 用精确 FQCN 等值比较（不用 startsWith/contains，防 app 仿冒类名），并要求类与
   * java.lang.Object 同一个 classloader（即在 boot classpath）：ART 里 boot classpath
   * 的类返回 BootClassLoader 而不是 null（实测 API35：RuntimeInit$KillApplicationHandler
   * 的 loader 是 java.lang.BootClassLoader），app dex 里仿冒的同名类则是 PathClassLoader
   * /DexClassLoader，据此排除。 */
  private static final String[] PLATFORM_UNCAUGHT_HANDLER_CLASSES = {
      "com.android.internal.os.RuntimeInit$KillApplicationHandler",
      "com.android.internal.os.RuntimeInit$UncaughtHandler",
  };

  /**
   * 是否是平台白名单里的默认未捕获异常处理器（崩溃时唯一允许回调的对象）。
   * <p>
   * {@code ThreadHook.setDefaultUncaughtExceptionHandler$Hook} 也用它判断"这次 set 是
   * 平台自己在安装 handler，必须真的写进 Thread 字段"——被影子钩子吞掉会让真实字段永久
   * 停在我们自己的 CrashHandler 上。
   */
  public static boolean isPlatformHandler(Thread.UncaughtExceptionHandler handler) {
    if (handler == null)
      return false;
    Class<?> clazz = handler.getClass();
    // boot classpath 的类与 Object 共享同一个 classloader（ART 上是 BootClassLoader，非 null）
    if (clazz.getClassLoader() != Object.class.getClassLoader())
      return false;
    String name = clazz.getName();
    for (String platformClass : PLATFORM_UNCAUGHT_HANDLER_CLASSES) {
      if (platformClass.equals(name))
        return true;
    }
    return false;
  }

  /**
   * 是否是我们自己的 CrashHandler（不能当成"注入前的真实 handler"：记下来崩溃时会自调用，
   * 无限递归）。
   * <p>
   * 按类名比较而不是引用比较：同一进程里若有另一份 agent dex（不同 Class 对象、同 FQCN），
   * 引用比较认不出来，会把它记成 preExisting —— 注释承诺的"另一份 agent dex 也一样"必须
   * 由这里兑现。
   */
  public static boolean isOurCrashHandler(Thread.UncaughtExceptionHandler handler,
      String crashHandlerClassName) {
    if (handler == null || crashHandlerClassName == null)
      return false;
    return handler.getClass().getName().equals(crashHandlerClassName);
  }

  /** {@link #plan} 的结果；null 表示"本次不改任何状态"。 */
  public static final class Plan {
    /** 是否记录 app 可见影子值（preExisting*）。 */
    public final boolean capturePreExisting;
    /** 影子值（capturePreExisting 为 true 时有效）。 */
    public final Thread.UncaughtExceptionHandler preExisting;
    /** 崩溃时唯一允许回调的平台 handler；null = 保持现状。 */
    public final Thread.UncaughtExceptionHandler original;
    /** 只用于崩溃日志的"被顶掉的 app handler"类名；null = 保持现状。 */
    public final String skippedAppHandlerName;

    Plan(boolean capturePreExisting, Thread.UncaughtExceptionHandler preExisting,
        Thread.UncaughtExceptionHandler original, String skippedAppHandlerName) {
      this.capturePreExisting = capturePreExisting;
      this.preExisting = preExisting;
      this.original = original;
      this.skippedAppHandlerName = skippedAppHandlerName;
    }
  }

  /**
   * 根据"真实字段里的 handler"决定本次 reset 要写哪些状态。
   *
   * @param current                {@code Thread} 静态字段里**真实安装**的 handler
   *                               （不是被 get 钩子替换过的影子值）
   * @param currentIsPlatform      调用方用 {@link #isPlatformHandler} 判定的结果
   *                               （判定要 classloader，放在这里会让纯逻辑依赖 ART 行为）
   * @param crashHandlerClassName  我们自己 CrashHandler 的类名（见 {@link #isOurCrashHandler}）
   * @param preExistingCaptured    已经记录过 app 可见影子值
   * @param hasOriginal            已经记录过原 handler
   * @param skippedAppHandlerName  已记录的"被顶掉的 app handler"类名（null = 还没记）
   * @return 要写的新状态；null = 本次没有任何可写的东西（保持现状）
   */
  public static Plan plan(Thread.UncaughtExceptionHandler current, boolean currentIsPlatform,
      String crashHandlerClassName, boolean preExistingCaptured, boolean hasOriginal,
      String skippedAppHandlerName) {
    /* 硬约定②：null / 我们自己的 handler 不是"注入前的真实 handler"。
     * 这里必须**什么都不写**（尤其是不能置 preExistingCaptured）：注入早于平台 handler
     * 安装时先读到 null，若此刻冻结"已捕获"，平台 handler 之后再也采纳不进来，
     * 崩溃时没有白名单对象可回调 ⇒ FATAL/dropbox 整链消失。
     * （另一条路径见 ThreadHook.setDefaultUncaughtExceptionHandler$Hook：平台的 set
     * 不再被影子钩子吞掉，真实字段迟早会变成平台 handler，下一次 reset 就能抓到。） */
    if (current == null || isOurCrashHandler(current, crashHandlerClassName))
      return null;
    boolean capture = !preExistingCaptured;
    Thread.UncaughtExceptionHandler original = null;
    String skipped = null;
    if (!hasOriginal) {
      if (currentIsPlatform) {
        /* 即使 preExistingCaptured 早已被 app handler 占住，平台 handler 也必须采纳：
         * 两个字段的语义不同（影子值 vs 崩溃回调对象），不能因为前者已记就放弃后者。 */
        original = current;
      } else if (skippedAppHandlerName == null) {
        /* 硬约定①：app 的 handler 只记类名（崩溃时打一行 skip 日志），永不记录/调用。 */
        skipped = current.getClass().getName();
      }
    }
    if (!capture && original == null && skipped == null)
      return null;
    return new Plan(capture, current, original, skipped);
  }
}
