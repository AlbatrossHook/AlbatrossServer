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
"""`injection_namespace.plan()` 的 P4 一致性闸门回归测试（2026-11-25 审核 P1）。

`target == source` 分支曾经按 `artifact_needs_native_method_rewrite` 预判：
返回 False 就直接复用 raw `app_agent.dex`。被**别的 seed/mapping** 改写过的
dex 已没有 canonical 形态的声明、预判返回 False，于是 foreign mapping 被
原样推上设备 → 运行期 `NoSuchMethodError`。修复后该分支无条件走
`prepare_artifact`（内部先做 foreign-seed 一致性断言再 needs_p4 短路）。
"""
import os
import tempfile
import unittest
from unittest import mock

from albatross import dex_namespace
from albatross import injection_namespace
from albatross.common import Configuration
from albatross.exceptions import PluginInjectionError

NS = 'canon.ns'


class _FakeNativePlan:
  """`bool(plan) == True` 的最小桩（NativeMethodPlan.empty() 是 falsy）。"""

  declarations = (('Lx/A;', 'm', '()V'),)
  methods = {'m': 'p4m'}

  def __bool__(self):
    return True

  def fingerprint(self):
    return 'fake-plan-fp'


def _plan_patches(app_agent, native_plan):
  return [
    mock.patch.object(Configuration, 'app_agent_file', app_agent),
    mock.patch.object(Configuration, 'system_server_agent_file',
                      app_agent + '.system'),
    mock.patch.object(Configuration, 'native_methods', native_plan),
    mock.patch.object(injection_namespace, 'payload_class_map_error',
                      lambda: None),
    mock.patch.object(injection_namespace, '_plan_cache_key',
                      lambda target: ('test-key', target)),
    mock.patch.object(injection_namespace, 'payload_namespace',
                      lambda: NS),
    mock.patch.object(injection_namespace, 'resource_agent_namespace',
                      lambda: NS),
    mock.patch.object(injection_namespace, 'pinned_namespaces',
                      lambda: frozenset()),
    mock.patch.object(injection_namespace, 'mapped_class_name',
                      lambda ns, rel: ns + '.' + rel.rsplit('/', 1)[-1]),
    mock.patch.object(injection_namespace, 'app_agent_source_sha256',
                      lambda: 'sha'),
  ]


class PlanSameNamespaceP4Test(unittest.TestCase):

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self._tmp.cleanup)
    self.app_agent = os.path.join(self._tmp.name, 'app_agent.dex')
    with open(self.app_agent, 'wb') as fp:
      fp.write(b'dex\n037\0foreign-rewritten')
    injection_namespace.INJECTION_NAMESPACE_CACHE.clear()
    self.addCleanup(injection_namespace.INJECTION_NAMESPACE_CACHE.clear)

  def test_foreign_seed_dex_is_rejected_instead_of_passed_through(self):
    """预判 False（canonical 名已空）时仍要过 prepare_artifact 的一致性断言。"""
    calls = []
    def fake_prepare(path, target, **kwargs):
      calls.append((path, target))
      raise dex_namespace.DexNamespaceError(
        'dex carries a foreign P4 native-method mapping (different seed?)')
    patches = _plan_patches(self.app_agent, _FakeNativePlan()) + [
      mock.patch.object(dex_namespace, 'artifact_needs_native_method_rewrite',
                        lambda *a, **k: False),
      mock.patch.object(dex_namespace, 'prepare_artifact', fake_prepare),
    ]
    for patch in patches:
      self.addCleanup(patch.stop)
      patch.start()
    with self.assertRaises(PluginInjectionError) as ctx:
      injection_namespace.plan(NS)
    self.assertIn('foreign P4', str(ctx.exception))
    # 关键：必须真的调用了 prepare_artifact——旧代码预判 False 时根本不调用。
    self.assertEqual(1, len(calls))
    self.assertEqual(os.path.abspath(self.app_agent), calls[0][0])

  def test_same_seed_rewritten_dex_reuses_input_path(self):
    """prepare_artifact 短路返回输入路径时，plan 的 app_agent_dex 就是它。"""
    def fake_prepare(path, target, **kwargs):
      return os.path.abspath(path)
    patches = _plan_patches(self.app_agent, _FakeNativePlan()) + [
      mock.patch.object(dex_namespace, 'prepare_artifact', fake_prepare),
    ]
    for patch in patches:
      self.addCleanup(patch.stop)
      patch.start()
    plan = injection_namespace.plan(NS)
    self.assertEqual(os.path.abspath(self.app_agent), plan.app_agent_dex)

  def test_empty_native_plan_still_goes_through_prepare(self):
    """canonical 载荷（无 P4 计划）：prepare_artifact 的 source==target 短路返回原路径。"""
    def fake_prepare(path, target, **kwargs):
      return os.path.abspath(path)
    patches = _plan_patches(
      self.app_agent, dex_namespace.NativeMethodPlan.empty()) + [
        mock.patch.object(dex_namespace, 'prepare_artifact', fake_prepare),
    ]
    for patch in patches:
      self.addCleanup(patch.stop)
      patch.start()
    plan = injection_namespace.plan(NS)
    self.assertEqual(os.path.abspath(self.app_agent), plan.app_agent_dex)


class RewritePluginSameNamespaceP4Test(unittest.TestCase):

  def _plan(self):
    return injection_namespace.InjectionNamespace(
      namespace='aa.bb', albatross_class_name='', agent_class='', app_agent_dex='',
      resource_namespace='qing.albatross', framework_relative=frozenset(),
      native_plan=_FakeNativePlan())

  def test_plugin_goes_through_prepare_even_when_needs_p4_is_false(self):
    """target==source 且预判 False 也不能直通：foreign-seed 只能靠 prepare_artifact 拦住。"""
    calls = []
    def fake_prepare(path, target, **kwargs):
      calls.append((path, target, kwargs.get('kind')))
      return path
    with mock.patch.object(dex_namespace, 'detect_artifact_namespace',
                           lambda *a, **k: 'aa.bb'), \
         mock.patch.object(dex_namespace, 'artifact_needs_native_method_rewrite',
                           lambda *a, **k: False), \
         mock.patch.object(dex_namespace, 'prepare_artifact', fake_prepare), \
         mock.patch.object(injection_namespace, 'pinned_namespaces', lambda: frozenset()):
      out, cls = self._plan().rewrite_plugin('/tmp/plugin.dex', 'aa.bb.Plugin')
    self.assertEqual('/tmp/plugin.dex', out)
    self.assertEqual('aa.bb.Plugin', cls)
    self.assertEqual([('/tmp/plugin.dex', 'aa.bb', 'plugin')], calls)

  def test_plugin_without_p4_still_passes_through(self):
    plan = injection_namespace.InjectionNamespace(
      namespace='aa.bb', albatross_class_name='', agent_class='', app_agent_dex='',
      resource_namespace='qing.albatross', framework_relative=frozenset(),
      native_plan=dex_namespace.NativeMethodPlan.empty())
    calls = []
    def fake_prepare(path, target, **kwargs):
      calls.append(path)
      return path
    with mock.patch.object(dex_namespace, 'detect_artifact_namespace',
                           lambda *a, **k: 'aa.bb'), \
         mock.patch.object(dex_namespace, 'prepare_artifact', fake_prepare):
      out, cls = plan.rewrite_plugin('/tmp/plugin.dex', 'aa.bb.Plugin')
    self.assertEqual('/tmp/plugin.dex', out)
    self.assertEqual('aa.bb.Plugin', cls)
    self.assertEqual([], calls)


if __name__ == '__main__':
  unittest.main()
