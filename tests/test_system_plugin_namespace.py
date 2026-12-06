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

"""system_server 插件的命名空间改写（离线用例，不连设备）。

设备上装的是改名核心（核心包 namespace.json 的 manager_namespace 非 canonical）
时，system_server 里的 agent 是 `<ns>.*`；canonical 插件 dex 的父类
`qing.albatross.agent.AlbatrossPlugin` 在同一个 JVM 里解析不到，加载必然
`DEX_INIT_FAIL(6)`（日志里是 ClassNotFoundException + suppressed
NoClassDefFoundError）。所以 `load_system_plugin` 必须先按 system_server **实际**
命名空间改写插件 dex / 入口类。

覆盖：
- 活体探测（运行中 agent 的 get_agent_namespace）优先，按 system_server pid 缓存；
- canonical 恒等：不改写、原类名原样下发；
- 非 canonical：走 plugin_plan（不构建 app_agent.dex）+ 映射入口类；
- plugin_lib 存在时保留插件 own 类名；
- 活体探测失败 → 核心包 manifest 兜底 + 告警；manifest 也没有 → 告警 + canonical；
- 显式 namespace= 覆盖探测。

用法：cd albatross-python && python3 -m pytest tests/test_system_plugin_namespace.py
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from albatross import device as device_mod
from albatross import injection_namespace
from albatross.albatross_client import DexLoadResult, RunTimeISA
from albatross.common import Configuration
from albatross.device import AlbatrossDevice


class FakeSystemClient:

  def __init__(self, pid=9991, load_result=DexLoadResult.DEX_LOAD_SUCCESS, isa=RunTimeISA.ISA_ARM64):
    self.pid = pid
    self.load_result = load_result
    self.isa = isa
    self.load_calls = []

  def get_process_pid(self, name):
    return self.pid

  def get_process_isa(self, pid):
    return self.isa

  def load_system_plugin(self, dex, lib, cls, params, flags):
    self.load_calls.append((dex, lib, cls, params, flags))
    return self.load_result


class RecordingPlan:
  """只实现 load_system_plugin 用到的 rewrite_plugin。"""

  def __init__(self, rewritten_dex, mapped_class):
    self.namespace = None
    self.rewritten_dex = rewritten_dex
    self.mapped_class = mapped_class
    self.calls = []

  def rewrite_plugin(self, plugin_dex, plugin_class, **kwargs):
    self.calls.append((plugin_dex, plugin_class, kwargs))
    return self.rewritten_dex, self.mapped_class


def make_device(client, live_namespace=None):
  dev = AlbatrossDevice.__new__(AlbatrossDevice)
  dev.__dict__['client'] = client
  dev.__dict__['init_plugin_env'] = True
  dev.__dict__['_system_server_namespace_cache'] = None
  dev.__dict__['lib_dir'] = '/data/local/tmp/'
  dev.__dict__['lib32_dir'] = '/data/local/tmp/'
  dev.pushed = []

  def push_file(src, dst, **kwargs):
    dev.pushed.append((src, dst))
    return True

  dev.push_file = push_file
  dev.get_agent_namespace = lambda pid: live_namespace
  return dev


class SystemPluginNamespaceTest(unittest.TestCase):

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self._tmp.cleanup)
    tmp = Path(self._tmp.name)
    self.plugin_dex = tmp / 'system_plugin.jar'
    self.plugin_dex.write_bytes(b'dex\n037\0canonical-plugin')
    self.rewritten_dex = tmp / 'system_plugin.rewritten.dex'
    self.rewritten_dex.write_bytes(b'dex\n037\0rewritten-plugin')

  def _run(self, dev, **kwargs):
    kwargs.setdefault('plugin_class', 'qing.albatross.plugin.sys.SampleSystemPlugin')
    return dev.load_system_plugin(str(self.plugin_dex), **kwargs)

  def test_canonical_live_is_identity(self):
    client = FakeSystemClient()
    dev = make_device(client, live_namespace='qing.albatross')
    plan = RecordingPlan(str(self.rewritten_dex), 'mapped.Entry')
    with mock.patch.object(device_mod, 'injection_plugin_plan', lambda ns: plan):
      self.assertTrue(self._run(dev))
    self.assertEqual([], plan.calls)
    dex, lib, cls, _, _ = client.load_calls[0]
    self.assertEqual(Configuration.app_plugin_home + 'system_plugin.jar', dex)
    self.assertEqual('qing.albatross.plugin.sys.SampleSystemPlugin', cls)
    self.assertIn((str(self.plugin_dex), dex), dev.pushed)

  def test_namespaced_live_rewrites_and_maps_entry(self):
    client = FakeSystemClient()
    dev = make_device(client, live_namespace='zz1.qq2')
    plan = RecordingPlan(str(self.rewritten_dex), 'zz1.qq2.iaav3c.D5iveqkibl')
    used = []

    def fake_plan(namespace):
      used.append(namespace)
      return plan

    with mock.patch.object(device_mod, 'injection_plugin_plan', fake_plan):
      self.assertTrue(self._run(dev))
    self.assertEqual(['zz1.qq2'], used)
    self.assertEqual(1, len(plan.calls))
    self.assertTrue(plan.calls[0][2]['rename_own_classes'])
    dex, _, cls, _, _ = client.load_calls[0]
    self.assertEqual(Configuration.app_plugin_home + 'system_plugin.rewritten.dex', dex)
    self.assertEqual('zz1.qq2.iaav3c.D5iveqkibl', cls)
    self.assertEqual(str(self.rewritten_dex), dev.pushed[-1][0])

  def test_plugin_lib_keeps_own_class_names(self):
    lib = Path(self._tmp.name) / 'libprobe.so'
    lib.write_bytes(b'\x7fELF')
    client = FakeSystemClient()
    dev = make_device(client, live_namespace='zz1.qq2')
    plan = RecordingPlan(str(self.rewritten_dex), 'zz1.qq2.iaav3c.D5iveqkibl')
    with mock.patch.object(device_mod, 'injection_plugin_plan', lambda ns: plan):
      self.assertTrue(self._run(dev, plugin_lib=str(lib)))
    self.assertFalse(plan.calls[0][2]['rename_own_classes'])
    self.assertEqual('/data/local/tmp/libprobe.so', client.load_calls[0][1])

  def test_live_probe_failure_falls_back_to_manifest(self):
    client = FakeSystemClient()
    dev = make_device(client, live_namespace=None)
    plan = RecordingPlan(str(self.rewritten_dex), 'ns.Mapped')
    with mock.patch.object(injection_namespace, 'manifest_system_namespace',
                           lambda: 'zz1.qq2'), \
        mock.patch.object(device_mod, 'injection_plugin_plan', lambda ns: plan), \
        self.assertLogs('albatross', level='WARNING') as logs:
      self.assertTrue(self._run(dev))
    self.assertIn('falling back', '\n'.join(logs.output))
    self.assertEqual('ns.Mapped', client.load_calls[0][2])

  def test_no_manifest_assumes_canonical_with_warning(self):
    client = FakeSystemClient()
    dev = make_device(client, live_namespace=None)
    with mock.patch.object(injection_namespace, 'manifest_system_namespace', lambda: None), \
        self.assertLogs('albatross', level='WARNING') as logs:
      self.assertTrue(self._run(dev))
    self.assertIn('assuming canonical', '\n'.join(logs.output))
    self.assertEqual('qing.albatross.plugin.sys.SampleSystemPlugin', client.load_calls[0][2])

  def test_explicit_namespace_overrides_live_probe(self):
    client = FakeSystemClient()
    dev = make_device(client, live_namespace='qing.albatross')
    plan = RecordingPlan(str(self.rewritten_dex), 'zz1.qq2.iaav3c.D5iveqkibl')
    used = []
    with mock.patch.object(device_mod, 'injection_plugin_plan',
                           lambda ns: used.append(ns) or plan):
      self.assertTrue(self._run(dev, namespace='zz1.qq2'))
    self.assertEqual(['zz1.qq2'], used)
    self.assertEqual('zz1.qq2.iaav3c.D5iveqkibl', client.load_calls[0][2])

  def test_live_namespace_is_cached_by_system_server_pid(self):
    client = FakeSystemClient(pid=9991)
    dev = make_device(client, live_namespace='zz1.qq2')
    probes = []

    def probe(pid):
      probes.append(pid)
      return 'zz1.qq2'

    dev.get_agent_namespace = probe
    self.assertEqual('zz1.qq2', dev.system_server_namespace())
    self.assertEqual('zz1.qq2', dev.system_server_namespace())
    self.assertEqual([9991], probes)
    client.pid = 10000  # system_server 重启后 pid 变化 → 重新探测
    dev.get_agent_namespace = lambda pid: 'qing.albatross'
    self.assertEqual('qing.albatross', dev.system_server_namespace())

  def test_load_failure_returns_false(self):
    client = FakeSystemClient(load_result=DexLoadResult.DEX_INIT_FAIL)
    dev = make_device(client, live_namespace='qing.albatross')
    self.assertFalse(self._run(dev))


class ManifestSystemNamespaceTest(unittest.TestCase):

  def _manifest(self, payload):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    Path(tmp.name, 'namespace.json').write_text(payload, encoding='utf-8')
    patch = mock.patch.object(Configuration, 'resource_dir', tmp.name + '/')
    patch.start()
    self.addCleanup(patch.stop)

  def test_manager_namespace_wins(self):
    self._manifest('{"namespace": "qing.albatross", "manager_namespace": "zz1.qq2"}')
    self.assertEqual('zz1.qq2', injection_namespace.manifest_system_namespace())

  def test_falls_back_to_namespace(self):
    self._manifest('{"namespace": "qing.albatross", "class_map_version": 2}')
    self.assertEqual('qing.albatross', injection_namespace.manifest_system_namespace())

  def test_missing_or_broken_manifest_returns_none(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    with mock.patch.object(Configuration, 'resource_dir', tmp.name + '/'):
      self.assertIsNone(injection_namespace.manifest_system_namespace())
    self._manifest('{"manager_namespace": "Not A Namespace"}')
    self.assertIsNone(injection_namespace.manifest_system_namespace())


if __name__ == '__main__':
  unittest.main()
