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
package qing.albatross.app.agent.client;

public interface AlbatrossServerApi {

  byte getProcessIsa(int pid);


  byte getServiceIsa();

  int getProcessPid(String processName);

  byte injectAlbatross(int pid, int flags, String tempDir);

  boolean set_2ndArchLib(String libPath);

  boolean setArchLib(String libPath);


  byte loadPlugin(int pid, String appAgentDex, String agentLib, String albatrossClass, String agentClass,
                  String agentRegisterFunc, int albatrossInitFlags, String extraInfo, String pluginDex, String pluginLib,
                  String pluginClass, String argString, int argInt);

  byte loadDex(int pid, String dexPath, String libPath, String registerClass, String className, String loaderFunc, int albatrossInitFlags, String param1, int param2);

  byte registerPlugin(int pluginId, String pluginDex, String pluginLib, String pluginClass, String param1, int param2);

  byte modifyPlugin(int pluginId, String pluginClass, String param1, int param2);

  byte deletePlugin(int pluginId,boolean affectExist);

  boolean deletePluginRule(int pluginId, int appId);

  byte addPluginRule(int pluginId, int appId, String process);

  /**
   * 添加插件规则并附带 launch 二级过滤（进程名/组件类型）。
   *
   * <p>process 语义同 {@link #addPluginRule}（uid 1000 时是包名 token）；filterPkg 是过滤项
   * 挂靠的包名（null = 对该 uid 的所有包生效）；processes/types 是逗号分隔的规格。
   * 旧根服务没有这个 RPC 时客户端会拿到 {@code SET_FILTER_ERR}，不会静默降级。
   */
  byte addPluginRuleEx(int pluginId, int appId, String process, String filterPkg,
      String processes, String types);

  void setAppInfo(int uid, String info);

  byte disablePlugin(int pid, int pluginId);

  byte setAppAgent(String agentDex, String agentLib, String albatrossClass, String agentClass, String registerFunc, int albatrossInitFlags);

  byte setSystemServerAgent(String agentDex, String agentClass, String serverName, int albatrossInitFlags, String serverAddress, int initFlags);


  boolean patchSelinux();

  /* 动态追加 SELinux allow 规则（allow <source> <target>:<klass> { <perms> }）。
   * 返回成功 ensure 的权限条数（含原本已存在的），负值为服务端错误码。 */
  int addSelinuxRule(String source, String target, String klass, String perms);

  boolean supportExtendKpm();

  boolean setInjectFlags(int flags, String tempPath);

  boolean isInjected();

  int getTid();

  void stop();

  byte loadSystemPlugin(String pluginDex, String pluginLib, String pluginCLass, String pluginParams, int pluginFlags);


  String shell(String command);

  String uidProcesses(int uid, boolean onlyJava);

  boolean isLsposedInjected();

}
