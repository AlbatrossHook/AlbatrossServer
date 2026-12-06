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

"""system_server 半初始化 agent：探测 / 自愈 / 限流 的单元测试。

背景：`SystemServerInjectAgent.loadLibrary` 先 createServer（native 侧置上
"已初始化"）再 init；init 失败后进程里只剩 native/基础 RPC 表，load_dex 永久
refuse-re-init。这里用假 client 覆盖客户端侧的四条路径：
  1. 健康 agent（表里有 init）直接放行；
  2. 半初始化（表里没有 init）判成 SystemServerAgentIncomplete；
  3. system_server_client 撞上它时重启一次再重试；
  4. 设备侧节流 / 关闭开关时不反复重启。
"""

import time
import unittest
from unittest import mock

from albatross import device
from albatross.exceptions import SystemServerAgentIncomplete


class FakeSystemClient:
  allowed = ('init', 'get_version', 'get_top_activity')
  init_result = True
  instances = []
  # _init_system_server_client 会读这两个类属性拼 load_dex 参数
  inject_flags = 0
  albatross_init_flags = 0

  def __init__(self, port, host=None, name=None, timeout=None):
    self.port = port
    self.host = host
    self.name = name
    self.allow_apis = {name: index for index, name in enumerate(self.allowed)}
    self.init_calls = 0
    self.closed = False
    FakeSystemClient.instances.append(self)

  def init(self):
    self.init_calls += 1
    return self.init_result

  def close(self):
    self.closed = True


class BaseOnlySystemClient(FakeSystemClient):
  """半初始化形态：只剩 native/基础方法，没有 init。"""

  allowed = ('load_dex', 'add_plugin', 'cmodule_run', 'subscribe')


class FailingInitSystemClient(FakeSystemClient):
  init_result = False


class FakeDevice(device.AlbatrossDevice):

  def __init__(self, client_class=FakeSystemClient):
    self.device_id = 'fake-device'
    self.system_client_class_impl = client_class
    self.cleaned_forwards = []
    self.restarts = []
    self.selfheal_guard = 0

  def _cleanup_failed_forward(self, port, reason):
    self.cleaned_forwards.append((port, reason))

  def restart_system_server(self, reason='', sleep_time=1):
    self.restarts.append((reason, sleep_time))

  def _record_system_server_selfheal(self, when):
    self.selfheal_guard = int(when)

  def _system_server_selfheal_last_at(self):
    return self.selfheal_guard


class ConnectSystemServerClientTest(unittest.TestCase):

  def setUp(self):
    FakeSystemClient.instances = []

  def test_complete_agent_api_passes(self):
    fake = FakeDevice()
    client = fake._connect_system_server_client(1234)
    self.assertIsInstance(client, FakeSystemClient)
    self.assertEqual(1, client.init_calls)
    self.assertFalse(client.closed)
    self.assertEqual([], fake.cleaned_forwards)

  def test_half_initialized_agent_is_reported(self):
    fake = FakeDevice(BaseOnlySystemClient)
    with self.assertRaises(SystemServerAgentIncomplete) as raised:
      fake._connect_system_server_client(1234)
    message = str(raised.exception)
    self.assertIn('no init rpc', message)
    self.assertEqual([(1234, 'system client initialization failure')], fake.cleaned_forwards)
    self.assertTrue(FakeSystemClient.instances[0].closed)

  def test_failed_init_is_reported(self):
    fake = FakeDevice(FailingInitSystemClient)
    with self.assertRaises(SystemServerAgentIncomplete) as raised:
      fake._connect_system_server_client(1234)
    self.assertIn('init() returned false', str(raised.exception))
    self.assertTrue(FakeSystemClient.instances[0].closed)


class LoadDexResultTest(unittest.TestCase):
  """load_dex 的返回码：半初始化必须单独报出来，不能再伪装成"已加载"/普通失败。

  背景：native 侧 `dexClassLoaders` 按路径记账、`server->userData` 由 Java 的
  createServer 置上，两者在 Java 初始化失败后都不回滚 ⇒ 第二次 load_dex 以前返回
  DEX_ALREADY_LOAD（客户端当成功，最后只剩一句"半初始化"）。现在 native 回
  DEX_HALF_INIT，客户端据此直接走"只能重启"的结论。
  """

  class Device(FakeDevice):

    def __init__(self, load_result):
      super().__init__()
      self.client = mock.Mock()
      self.client.inject_albatross.return_value = 0
      self.client.load_dex.return_value = load_result
      self.system_server_init_flags = 3

    def is_selinux_on(self):
      return False

    def check_system_server_update(self, client):
      pass

    def system_server_pid(self, client=None):
      return 111

  def test_half_init_raises_incomplete(self):
    fake = self.Device(device.DexLoadResult.DEX_HALF_INIT)
    with self.assertRaises(SystemServerAgentIncomplete) as raised:
      fake._init_system_server_client()
    message = str(raised.exception)
    self.assertIn('DEX_HALF_INIT', message)
    self.assertIn('half-initialized', message)

  def test_other_failure_reports_real_code(self):
    fake = self.Device(device.DexLoadResult.DEX_CLASS_NO_FIND)
    with mock.patch.object(device, 'logger') as logger:
      result = fake._init_system_server_client()
    self.assertIs(device.cached_property.nil_value, result)
    self.assertTrue(logger.warning.called)
    logged = ' '.join(str(arg) for arg in logger.warning.call_args[0])
    self.assertIn('DEX_CLASS_NO_FIND', logged)


