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

class AlbatrossException(Exception):
  pass


class ResourceNotFound(AlbatrossException):
  """The Android payload (jniLibs/agent) could not be located.

  Raised lazily when the payload is first needed, so importing the package
  never depends on a downloaded release resource bundle.
  """


class PluginBuildError(AlbatrossException):
  """Compiling a Java plugin to a dex failed (bad source, missing toolchain,
  missing AlbatrossPlugin support class, javac/d8 error, ...)."""


class PluginInjectionError(AlbatrossException):
  """The plugin dex could not be injected into the target app (bad plugin
  file/class, no root, no running process, ...)."""


class PluginStoreError(AlbatrossException):
  """A plugin is missing from (or inconsistent in) the local plugin store."""

  def __init__(self, message, code='plugin_store_error'):
    super().__init__(message)
    self.code = code


class PluginRepoError(AlbatrossException):
  """A plugin repository could not be fetched, parsed or verified."""

  def __init__(self, message, code='plugin_repo_error'):
    super().__init__(message)
    self.code = code


class SystemServerAgentIncomplete(AlbatrossException):
  """system_server 里的 agent 只完成了 native 半边：unix 端点活着，但 Java 侧 RPC 表没注册。

  `SystemServerInjectAgent.loadLibrary` 先 `createServer()`（native 侧置上
  `server->userData`）再 `init()`；init 返回 false / registerApi 抛异常后，进程里
  就永久留下"端点能连、RPC 表只有 native/基础方法（没有 init/get_version）"的
  状态，之后每次 `load_dex` 都被 refuse-re-init 拒绝。除了重启 system_server
  没有恢复路径（该错误态下进程只能重启）。
  """
  code = 'system_server_agent_incomplete'


class DeviceOffline(AlbatrossException):
  code = 'device_offline'

  def __init__(self, device):
    self.device = device

  def __repr__(self):
    return f'device {self.device} offline'

  __str__ = __repr__


class DeviceNoFindErr(AlbatrossException):
  code = 'usage'

  def __init__(self, device_id):
    self.device_id = device_id

  def __repr__(self):
    return (f'device {self.device_id} not found; check `adb devices -l` '
            'or pass an existing serial')

  __str__ = __repr__


class NoDeviceFound(AlbatrossException):
  code = 'usage'

  def __init__(self, message=None):
    super().__init__(message or 'no online device found; connect a device (check `adb devices -l`) '
                                'or pass --device <serial>')


class DeviceNotRoot(AlbatrossException):
  def __init__(self, device):
    self.device = device

  def __repr__(self):
    return (f'device {self.device} is not rooted; root (su -c id = uid=0) is required '
            'to inject the app_agent')

  __str__ = __repr__


class DeviceReboot(AlbatrossException):
  pass


class PackageNotInstalled(AlbatrossException):
  def __init__(self, package):
    self.package = package

  def __repr__(self):
    return f'package {self.package} not install'

  __str__ = __repr__


class AttachFailed(AlbatrossException):
  """attach 系列(attach/attach_with_plugin_ids/attach_with_plugins/launch_fast)没有任何进程成功。

  只在调用方显式传 raise_on_fail=True 时抛出,默认行为仍是返回空列表(向后兼容)。
  failures 与日志里打印的汇总同源,每项形如
  {'pid': int|None, 'stage': 'process'|'inject_albatross'|'load_plugin'|'load_plugin_by_id'|'args',
   'result': 'INJECT_PROCESS_SLEEPING(-6)'|None, 'detail': str|None, 'hint': str|None}。
  """

  def __init__(self, action, target, failures=None):
    self.action = action
    self.target = target
    self.failures = list(failures or [])

  def describe(self):
    lines = [f'{self.action} {self.target}: 全部失败,没有任何进程/规则生效']
    for item in self.failures:
      line = f"  - pid={item.get('pid')} {item.get('stage')}"
      if item.get('result'):
        line += f" -> {item['result']}"
      if item.get('detail'):
        line += f" ({item['detail']})"
      if item.get('hint'):
        line += f"; {item['hint']}"
      lines.append(line)
    return '\n'.join(lines)

  def __repr__(self):
    return self.describe()

  __str__ = __repr__
