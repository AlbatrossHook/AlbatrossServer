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

"""插件 own 类的**嵌入**描述符（数组/泛型）必须跟类名一起改写。

背景（2026-11-18 真机）：按设备命名空间改写 sample 插件时，`Operator$Profile`
等 own 类被改名，但 `[Lcom/sample/alb/Operator$Profile;` 这种**数组描述符**留在
canonical（同一 dex 里还有 `[Lcom/sample/alb/SampleUsim;`）。运行到该类型时 ART 抛
`NoClassDefFoundError: Failed resolution of: [Lcom/sample/alb/Operator$Profile;`
→ `set_device_sim` 全部失败。

根因：`_ClassRenamePlan.rewrite()` 第 1 步只做**整串**映射（`own_exact`），框架
描述符正则又只认框架命名空间前缀；own 包（`com.sample.alb`）的数组/泛型形态两个
都不命中。这里锁住 plan 层的修复：按描述符查 `own_desc_map` 替换。
"""
import unittest

from albatross import class_map, dex_namespace

TARGET = 'albns.test'
SOURCE = 'qing.albatross'
OWN_PACKAGE = 'com.sample.alb'
OWN_DESCRIPTORS = frozenset([
  b'Lcom/sample/alb/Operator;',
  b'Lcom/sample/alb/Operator$Profile;',
  b'Lcom/sample/alb/SampleUsim;',
  b'Lcom/sample/alb/SamplePlugin;',
])


def make_plan(target=TARGET, rename_own_classes=True):
  return dex_namespace._ClassRenamePlan(
    SOURCE, target, kind='plugin',
    framework_relative=frozenset(),
    own_descriptors=OWN_DESCRIPTORS,
    rename_own_classes=rename_own_classes,
    own_packages=(OWN_PACKAGE,))


def mapped_descriptor(fqcn, target=TARGET):
  return ('L' + class_map.map_fqcn(target, fqcn).replace('.', '/') + ';').encode()


class OwnDescriptorRewriteTest(unittest.TestCase):

  def test_array_of_nested_own_class_is_rewritten(self):
    plan = make_plan()
    payload = b'[Lcom/sample/alb/Operator$Profile;'
    expected = b'[' + mapped_descriptor('com.sample.alb.Operator$Profile')
    self.assertEqual(expected, plan.rewrite(payload))
    self.assertNotIn(b'[Lcom/sample/alb/Operator$Profile;', plan.rewrite(payload))

  def test_array_of_plain_own_class_is_rewritten(self):
    plan = make_plan()
    payload = b'[Lcom/sample/alb/SampleUsim;'
    self.assertEqual(b'[' + mapped_descriptor('com.sample.alb.SampleUsim'), plan.rewrite(payload))

  def test_generic_signature_embeds_own_class(self):
    plan = make_plan()
    payload = b'Ljava/util/List<Lcom/sample/alb/Operator$Profile;>;'
    out = plan.rewrite(payload)
    self.assertNotIn(b'Lcom/sample/alb/Operator$Profile;', out)
    self.assertIn(mapped_descriptor('com.sample.alb.Operator$Profile'), out)

  def test_whole_string_form_still_works(self):
    plan = make_plan()
    self.assertEqual(mapped_descriptor('com.sample.alb.SamplePlugin'),
                     plan.rewrite(b'Lcom/sample/alb/SamplePlugin;'))

  def test_framework_descriptor_is_handled_by_framework_rule(self):
    plan = make_plan()
    # 框架类不在 own_desc_map 里，由后面的框架前缀正则负责：这一步只映射**类名
    # 相对路径**并保留 source 命名空间前缀（外层 `_rewrite_string_payload` 再做
    # 命名空间 token 替换）。own 规则不能抢先把它当 own 类乱映射。
    payload = b'[Lqing/albatross/core/Albatross;'
    expected = ('[L' + SOURCE.replace('.', '/') + '/'
                + class_map.map_relative(TARGET, 'core/Albatross') + ';').encode()
    self.assertEqual(expected, plan.rewrite(payload))

  def test_conservative_mode_keeps_own_class_names(self):
    # plugin_lib 存在时（rename_own_classes=False）own 类保守不改名，
    # 数组描述符也必须保持原样，否则 Java_ 静态导出会失配。
    plan = make_plan(rename_own_classes=False)
    payload = b'[Lcom/sample/alb/Operator$Profile;'
    self.assertEqual(payload, plan.rewrite(payload))

  def test_canonical_target_is_identity(self):
    plan = make_plan(target=SOURCE)
    payload = b'[Lcom/sample/alb/Operator$Profile;'
    self.assertEqual(payload, plan.rewrite(payload))


if __name__ == '__main__':
  unittest.main()