class SystemServerClientSelfHealTest(unittest.TestCase):
  def _healing_device(self, heal_result=True):
    class HealingDevice(FakeDevice):
      def __init__(self):
        super().__init__()
        self.attempts = 0
        self.heal_reasons = []

      def _init_system_server_client(self):
        self.attempts += 1
        if self.attempts == 1:
          raise SystemServerAgentIncomplete('half-initialized')
        return 'connected'

      def try_self_heal_system_server(self, reason):
        self.heal_reasons.append(reason)
        return heal_result

    return HealingDevice()

  def test_retries_once_after_self_heal(self):
    fake = self._healing_device(True)
    self.assertEqual('connected', fake.system_server_client)
    self.assertEqual(2, fake.attempts)
    self.assertEqual(1, len(fake.heal_reasons))

  def test_raises_when_self_heal_is_refused(self):
    fake = self._healing_device(False)
    with self.assertRaises(SystemServerAgentIncomplete):
      fake.system_server_client
    self.assertEqual(1, fake.attempts)


class SelfHealRestartTest(unittest.TestCase):

  def _device(self, ready=True, new_pid=222):
    class RestartDevice(FakeDevice):
      def __init__(self):
        super().__init__()
        self.client = mock.Mock()
        self.client.get_process_pid.return_value = 111
        self.pid_waits = []
        self.ready_waits = []

      def wait_system_server_pid_change(self, client, old_pid, timeout=90):
        self.pid_waits.append((old_pid, timeout))
        return new_pid

      def wait_system_server_ready(self, client, pid=None, timeout=60):
        self.ready_waits.append((pid, timeout))
        return ready

    return RestartDevice()

  def test_restarts_and_waits_for_readiness(self):
    fake = self._device(ready=True)
    self.assertTrue(fake.try_self_heal_system_server('half-initialized'))
    self.assertEqual(1, len(fake.restarts))
    self.assertIn('system_server agent self-heal', fake.restarts[0][0])
    self.assertEqual([(111, 90)], fake.pid_waits)
    self.assertEqual([(222, 60)], fake.ready_waits)
    self.assertGreater(fake.selfheal_guard, 0)
    fake.client.reconnect.assert_called_once()

  def test_aborts_when_server_never_ready(self):
    fake = self._device(ready=False)
    self.assertFalse(fake.try_self_heal_system_server('half-initialized'))
    self.assertEqual(1, len(fake.restarts))
    fake.client.reconnect.assert_not_called()

  def test_aborts_when_pid_never_changes(self):
    fake = self._device(new_pid=None)
    self.assertFalse(fake.try_self_heal_system_server('half-initialized'))
    fake.client.reconnect.assert_not_called()

  def test_interval_guard_prevents_restart_loops(self):
    fake = self._device()
    fake.selfheal_guard = int(time.time()) - 10
    self.assertFalse(fake.try_self_heal_system_server('half-initialized'))
    self.assertEqual([], fake.restarts)

  def test_env_switch_disables_self_heal(self):
    fake = self._device()
    with mock.patch.object(device.AlbatrossDevice, 'system_server_selfheal_enabled', False):
      self.assertFalse(fake.try_self_heal_system_server('half-initialized'))
    self.assertEqual([], fake.restarts)


class AgentDetectionTest(unittest.TestCase):

  def test_endpoint_evidence_covers_blind_maps(self):
    class BlindDevice(FakeDevice):
      def _system_server_agent_state(self, pid, agent_dst, check_lib=False):
        return False, False

      def _system_server_agent_endpoint_present(self, client, pid):
        return True

    has_agent, stale = BlindDevice()._system_server_agent_detected(mock.Mock(), 7, '/x.dex')
    self.assertTrue(has_agent)
    self.assertFalse(stale)

  def test_no_agent_without_mapping_or_endpoint(self):
    class EmptyDevice(FakeDevice):
      def _system_server_agent_state(self, pid, agent_dst, check_lib=False):
        return False, False

      def _system_server_agent_endpoint_present(self, client, pid):
        return False

    self.assertEqual((False, False), EmptyDevice()._system_server_agent_detected(
      mock.Mock(), 7, '/x.dex'))

  def test_endpoint_probe_swallows_rpc_errors(self):
    client = mock.Mock()
    client.get_address.side_effect = RuntimeError('socket closed')
    self.assertFalse(device.AlbatrossDevice._system_server_agent_endpoint_present(
      object.__new__(device.AlbatrossDevice), client, 7))


