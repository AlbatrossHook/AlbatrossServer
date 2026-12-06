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

"""app 端 Java API 校验（APP_AGENT_PROBE_API）的回归。

背景：`load_plugin` 返回 20/21 只代表原生侧装载调用链走完，Java 侧仍可能没有注册
任何 RPC（旧库把首次失败留在路径备忘里、第二次直接回 21；半初始化 agent 的端点也
活着）。Wifi1 2026-11-18 现场就是这样：注入"成功"，直到业务调
`current_activity()` 才炸 `AttributeError: ... has no rpc api or broadcast`。
这里锁住客户端的兜底判定：成功必须落到 app 的 RPC 表上。
"""
import unittest
from types import SimpleNamespace

from albatross import device
from albatross.albatross_client import DexLoadResult, InjectResult
from albatross.exceptions import AttachFailed


class FakeAppClient:

  def __init__(self, apis):
    self.allow_apis = {name: index for index, name in enumerate(apis)}
    self.closed = False

  def close(self):
    self.closed = True


class FakeClient:

  def __init__(self, load_result=None, pids=(42,)):
    self.pids = list(pids)
    self.load_result = load_result
    self.calls = []

  def get_java_processes_by_uid(self, uid):
    return list(self.pids)

  def inject_albatross(self, pid, flags, temp_dir):
    self.calls.append(('inject_albatross', pid))
    return InjectResult.SUCCESS

  def load_plugin(self, *args):
    self.calls.append(('load_plugin', args[0]))
    return self.load_result

  def load_plugin_by_id(self, pid, plugin_id):
    self.calls.append(('load_plugin_by_id', pid, plugin_id))
    return self.load_result

  def get_process_isa(self, pid):
    from albatross.albatross_client import RunTimeISA
    return RunTimeISA.ISA_ARM64

  def process_uid(self, pid):
    return 10086

  def get_address(self, pid):
    return 'albatross_%d' % pid


def make_device(load_result, apis):
  """apis=None 模拟"连不上 RPC"（判定不了）。"""
  dev = device.AlbatrossDevice.__new__(device.AlbatrossDevice)
  client = FakeClient(load_result)
  dev.__dict__['client'] = client
  dev.__dict__['agent_dex'] = '/data/local/tmp/app_agent.dex'
  dev.__dict__['init_plugin_env'] = True
  dev.get_package_uid = lambda pkg: 10086
  dev.push_file = lambda *args, **kwargs: True
  dev.__dict__['file_type'] = None
  dev.get_package_version_code = lambda pkg: 1
  from albatross.injection_namespace import payload_namespace
  dev.current_agent_namespace = lambda: payload_namespace()
  dev.agent_dex_for = lambda namespace=None: dev.__dict__['agent_dex']
  dev.app_rpc_apis = lambda pid, timeout=8: None if apis is None else set(apis)
  return dev, client


class AppAgentVerifyTest(unittest.TestCase):

  def test_probe_present_means_ready(self):
    dev, _ = make_device(None, [device.APP_AGENT_PROBE_API, 'get_agent_namespace'])
    self.assertTrue(dev.app_agent_ready(42))

  def test_base_only_table_is_not_ready(self):
    # 半初始化 agent 的端点活着，但表里只有 native 基础方法（现场实测 37 个）。
    dev, _ = make_device(None, ['get_address', 'get_agent_namespace', 'inject_albatross'])
    self.assertFalse(dev.app_agent_ready(42))

  def test_unreachable_rpc_is_unknown(self):
    dev, _ = make_device(None, None)
    self.assertIsNone(dev.app_agent_ready(42))

  def test_attach_downgrades_fake_success_when_java_api_missing(self):
    # 旧库毒化后第二次 load_plugin 回 21；原生说成功、Java 表里没有业务 API。
    dev, _ = make_device(DexLoadResult.DEX_ALREADY_LOAD,
      ['get_address', 'get_agent_namespace'])
    with self.assertRaises(AttachFailed) as ctx:
      dev.attach(42, None, None, raise_on_fail=True)
    failure = ctx.exception.failures[0]
    self.assertEqual(('verify_agent_api', 42), (failure['stage'], failure['pid']))
    self.assertIn('DEX_ALREADY_LOAD(21)', failure['detail'])
    self.assertIn(device.APP_AGENT_PROBE_API, failure['detail'])
    self.assertIn('DEX_HALF_INIT', failure['hint'])

  def test_attach_succeeds_when_java_api_present(self):
    dev, _ = make_device(DexLoadResult.DEX_ALREADY_LOAD,
      [device.APP_AGENT_PROBE_API, 'current_activity'])
    self.assertEqual([42], dev.attach(42, None, None, raise_on_fail=True))

  def test_attach_with_plugin_ids_downgrades_fake_success(self):
    dev, _ = make_device(DexLoadResult.DEX_ALREADY_LOAD, ['get_address'])
    plugin = SimpleNamespace(plugin_id=7, plugin_class='a.b.C')
    with self.assertRaises(AttachFailed) as ctx:
      dev.attach_with_plugin_ids(42, [plugin], raise_on_fail=True)
    failure = ctx.exception.failures[0]
    self.assertEqual('verify_agent_api', failure['stage'])
    self.assertIn('load_plugin_by_id', failure['detail'])

  def test_attach_with_plugin_ids_keeps_real_success(self):
    dev, _ = make_device(DexLoadResult.DEX_ALREADY_LOAD, [device.APP_AGENT_PROBE_API])
    plugin = SimpleNamespace(plugin_id=7, plugin_class='a.b.C')
    self.assertEqual([(42, plugin)], dev.attach_with_plugin_ids(42, [plugin], raise_on_fail=True))

  def test_wait_app_api_sees_late_registration(self):
    dev, _ = make_device(None, ['get_address'])
    calls = {'n': 0}

    def apis(pid, timeout=8):
      calls['n'] += 1
      # 前两次只有基础方法（launch 冷启动窗口），第三次插件注册完
      return set(['get_address']) if calls['n'] < 3 else set(['get_address', 'current_activity'])

    dev.app_rpc_apis = apis
    ok, apis = dev.wait_app_api(42, 'current_activity', timeout=5, interval=0)
    self.assertTrue(ok)
    self.assertIn('current_activity', apis)

  def test_wait_app_api_times_out_with_last_table(self):
    dev, _ = make_device(None, ['get_address'])
    ok, apis = dev.wait_app_api(42, 'current_activity', timeout=0, interval=0)
    self.assertFalse(ok)
    self.assertEqual({'get_address'}, apis)


if __name__ == '__main__':
  unittest.main()
