import io
import os
import tempfile
import unittest
import zipfile

from albatross import agent_version

TAG = b'albatross-system-agent-v'
DEX_HEAD = b'dex\n035\x00' + b'\x00' * 24


def fake_dex(version, extra=b''):
  return DEX_HEAD + TAG + str(version).encode() + b'\x00' + extra


class ParseAgentVersionTest(unittest.TestCase):

  def test_raw_dex(self):
    self.assertEqual(3, agent_version.parse_agent_version(fake_dex(3)))

  def test_two_digit_version(self):
    self.assertEqual(12, agent_version.parse_agent_version(fake_dex(12)))

  def test_no_tag(self):
    self.assertIsNone(agent_version.parse_agent_version(b'dex\n035\x00nothing here'))

  def test_empty(self):
    self.assertIsNone(agent_version.parse_agent_version(b''))
    self.assertIsNone(agent_version.parse_agent_version(None))

  def test_conflicting_versions_are_ambiguous(self):
    data = fake_dex(3, extra=TAG + b'4\x00')
    self.assertIsNone(agent_version.parse_agent_version(data))

  def test_str_input(self):
    self.assertEqual(3, agent_version.parse_agent_version(fake_dex(3).decode('latin-1')))


class ReadAgentVersionTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)

  def write(self, name, data):
    path = os.path.join(self.tmp.name, name)
    with open(path, 'wb') as fp:
      fp.write(data)
    return path

  def test_raw_dex_file(self):
    self.assertEqual(3, agent_version.read_agent_version(self.write('system_server.dex', fake_dex(3))))

  def test_apk_shape(self):
    # --agent-dex-from-apk 的逃生口会把 APK 原样当 dex 用：classes*.dex 是 deflate 的，
    # 必须按条目解压后再扫，否则版本会被判成"未知"（退回旧判据）。
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
      archive.writestr('classes.dex', fake_dex(4))
      archive.writestr('resources.arsc', b'\x00' * 16)
    path = self.write('system_agent.apk', buffer.getvalue())
    self.assertEqual(4, agent_version.read_agent_version(path))

  def test_apk_without_dex(self):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
      archive.writestr('AndroidManifest.xml', b'\x00' * 8)
    path = self.write('broken.apk', buffer.getvalue())
    self.assertIsNone(agent_version.read_agent_version(path))

  def test_missing_file(self):
    self.assertIsNone(agent_version.read_agent_version(os.path.join(self.tmp.name, 'nope.dex')))

  def test_dex_without_tag(self):
    self.assertIsNone(agent_version.read_agent_version(self.write('old.dex', b'dex\n035\x00')))


class DecideRestartTest(unittest.TestCase):

  def decide(self, **kwargs):
    params = dict(has_agent=True, running=None, deployed=None, file_updated=False,
      mapping_stale=False, running_has_version_rpc=True,
      policy=agent_version.RESTART_POLICY_VERSION)
    params.update(kwargs)
    return agent_version.decide_system_server_restart(**params)

  def test_no_agent_never_restarts(self):
    self.assertFalse(self.decide(has_agent=False, running=1, deployed=3, file_updated=True)[0])

  def test_running_older_than_deployed_restarts(self):
    restart, reason = self.decide(running=2, deployed=3)
    self.assertTrue(restart)
    self.assertIn('v2 < deployed v3', reason)

  def test_equal_version_does_not_restart_even_if_file_changed(self):
    # 这就是本次优化的核心场景：改了注释/日志、字节变了、版本号没 bump。
    self.assertFalse(self.decide(running=3, deployed=3, file_updated=True)[0])
    self.assertFalse(self.decide(running=3, deployed=3, mapping_stale=True)[0])

  def test_running_newer_does_not_downgrade(self):
    restart, reason = self.decide(running=4, deployed=3, file_updated=True)
    self.assertFalse(restart)
    self.assertIn('not downgrading', reason)

  def test_unknown_running_with_file_update_restarts(self):
    self.assertTrue(self.decide(running=None, deployed=3, file_updated=True)[0])

  def test_unknown_running_with_stale_mapping_restarts(self):
    self.assertTrue(self.decide(running=None, deployed=3, mapping_stale=True)[0])

  def test_unknown_running_nothing_changed_does_not_restart(self):
    self.assertFalse(self.decide(running=None, deployed=3)[0])

  def test_unknown_running_without_version_rpc_restarts(self):
    # 老 agent（版本门控之前的构建）连 get_version 都没有：运行中的 agent 确定比任何
    # 带版本的部署都旧，可以重启；这与探针超时/agent 忙（下面那条）不同。
    restart, reason = self.decide(running=None, deployed=3, running_has_version_rpc=False)
    self.assertTrue(restart)
    self.assertIn('get_version', reason)

  def test_probe_failure_does_not_restart(self):
    # agent 忙/RPC 超时只是探针失败：运行版本未知，但没有任何证据说明它旧，不能重启。
    self.assertFalse(self.decide(running=None, deployed=3)[0])

  def test_unknown_deployed_falls_back_to_old_predicate(self):
    self.assertTrue(self.decide(running=3, deployed=None, file_updated=True)[0])
    self.assertTrue(self.decide(running=3, deployed=None, mapping_stale=True)[0])
    self.assertFalse(self.decide(running=3, deployed=None)[0])

  def test_policy_always_restores_old_behaviour(self):
    self.assertTrue(self.decide(running=3, deployed=3, file_updated=True,
      policy=agent_version.RESTART_POLICY_ALWAYS)[0])
    self.assertTrue(self.decide(running=3, deployed=3, mapping_stale=True,
      policy=agent_version.RESTART_POLICY_ALWAYS)[0])
    self.assertFalse(self.decide(running=3, deployed=3,
      policy=agent_version.RESTART_POLICY_ALWAYS)[0])


class RestartPolicyTest(unittest.TestCase):

  def test_default(self):
    self.assertEqual(agent_version.RESTART_POLICY_VERSION, agent_version.restart_policy_from_env({}))

  def test_always(self):
    self.assertEqual(agent_version.RESTART_POLICY_ALWAYS, agent_version.restart_policy_from_env(
      {agent_version.RESTART_POLICY_ENV: ' ALWAYS '}))

  def test_invalid_falls_back(self):
    self.assertEqual(agent_version.RESTART_POLICY_VERSION, agent_version.restart_policy_from_env(
      {agent_version.RESTART_POLICY_ENV: 'sometimes'}))


if __name__ == '__main__':
  unittest.main()