class ScriptedShellDevice(FakeDevice):
  """shell 按脚本返回（字符串或异常），client 侧 RPC 可单独打桩。"""

  def __init__(self, shell_outputs):
    super().__init__()
    self.shell_outputs = list(shell_outputs)
    self.shell_calls = []

  def shell(self, cmd, timeout=None, su_cmd=False, return_code=False):
    self.shell_calls.append(cmd)
    value = self.shell_outputs.pop(0) if self.shell_outputs else ''
    if isinstance(value, Exception):
      raise value
    return value


class SystemServerPidTest(unittest.TestCase):
  """重启 system_server 可能连带重启 adbd：取 pid 必须优先走 adb shell。"""

  def test_prefers_adb_shell(self):
    fake = ScriptedShellDevice(['1234\n'])
    self.assertEqual(1234, fake.system_server_pid(mock.Mock()))
    self.assertEqual(['pidof system_server'], fake.shell_calls)

  def test_falls_back_to_rpc_when_shell_fails(self):
    fake = ScriptedShellDevice([RuntimeError('adb: device offline')])
    client = mock.Mock()
    client.get_process_pid.return_value = 77
    self.assertEqual(77, fake.system_server_pid(client))

  def test_returns_zero_when_both_channels_fail(self):
    fake = ScriptedShellDevice([''])
    client = mock.Mock()
    client.get_process_pid.side_effect = RuntimeError('socket closed')
    self.assertEqual(0, fake.system_server_pid(client))

  def test_pid_change_uses_shell_when_rpc_is_dead(self):
    class DeadRpcDevice(ScriptedShellDevice):
      def system_server_pid(self, client=None):
        # 模拟 adb 重启窗口：RPC 侧恒失败，只有 shell 能看到 pid 变化
        return int(self.shell('pidof system_server'))

    fake = DeadRpcDevice(['111', '111', '111', '222'])
    client = mock.Mock()
    client.get_process_pid.side_effect = RuntimeError('socket closed')
    with mock.patch.object(device.time, 'sleep', lambda *_: None):
      self.assertEqual(222, fake.wait_system_server_pid_change(client, 111, timeout=10))

  def test_ready_probe_uses_shell_pid(self):
    fake = ScriptedShellDevice(['111', 'found', '0'])
    client = mock.Mock()
    client.get_process_pid.side_effect = RuntimeError('socket closed')
    self.assertTrue(fake.wait_system_server_ready(client, 111, timeout=5))


class RestartSystemServerTest(unittest.TestCase):
  """stop/start 期间 adbd 可能被一起带走：start 必须能重试，不能抛出去就完事。"""

  def _device(self, stop_error=None, start_errors=0):
    class RestartDevice(FakeDevice):
      def __init__(self):
        super().__init__()
        self.commands = []
        self.start_errors_left = start_errors

      def shell(self, cmd, timeout=None, su_cmd=False, return_code=False):
        return ''

      def restart_system_server(self, reason='', sleep_time=1):
        # FakeDevice 把整个方法打桩了；这里要测真实实现
        return device.AlbatrossDevice.restart_system_server(self, reason, sleep_time)

      def root_shell(self, cmd, **kwargs):
        self.commands.append(cmd)
        if cmd == 'stop' and stop_error is not None:
          raise stop_error
        if cmd == 'start' and self.start_errors_left > 0:
          self.start_errors_left -= 1
          raise RuntimeError('adb: device offline')
        return ''

    return RestartDevice()

  def test_stop_failure_still_issues_start(self):
    fake = self._device(stop_error=RuntimeError('adb: device offline'))
    with mock.patch.object(device.time, 'sleep', lambda *_: None):
      fake.restart_system_server('test', 0)
    self.assertIn('stop', fake.commands)
    self.assertIn('start', fake.commands)

  def test_start_is_retried_after_adb_restart(self):
    fake = self._device(start_errors=2)
    with mock.patch.object(device.time, 'sleep', lambda *_: None):
      fake.restart_system_server('test', 0)
    self.assertEqual(['stop', 'start', 'start', 'start'], fake.commands)


if __name__ == '__main__':
  unittest.main()
