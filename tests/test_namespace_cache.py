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

"""命名空间缓存的路径与缓存语义（离线用例，不连设备）。

覆盖三处客户端侧问题（外层 native 的同族修复见
`src/server/albatross_server_impl.cpp::alb_ns_shared_root_len()`）：

- **缓存根不再嵌套**：Manager 重连时会把 `prepare_core` 的产物路径再当输入下发
  （`PluginConnection.java` 拿第 0 行调 `set_app_agent`），输入形如
  `<root>/.albatross_ns/<ns>/app_agent.dex.<hash>.dex`；本地回退若继续用它的
  `parent` 当缓存根，缓存目录会逐次嵌套、永不命中。缓存根要截断到第一层
  `/.albatross_ns/` 之前（与外层 `alb_ns_shared_root_len()` 同口径）。
- **`system_server_namespace` 不缓存 None**：未注入时 pid 也存在，缓存 None 会让
  同一 pid 内永不重试、一直回退 manifest 并每次告警。
- **本地回退只吃主机路径**：设备路径抛 `DexNamespaceError`（不是 `FileNotFoundError`），
  文案点名"根服务"/host。

用法：cd albatross-python && python3 -m unittest tests.test_namespace_cache -v
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from albatross import albatross_client as client_mod
from albatross import dex_namespace
from albatross import device as device_mod
from albatross.device import AlbatrossDevice

NS = 'zz1.qq2'
CANONICAL = 'qing.albatross'
PRODUCT_NAME = 'app_agent.dex.0badc0de.dex'


def cache_count(path):
  """路径里 `.albatross_ns` 完整路径段的个数（嵌套计数器）。"""
  return Path(path).parts.count('.albatross_ns')


class NamespaceCacheRootTest(unittest.TestCase):
  """`namespace_cache_root` / `namespace_cache_dir` 的路径算法。"""

  def test_plain_input_uses_parent(self):
    root = client_mod.namespace_cache_root('/data/local/tmp/app_agent.dex')
    self.assertEqual(Path('/data/local/tmp'), root)
    self.assertEqual(Path('/data/local/tmp/.albatross_ns') / NS,
                     client_mod.namespace_cache_dir('/data/local/tmp/app_agent.dex', NS))

  def test_product_input_anchors_at_shared_root(self):
    product = f'/data/local/tmp/core/.albatross_ns/{NS}/{PRODUCT_NAME}'
    self.assertEqual(Path('/data/local/tmp/core'),
                     client_mod.namespace_cache_root(product))
    cache = client_mod.namespace_cache_dir(product, NS)
    self.assertEqual(Path('/data/local/tmp/core/.albatross_ns') / NS, cache)
    self.assertEqual(1, cache_count(cache))

  def test_already_nested_input_self_heals(self):
    """历史脏状态（两层缓存目录）也回到共享根，而不是继续加深。"""
    dirty = (f'/data/local/tmp/core/.albatross_ns/{NS}/'
             f'.albatross_ns/{NS}/{PRODUCT_NAME}')
    self.assertEqual(Path('/data/local/tmp/core'),
                     client_mod.namespace_cache_root(dirty))
    self.assertEqual(1, cache_count(client_mod.namespace_cache_dir(dirty, 'aa1.bb2')))

  def test_similar_directory_name_is_not_a_marker(self):
    """只认完整路径段：`foo.albatross_ns` / `x.albatross_nsy` 不算缓存目录。"""
    for path in ('/data/local/tmp/foo.albatross_ns/app.dex',
                 '/data/local/tmp/x.albatross_nsy/app.dex'):
      with self.subTest(path=path):
        self.assertEqual(Path(path).parent,
                         client_mod.namespace_cache_root(path))

  def test_relative_and_bare_inputs(self):
    self.assertEqual(Path('.'), client_mod.namespace_cache_root('app.dex'))
    self.assertEqual(Path('build'), client_mod.namespace_cache_root('build/app.dex'))
    # 相对路径首段就是缓存目录本身
    self.assertEqual(Path('.'), client_mod.namespace_cache_root(
      f'.albatross_ns/{NS}/{PRODUCT_NAME}'))

  def test_cache_segment_directly_under_root(self):
    self.assertEqual(Path('/'), client_mod.namespace_cache_root(
      f'/.albatross_ns/{NS}/{PRODUCT_NAME}'))
    self.assertEqual(Path('/.albatross_ns') / NS,
                     client_mod.namespace_cache_dir('/app_agent.dex', NS))

  def test_root_path_named_albatross_ns_is_truncated(self):
    """已知取舍：rootPath 本身叫 `.albatross_ns` 时按缓存段截断（与外层同口径）。"""
    path = f'/data/local/tmp/x/.albatross_ns/{PRODUCT_NAME}'
    self.assertEqual(Path('/data/local/tmp/x'),
                     client_mod.namespace_cache_root(path))
    self.assertEqual(1, cache_count(client_mod.namespace_cache_dir(path, NS)))


class _OfflineClient:
  """RPC 全部失败、强制走本地回退的客户端（不建 socket）。"""

  def __init__(self):
    self.calls = []

  def call_dynamic(self, name, *args, **kwargs):
    self.calls.append((name, args))
    raise dex_namespace.DexNamespaceError(f'offline: {name}')


def make_offline_client():
  client = client_mod.AlbatrossClient.__new__(client_mod.AlbatrossClient)
  client.__dict__['call_dynamic'] = _OfflineClient().call_dynamic
  return client


def patch_dex():
  """把 dex 层换成确定性桩：探测出 canonical，改写把输入前缀成 `R:`（内容可追踪）。"""
  patches = [
    mock.patch.object(dex_namespace, 'detect_namespace',
                      lambda data, kind='framework': CANONICAL),
    mock.patch.object(dex_namespace, 'rewrite_dex',
                      lambda data, ns, **kwargs: b'R:' + data),
    mock.patch.object(dex_namespace, 'rewrite_class_name',
                      lambda name, source, ns, **kwargs: ns + '.mapped.Entry'),
  ]
  for patch in patches:
    patch.start()
  return patches


class LocalFallbackCacheRootTest(unittest.TestCase):
  """三个便捷方法走本地回退时的缓存根（不再嵌套）。"""

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self._tmp.cleanup)
    self.root = Path(self._tmp.name) / 'core'
    self.root.mkdir()
    self.input = self.root / 'app_agent.dex'
    self.input.write_bytes(b'dex\n037\0canonical')
    for patch in patch_dex():
      self.addCleanup(patch.stop)
    self.client = make_offline_client()

  def test_rewrite_output_lands_in_shared_cache_root(self):
    out_path, mapped = self.client.rewrite_dex_namespace(
      str(self.input), NS, entry_class='qing.albatross.plugin.Demo')
    self.assertEqual(self.root / '.albatross_ns' / NS / 'app_agent.dex', Path(out_path))
    self.assertEqual(1, cache_count(out_path))
    self.assertEqual(NS + '.mapped.Entry', mapped)
    self.assertEqual(b'R:dex\n037\0canonical', Path(out_path).read_bytes())

  def test_content_change_with_preserved_mtime_is_not_reused(self):
    """`cp -p` 形态（内容变、mtime 保持旧）：本地回退每次都重读重写，不复用旧产物。

    本地回退没有"按 mtime 命中的复用"逻辑（这是有意的：mtime 只有秒级分辨率，
    被保时间戳覆盖时不可靠）；本用例把它钉住，避免以后加入基于 mtime 的复用。
    """
    out_path, _ = self.client.rewrite_dex_namespace(str(self.input), NS)
    stat = self.input.stat()
    self.input.write_bytes(b'dex\n037\0manual-v2')
    os.utime(self.input, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    out_path2, _ = self.client.rewrite_dex_namespace(str(self.input), NS)
    self.assertEqual(out_path, out_path2)
    self.assertEqual(b'R:dex\n037\0manual-v2', Path(out_path2).read_bytes())

  def test_product_input_does_not_nest(self):
    """模拟 Manager 重连：把产物路径再当输入，缓存目录保持在共享根下。"""
    produced, _ = self.client.rewrite_dex_namespace(str(self.input), NS)
    self.assertEqual(1, cache_count(produced))
    seen = []
    for _ in range(3):
      produced, _ = self.client.rewrite_dex_namespace(produced, NS)
      seen.append(produced)
    for path in seen:
      self.assertEqual(1, cache_count(path))
      self.assertEqual(Path(produced), Path(seen[0]))
    self.assertEqual(
      self.root / '.albatross_ns' / NS / 'app_agent.dex', Path(seen[-1]))

  def test_prepare_core_nested_inputs_use_shared_root(self):
    system_dex = self.root / 'system_server.dex'
    system_dex.write_bytes(b'dex\n037\0canonical-system')
    produced = self.client.prepare_core_namespace(
      NS, str(self.input), str(system_dex))
    self.assertEqual(self.root / '.albatross_ns' / NS / 'app_agent.dex',
                     Path(produced['agent_dex']))
    self.assertEqual(self.root / '.albatross_ns' / NS / 'system_server.dex',
                     Path(produced['system_server_dex']))
    # 第二次把产物再下发回去（Manager 重连形态）
    again = self.client.prepare_core_namespace(
      NS, produced['agent_dex'], produced['system_server_dex'])
    for key in ('agent_dex', 'system_server_dex'):
      self.assertEqual(1, cache_count(again[key]))
      self.assertEqual(Path(produced[key]), Path(again[key]))

  def test_canonical_identity_still_copies_to_cache(self):
    """源命名空间 == 目标时内容原样，但仍落到共享根的缓存目录。"""
    out_path, _ = self.client.rewrite_dex_namespace(str(self.input), CANONICAL)
    self.assertEqual(self.root / '.albatross_ns' / CANONICAL / 'app_agent.dex',
                     Path(out_path))
    self.assertEqual(self.input.read_bytes(), Path(out_path).read_bytes())


class LocalFallbackDevicePathTest(unittest.TestCase):
  """设备路径在本地回退里必须是 `DexNamespaceError`（不是 FileNotFoundError）。"""

  DEVICE_DEX = '/data/local/tmp/albatross/app_agent.dex'

  def setUp(self):
    self.client = make_offline_client()

  def assert_namespace_error(self, func, *args, expect_path=None, **kwargs):
    with self.assertRaises(dex_namespace.DexNamespaceError) as ctx:
      func(*args, **kwargs)
    message = str(ctx.exception)
    self.assertIn('根服务', message)
    self.assertIn('host', message)
    if expect_path is not None:
      self.assertIn(expect_path, message)
    self.assertNotIsInstance(ctx.exception, FileNotFoundError)
    return message

  def test_detect_rejects_device_path(self):
    self.assert_namespace_error(
      self.client.detect_dex_namespace, self.DEVICE_DEX, expect_path=self.DEVICE_DEX)

  def test_rewrite_rejects_device_path(self):
    self.assert_namespace_error(
      self.client.rewrite_dex_namespace, self.DEVICE_DEX, NS,
      expect_path=self.DEVICE_DEX)

  def test_prepare_core_rejects_device_path(self):
    self.assert_namespace_error(
      self.client.prepare_core_namespace, NS, self.DEVICE_DEX,
      '/data/local/tmp/albatross/system_server.dex', expect_path=self.DEVICE_DEX)

  def test_unreadable_host_file_is_wrapped(self):
    """主机路径但读不了（目录）→ 同样是 DexNamespaceError。"""
    with tempfile.TemporaryDirectory() as tmp:
      self.assert_namespace_error(
        self.client.detect_dex_namespace, tmp, expect_path=tmp)

  def test_local_fallback_disabled_keeps_original_error(self):
    """local_fallback=False 时不包装（调用方要看到原始 RPC 错误）。"""
    with self.assertRaises(dex_namespace.DexNamespaceError) as ctx:
      self.client.detect_dex_namespace(self.DEVICE_DEX, local_fallback=False)
    self.assertIn('offline: dex_namespace_detect', str(ctx.exception))
    self.assertNotIn('根服务', str(ctx.exception))


class _FakeSystemClient:

  def __init__(self, pid=4242):
    self.pid = pid

  def get_process_pid(self, name):
    assert name == 'system_server', name
    return self.pid


def make_device(answers):
  """answers：每次活体探测依次返回的值（None = 未注入/老 agent）。"""
  device = AlbatrossDevice.__new__(AlbatrossDevice)
  device.__dict__['client'] = _FakeSystemClient()
  device.__dict__['_system_server_namespace_cache'] = None
  probes = []

  def probe(pid):
    probes.append(pid)
    return answers.pop(0) if answers else None

  device.get_agent_namespace = probe
  return device, probes


class SystemServerNamespaceCacheTest(unittest.TestCase):
  """`system_server_namespace` 只缓存成功探测（P2-2）。"""

  def test_none_is_not_cached_and_next_probe_is_adopted(self):
    device, probes = make_device([None, NS, NS])
    self.assertIsNone(device.system_server_namespace())
    self.assertIsNone(device.__dict__.get('_system_server_namespace_cache'))
    # 同一 pid 内会重试：注入完成后立刻采纳真实值
    self.assertEqual(NS, device.system_server_namespace())
    self.assertEqual((4242, NS), device.__dict__.get('_system_server_namespace_cache'))
    # 命中缓存，不再探测
    self.assertEqual(NS, device.system_server_namespace())
    self.assertEqual([4242, 4242], probes)

  def test_pid_change_invalidates_success_cache(self):
    device, probes = make_device([NS, CANONICAL])
    self.assertEqual(NS, device.system_server_namespace())
    device.client.pid = 5000
    self.assertEqual(CANONICAL, device.system_server_namespace())
    self.assertEqual([4242, 5000], probes)

  def test_failed_refresh_keeps_previous_success(self):
    device, probes = make_device([NS, None, NS])
    self.assertEqual(NS, device.system_server_namespace())
    self.assertIsNone(device.system_server_namespace(refresh=True))
    # 旧值仍在缓存里（同一 pid 的命名空间不会变）
    self.assertEqual((4242, NS), device.__dict__.get('_system_server_namespace_cache'))
    self.assertEqual(NS, device.system_server_namespace())
    self.assertEqual([4242, 4242], probes)

  def test_plugin_namespace_warns_only_until_live_probe_succeeds(self):
    """第一次 None → manifest 兜底并告警；第二次成功 → 采纳且不再告警。"""
    device, probes = make_device([None, NS])
    from albatross import injection_namespace
    with mock.patch.object(injection_namespace, 'manifest_system_namespace',
                           lambda: NS), \
        mock.patch.object(device_mod.logger, 'warning') as warning:
      self.assertEqual(NS, device._system_plugin_namespace())
      self.assertEqual(1, warning.call_count)
      warning.reset_mock()
      self.assertEqual(NS, device._system_plugin_namespace())
      self.assertEqual(0, warning.call_count)
    self.assertEqual([4242, 4242], probes)

  def test_warning_retries_after_injection(self):
    """注入前每次调用都重试（会告警）；注入后停止告警。"""
    device, probes = make_device([None, None, CANONICAL])
    from albatross import injection_namespace
    with mock.patch.object(injection_namespace, 'manifest_system_namespace',
                           lambda: NS), \
        mock.patch.object(device_mod.logger, 'warning') as warning:
      self.assertEqual(NS, device._system_plugin_namespace())
      self.assertEqual(NS, device._system_plugin_namespace())
      self.assertEqual(2, warning.call_count)
      self.assertEqual(CANONICAL, device._system_plugin_namespace())
      self.assertEqual(2, warning.call_count)
    self.assertEqual([4242, 4242, 4242], probes)


if __name__ == '__main__':
  unittest.main()
