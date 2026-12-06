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

"""init_plugin_env 的 system_server 命名空间防护（离线用例，不连设备）。

根服务注入 system_server 时把 `set_app_agent` 下发的 `albatross_class_name`
当 core 类用（src/server/albatross_server_impl.cpp 的 getSystemInjectInstance）。
所以 app agent 的命名空间必须与**运行中的 system_server** 一致：不一致时
（例如设备上是 Manager 装的改名核心，而 Python 客户端用 canonical resource）
覆盖 system agent 会在下一次重启后把原生方法注册到不存在的类上，agent 半死
——表现为 `DEX_SEND_ERR` / `get_version` 缺失（2026-11-16 实机定案）。

覆盖：
- 活体命名空间未知（agent 未注入/老 agent）→ 沿用设备记录（旧行为）；
- 设备记录是过期的按次命名空间 → 以活体值为准（避免毒化 system core 类）；
- 活体值与本地载荷不一致 → 不更新 system agent（有逃生口环境变量）；
- 活体值与载荷一致（正常改名核心）→ 正常更新。

用法：cd albatross-python && python3 -m pytest tests/test_system_agent_namespace_guard.py
"""
import unittest
from types import SimpleNamespace
from unittest import mock

from albatross import device as device_mod
from albatross import injection_namespace
from albatross.albatross_client import InjectFlag
from albatross.device import AlbatrossDevice

CANONICAL = 'qing.albatross'
RENAMED = 'zz1.qq2'
STALE_RECORD = 'dnvj7a.fkg9eb'


class FakeClient:

  def __init__(self):
    self.calls = []

  def set_system_server_agent(self, *args):
    self.calls.append(('system_agent', args))

  def set_app_agent(self, *args):
    self.calls.append(('app_agent', args))

  def set_inject_flags(self, *args):
    pass

  def patch_selinux(self):
    return True

  def names(self):
    return [name for name, _ in self.calls]


class FakePlan:

  def __init__(self, namespace):
    self.namespace = namespace
    self.albatross_class_name = namespace + '/core/Albatross'
    self.agent_class = namespace + '/app/agent/AppInjectAgent'
    self.app_agent_dex = '/fake/agent.dex'


def make_device(live_namespace):
  device = AlbatrossDevice.__new__(AlbatrossDevice)
  device.__dict__['client'] = FakeClient()
  device.__dict__['_system_server_namespace_cache'] = (4242, live_namespace)
  device.__dict__['app_init_flags'] = 0
  device.__dict__['system_server_init_flags'] = 3
  device.__dict__['app_inject_flags'] = InjectFlag.KEEP | InjectFlag.UNIX
  device.__dict__['temp_path'] = None
  device.__dict__['is_root'] = True
  device.__dict__['_plugin_env_server_pids'] = None
  device._current_server_pids = lambda: (4242,)
  device.system_server_namespace = lambda refresh=False: live_namespace
  device.check_system_server_update = mock.Mock()
  device.current_agent_namespace = lambda: STALE_RECORD
  device.agent_dex_for = lambda namespace=None: '/fake/agent.dex'
  device.setenforce = lambda value: None
  return device


class SystemAgentNamespaceGuardTest(unittest.TestCase):

  def _init(self, live, payload=CANONICAL):
    device = make_device(live)
    planned = []

    def fake_plan(namespace):
      planned.append(namespace)
      return FakePlan(namespace)

    patches = [
      mock.patch.object(device_mod, 'injection_namespace_plan', fake_plan),
      mock.patch.object(injection_namespace, 'payload_namespace', lambda: payload),
    ]
    for patch in patches:
      patch.start()
      self.addCleanup(patch.stop)
    with mock.patch.dict('os.environ', {}, clear=False) as env:
      env.pop('ALBATROSS_SYSTEM_AGENT_OVERWRITE', None)
      ok = device.init_plugin_env
    return device, planned, ok

  def test_unknown_live_namespace_keeps_device_record(self):
    device, planned, ok = self._init(None, payload=CANONICAL)
    self.assertTrue(ok)
    self.assertEqual([STALE_RECORD], planned)
    self.assertEqual(['system_agent', 'app_agent'], device.client.names())
    device.check_system_server_update.assert_called_once()

  def test_stale_injection_record_follows_live_namespace(self):
    """设备记录是上次 B 档随机命名空间时，core 类必须跟运行中的 system_server。"""
    device, planned, ok = self._init(CANONICAL, payload=CANONICAL)
    self.assertTrue(ok)
    self.assertEqual([CANONICAL], planned)
    self.assertEqual(['system_agent', 'app_agent'], device.client.names())

  def test_mismatched_payload_skips_system_agent_overwrite(self):
    device, planned, ok = self._init(RENAMED, payload=CANONICAL)
    self.assertTrue(ok)
    self.assertEqual([RENAMED], planned)
    self.assertEqual(['app_agent'], device.client.names())
    device.check_system_server_update.assert_not_called()

  def test_matching_renamed_payload_updates_normally(self):
    device, planned, ok = self._init(RENAMED, payload=RENAMED)
    self.assertTrue(ok)
    self.assertEqual([RENAMED], planned)
    self.assertEqual(['system_agent', 'app_agent'], device.client.names())
    device.check_system_server_update.assert_called_once()

  def test_escape_hatch_forces_overwrite(self):
    device = make_device(RENAMED)
    planned = []
    with mock.patch.object(device_mod, 'injection_namespace_plan',
                           lambda ns: planned.append(ns) or FakePlan(ns)), \
        mock.patch.object(injection_namespace, 'payload_namespace', lambda: CANONICAL), \
        mock.patch.dict('os.environ', {'ALBATROSS_SYSTEM_AGENT_OVERWRITE': '1'}):
      self.assertTrue(device.init_plugin_env)
    self.assertEqual([RENAMED], planned)
    self.assertEqual(['system_agent', 'app_agent'], device.client.names())
    device.check_system_server_update.assert_called_once()


if __name__ == '__main__':
  unittest.main()
