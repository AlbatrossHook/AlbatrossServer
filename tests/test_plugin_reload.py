"""--reload 的进程内插件热重载：调用顺序与失败分类。"""

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from albatross import device
from albatross.albatross_client import DexLoadResult, InjectResult, RunTimeISA, SetResult

PLUGIN_DEX = __file__


class _FakeNamespacePlan:
  """reload 状态机用例不碰真 dex：命名空间计划固定 canonical、插件原样返回。"""

  namespace = 'qing.albatross'
  albatross_class_name = 'qing/albatross/core/Albatross'
  agent_class = 'qing/albatross/app/agent/AppInjectAgent'
  app_agent_dex = '/data/local/tmp/app_agent.dex'

  def rewrite_plugin(self, plugin_dex, plugin_class, **kwargs):
    return plugin_dex, plugin_class


_PLAN_PATCH = None


def setUpModule():
  global _PLAN_PATCH
  _PLAN_PATCH = mock.patch.object(
    device, 'injection_namespace_plan', lambda namespace: _FakeNamespacePlan())
  _PLAN_PATCH.start()


def tearDownModule():
  if _PLAN_PATCH is not None:
    _PLAN_PATCH.stop()


class FakeReloadClient:

  def __init__(self, pids=(100,), inject_result=InjectResult.ALREADY,
               load_result=DexLoadResult.DEX_LOAD_SUCCESS,
               reload_result=DexLoadResult.DEX_LOAD_SUCCESS, plugin_id=7):
    self.pids = list(pids)
    self.inject_result = inject_result
    self.load_result = load_result
    self.reload_result = reload_result
    self.plugin_id = plugin_id
    self.calls = []
    self.load_plugin_args = []

  def get_java_processes_by_uid(self, uid):
    return list(self.pids)

  def inject_albatross(self, pid, flags, temp_dir):
    self.calls.append(('inject_albatross', pid))
    return self.inject_result

  def load_plugin(self, *args):
    self.calls.append(('load_plugin', args[0]))
    self.load_plugin_args.append(args)
    return self.load_result

  def register_plugin(self, plugin_id, dex, lib, cls, params, flags):
    self.calls.append(('register_plugin', plugin_id, dex, lib, cls, params, flags))
    return SetResult.SET_CHANGE

  def get_plugin_id(self, dex, cls):
    self.calls.append(('get_plugin_id', dex, cls))
    return self.plugin_id

  def unload_plugin_dex(self, pid, plugin_id):
    self.calls.append(('unload_plugin_dex', pid, plugin_id))
    return True

  def load_plugin_by_id(self, pid, plugin_id):
    self.calls.append(('load_plugin_by_id', pid, plugin_id))
    return self.reload_result

  def get_process_isa(self, pid):
    return RunTimeISA.ISA_ARM64

  def process_uid(self, pid):
    return 10086

  @property
  def launch_callback(self):
    return {}


def make_device(client):
  dev = device.AlbatrossDevice.__new__(device.AlbatrossDevice)
  dev.__dict__['client'] = client
  dev.__dict__['agent_dex'] = '/data/local/tmp/app_agent.dex'
  dev.__dict__['init_plugin_env'] = True
  dev.get_package_uid = lambda pkg: 10086
  dev.push_file = lambda *args, **kwargs: True
  # fake device 没有 adb/shell，file_type 是 cached_property，求值会去 shell('getenforce')
  dev.__dict__['file_type'] = None
  dev.agent_mapping_stale = lambda pid: False
  # 命名空间探测会走 device_config -> adb serial；fake device 没有 adb，
  # 直接钉成 canonical（这些用例只关心 reload 的状态机）。
  dev.current_agent_namespace = lambda: 'qing.albatross'
  dev.get_agent_namespace = lambda pid: 'qing.albatross'
  # agent_dex_for 会经 device_config 读 adb serial；fake device 直接给设备路径。
  dev.agent_dex_for = lambda namespace: '/data/local/tmp/app_agent.dex'
  return dev


