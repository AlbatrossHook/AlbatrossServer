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
"""P4 foreign-mapping 判定的误伤边界回归。"""
import unittest
from unittest import mock

from albatross import dex_namespace as dn


class ForeignMappingShapeTest(unittest.TestCase):

  def test_non_p4_same_signature_overload_is_not_foreign(self):
    """普通重载 `hookClass(Class)` 不能因同 class+proto 被误判 foreign。"""
    decls = {(b'Lcore/Albatross;', 'unBackupHookerFieldNative', '(Ljava/lang/Class;)I')}
    plan = dn.NativeMethodPlan(
      {'unBackupHookerFieldNative': 'mabcdefgh'}, decls, seed='test')

    class FakeImage:
      def __init__(self, name):
        self.methods = [(0, 0, 0)]
        self.name = name
      def string(self, _idx):
        return self.name
      def type_descriptor(self, _idx):
        return b'Lqing/albatross/core/Albatross;'

    patches = [
      mock.patch.object(dn, '_canonical_descriptor_for_source',
                        return_value=b'Lcore/Albatross;'),
      mock.patch.object(dn, '_proto_descriptor',
                        return_value='(Ljava/lang/Class;)I'),
    ]
    for patch in patches:
      self.addCleanup(patch.stop)
      patch.start()
    self.assertEqual([], dn._foreign_native_mapping_problems(
      FakeImage(b'hookClass'), plan, None))
    problems = dn._foreign_native_mapping_problems(
      FakeImage(b'mzzzzzzzz'), plan, None)
    self.assertEqual(1, len(problems))
    self.assertIn('foreign P4 mapping', problems[0])


if __name__ == '__main__':
  unittest.main()
