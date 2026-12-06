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

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/** shared uid 包 token 的精确匹配/增删（纯 JVM 单测）。 */
public class PackageTokensTest {

  @Test
  public void hasIsExactToken() {
    assertTrue(PackageTokens.has(":com.foo", "com.foo"));
    assertTrue(PackageTokens.has(":com.foo:com.foobar", "com.foo"));
    assertTrue(PackageTokens.has(":com.foo:com.foobar", "com.foobar"));
    /* 前缀包不能互相命中（旧 contains 在这里误判） */
    assertFalse(PackageTokens.has(":com.foobar", "com.foo"));
    assertFalse(PackageTokens.has(":com.foo", "com.foobar"));
    assertFalse(PackageTokens.has(":com.foo", "foo"));
    assertFalse(PackageTokens.has(null, "com.foo"));
    assertFalse(PackageTokens.has(":com.foo", null));
    assertFalse(PackageTokens.has(":com.foo", ""));
  }

  @Test
  public void addAppendsOnlyWhenMissing() {
    assertEquals(":com.foo", PackageTokens.add(null, "com.foo"));
    assertEquals(":com.foo", PackageTokens.add("", "com.foo"));
    String cond = ":com.foobar";
    /* 已存在：原样返回（同一引用，调用方据引用判变化） */
    assertSame(cond, PackageTokens.add(cond, "com.foobar"));
    /* 前缀包必须能追加（旧 contains(":com.foo") 在 ":com.foobar" 上误判已存在） */
    assertEquals(":com.foobar:com.foo", PackageTokens.add(cond, "com.foo"));
    assertSame(cond, PackageTokens.add(cond, null));
  }

  @Test
  public void removeIsExactToken() {
    assertEquals(":com.foobar", PackageTokens.remove(":com.foo:com.foobar", "com.foo"));
    assertEquals(":com.foo", PackageTokens.remove(":com.foo:com.foobar", "com.foobar"));
    assertEquals("", PackageTokens.remove(":com.foo", "com.foo"));
    String cond = ":com.foobar";
    /* 旧 replace(":com.foo", "") 会把它截成 ":bar"；精确删除必须原样返回 */
    assertSame(cond, PackageTokens.remove(cond, "com.foo"));
    assertEquals("", PackageTokens.remove(cond, "com.foobar"));
    /* 同一 token 出现多次（理论上不会，但删除要全收口） */
    assertEquals(":com.foobar", PackageTokens.remove(":com.foo:com.foobar:com.foo", "com.foo"));
  }
}
