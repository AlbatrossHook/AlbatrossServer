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
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.junit.After;
import org.junit.Before;
import org.junit.Test;

/**
 * {@code setIntercept} 的回执语义（agent v7）。
 *
 * <p>v7 起这个方法由 void 改为 boolean：根服务（native armIntercept）按返回值决定
 * 「记账」还是「回滚并报 SYSTEM_CRASHED」。旧实现是 void，根服务只能判「发出去了」，
 * agent 侧装钩缺失/写表失败完全不可观测——真机形态是 Manager 显示已同步、
 * launch 拦截静默不生效。
 *
 * <p>成功口径：launch 拦截钩子已装（{@code isInit}，由 initIntercept() 置位）+ 写表
 * 成功（token 已存在也算成功，根服务重连/重复 add 会重下发，幂等）。没有 AMS 钩子时
 * interceptApps 没有任何读者，写进去也永远不会触发 launch 注入 ⇒ 必须返回 false
 * 且不在 agent 里留下半条状态。
 */
public class SystemServerInjectAgentInterceptTest {

  private SystemServerInjectAgent agent;

  @Before
  public void setUp() {
    agent = SystemServerInjectAgent.v();
    SystemServerInjectAgent.interceptApps.clear();
    SystemServerInjectAgent.interceptAll = false;
    agent.isInit = false;
  }

  @After
  public void tearDown() {
    SystemServerInjectAgent.interceptApps.clear();
    SystemServerInjectAgent.interceptAll = false;
    agent.isInit = false;
  }

  /** 版本 tag 是根服务能力门（native SYSTEM_AGENT_VERSION_SET_INTERCEPT_ACK）的唯一依据。 */
  @Test
  public void versionTagEnablesTheAck() {
    // v7 是 native 能力门的下限（src/server/albatross_server_impl.cpp 的
    // SYSTEM_AGENT_VERSION_SET_INTERCEPT_ACK）；tag 必须与 AGENT_VERSION 自洽
    // （客户端扫 tag、agent 自报 AGENT_VERSION），不要用回退 tag 让测试变绿。
    assertTrue("agent version must satisfy the native v7 ack gate",
        SystemServerInjectAgent.AGENT_VERSION >= 7);
    assertTrue("version tag must agree with AGENT_VERSION: " + SystemServerInjectAgent.AGENT_VERSION_TAG,
        SystemServerInjectAgent.AGENT_VERSION_TAG.endsWith("-v" + SystemServerInjectAgent.AGENT_VERSION));
  }

  /** 钩子没装：返回值 false，且**不写表**（不留"看着挂上了、其实没人读"的状态）。 */
  @Test
  public void refusesToArmWithoutLaunchHooks() {
    assertFalse(agent.setIntercept(10123, "com.example.app"));
    assertNull(SystemServerInjectAgent.interceptApps.get(10123));
    // uid 全进程形态同样拒绝
    assertFalse(agent.setIntercept(10124, null));
    assertNull(SystemServerInjectAgent.interceptApps.get(10124));
  }

  /** 钩子已装：包形态 / 聚合 token 形态 / uid 全进程形态都返回 true，重复下发幂等。 */
  @Test
  public void armsAllFormsWhenHooksInstalled() {
    agent.isInit = true;

    // uid > SYSTEM_UID：单包形态
    assertTrue(agent.setIntercept(10123, "com.example.app"));
    assertTrue(PackageTokens.has(SystemServerInjectAgent.shouldInterceptUid(10123), "com.example.app"));
    // 同一包重复下发（根服务重连/重复 add）：仍然成功，语义幂等
    assertTrue(agent.setIntercept(10123, "com.example.app"));

    // uid == SYSTEM_UID：':pkg' 聚合串，第二个包必须能追加
    assertTrue(agent.setIntercept(1000, "com.android.settings"));
    assertTrue(agent.setIntercept(1000, "com.android.phone"));
    String shared = SystemServerInjectAgent.shouldInterceptUid(1000);
    assertTrue(PackageTokens.has(shared, "com.android.settings"));
    assertTrue(PackageTokens.has(shared, "com.android.phone"));

    // uid 全进程形态
    assertTrue(agent.setIntercept(10456, null));
    assertEquals(SystemServerInjectAgent.NO_FILTER, SystemServerInjectAgent.shouldInterceptUid(10456));
  }

  /** 空包名不是有效武装（native 不会发，直接 RPC 调用者可能），必须 false 且不写表。 */
  @Test
  public void rejectsEmptyPackage() {
    agent.isInit = true;
    assertFalse(agent.setIntercept(10789, ""));
    assertNull(SystemServerInjectAgent.interceptApps.get(10789));
  }

  /** interceptAll 与 setIntercept 是两条独立通路，后者不覆盖前者。 */
  @Test
  public void doesNotClobberInterceptAll() {
    agent.isInit = true;
    SystemServerInjectAgent.interceptAll = true;
    assertTrue(agent.setIntercept(10890, "com.example.app"));
    assertTrue(SystemServerInjectAgent.interceptAll);
    assertEquals(SystemServerInjectAgent.NO_FILTER, SystemServerInjectAgent.shouldInterceptUid(99999));
  }
}
