import atexit
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

from albatross import device
from albatross.albatross_client import DexLoadResult, InjectResult, RunTimeISA, SetResult
from albatross.exceptions import AttachFailed
from albatross.injection_namespace import payload_namespace


class FakeClient:

  def __init__(self, pids=(), inject_result=None, load_result=None, rule_result=SetResult.SET_OK):
    self.pids = list(pids)
    self.inject_result = inject_result
    self.load_result = load_result
    self.rule_result = rule_result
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

  def load_plugin_by_id(self, pid, plugin_id):
    self.calls.append(('load_plugin_by_id', pid, plugin_id))
    return self.load_result

  def get_process_isa(self, pid):
    return RunTimeISA.ISA_ARM64

  def process_uid(self, pid):
    return 10086

  def add_plugin_rule(self, plugin_id, uid, pkg):
    self.calls.append(('add_plugin_rule', plugin_id, uid))
    return self.rule_result

  def set_app_info(self, uid, info):
    self.calls.append(('set_app_info', uid, info))


def make_device(pids=(), inject_result=None, load_result=None, rule_result=SetResult.SET_OK, uid=10086):
  dev = device.AlbatrossDevice.__new__(device.AlbatrossDevice)
  client = FakeClient(pids, inject_result, load_result, rule_result)
  dev.__dict__['client'] = client
  dev.__dict__['agent_dex'] = '/data/local/tmp/app_agent.dex'
  dev.__dict__['init_plugin_env'] = True
  dev.get_package_uid = lambda pkg: uid
  dev.push_file = lambda *args, **kwargs: True
  # fake device 没有 adb/shell，file_type 是 cached_property，求值会去 shell('getenforce')
  dev.__dict__['file_type'] = None
  dev.stop_app = lambda pkg: None
  dev.start_app = lambda pkg: None
  dev.get_package_version_code = lambda pkg: 1
  # attach() 现在按命名空间计划取 agent dex。fake device 没有 device_id/adb：
  # current_agent_namespace()/agent_dex_for() 会去读设备配置（serial/device_config）
  # 和 resource 载荷，直接钉成"载荷自带的命名空间 + 已推好的 agent dex 路径"——这样
  # 计划不会走 dex 重写分支（target == source），用例保持封闭、不碰用户配置目录。
  dev.current_agent_namespace = lambda: payload_namespace()
  dev.agent_dex_for = lambda namespace=None: dev.__dict__['agent_dex']
  return dev, client


# attach() 会先探测 plugin_dex 的命名空间（按次注入要决定是否重写）。指向本文件
# 会让探测报 "not a raw dex or a zip archive" 而拒绝注入，所以给一个能解析、但
# 探测不出命名空间的最小 dex——探测为 None 时插件原样使用，正是这些用例要的路径。
_FAKE_DEX_DIR = tempfile.mkdtemp(prefix='albatross-attach-diag-')
atexit.register(shutil.rmtree, _FAKE_DEX_DIR, True)
PLUGIN_DEX = os.path.join(_FAKE_DEX_DIR, 'plugin.dex')
with open(PLUGIN_DEX, 'wb') as _dex_fp:
  _dex_fp.write(b'dex\n035\x00Ldemo/TinyPlugin;\x00' + b'\x00' * 16)


