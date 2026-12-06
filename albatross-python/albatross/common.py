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
import json
import logging
import os
import shutil
import signal
from pathlib import Path

import toml
import re
import subprocess
from . import resources
from . import class_map
from .exceptions import ResourceNotFound
from .wrapper import cached_class_property

OUT_TIME_CODE = 996
FAULT_CODE = 997
DEFAULT_NAMESPACE = 'qing.albatross'


def _mapped_relative(namespace, relative):
  """框架类相对路径按命名空间映射简单名（canonical 恒等）。"""
  if class_map.is_canonical(namespace):
    return relative
  return class_map.map_relative(namespace, relative)


import random
import string

logger = logging.getLogger("albatross")

lib_origin_name = 'libalbatross_base.so'
SYSTEM_UID = 1000

ERROR_SPLIT = b"Error:\n"
ERROR_SPLIT2 = b'\n' + ERROR_SPLIT


def generate_random_variable_name(length=None, min_length=1, max_length=20, underline=True):
  """
  生成随机变量名，可指定长度或使用随机长度

  参数:
      length: 可选，变量名的固定长度。如果为None，则使用随机长度
      min_length: 随机长度时的最小长度，默认为1
      max_length: 随机长度时的最大长度，默认为20

  返回:
      随机生成的符合Python命名规范的变量名
  """
  # 确定最终使用的长度
  if length is not None:
    if length <= 0:
      raise ValueError("变量名长度必须大于0")
    final_length = length
  else:
    if min_length <= 0 or max_length < min_length:
      raise ValueError("无效的长度范围设置")
    final_length = random.randint(min_length, max_length)

  # 第一个字符只能是字母或下划线
  first_chars = string.ascii_letters
  # 后续字符可以是字母、数字或下划线
  other_chars = string.ascii_letters + string.digits
  if underline:
    first_chars += '_'
    other_chars += '_'

  # 生成第一个字符
  variable_name = [random.choice(first_chars)]

  # 生成剩余字符
  if final_length > 1:
    variable_name += [random.choice(other_chars) for _ in range(final_length - 1)]

  return ''.join(variable_name)


def generate_app_agent_name() -> str:
  """app agent dex 的每设备随机文件名。

  部署在 `app_plugin_home`（默认 /data/dalvik-cache/）：app 自己列不了该目录，
  但同 uid 知道完整文件名就能 open（文件 444、内容是完整 dex），所以名字的熵
  是唯一门槛。8~12 位（63^8 ≈ 2.5e14）不可枚举；旧的 2~6 位（几千~几十万种）
  可被 `framework-<短名>.jar` 暴力命中。
  """
  return 'framework-' + generate_random_variable_name(min_length=8, max_length=12) + '.jar'


def run_shell(cmd, timeout=20, split=False, shell=True):
  cmdshell = None
  try:
    cmdshell = subprocess.Popen(
      cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=shell,
      start_new_session=(os.name == 'posix'))
    try:
      stdout, stderr = cmdshell.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
      # Killing only the shell leaves adb/shell descendants running.  Start
      # commands in their own session so the whole timed-out command is
      # terminated and reaped.
      try:
        if os.name == 'posix':
          os.killpg(cmdshell.pid, signal.SIGKILL)
        else:
          cmdshell.kill()
      except (ProcessLookupError, OSError):
        pass
      try:
        cmdshell.communicate()
      except Exception:
        pass
      return OUT_TIME_CODE, b""
    if stdout and stderr:
      lines = ERROR_SPLIT2.join([stdout, stderr])
    elif stderr:
      lines = ERROR_SPLIT + stderr
    else:
      lines = stdout
    if split:
      return cmdshell.returncode, re.split("[\r\n]+", lines.decode("utf-8").strip())
    return cmdshell.returncode, lines
  except Exception as e:
    return FAULT_CODE, str(e).encode()


