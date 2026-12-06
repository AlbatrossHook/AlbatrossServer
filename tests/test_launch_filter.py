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
import unittest

from albatross.launch_filter import (
  ComponentType,
  LaunchFilterError,
  has_filter,
  normalize,
  normalize_component_types,
  normalize_processes,
)


class NormalizeTest(unittest.TestCase):

  def test_none_and_blank_mean_no_filter(self):
    self.assertIsNone(normalize_processes(None))
    self.assertIsNone(normalize_processes('   '))
    self.assertIsNone(normalize_processes([]))
    self.assertIsNone(normalize_component_types(None))
    self.assertFalse(has_filter(None, None))

  def test_process_specs(self):
    self.assertEqual('main', normalize_processes(' main '))
    self.assertEqual('main,!:push', normalize_processes([' main ', ' !:push ']))
    self.assertEqual('main,:remote', normalize_processes('main, :remote'))
    self.assertEqual('com.foo*,?:x', normalize_processes('com.foo*,?:x'))

  def test_component_type_specs(self):
    self.assertEqual('activity,service', normalize_component_types('activity, service'))
    self.assertEqual('content provider', normalize_component_types('content provider'))
    self.assertEqual('activity,!restart', normalize_component_types(['activity', '!restart']))

  def test_component_type_enum(self):
    # 单个枚举 / 枚举列表 / 与字符串排除项混写都能落到规范字符串
    self.assertEqual('activity', normalize_component_types(ComponentType.ACTIVITY))
    self.assertEqual('activity,service',
                     normalize_component_types([ComponentType.ACTIVITY, ComponentType.SERVICE]))
    self.assertEqual('activity,!service',
                     normalize_component_types([ComponentType.ACTIVITY, ComponentType.SERVICE.exclude()]))
    self.assertEqual('activity,!service',
                     normalize_component_types([ComponentType.ACTIVITY, '!service']))
    # 枚举覆盖文档里的全部分类，且值就是 agent 认的规范串
    self.assertEqual(
      {'activity', 'service', 'broadcast', 'provider', 'restart', 'system', 'backup',
       'added-application', 'link-fail', 'on-hold', 'other', '*'},
      set(ComponentType.values()))
    self.assertEqual('!service', ComponentType.SERVICE.exclude())
    # str()/f-string 落到规范值（Python 3.10 的 str-Enum 默认会给出 "ComponentType.X"）
    self.assertEqual('activity', str(ComponentType.ACTIVITY))
    self.assertEqual('activity,service', f'{ComponentType.ACTIVITY},{ComponentType.SERVICE}')
    # 拼错的成员在属性访问期就失败（不会静默传一个匹配不到的类型）
    with self.assertRaises(AttributeError):
      ComponentType.ACTIVTY  # noqa: B018

  def test_component_type_keeps_spaces_but_process_rejects_them(self):
    self.assertEqual('content provider', normalize_component_types('content provider'))
    with self.assertRaises(LaunchFilterError):
      normalize_processes('com.foo bar')

  def test_invalid_specs(self):
    for bad in ('a,,b', 'main,', ',main', '!', ' ! ', 'a"b', 'a\\b', 'a=b', 'a;b'):
      with self.assertRaises(LaunchFilterError):
        normalize_processes(bad)
    with self.assertRaises(LaunchFilterError):
      normalize_component_types('activity=>1')

  def test_wrong_types(self):
    with self.assertRaises(LaunchFilterError):
      normalize_processes(123)
    with self.assertRaises(LaunchFilterError):
      normalize_processes(['main', 7])

  def test_limits(self):
    with self.assertRaises(LaunchFilterError):
      normalize_processes('a' * 600)
    with self.assertRaises(LaunchFilterError):
      normalize_processes(','.join(['p%d' % i for i in range(40)]))

  def test_normalize_pair(self):
    self.assertEqual(('main', 'activity'), normalize(' main ', 'activity'))
    self.assertFalse(has_filter(None, None))
    self.assertTrue(has_filter('main', None))


if __name__ == '__main__':
  unittest.main()
