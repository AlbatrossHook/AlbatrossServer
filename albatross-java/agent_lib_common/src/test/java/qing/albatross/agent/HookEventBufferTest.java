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

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;

import org.json.JSONException;
import static org.junit.Assert.assertTrue;

import org.json.JSONObject;
import org.junit.Before;
import org.junit.Test;

/**
 * HookEventBuffer 的环形/游标/转义语义测试（纯 JVM，不依赖 Android）。
 */
public class HookEventBufferTest {

  @Before
  public void setUp() {
    HookEventBuffer.enable(8);
    // 单例跨测试共享，seq 归 1 让各用例的 seq 断言独立可判
    HookEventBuffer.resetForTest();
  }

  private static JSONObject parse(String line) {
    try {
      return new JSONObject(line);
    } catch (JSONException e) {
      throw new AssertionError("bad json line: " + line, e);
    }
  }

  @Test
  public void enableDisable() throws JSONException {
    HookEventBuffer.disable();
    assertFalse(HookEventBuffer.ENABLED);
    HookEventBuffer.enable(0);
    assertTrue(HookEventBuffer.ENABLED);
    assertEquals(HookEventBuffer.DEFAULT_CAPACITY,
        new JSONObject(HookEventBuffer.status()).getInt("capacity"));
    HookEventBuffer.disable();
    assertFalse(HookEventBuffer.ENABLED);
  }

  @Test
  public void ringOverwriteCountsDropped() throws JSONException {
    for (int i = 0; i < 12; i++) {
      HookEventBuffer.record("dyn", "enter", "m" + i, null, null, null, 1, "t");
    }
    JSONObject status = new JSONObject(HookEventBuffer.status());
    assertEquals(12, status.getInt("appended"));
    assertEquals(4, status.getInt("dropped")); // 12 条进容量 8 的环
    assertEquals(8, status.getInt("readable"));

    String out = HookEventBuffer.pull(0, 0);
    String[] lines = out.endsWith("\n") ? out.substring(0, out.length() - 1).split("\n") : out.split("\n");
    assertEquals("#", lines[0].substring(0, 1));
    JSONObject header = new JSONObject(lines[0].substring(1));
    assertEquals(5, header.getInt("first_seq")); // 最旧保留 seq=5
    assertEquals(13, header.getInt("next_seq"));
    assertEquals(4, header.getInt("skipped"));   // cursor=0 之前被覆盖 4 条
    // 逐条校验 JSON 合法且方法名正确
    JSONObject first = parse(lines[1]);
    assertEquals(5, first.getInt("seq"));
    assertEquals("m4", first.getString("method"));
    JSONObject last = parse(lines[lines.length - 1]);
    assertEquals(12, last.getInt("seq"));
    assertEquals("m11", last.getString("method"));
  }

  @Test
  public void cursorPagination() throws JSONException {
    for (int i = 0; i < 5; i++) {
      HookEventBuffer.record("ins", "enter", "f" + i, null, null, null, 7, "worker");
    }
    // 拉前 2 条
    String out = HookEventBuffer.pull(0, 0);
    String[] lines = out.endsWith("\n") ? out.substring(0, out.length() - 1).split("\n") : out.split("\n");
    assertEquals(6, lines.length); // header + 5 条
    assertEquals(2, parse(lines[2]).getInt("seq"));
    // 从 cursor=2 拉剩下的 3 条
    String pull2 = HookEventBuffer.pull(2, 0);
    String[] rest = pull2.endsWith("\n") ? pull2.substring(0, pull2.length() - 1).split("\n") : pull2.split("\n");
    assertEquals(4, rest.length);
    assertEquals(3, parse(rest[1]).getInt("seq"));
    assertEquals(5, parse(rest[3]).getInt("seq"));
    // 追赶后（cursor=next_seq-1）再拉为空
    String empty = HookEventBuffer.pull(5, 0);
    assertFalse(empty.contains("{\"seq\""));
  }

  @Test
  public void maxBytesStopsAtLineBoundary() throws JSONException {
    for (int i = 0; i < 5; i++) {
      HookEventBuffer.record("dyn", "leave", "g" + i, null, null, "some-return-value", 1, "t");
    }
    String out = HookEventBuffer.pull(0, 200);
    String[] lines = out.endsWith("\n") ? out.substring(0, out.length() - 1).split("\n") : out.split("\n");
    assertTrue("should be truncated", lines.length < 6);
    assertTrue(lines.length >= 2);
    // 每行都是完整 JSON（行边界截断不破坏记录）
    for (int i = 1; i < lines.length; i++) {
      parse(lines[i]);
    }
  }