class AttachDiagnosticsTest(unittest.TestCase):

  def test_no_running_process_is_reported(self):
    dev, _ = make_device(pids=[], uid=10086)
    with self.assertLogs('albatross', level='ERROR') as logs:
      self.assertEqual([], dev.attach('com.foo', PLUGIN_DEX, 'a.b.C'))
    output = '\n'.join(logs.output)
    self.assertIn('attach com.foo: 全部失败', output)
    self.assertIn('uid=10086 没有运行中的 java 进程', output)

    with self.assertRaises(AttachFailed) as ctx:
      dev.attach('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True)
    self.assertEqual('process', ctx.exception.failures[0]['stage'])
    self.assertIn('start_app', ctx.exception.failures[0]['hint'])

  def test_unknown_package_is_distinguished_from_not_running(self):
    dev, _ = make_device(pids=[], uid=None)
    with self.assertRaises(AttachFailed) as ctx:
      dev.attach('com.not.installed', PLUGIN_DEX, 'a.b.C', raise_on_fail=True)
    self.assertIn('包未安装或 uid 解析失败', ctx.exception.failures[0]['detail'])
    self.assertIn('get_package_uid', ctx.exception.failures[0]['hint'])

  def test_inject_result_code_is_reported(self):
    dev, _ = make_device(pids=[42], inject_result=InjectResult.INJECT_PROCESS_SLEEPING)
    with self.assertLogs('albatross', level='ERROR') as logs:
      self.assertEqual([], dev.attach('com.foo', PLUGIN_DEX, 'a.b.C'))
    output = '\n'.join(logs.output)
    self.assertIn('INJECT_PROCESS_SLEEPING(-6)', output)
    self.assertIn('sleeping/frozen', output)

    with self.assertRaises(AttachFailed) as ctx:
      dev.attach('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True)
    failure = ctx.exception.failures[0]
    self.assertEqual(('inject_albatross', 42), (failure['stage'], failure['pid']))
    self.assertEqual('INJECT_PROCESS_SLEEPING(-6)', failure['result'])

  def test_load_plugin_result_code_is_reported(self):
    dev, _ = make_device(pids=[42], inject_result=InjectResult.SUCCESS,
      load_result=DexLoadResult.DEX_CLASS_NO_FIND)
    with self.assertRaises(AttachFailed) as ctx:
      dev.attach('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True)
    failure = ctx.exception.failures[0]
    self.assertEqual(('load_plugin', 42), (failure['stage'], failure['pid']))
    self.assertEqual('DEX_CLASS_NO_FIND(5)', failure['result'])
    self.assertEqual('a.b.C', failure['detail'])
    self.assertIn('plugin_class', failure['hint'])

  def test_success_returns_pid_without_errors(self):
    dev, _ = make_device(pids=[42], inject_result=InjectResult.SUCCESS,
      load_result=DexLoadResult.DEX_LOAD_SUCCESS)
    with self.assertNoLogs('albatross', level='WARNING'):
      self.assertEqual([42], dev.attach('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True))

  def test_partial_failure_warns_and_keeps_successes(self):
    dev, client = make_device(pids=[42, 43], inject_result=InjectResult.SUCCESS,
      load_result=DexLoadResult.DEX_LOAD_SUCCESS)
    original = client.inject_albatross

    def inject(pid, flags, temp_dir):
      if pid == 43:
        return InjectResult.PROCESS_DEAD
      return original(pid, flags, temp_dir)

    client.inject_albatross = inject
    with self.assertLogs('albatross', level='WARNING') as logs:
      self.assertEqual([42], dev.attach('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True))
    output = '\n'.join(logs.output)
    self.assertIn('部分失败(成功 1 项)', output)
    self.assertIn('PROCESS_DEAD(-4)', output)

  def test_attach_with_plugin_ids_reports_plugin_id(self):
    dev, _ = make_device(pids=[42], inject_result=InjectResult.SUCCESS,
      load_result=DexLoadResult.DEX_INIT_FAIL)
    plugin = SimpleNamespace(plugin_id=7, plugin_class='a.b.C')
    with self.assertRaises(AttachFailed) as ctx:
      dev.attach_with_plugin_ids('com.foo', [plugin], raise_on_fail=True)
    failure = ctx.exception.failures[0]
    self.assertEqual('load_plugin_by_id', failure['stage'])
    self.assertEqual('DEX_INIT_FAIL(6)', failure['result'])
    self.assertIn('id=7', failure['detail'])

  def test_attach_with_plugin_ids_empty_plugin_list_is_reported(self):
    dev, _ = make_device(pids=[42], inject_result=InjectResult.SUCCESS)
    with self.assertRaises(AttachFailed) as ctx:
      dev.attach_with_plugin_ids('com.foo', [], raise_on_fail=True)
    self.assertEqual('args', ctx.exception.failures[0]['stage'])

  def test_launch_fast_rule_failure_returns_false(self):
    dev, _ = make_device(rule_result=SetResult.NOT_EXISTS)
    dev.register_plugin = lambda *args, **kwargs: SimpleNamespace(plugin_id=7, plugin_class='a.b.C')
    with self.assertLogs('albatross', level='ERROR') as logs:
      self.assertFalse(dev.launch_fast('com.foo', PLUGIN_DEX, 'a.b.C'))
    self.assertIn('NOT_EXISTS(2)', '\n'.join(logs.output))

    with self.assertRaises(AttachFailed) as ctx:
      dev.launch_fast('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True)
    self.assertEqual('add_plugin_rule', ctx.exception.failures[0]['stage'])

  def test_launch_fast_keeps_working_on_success(self):
    dev, client = make_device(rule_result=SetResult.SET_OK)
    dev.register_plugin = lambda *args, **kwargs: SimpleNamespace(plugin_id=7, plugin_class='a.b.C')
    self.assertTrue(dev.launch_fast('com.foo', PLUGIN_DEX, 'a.b.C', raise_on_fail=True))
    self.assertIn(('add_plugin_rule', 7, 10086), client.calls)

  def test_attach_agent_only_skips_plugin_dex(self):
    dev, client = make_device(pids=[42], inject_result=InjectResult.SUCCESS,
      load_result=DexLoadResult.DEX_LOAD_SUCCESS)
    pushed = []
    dev.push_file = lambda *args, **kwargs: pushed.append(args[0]) or True
    self.assertEqual([42], dev.attach('com.foo', None, None, raise_on_fail=True))
    args = client.load_plugin_args[0]
    # (pid, agent_dex, agent_lib, albatross_class, agent_class, register_func, flags,
    #  extra_info, plugin_dex, plugin_lib, plugin_class, plugin_params, plugin_flags)
    self.assertIsNone(args[8])
    self.assertIsNone(args[9])
    self.assertIsNone(args[10])
    self.assertEqual([], pushed)

  def test_attach_agent_only_rejects_class_without_dex(self):
    dev, _ = make_device(pids=[42])
    with self.assertRaises(ValueError):
      dev.attach('com.foo', None, 'a.b.C')

  def test_launch_agent_only_rejects_class_without_dex(self):
    dev, _ = make_device()
    with self.assertRaises(ValueError):
      dev.launch('com.foo', None, 'a.b.C')

  def test_launch_fast_requires_plugin(self):
    dev, _ = make_device()
    with self.assertRaises(ValueError):
      dev.launch_fast('com.foo', None, None)


if __name__ == '__main__':
  unittest.main()