class ReloadSequenceTest(unittest.TestCase):

  def _attach(self, client, **kwargs):
    dev = make_device(client)
    report = {}
    with mock.patch('albatross.device.time.sleep', return_value=None):
      pids = dev.attach('qing.albatross', PLUGIN_DEX, 'demo.TinyPlugin',
                        raise_on_fail=kwargs.pop('raise_on_fail', False),
                        report=report, **kwargs)
    return pids, report

  def test_reload_unloads_then_loads_by_id(self):
    client = FakeReloadClient()
    pids, report = self._attach(client, reload=True)
    self.assertEqual([100], pids)
    self.assertEqual([100], report['reloaded'])
    self.assertEqual([], report['already_loaded'])
    kinds = [call[0] for call in client.calls]
    self.assertEqual(['inject_albatross', 'load_plugin', 'register_plugin',
                      'get_plugin_id', 'unload_plugin_dex', 'load_plugin_by_id'], kinds)
    # 第一次 load_plugin 只初始化 agent：plugin_dex 必须是 None，避免插件 load() 跑两遍
    self.assertIsNone(client.load_plugin_args[0][8])
    self.assertEqual(('unload_plugin_dex', 100, 7), client.calls[4])

  def test_reload_treats_already_load_as_failure(self):
    client = FakeReloadClient(reload_result=DexLoadResult.DEX_ALREADY_LOAD)
    with self.assertLogs('albatross', level='ERROR') as logs:
      pids, report = self._attach(client, reload=True)
    self.assertEqual([], pids)
    self.assertEqual([], report['reloaded'])
    self.assertIn('reload_plugin', '\n'.join(logs.output))

  def test_reload_with_unknown_plugin_id_skips_unload(self):
    client = FakeReloadClient(plugin_id=-100)
    with self.assertLogs('albatross', level='ERROR') as logs:
      pids, report = self._attach(client, reload=True)
    self.assertEqual([], pids)
    self.assertNotIn('unload_plugin_dex', [call[0] for call in client.calls])
    self.assertIn('pluginTable', '\n'.join(logs.output))

  def test_without_reload_already_load_is_reported_not_unloaded(self):
    client = FakeReloadClient(load_result=DexLoadResult.DEX_ALREADY_LOAD)
    pids, report = self._attach(client, reload=False)
    self.assertEqual([100], pids)
    self.assertEqual([100], report['already_loaded'])
    self.assertNotIn('unload_plugin_dex', [call[0] for call in client.calls])
    self.assertNotIn('register_plugin', [call[0] for call in client.calls])

  def test_reload_requires_plugin_class(self):
    """没有类名时 pluginTable 的 (dex, class) 键查不到，且服务端 Str() 会把空串变 nullptr。"""
    client = FakeReloadClient()
    dev = make_device(client)
    with self.assertRaises(ValueError) as ctx:
      with mock.patch('albatross.device.time.sleep', return_value=None):
        dev.attach('qing.albatross', PLUGIN_DEX, None, reload=True, report={})
    self.assertIn('requires plugin_class', str(ctx.exception))
    self.assertEqual([], [c[0] for c in client.calls])

  def test_reload_without_plugin_is_plain_agent_only_attach(self):
    client = FakeReloadClient(load_result=DexLoadResult.DEX_LOAD_SUCCESS)
    dev = make_device(client)
    with mock.patch('albatross.device.time.sleep', return_value=None):
      pids = dev.attach('qing.albatross', None, None, reload=True, report={})
    self.assertEqual([100], pids)
    self.assertEqual(['inject_albatross', 'load_plugin'], [c[0] for c in client.calls])
    self.assertIsNone(client.load_plugin_args[0][8])

  def test_reload_registers_device_paths(self):
    """pluginTable 里的 dex/lib 路径必须与常规注入一致，否则 unload 按另一个路径找不到 loader。"""
    client = FakeReloadClient()
    dev = make_device(client)
    dev.__dict__['lib_dir'] = '/data/local/tmp/'
    lib = os.path.join(os.path.dirname(PLUGIN_DEX), 'libreload_probe.so')
    Path(lib).write_bytes(b'\x7fELF')
    with mock.patch('albatross.device.time.sleep', return_value=None):
      dev.attach('qing.albatross', PLUGIN_DEX, 'demo.TinyPlugin', plugin_lib=lib,
                 reload=True, report={})
    reg = next(c for c in client.calls if c[0] == 'register_plugin')
    self.assertEqual('/data/dalvik-cache/' + os.path.basename(PLUGIN_DEX), reg[2])
    self.assertEqual('/data/local/tmp/libreload_probe.so', reg[3])


