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

"""init_plugin_env 缓存与 root server 进程生命周期（离线用例，不连设备）。

缓存语义："这台设备**当前那个** root server 进程上，插件环境（system_server agent
路径/类名、app agent、inject flags、SELinux 补丁）已经配好了"。这些状态全部写在
server 进程内存里（src/server 的 setSystemServerAgent/setAppAgent 改的是静态变量），
所以 server 换进程之后缓存必须作废，否则 `if not self.init_plugin_env` 与
`assert self.init_plugin_env`（launch_fast/clear_plugins 等）会放行一个空环境，
表现为插件加载失败或静默走错路径。

覆盖：
- 配好环境时记下 server pid；配失败不记；
- 接管已运行的 server：同一进程（纯重连）保留缓存，换进程失效；
- 连接失败后杀掉/重启 server 的路径（含 DeviceReboot 提前抛出）失效；
- update_kill 分支、kill_client、设备 reboot 失效。

用法：cd albatross-python && python3 -m pytest tests/test_plugin_env_cache.py
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from albatross import device as device_mod
from albatross.common import Configuration
from albatross.device import AlbatrossDevice
from albatross.exceptions import DeviceReboot

ENV_METHODS = ('set_system_server_agent', 'set_app_agent', 'set_inject_flags')


class FakeClient:
  """只实现 get_client/init_plugin_env 会碰的 RPC。"""

  def __init__(self, fail_on=None):
    self.env_calls = []
    self.arch_libs = []
    self.closed = False
    self.fail_on = fail_on

  def _record(self, name, args):
    if self.fail_on == name:
      raise RuntimeError(f'{name} failed')
    self.env_calls.append((name, args))

  def set_system_server_agent(self, *args):
    self._record('set_system_server_agent', args)

  def set_app_agent(self, *args):
    self._record('set_app_agent', args)

  def set_inject_flags(self, *args):
    self._record('set_inject_flags', args)

  def patch_selinux(self):
    return True

  def set_arch_lib(self, path):
    self.arch_libs.append(path)

  def close(self):
    self.closed = True

  def env_names(self):
    return [name for name, _ in self.env_calls]


class PluginEnvCacheTest(unittest.TestCase):

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self._tmp.cleanup)
    tmp = Path(self._tmp.name)
    server_file = tmp / 'albatross_server'
    lib_file = tmp / 'libalbatross_base.so'
    server_file.write_text('server')
    lib_file.write_text('lib')
    # 不依赖本机 resource/ 与 ~/.albatross 配置：固定 server 路径与 lib 名
    patches = [
      mock.patch.object(Configuration, 'get_server_path',
                        staticmethod(lambda arch: (str(server_file), str(lib_file), None))),
      mock.patch.object(Configuration, 'server_dst_path', 'albatross_server'),
      mock.patch.object(Configuration, 'server_port', 19088),
      mock.patch.object(Configuration, 'lib_path', '/data/dalvik-cache/'),
      mock.patch.object(Configuration, 'lib_name', 'libalbatross_test.so'),
    ]
    for patch in patches:
      patch.start()
      self.addCleanup(patch.stop)

  # ---- 夹具 -------------------------------------------------------------

  def make_device(self, pids=(101,), pidof_error=False):
    device = AlbatrossDevice.__new__(AlbatrossDevice)
    device.__dict__.update(
      device_id='fake-device',
      cpu_abi='arm64-v8a',
      anti_detection=False,
      usb_mode=True,
      shell_user='shell',
      shellcmd_list=['adb', '-s', 'fake-device', 'shell'],
      _owned_forward_ports=set(),
      serial_no='fake-serial',
      file_type=None,
      support_32=False,
      is_root=True,
    )
    self.pids = list(pids)
    if pidof_error:
      device.pidof = mock.Mock(side_effect=RuntimeError('shell died'))
    else:
      device.pidof = lambda name: list(self.pids)
    self.root_shell_calls = []
    device.shell = mock.Mock(return_value='')
    device.root_shell = lambda cmd, *a, **k: self.root_shell_calls.append(cmd)
    device.push_file = mock.Mock(return_value=0)
    device.get_forward_port = lambda port: 40000
    device.adb_cmd = mock.Mock()
    return device

  def configure_env_stack(self, client, device=None):
    """让 init_plugin_env 只依赖 fake client（对齐 test/init_plugin_env_test.py 的桩）。"""
    plan = SimpleNamespace(
      namespace=Configuration.namespace,
      albatross_class_name='qing/albatross/core/Albatross',
      agent_class='qing/albatross/app/agent/AppInjectAgent',
      app_agent_dex='/fake/app_agent.dex',
    )
    device = device or self.make_device()
    device.__dict__['client'] = client
    device.app_init_flags = 0
    device.system_server_init_flags = 3
    device.check_system_server_update = lambda c: None
    device.current_agent_namespace = lambda: Configuration.namespace
    device.agent_dex_for = lambda namespace=None: '/fake/agent.dex'
    return device, mock.patch.object(device_mod, 'injection_namespace_plan', return_value=plan)

  def seed_env_cache(self, device, pids=(101,)):
    """模拟"此前已经在这台设备的某个 server 进程上配好环境"。"""
    device.__dict__['init_plugin_env'] = True
    device._plugin_env_server_pids = pids

  # ---- init_plugin_env 记录归属 -----------------------------------------

  def test_successful_init_records_server_pids(self):
    device, plan_patch = self.configure_env_stack(FakeClient())
    with plan_patch:
      self.assertTrue(device.init_plugin_env)
    self.assertIs(device.__dict__['init_plugin_env'], True)
    self.assertEqual((101,), device._plugin_env_server_pids)
    self.assertEqual(['set_system_server_agent', 'set_app_agent'],
                     device.client.env_names())

  def test_failed_init_neither_caches_nor_records_pids(self):
    device, plan_patch = self.configure_env_stack(FakeClient(fail_on='set_app_agent'))
    with plan_patch:
      result = device.init_plugin_env
    self.assertFalse(result)
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertIsNone(device._plugin_env_server_pids)

  # ---- 接管已运行的 server ----------------------------------------------

  def _takeover_device(self, pids, **kwargs):
    device = self.make_device(pids=pids, **kwargs)
    client = FakeClient()
    device.albatross_client_impl = mock.Mock(return_value=client)
    return device, client

  def test_takeover_same_server_process_keeps_cache(self):
    device, client = self._takeover_device(pids=(101,))
    self.seed_env_cache(device, (101,))
    self.assertIs(device.get_client(), client)
    # 纯重连：server 进程没变，不能把一次环境重放变成每次重连都重放
    self.assertTrue(device.__dict__['init_plugin_env'])
    self.assertEqual((101,), device._plugin_env_server_pids)
    self.assertEqual([], client.env_calls)

  def test_takeover_replaced_server_clears_cache(self):
    device, client = self._takeover_device(pids=(202,))
    self.seed_env_cache(device, (101,))
    device.get_client()
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertIsNone(device._plugin_env_server_pids)

  def test_next_init_after_replaced_server_replays_env(self):
    device, client = self._takeover_device(pids=(202,))
    self.seed_env_cache(device, (101,))
    device.get_client()
    device, plan_patch = self.configure_env_stack(client, device)
    with plan_patch:
      self.assertTrue(device.init_plugin_env)
    # 新 server 进程上确实重新下发了环境，归属也更新到新 pid
    self.assertEqual(['set_system_server_agent', 'set_app_agent'], client.env_names())
    self.assertEqual((202,), device._plugin_env_server_pids)

  def test_takeover_without_cached_env_does_not_touch_it(self):
    device, client = self._takeover_device(pids=(202,))
    device.get_client()
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertEqual([], client.env_calls)

  def test_unknown_server_pid_is_treated_as_invalidated(self):
    device, _ = self._takeover_device(pids=(), pidof_error=True)
    self.seed_env_cache(device, (101,))
    device.get_client()
    self.assertNotIn('init_plugin_env', device.__dict__)

  # ---- 连接失败 / 重启 / kill / reboot ----------------------------------

  def test_connect_failure_restart_clears_cache(self):
    device = self.make_device(pids=(101,))
    device.albatross_client_impl = mock.Mock(side_effect=RuntimeError('connect refused'))
    self.seed_env_cache(device, (101,))
    # kill 之后 pid 没变（杀失败）→ 走 reboot + DeviceReboot，尾部那次失效到不了
    with self.assertRaises(DeviceReboot):
      device.get_client()
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertIsNone(device._plugin_env_server_pids)
    self.assertEqual(['kill -9 101'], self.root_shell_calls)
    device.adb_cmd.assert_called_once_with('reboot')

  def test_update_kill_branch_clears_cache(self):
    device = self.make_device(pids=(101,))
    device.push_file = mock.Mock(return_value=1)  # update=True 且 update_kill=True
    self.seed_env_cache(device, (101,))
    with mock.patch.object(device_mod.subprocess, 'Popen', side_effect=RuntimeError('stop here')):
      with self.assertRaises(RuntimeError):
        device.get_client()
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertIsNone(device._plugin_env_server_pids)
    self.assertEqual(['kill -9 101'], self.root_shell_calls)

  def test_kill_client_clears_cache(self):
    device = self.make_device(pids=(101,))
    self.seed_env_cache(device, (101,))
    device.kill_client('test')
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertIsNone(device._plugin_env_server_pids)

  def test_kill_client_keeps_cache_when_nothing_killed(self):
    device = self.make_device(pids=())
    self.seed_env_cache(device, ())
    device.kill_client('test')
    # 没杀掉任何进程：server 可能还活着，别无谓重放环境
    self.assertTrue(device.__dict__['init_plugin_env'])
    self.assertEqual((), device._plugin_env_server_pids)

  def test_reboot_clears_cache(self):
    device = self.make_device()
    self.seed_env_cache(device, (101,))
    device.reboot('test')
    self.assertNotIn('init_plugin_env', device.__dict__)
    self.assertIsNone(device._plugin_env_server_pids)
    device.adb_cmd.assert_called_once_with('reboot')


if __name__ == '__main__':
  unittest.main(verbosity=2)
