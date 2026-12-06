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

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Before;
import org.junit.Test;

/** LaunchFilter 的纯 JVM 单测（不依赖 Android）。 */
public class LaunchFilterTest {

  private static final int UID = 10123;
  private static final String PKG = "com.foo";
  private static final String MAIN = "com.foo";
  private static final String REMOTE = "com.foo:remote";
  private static final String PUSH = "com.foo:push";

  @Before
  public void setUp() {
    LaunchFilter.clearAll();
  }

  @Test
  public void noFilterPassesEverything() {
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "service"));
    assertTrue(LaunchFilter.matches(999, "other.pkg", "other.pkg:remote", null));
  }

  @Test
  public void mainTokenMatchesOnlyDefaultProcess() {
    assertTrue(LaunchFilter.update(UID, PKG, "main", null));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertFalse(LaunchFilter.matches(UID, PKG, REMOTE, "activity"));
  }

  @Test
  public void mainWithoutPkgFallsBackToNoColon() {
    assertTrue(LaunchFilter.update(UID, null, "main", null));
    assertTrue(LaunchFilter.matches(UID, null, MAIN, "activity"));
    assertFalse(LaunchFilter.matches(UID, null, REMOTE, "activity"));
  }

  @Test
  public void colonSuffixMatchesSubProcess() {
    assertTrue(LaunchFilter.update(UID, PKG, ":remote", null));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "service"));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    /* 不带冒号也按冒号后的最后一段匹配 */
    assertTrue(LaunchFilter.update(UID, PKG, "push", null));
    assertTrue(LaunchFilter.matches(UID, PKG, PUSH, "service"));
    assertFalse(LaunchFilter.matches(UID, PKG, REMOTE, "service"));
  }

  @Test
  public void globMatchesFullProcessName() {
    assertTrue(LaunchFilter.update(UID, PKG, "com.foo*", null));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "activity"));
    assertFalse(LaunchFilter.matches(UID, PKG, "com.bar", "activity"));
  }

  @Test
  public void exclusionWins() {
    assertTrue(LaunchFilter.update(UID, PKG, "!com.foo", null));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "service"));

    /* 只有排除项时默认放行，命中排除即拒绝 */
    assertTrue(LaunchFilter.update(UID, PKG, "!*:push", null));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "service"));
    assertFalse(LaunchFilter.matches(UID, PKG, PUSH, "service"));
  }

  @Test
  public void activityCategoryCoversVariants() {
    assertTrue(LaunchFilter.update(UID, PKG, null, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "top-activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "next-top-activity"));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "service"));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "broadcast"));
  }

  @Test
  public void providerAndRawTypeNames() {
    assertTrue(LaunchFilter.update(UID, PKG, null, "content provider,service"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "content provider"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "service"));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "broadcast"));
  }

  @Test
  public void serviceExclusion() {
    assertTrue(LaunchFilter.update(UID, PKG, null, "!service"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "service"));
  }

  @Test
  public void restartSkipsTypeFilter() {
    assertTrue(LaunchFilter.update(UID, PKG, null, "activity"));
    /* 崩溃重启无法还原原始原因：类型过滤跳过，只按 pkg/进程名判 */
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "restart"));
    /* 进程名过滤仍然生效 */
    assertTrue(LaunchFilter.update(UID, PKG, "main", "activity"));
    assertFalse(LaunchFilter.matches(UID, PKG, REMOTE, "restart"));
  }

  @Test
  public void unknownTypeIsInert() {
    assertTrue(LaunchFilter.update(UID, PKG, null, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, null));
    assertTrue(LaunchFilter.update(UID, PKG, null, "!activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, null));
  }

  @Test
  public void otherMatchesUnknownTypes() {
    assertTrue(LaunchFilter.update(UID, PKG, null, "other"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "vendor-custom"));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, ""));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
  }

  @Test
  public void perPackageItemsAreOred() {
    /* 共享 uid：同一个 uid 下 A 包只要 main，B 包只要 :remote */
    assertTrue(LaunchFilter.update(UID, "com.a", "main", null));
    assertTrue(LaunchFilter.update(UID, "com.b", ":remote", null));
    assertTrue(LaunchFilter.matches(UID, "com.a", "com.a", "activity"));
    assertFalse(LaunchFilter.matches(UID, "com.a", "com.a:remote", "activity"));
    assertTrue(LaunchFilter.matches(UID, "com.b", "com.b:remote", "service"));
    assertFalse(LaunchFilter.matches(UID, "com.b", "com.b", "activity"));
    /* uid 里没有的包一律拒绝（过滤项存在时必须是某个 item 命中） */
    assertFalse(LaunchFilter.matches(UID, "com.c", "com.c", "activity"));
  }

  @Test
  public void lastWriterWinsForSamePackage() {
    assertTrue(LaunchFilter.update(UID, PKG, "main", null));
    assertTrue(LaunchFilter.update(UID, PKG, ":remote", "service"));
    assertFalse(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "service"));
  }

  @Test
  public void emptySpecRemoves() {
    assertTrue(LaunchFilter.update(UID, PKG, "main", null));
    assertTrue(LaunchFilter.update(UID, "com.a", "main", null));
    /* 只删单个 pkg 的 item：com.a 的 item 没了，com.foo 的仍在（uid 有过滤项时必须是某个 item 命中） */
    assertTrue(LaunchFilter.update(UID, "com.a", null, null));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
    assertFalse(LaunchFilter.matches(UID, "com.a", "com.a", "activity"));
    /* pkg == null 删整个 uid */
    assertTrue(LaunchFilter.update(UID, null, null, null));
    assertFalse(LaunchFilter.hasFilter(UID));
    assertTrue(LaunchFilter.matches(UID, "com.a", "com.a", "activity"));
  }

  @Test
  public void invalidSpecIsRejectedAndKeepsState() {
    assertFalse(LaunchFilter.update(UID, PKG, "a,,b", null));
    assertFalse(LaunchFilter.update(UID, PKG, "!", null));
    assertFalse(LaunchFilter.update(UID, PKG, "a b", null));
    assertFalse(LaunchFilter.update(UID, PKG, null, "activity=>1"));
    assertFalse(LaunchFilter.hasFilter(UID));
    assertTrue(LaunchFilter.matches(UID, PKG, MAIN, "activity"));
  }

  @Test
  public void removeUidAndClearAll() {
    assertTrue(LaunchFilter.update(UID, PKG, "main", null));
    LaunchFilter.removeUid(UID);
    assertFalse(LaunchFilter.hasFilter(UID));
    assertTrue(LaunchFilter.update(UID, PKG, "main", null));
    LaunchFilter.clearAll();
    assertFalse(LaunchFilter.hasFilter(UID));
    assertTrue(LaunchFilter.matches(UID, PKG, REMOTE, "activity"));
  }

  @Test
  public void globMatcher() {
    assertTrue(LaunchFilter.globMatch("*", "a:b"));
    assertTrue(LaunchFilter.globMatch("com.f?o", "com.foo"));
    assertTrue(LaunchFilter.globMatch("*:remote*", "com.foo:remote2"));
    assertFalse(LaunchFilter.globMatch("com.foo", "com.foo:remote"));
    assertTrue(LaunchFilter.globMatch("*foo*", "xxfoo yy".replace(" ", "")));
  }
}