class MultiPluginReloadTest(unittest.TestCase):

  def _plugins(self):
    return [SimpleNamespace(plugin_id=7, plugin_class='demo.A', dex_device_dst='/data/dalvik-cache/a.dex',
                            plugin_lib=None, plugin_params=None, plugin_flags=0),
            SimpleNamespace(plugin_id=8, plugin_class='demo.B', dex_device_dst='/data/dalvik-cache/b.dex',
                            plugin_lib=None, plugin_params=None, plugin_flags=0)]

  def test_attach_with_plugin_ids_reload_unloads_before_load(self):
    client = FakeReloadClient()
    dev = make_device(client)
    pids = dev.attach_with_plugin_ids([100], self._plugins(), reload=True)
    self.assertEqual(2, len(pids))
    self.assertEqual(['inject_albatross',
                      'unload_plugin_dex', 'load_plugin_by_id',
                      'unload_plugin_dex', 'load_plugin_by_id'],
                     [c[0] for c in client.calls])

  def test_attach_with_plugin_ids_reload_treats_already_as_failure(self):
    client = FakeReloadClient(reload_result=DexLoadResult.DEX_ALREADY_LOAD)
    dev = make_device(client)
    with self.assertLogs('albatross', level='ERROR') as logs:
      pids = dev.attach_with_plugin_ids([100], self._plugins(), reload=True)
    self.assertEqual([], pids)
    self.assertIn('load_plugin_by_id', '\n'.join(logs.output))

  def test_attach_with_plugins_reload_unloads_before_load(self):
    client = FakeReloadClient(load_result=DexLoadResult.DEX_LOAD_SUCCESS)
    dev = make_device(client)
    pids = dev.attach_with_plugins([100], self._plugins(), reload=True)
    self.assertEqual(2, len(pids))
    self.assertEqual(['inject_albatross',
                      'unload_plugin_dex', 'load_plugin',
                      'unload_plugin_dex', 'load_plugin'],
                     [c[0] for c in client.calls])

  def test_attach_with_plugins_reload_treats_already_as_failure(self):
    client = FakeReloadClient(load_result=DexLoadResult.DEX_ALREADY_LOAD)
    dev = make_device(client)
    with self.assertLogs('albatross', level='ERROR') as logs:
      pids = dev.attach_with_plugins([100], self._plugins(), reload=True)
    self.assertEqual([], pids)
    self.assertIn('load_plugin', '\n'.join(logs.output))


class AgentMappingStaleTest(unittest.TestCase):

  def _device_with_maps(self, maps):
    dev = device.AlbatrossDevice.__new__(device.AlbatrossDevice)
    dev.root_shell = lambda cmd, **kwargs: maps
    return dev

  def test_deleted_mapping_marks_stale(self):
    dev = self._device_with_maps(
      '7f00-7f10 r-xp 00000000 fd:00 123 /data/local/tmp/libalbatross_base.so (deleted)\n')
    self.assertTrue(dev.agent_mapping_stale(100))

  def test_live_mapping_is_not_stale(self):
    dev = self._device_with_maps(
      '7f00-7f10 r-xp 00000000 fd:00 123 /data/local/tmp/libalbatross_base.so\n')
    self.assertFalse(dev.agent_mapping_stale(100))

  def test_hidden_maps_is_not_stale(self):
    # 反检测/rwbp 隐藏映射时读不到 albatross 行：不能当成"没变化"的证据，但也只能返回 False
    dev = self._device_with_maps('7f00-7f10 r-xp 00000000 fd:00 123 /system/lib64/libc.so\n')
    self.assertFalse(dev.agent_mapping_stale(100))


if __name__ == '__main__':
  unittest.main()
