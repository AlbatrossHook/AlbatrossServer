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

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * {@link UncaughtHandlerCapture} 的 host 单测：默认未捕获异常处理器"捕获策略"的纯逻辑。
 *
 * <p>覆盖 2026-11-12 审核 P1 的两条判断（设备/ART 相关的一半见 demo 的
 * {@code DefaultUncaughtHandlerTest}）：
 * <ol>
 *   <li>读到 {@code null} / 我们自己的 CrashHandler 时**不置 preExistingCaptured**：
 *       否则注入早于平台 handler 安装时会把影子值冻死，平台 handler 之后再也采纳不进来，
 *       崩溃时 FATAL/dropbox 整链消失；</li>
 *   <li>只有合格对象才记录：平台白名单 handler 进 {@code original}（崩溃时唯一允许回调），
 *       app 的 handler 只进 {@code skipped}（只打日志，永不调用）。</li>
 * </ol>
 *
 * <p>这里不做 classloader 判定的正向用例（host JVM 里造不出 boot classpath 的类），
 * 平台判定作为输入参数传入；{@link UncaughtHandlerCapture#isPlatformHandler} 只锁
 * "null 不是平台 handler" 与"非白名单类不是平台 handler"。
 */
public class UncaughtHandlerCaptureTest {

  /** 我们自己 CrashHandler 的类名（模拟同 FQCN 的另一份 agent dex）。 */
  private static final String CRASH_HANDLER_NAME = FakeCrashHandler.class.getName();

  static final class FakeCrashHandler implements Thread.UncaughtExceptionHandler {
    @Override
    public void uncaughtException(Thread t, Throwable e) {
    }
  }

  static final class AppHandler implements Thread.UncaughtExceptionHandler {
    @Override
    public void uncaughtException(Thread t, Throwable e) {
    }
  }

  /** 平台白名单 handler 的替身（类别名不同即可；classloader 判定由参数模拟）。 */
  static final class FakePlatformHandler implements Thread.UncaughtExceptionHandler {
    @Override
    public void uncaughtException(Thread t, Throwable e) {
    }
  }

  private static final AppHandler APP_HANDLER = new AppHandler();

  @Test
  public void nullHandlerCapturesNothing() {
    assertNull("null 不能冻结 preExistingCaptured（否则平台 handler 永远采纳不进来）",
        UncaughtHandlerCapture.plan(null, false, CRASH_HANDLER_NAME, false, false, null));
  }

  @Test
  public void nullHandlerKeepsNothingEvenWhenStateAlreadyPartial() {
    // 已经抓过影子值（preExistingCaptured=true）但还没 original：读到 null 仍然什么都不写。
    assertNull(UncaughtHandlerCapture.plan(null, false, CRASH_HANDLER_NAME, true, false, null));
  }

  @Test
  public void ourCrashHandlerCapturesNothing() {
    FakeCrashHandler ours = new FakeCrashHandler();
    // 引用相同/不同都按类名判（另一份 agent dex 是同 FQCN 的另一个 Class 对象）
    assertNull("自己的 CrashHandler 不是\"注入前的 handler\"",
        UncaughtHandlerCapture.plan(ours, false, CRASH_HANDLER_NAME, false, false, null));
    assertNull("另一份 agent dex 的同名 CrashHandler 也不能记",
        UncaughtHandlerCapture.plan(new FakeCrashHandler(), false, CRASH_HANDLER_NAME, false, false, null));
  }

  @Test
  public void platformHandlerIsAdoptedAsOriginal() {
    FakePlatformHandler platform = new FakePlatformHandler();
    UncaughtHandlerCapture.Plan plan =
        UncaughtHandlerCapture.plan(platform, true, CRASH_HANDLER_NAME, false, false, null);
    assertNotNull(plan);
    assertTrue("第一次见到平台 handler 要记影子值", plan.capturePreExisting);
    assertEquals(platform, plan.preExisting);
    assertEquals("平台 handler 是崩溃时唯一允许回调的对象", platform, plan.original);
    assertNull("平台 handler 不能进 skipped", plan.skippedAppHandlerName);
  }

  @Test
  public void appHandlerIsOnlyRecordedAsSkipped() {
    UncaughtHandlerCapture.Plan plan =
        UncaughtHandlerCapture.plan(APP_HANDLER, false, CRASH_HANDLER_NAME, false, false, null);
    assertNotNull(plan);
    assertTrue(plan.capturePreExisting);
    assertEquals(APP_HANDLER, plan.preExisting);
    assertNull("app handler 绝不能成为崩溃回调对象（硬约定）", plan.original);
    assertEquals(AppHandler.class.getName(), plan.skippedAppHandlerName);
  }

  @Test
  public void laterPlatformHandlerIsAdoptedEvenWhenShadowWasFrozenByAppHandler() {
    // 注入时真实字段是 app 的 handler（preExisting 已记它），之后平台 handler 又装进来：
    // original 仍必须采纳平台 handler，否则崩溃时没有白名单对象可回调。
    FakePlatformHandler platform = new FakePlatformHandler();
    UncaughtHandlerCapture.Plan plan =
        UncaughtHandlerCapture.plan(platform, true, CRASH_HANDLER_NAME, true, false,
            AppHandler.class.getName());
    assertNotNull(plan);
    assertFalse("影子值已记过，不再覆盖", plan.capturePreExisting);
    assertEquals("平台 handler 必须被采纳", platform, plan.original);
    assertNull("skipped 已记过，不再改", plan.skippedAppHandlerName);
  }

  @Test
  public void alreadyHaveOriginalDoesNotChangeIt() {
    // original 已抓到（平台 handler），后来的 app handler 不能顶掉它，也不改 skipped。
    UncaughtHandlerCapture.Plan plan =
        UncaughtHandlerCapture.plan(APP_HANDLER, false, CRASH_HANDLER_NAME, true, true, null);
    assertNull("影子值已抓、original 已有、skipped 不需要记录 ⇒ 本次无操作", plan);
  }

  @Test
  public void skippedAppHandlerNameIsRecordedOnlyOnce() {
    UncaughtHandlerCapture.Plan plan =
        UncaughtHandlerCapture.plan(APP_HANDLER, false, CRASH_HANDLER_NAME, true, false,
            "com.example.FirstHandler");
    assertNull("skipped 已记过就不再改（只用于崩溃日志）", plan);
  }

  @Test
  public void platformPredicateRejectsNullAndOtherClasses() {
    assertFalse(UncaughtHandlerCapture.isPlatformHandler(null));
    // app dex 里的任意类都不是平台 handler（正向用例在设备上：RuntimeInit$KillApplicationHandler）
    assertFalse(UncaughtHandlerCapture.isPlatformHandler(APP_HANDLER));
  }

  @Test
  public void ourCrashHandlerNameMatching() {
    assertFalse(UncaughtHandlerCapture.isOurCrashHandler(null, CRASH_HANDLER_NAME));
    assertFalse(UncaughtHandlerCapture.isOurCrashHandler(APP_HANDLER, CRASH_HANDLER_NAME));
    assertTrue(UncaughtHandlerCapture.isOurCrashHandler(new FakeCrashHandler(), CRASH_HANDLER_NAME));
  }
}