  @Test
  public void recordFieldsAndEscaping() throws JSONException {
    HookEventBuffer.record("dyn", "enter", "com.x.Y\"z\\n", "obj with \"quote\"",
        "[\"a\\b\", 1]", null, 42, "th\"read");
    String out = HookEventBuffer.pull(0, 0);
    String[] lines = out.endsWith("\n") ? out.substring(0, out.length() - 1).split("\n") : out.split("\n");
    JSONObject record = parse(lines[1]);
    assertEquals("com.x.Y\"z\\n", record.getString("method"));
    assertEquals("obj with \"quote\"", record.getString("this"));
    assertEquals("[\"a\\b\", 1]", record.getString("args"));
    assertEquals("th\"read", record.getString("thread"));
    assertEquals(42, record.getInt("tid"));
    assertEquals("dyn", record.getString("kind"));
    assertEquals("enter", record.getString("phase"));
    assertTrue(record.has("ts"));
    assertTrue(record.getLong("seq") > 0);
  }

  @Test
  public void clearKeepsCursorMonotonic() throws JSONException {
    HookEventBuffer.record("dyn", "enter", "a", null, null, null, 1, "t");
    long nextBefore = new JSONObject(HookEventBuffer.status()).getLong("next_seq");
    HookEventBuffer.clear();
    assertEquals(0, new JSONObject(HookEventBuffer.status()).getInt("readable"));
    assertEquals(nextBefore, new JSONObject(HookEventBuffer.status()).getLong("next_seq"));
    // 清空后旧 cursor 拉不到东西也不出错
    String out = HookEventBuffer.pull(1, 0);
    assertFalse(out.contains("{\"seq\""));
    HookEventBuffer.record("dyn", "enter", "b", null, null, null, 1, "t");
    assertEquals(nextBefore,
        parse(HookEventBuffer.pull(0, 0).split("\n")[1]).getLong("seq"));
  }

  @Test
  public void concurrentRecording() throws InterruptedException {
    HookEventBuffer.enable(1024);
    HookEventBuffer.clear();
    Thread[] threads = new Thread[4];
    for (int t = 0; t < threads.length; t++) {
      final int base = t * 100;
      threads[t] = new Thread(() -> {
        for (int i = 0; i < 100; i++) {
          HookEventBuffer.record("dyn", "enter", "c" + (base + i), null, null, null, 1, "t");
        }
      });
      threads[t].start();
    }
    for (Thread thread : threads) {
      thread.join();
    }
    String out = HookEventBuffer.pull(0, 0);
    String[] lines = out.endsWith("\n") ? out.substring(0, out.length() - 1).split("\n") : out.split("\n");
    assertEquals(401, lines.length); // header + 400 条，无丢失
  }

  /**
   * 回归：record（命中线程）与 enable/pull/clear/status（RPC 线程）并发交错。
   * 曾因 record 用实例锁、其余用类锁互不互斥，enable 换环/重置 seq 与在飞
   * record 交错可令 pull 算出负下标（ring[-1]）或撕裂 long。统一 INSTANCE 锁后
   * 必须无异常完成。
   */
  @Test
  public void recordVersusPullEnableClear() throws InterruptedException {
    HookEventBuffer.enable(64);
    HookEventBuffer.clear();
    final Throwable[] failure = {null};
    Thread recorder = new Thread(() -> {
      try {
        for (int i = 0; i < 20000; i++) {
          HookEventBuffer.record("dyn", "enter", "m" + i, new Object(), "a", null, 1, "t");
        }
      } catch (Throwable e) {
        failure[0] = e;
      }
    });
    Thread puller = new Thread(() -> {
      try {
        for (int i = 0; i < 2000; i++) {
          HookEventBuffer.pull(i, 4096);
          HookEventBuffer.status();
          if ((i % 500) == 499) {
            HookEventBuffer.clear();
            HookEventBuffer.enable(32);   // 换容量：最凶的交错源
            HookEventBuffer.enable(64);
          }
        }
      } catch (Throwable e) {
        failure[0] = e;
      }
    });
    recorder.start();
    puller.start();
    recorder.join(30000);
    puller.join(30000);
    assertEquals(false, recorder.isAlive());
    assertEquals(false, puller.isAlive());
    if (failure[0] != null) {
      throw new AssertionError("concurrent access failed", failure[0]);
    }
  }

  /** 回归：receiver 的 toString() 抛异常时必须被兜住，不能逃进被插桩调用点 */
  @Test
  public void hostileReceiverToString() throws JSONException {
    HookEventBuffer.enable(8);
    HookEventBuffer.clear();
    Object hostile = new Object() {
      @Override
      public String toString() {
        throw new IllegalStateException("boom");
      }
    };
    HookEventBuffer.record("ins", "enter", "hostile", hostile, null, null, 1, "t"); // 不得抛出
    String out = HookEventBuffer.pull(0, 0);
    String[] lines = out.split("\n");
    JSONObject row = parse(lines[1]);
    assertTrue(row.getString("this").contains("<toString threw"));
  }
}