def resolve_adb(configured='adb', environ=None, executable=None):
  environ = os.environ if environ is None else environ
  path = os.path.expanduser(os.path.expandvars(str(configured)))
  resolved = shutil.which(path)
  if resolved:
    return resolved
  if os.path.isfile(path):
    return os.path.abspath(path)
  if executable is None:
    executable = 'adb.exe' if os.name == 'nt' else 'adb'
  for env_name in ('ANDROID_SDK_ROOT', 'ANDROID_HOME'):
    sdk_root = environ.get(env_name)
    if not sdk_root:
      continue
    candidate = os.path.join(os.path.expanduser(os.path.expandvars(sdk_root)), 'platform-tools', executable)
    if os.path.isfile(candidate):
      return os.path.abspath(candidate)
  return None


class Configuration(object):

  @cached_class_property
  def config_path(self):
    """Config file that `config` reads (or bootstraps into)."""
    config_path = os.environ.get('ALBATROSS_CONFIG', None)
    if config_path and os.path.exists(config_path):
      return config_path
    local_config = os.path.dirname(__file__) + '/albatross_config_local.toml'
    if os.path.exists(local_config):
      return local_config
    return str(Path.home()) + '/.albatross/albatross_config.toml'

  @cached_class_property
  def config(self):
    config_path = self.config_path
    if os.path.exists(config_path):
      with open(config_path) as fp:
        return toml.load(fp)
    with open(os.path.dirname(__file__) + '/albatross_config.toml') as fp:
      config = toml.load(fp)
    lib_name = generate_random_variable_name(min_length=3, max_length=6)
    config['lib_name'] = f'lib{lib_name}.so'
    # 'random' = 由 device.py 给每台设备单独生成（8~12 位随机名并持久化）。
    # 不要在这里写死具体名字：3 位随机只有 ~25 万种，同 uid 的检测方按
    # `/data/dalvik-cache/framework-<短名>.jar` 暴力枚举可命中（见
    # 载荷落盘约定一致）。
    config['app_agent_name'] = 'random'
    config['system_server_agent_file'] = f'/data/local/tmp/system_{generate_random_variable_name(8)}.jar'
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    with open(config_path, 'w') as fp:
      toml.dump(config, fp)
    return config

  @staticmethod
  def __make_get(name, default_value):
    def func(self):
      res = self.config.get(name, default_value)
      if res != default_value:
        if type(default_value) == str:
          if default_value[-1] == '/' and res[-1] != '/':
            res += '/'
      return res

    func.__name__ = name
    return cached_class_property(func)

  lib_name = __make_get('lib_name', lib_origin_name)

  @cached_class_property
  def adb(self):
    configured = self.config.get('adb_path', 'adb')
    resolved = resolve_adb(configured)
    if resolved:
      return resolved
    logger.error('adb executable not found; configure adb_path or add adb to PATH')
    return cached_class_property.nil_value

  @cached_class_property
  def config_dir(self):
    res = self.config.get('config_dir')
    if res:
      os.makedirs(res, exist_ok=True)
      if os.path.exists(res):
        return res
      logger.warning(f'config_dir {res} is configured but does not exist')
    res = str(Path.home()) + "/.albatross/"
    os.makedirs(res, exist_ok=True)
    return res

  @cached_class_property
  def plugin_home(self):
    """Installed plugin store (bundle contents kept outside the build cache)."""
    res = self.config.get('plugin_home')
    if res:
      return os.path.abspath(os.path.expanduser(res))
    return os.path.join(self.config_dir, 'plugins')

  @cached_class_property
  def resource_dir(self):
    res = self.config.get('resource_dir')
    if res and not os.path.isdir(res):
      logger.warning(f'resource_dir {res} is configured but does not exist')
    resolved = resources.find_resource_dir(__file__, configured=res, environ=os.environ)
    if resolved is None:
      raise ResourceNotFound(resources.missing_resource_message(__file__, configured=res, environ=os.environ))
    return resolved

  @cached_class_property
  def jni_libs(self):
    jni_libs = self.config.get('jni_libs')
    if jni_libs and os.path.exists(jni_libs):
      if jni_libs[-1] != '/':
        jni_libs += '/'
      return jni_libs
    jni_libs = self.resource_dir + 'jniLibs/'
    return jni_libs

  @cached_class_property
  def agent_dir(self):
    agent_dir = self.config.get('agent_dir')
    if agent_dir and os.path.exists(agent_dir):
      if agent_dir[-1] != '/':
        agent_dir += '/'
      return agent_dir
    return self.resource_dir + 'agent/'

  @cached_class_property
  def system_server_agent_file(self):
    res = self.config.get('system_server_agent_file')
    if res:
      return res
    return self.agent_dir + "system_server.dex"

  @cached_class_property
  def app_agent_file(self):
    res = self.config.get('app_agent_file')
    if res:
      if os.path.exists(res):
        return res
      logger.warning(f'app_agent_file {res} is configured but does not exist')
    return self.agent_dir + "app_agent.dex"

  @cached_class_property
  def namespace(self):
    """Java 包命名空间；发布构建可整体随机化（见 script/apply_namespace.py）。

    优先级：ALBATROSS_NAMESPACE（进程级覆盖，构建/调试用）> TOML namespace >
    resource/namespace.json（发布构建随载荷分发，wheel 开箱即用）> canonical。
    只作为下面三个类名的默认值来源，单项仍可用同名配置覆盖。"""
    value = os.environ.get('ALBATROSS_NAMESPACE')
    if value:
      return str(value).strip().strip('.')
    value = self.config.get('namespace')
    if value:
      return str(value).strip().strip('.')
    # 随 resource 分发的命名空间：发布构建把 resource/namespace.json 打进了 wheel，
    # 不要求用户手写 TOML；读不到/格式坏一律回退 canonical。
    try:
      resource_dir = self.resource_dir
    except Exception:
      return DEFAULT_NAMESPACE
    try:
      with open(os.path.join(resource_dir, 'namespace.json')) as fp:
        value = json.load(fp).get('namespace')
    except (OSError, ValueError):
      return DEFAULT_NAMESPACE
    if not value:
      return DEFAULT_NAMESPACE
    return str(value).strip().strip('.')

  @cached_class_property
  def obfuscation(self):
    """载荷混淆参数（resource/obfuscation.json）；canonical 载荷返回空 dict。

    发布构建把 log tag / agent 版本前缀随 resource 分发（见
    script/apply_namespace.py --obf-seed），客户端按同一份值过滤日志、扫 agent dex
    读版本。读不到/格式坏一律当 canonical，不影响注入。"""
    try:
      resource_dir = self.resource_dir
    except Exception:
      return {}
    try:
      with open(os.path.join(resource_dir, 'obfuscation.json')) as fp:
        value = json.load(fp)
    except (OSError, ValueError):
      return {}
    return value if isinstance(value, dict) else {}

  @cached_class_property
  def native_methods(self):
    """P4 native 方法名计划（resource/native_methods.json）。

    canonical 载荷没有这个文件 → 返回空计划（行为与改动前一致）。文件存在但格式
    坏时**不能静默当空**：那会把 canonical dex 配给 P4 native lib，运行期
    `UnsatisfiedLinkError`。只有 `--obf-methods-dex` 发布才写这个文件。
    """
    from . import dex_namespace
    try:
      resource_dir = self.resource_dir
    except Exception:
      return dex_namespace.NativeMethodPlan.empty()
    path = os.path.join(resource_dir, 'native_methods.json')
    if not os.path.isfile(path):
      return dex_namespace.NativeMethodPlan.empty()
    try:
      with open(path, encoding='utf-8') as fp:
        value = json.load(fp)
    except (OSError, ValueError) as exc:
      raise ValueError(f'cannot read P4 native method metadata {path}: {exc}') from exc
    if not isinstance(value, dict):
      raise ValueError(f'invalid P4 native method metadata {path}: not an object')
    methods = value.get('methods')
    declarations = value.get('declarations') or []
    if methods is None:
      raise ValueError(f'invalid P4 native method metadata {path}: missing methods')
    try:
      return dex_namespace.NativeMethodPlan(
        methods, declarations, seed=value.get('seed', ''))
    except dex_namespace.DexNamespaceError as exc:
      raise ValueError(f'invalid P4 native method metadata {path}: {exc}') from exc

  @cached_class_property
  def agent_version_prefix(self):
    explicit = self.config.get('agent_version_prefix')
    if explicit:
      return str(explicit)
    return str(self.obfuscation.get('agent_version_prefix')
               or 'albatross-system-agent-v')

  @cached_class_property
  def selinux_file_type(self):
    """SELinux 域类型名（`<file_prefix>_file`），与 native 策略定义/授权同源。

    obf 发布载荷的 file prefix 是派生的（= log tag），客户端 chcon 必须读同一份
    resource/obfuscation.json；读不到按 canonical `albatross_file`。
    """
    from . import obfuscation_literals
    return obfuscation_literals.file_type(self.obfuscation)

  @cached_class_property
  def albatross_class_name(self):
    explicit = self.config.get('albatross_class_name')
    if explicit:
      return explicit
    return self.namespace.replace('.', '/') + '/' + _mapped_relative(
      self.namespace, 'core/Albatross')

  clear_history_launch = __make_get('clear_history_launch', True)

  @cached_class_property
  def albatross_agent_class(self):
    explicit = self.config.get('albatross_agent_class')
    if explicit:
      return explicit
    return self.namespace.replace('.', '/') + '/' + _mapped_relative(
      self.namespace, 'app/agent/AppInjectAgent')

  albatross_register_func = __make_get('albatross_register_func', "albatross_load_init")

  system_server_agent_dst = __make_get('system_server_agent_dst', '/data/local/tmp/albatross_server.dex')

  app_agent_name = __make_get('app_agent_name', 'random')

  app_plugin_home = __make_get('app_plugin_home', '/data/dalvik-cache/')

  support_abi_list = __make_get('support_abi_list', ['arm64-v8a', 'armeabi-v7a', 'x86_64', 'x86'])

  @cached_class_property
  def abi_lib_names(self):
    return {'arm64-v8a': 'arm64', 'armeabi-v7a': 'arm', 'x86_64': 'x86_64', 'x86': 'x86'}

  @cached_class_property
  def server_path_map(self):
    maps = {}
    jni_libs = self.jni_libs
    lib_name = lib_origin_name
    for arch in self.support_abi_list:
      arch_dir = jni_libs + arch + '/'
      if '64' in arch:
        maps[arch] = (arch_dir + 'albatross_server', arch_dir + lib_name,
        (jni_libs + f'armeabi-v7a/{lib_name}', 'arm') if 'arm64' in arch else (
          jni_libs + f'x86/{lib_name}', 'x86'))
      else:
        maps[arch] = (arch_dir + 'albatross_server', arch_dir + lib_name, None)
    return maps

  @classmethod
  def get_server_path(cls, arch):
    return cls.server_path_map[arch]

  server_dst_path = __make_get('server_dst_path', 'albatross_server')

  lib_path = __make_get('lib_path', '/data/dalvik-cache/')

  mount_path = __make_get('mount_path', '/system_ext/')

  server_port = __make_get('server_port', 19088)

  system_server_address = __make_get('system_server_address', 'localabstract:albatross_system_server')

  @cached_class_property
  def system_server_listen_address(self):
    address = self.system_server_address
    assert address.startswith('localabstract:')
    return address.split(':')[1]

  @cached_class_property
  def system_server_init_class(self):
    explicit = self.config.get('system_server_init_class')
    if explicit:
      return explicit
    return self.namespace.replace('.', '/') + '/' + _mapped_relative(
      self.namespace, 'android/system_server/SystemServerInjectAgent')
