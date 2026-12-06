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
"""multi-dex namespace 一致性回归。"""
import unittest
from unittest import mock

from albatross import dex_namespace as dn


class MultiDexNamespaceTest(unittest.TestCase):

  def test_mixed_detected_namespaces_fail_closed(self):
    with mock.patch.object(dn, 'detect_namespace', side_effect=['aa.bb', 'cc.dd']):
      with self.assertRaises(dn.DexNamespaceError) as ctx:
        dn._artifact_source_namespace([b'a', b'b'], 'framework')
    self.assertIn('mixes framework namespaces', str(ctx.exception))

  def test_undetectable_shell_dex_is_exempt(self):
    with mock.patch.object(dn, 'detect_namespace', side_effect=[None, 'aa.bb']):
      self.assertEqual('aa.bb', dn._artifact_source_namespace([b'a', b'b'], 'framework'))


if __name__ == '__main__':
  unittest.main()
