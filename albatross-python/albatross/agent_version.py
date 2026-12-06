# Copyright 2025 QingWan (qingwanmail@foxmail.com)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""system_server agent 的版本识别与"要不要重启 system_server"的判定。

agent 侧的唯一数据源是 ``SystemServerInjectAgent.AGENT_VERSION``；它被拼进
``AGENT_VERSION_TAG``（``"albatross-system-agent-v" + AGENT_VERSION``），javac 会把
这个常量表达式折叠成单个字符串常量进 dex 字符串池，所以这里可以直接在 dex 字节里
扫版本号，不需要 dexdump / build-tools，也不需要额外的 sidecar 文件（dex 走哪条分发
渠道都自带版本）。

重启判定只做一件事：**运行中的 agent 版本 < 设备上即将部署的 agent 版本**才值得软重启
system_server。版本相同（哪怕字节变了：改注释、改日志、内部重构）不重启——这正是这条
机制存在的理由。版本号忘了 bump 时用 ``ALBATROSS_SYSTEM_AGENT_RESTART=always`` 退回
"有变化就重启"的旧行为。
"""

import io
import os
import re
import zipfile

AGENT_VERSION_TAG_PREFIX = b'albatross-system-agent-v'
AGENT_VERSION_PATTERN = re.compile(re.escape(AGENT_VERSION_TAG_PREFIX) + rb'(\d+)')
_CLASS_DEX_PATTERN = re.compile(r'classes\d*\.dex$')

RESTART_POLICY_VERSION = 'version'
RESTART_POLICY_ALWAYS = 'always'
RESTART_POLICIES = (RESTART_POLICY_VERSION, RESTART_POLICY_ALWAYS)
RESTART_POLICY_ENV = 'ALBATROSS_SYSTEM_AGENT_RESTART'


def version_pattern(prefix=None):
  """版本 tag 的正则；prefix 为混淆构建的派生前缀（obfuscation.json 的
  ``agent_version_prefix``）。不给时用 canonical 前缀。"""
  if not prefix:
    return AGENT_VERSION_PATTERN
  raw = prefix.encode('utf-8', 'ignore') if isinstance(prefix, str) else prefix
  return re.compile(re.escape(raw) + rb'(\d+)')


def parse_agent_version(data, prefix=None) -> int | None:
  """从（裸）dex 字节里取 agent 版本；找不到或值不唯一时返回 None。"""
  if not data:
    return None
  if isinstance(data, str):
    data = data.encode('utf-8', 'ignore')
  pattern = version_pattern(prefix)
  versions = {int(match.group(1)) for match in pattern.finditer(data)}
  if len(versions) != 1:
    return None
  return versions.pop()


def read_agent_version(path, prefix=None) -> int | None:
  """读取本地 agent 文件（裸 dex 或 APK/JAR）里的版本；读不到返回 None。

  None 表示"这份 payload 没有版本信息"（老构建/非本仓产物/文件损坏），调用方应退回
  旧判据而不是当成版本 0——否则每次调用都会重启一次 system_server。
  """
  try:
    with open(path, 'rb') as fp:
      data = fp.read()
  except (OSError, TypeError):
    return None
  if data[:2] != b'PK':
    return parse_agent_version(data, prefix)
  # APK/JAR 形态：classes*.dex 被 deflate，原样扫字节扫不到 tag（--agent-dex-from-apk
  # 的逃生口会产出这种文件），按条目解压后再扫。
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      names = sorted(name for name in archive.namelist() if _CLASS_DEX_PATTERN.match(name))
      versions = {parse_agent_version(archive.read(name), prefix) for name in names}
  except (OSError, zipfile.BadZipFile):
    return None
  versions.discard(None)
  if len(versions) != 1:
    return None
  return versions.pop()


def restart_policy_from_env(environ=None) -> str:
  """ALBATROSS_SYSTEM_AGENT_RESTART 的取值；非法值按默认 version 处理。"""
  value = (environ if environ is not None else os.environ).get(RESTART_POLICY_ENV)
  if value is None:
    return RESTART_POLICY_VERSION
  value = str(value).strip().lower()
  return value if value in RESTART_POLICIES else RESTART_POLICY_VERSION


def decide_system_server_restart(*, has_agent, running, deployed, file_updated, mapping_stale,
                                 running_has_version_rpc=True, policy=RESTART_POLICY_VERSION):
  """返回 (是否重启, 原因)。

  has_agent       system_server 的 maps 里已经有 albatross agent
  running         运行中的 agent 版本（RPC get_version），拿不到为 None
  deployed        设备上即将部署的 agent 版本（本地 payload 的 tag），未知为 None
  file_updated    本次 push 确实改了设备上的 agent 文件
  mapping_stale   映射里的 agent dex 是 (deleted)/路径不符/多份（见
                  _system_server_agent_state）
  running_has_version_rpc  运行中的 agent 有没有 get_version RPC。running 为 None 时
                  用它区分两种"版本未知"：True = 探针没成功（agent 忙/超时/通道抖动），
                  False = 连上了但 RPC 表里没有 get_version（确定是老 agent）
  policy          version（默认，版本门控）/ always（旧行为：有变化或映射脏就重启）

  语义约定：
  - 版本相同 != 不部署：文件照推，只是不为它重启 system_server（下次真 bump 时一起生效）。
  - running > deployed 不重启：不靠重启去做降级。
  - 拿不到运行版本时分两种：agent 忙、RPC 超时、通道断开只是**探针失败**，不该变成
    一次 system_server 重启（退回旧判据）；而 RPC 表里没有 get_version 说明运行中的
    agent 确定早于版本门控（已知更旧），才允许重启。默认 True 的"未知"按探针失败处理。
  - payload 没有版本号时**退回旧判据**，而不是一律重启。
  """
  if not has_agent:
    return False, 'no agent injected yet'
  if policy == RESTART_POLICY_ALWAYS:
    if file_updated or mapping_stale:
      return True, 'policy=always: agent file updated or mapping stale'
    return False, 'policy=always: nothing changed'
  if deployed is None:
    if file_updated or mapping_stale:
      return True, 'deployed agent version unknown: agent file updated or mapping stale'
    return False, 'deployed agent version unknown: nothing changed'
  if running is None:
    if file_updated:
      return True, 'running agent version unknown: agent file updated'
    if mapping_stale:
      return True, 'running agent version unknown: agent mapping stale'
    if not running_has_version_rpc:
      # 确定的"运行中 agent 比任何带版本的部署都旧"（连 get_version 都没有），
      # 与探针失败（超时/agent 忙/通道抖动）不同，可以作为重启理由。
      return True, 'running agent predates get_version rpc (deployed v%d)' % deployed
    return False, 'running agent version unknown: nothing changed'
  if running < deployed:
    return True, f'running agent v{running} < deployed v{deployed}'
  if running > deployed:
    return False, f'running agent v{running} > deployed v{deployed} (not downgrading)'
  return False, f'running agent v{running} == deployed v{deployed}'
