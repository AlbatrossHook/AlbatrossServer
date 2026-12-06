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


import qing.albatross.exception.AlbatrossErr;
import qing.albatross.server.Broadcast;

public interface SystemServerApi {

  String getTopActivity(boolean detail);

  String getLaunchPackage();

  String getAllProcesses();

  String startActivity(String pkgName, String activity, int uid);

  String getTargetProcess(String pkgName);

  String sendBroadcast(String pkgName, String receiver, String action, int uid);

  String getAppProcesses();

  boolean init();


  int setInterceptApp(String packageName, boolean clear);

  int addWatchApp(String packageName, boolean clear);

  /**
   * 武装「拦截该 uid / uid 下的某个包」，返回**是否真的生效**（v7 起带回执）。
   *
   * <p>根服务（native {@code armIntercept}）按这个返回值决定记账还是回滚：false ⇒
   * 报 SYSTEM_CRASHED 并撤销本地规则。旧实现是 void，根服务只能判「发出去了」，
   * agent 侧装钩缺失/写表失败不可观测。
   *
   * @param uid     目标 uid；{@code process == null} 表示该 uid 的全进程形态（agent 存
   *                {@link qing.albatross.android.system_server.SystemServerInjectAgent#NO_FILTER}）
   * @param process 包名 token（uid ≤ 1000 时按 ':' 分隔的精确 token 追加去重）；null = 全进程
   * @return true = 写表成功（token 已存在也算成功，重连重下发是幂等的）**且** launch 拦截
   * 钩子已装（{@code initIntercept()} 成功过）；false = 未生效，调用方必须回滚
   */
  boolean setIntercept(int uid, String process);

  void removeIntercept(int uid, String process);

  /**
   * launch 注入的二级过滤：uid 命中后按 (包名, 进程名, 组件类型) 收窄。
   *
   * <p>过滤在 system_server 侧判定，不命中就完全不广播 —— 根服务/Python 订阅者不会
   * 注入，也没有 ack 与 removeIntercept 的副作用。
   *
   * @param uid       目标 uid（与 setIntercept/setInterceptApp 用的是同一个键）
   * @param pkg       过滤项挂靠的包名；null 表示对该 uid 的所有包生效（共享 uid 下按包区分）
   * @param processes 逗号分隔的进程规格：main、:remote、完整名/glob（* ?）、! 前缀排除
   * @param types     逗号分隔的组件类型：activity/service/broadcast/provider/restart/...，! 前缀排除
   * @return 规格是否被接受（空 token、裸 {@code !}、内嵌空白/非法字符、超长等非法规格拒绝并落日志）；
   * processes / types 都为空表示移除：pkg 为 null 时移除该 uid 的全部过滤项，否则只移除该 pkg 的
   */
  boolean setInterceptFilter(int uid, String pkg, String processes, String types);

  /** 当前 intercept uid 集合与 launch 过滤项（JSON 诊断，排查「为什么没注入」用）。 */
  String interceptFilterState();

  void clearIntercept();

  boolean forceStopApp(String pkgName);

  boolean setTopApp(String pkgName);

  boolean setInterceptAll(boolean intercept);

  int initIntercept();

  String getFrontActivity();

  String getFrontActivityQuick();

  void setAppAndroidId(int uid, String android_id) throws AlbatrossErr;

  @Broadcast
  byte launchProcess(int uid, int pid, String pkg, String processName, String data);


  @Broadcast
  void collectData(String data);

  int getVersion();

  String allowAppPermission(String pkgName, String permissionName, int uid);

  byte clearUid(int uid);

  void stabilityTest(int count);
}
