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

import os
import tempfile
import unittest
from unittest import mock

from albatross import device


MARKER = device.AlbatrossDevice.deploy_rename_marker


def make_transfer_device(root=True, shell_writable=False, mv_ok=True, root_ok=True,
                         shell_error=''):
  """mock 设备：shell/root_shell 都按命令行返回可判定的退出码。

  shell_writable 控制 `test -w <dir>`；mv_ok 控制同目录 mv；root_ok 控制 root
  cp+rename 命令是否打印成功标记；shell_error 是 `test -w` 失败时输出（用来模拟
  adb 通道错误，此时答案是"未知"而不是"不可写"）。push 结果默认成功，需要失败
  序列时由测试覆盖 `dev.adb_cmd`。
  """
  dev = device.AlbatrossDevice.__new__(device.AlbatrossDevice)
  dev.__dict__['is_root'] = root
  dev.shell_user = 'shell'
  dev.adb_cmd = mock.Mock(return_value=(0, b'pushed'))

  def shell_impl(cmd, timeout=None, su_cmd=False, return_code=False):
    if cmd.startswith('test -w '):
      return (0, '') if shell_writable else (1, shell_error)
    if cmd.startswith('test -d '):
      return (1, '')
    if cmd.startswith('mv -f '):
      return (0, '') if mv_ok else (1, '')
    return (0, '')

  def root_impl(cmd, timeout=None, **kwargs):
    if 'echo ' + MARKER in cmd:
      return MARKER if root_ok else ''
    return ''

  dev.shell = mock.Mock(side_effect=shell_impl)
  dev.root_shell = mock.Mock(side_effect=root_impl)
  dev.delete_file = mock.Mock(return_value=True)
  dev.check_deploy_downgrade = mock.Mock(return_value=True)
  return dev


def pushed_targets(dev):
  return [call[0][2] for call in dev.adb_cmd.call_args_list if call[0][0] == 'push']


def root_commands(dev):
  return [call[0][0] for call in dev.root_shell.call_args_list]


def shell_commands(dev):
  return [call[0][0] for call in dev.shell.call_args_list]


class GetFileMd5Test(unittest.TestCase):

  def test_garbage_output_returns_none(self):
    dev = make_transfer_device()
    dev.shell = mock.Mock(return_value='md5sum: not found')
    self.assertIsNone(dev.get_file_md5('/data/x'))

  def test_normal_md5(self):
    dev = make_transfer_device()
    dev.shell = mock.Mock(return_value='d41d8cd98f00b204e9800998ecf8427e  /data/x\n')
    self.assertEqual('d41d8cd98f00b204e9800998ecf8427e', dev.get_file_md5('/data/x'))

  def test_md5_uses_fixed_timeout(self):
    # md5sum 是 CPU 绑定（实测 200~470 MB/s，2GB 也就 5~10s），不按体积估；
    # 固定 120s 避免落到 shell 默认 20s 把大文件校验杀成 None（静默跳过校验）
    dev = make_transfer_device()
    dev.shell = mock.Mock(return_value='d41d8cd98f00b204e9800998ecf8427e  /data/x\n')
    dev.get_file_md5('/data/x')
    self.assertEqual(device._MD5_TIMEOUT, dev.shell.call_args.kwargs['timeout'])


class PushFileVerifyTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.local = os.path.join(self.tmp.name, 'src.bin')
    with open(self.local, 'wb') as fp:
      fp.write(b'payload')
    self.local_md5 = device.file_md5(self.local)
    self.dst = '/data/local/tmp/src.bin'

  def test_push_default_timeout_scales_with_size(self):
    # timeout=None（默认）按体积估 adb push 超时：固定 120s 对机队的大包不够用
    dev = make_transfer_device()
    dev.__dict__['usb_mode'] = True
    big = os.path.join(self.tmp.name, 'big.bin')
    with open(big, 'wb') as fp:
      fp.truncate(4 * device._MIB)
    big_md5 = device.file_md5(big)
    # 推送前设备上是旧内容；暂存落点与最终落点都一致
    dev.get_file_md5 = mock.Mock(side_effect=['0' * 32, big_md5, big_md5])
    self.assertTrue(dev.push_file(big, '/data/local/tmp/big.bin'))
    timeout = dev.adb_cmd.call_args.kwargs['timeout']
    self.assertEqual(device._transfer_timeout(4 * device._MIB, device._PUSH_RATE_USB_MIB_S), timeout)
    self.assertGreater(timeout, device._INSTALL_TIMEOUT_FIXED)

  def test_push_explicit_timeout_is_honored(self):
    dev = make_transfer_device()
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertTrue(dev.push_file(self.local, self.dst, timeout=7))
    self.assertEqual(7, dev.adb_cmd.call_args.kwargs['timeout'])

  def test_push_shell_writable_uses_same_dir_temp_then_rename(self):
    dev = make_transfer_device(root=False, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.UPDATED, dev.push_file_ex(self.local, self.dst))
    targets = pushed_targets(dev)
    self.assertEqual(1, len(targets))
    tmp = targets[0]
    self.assertTrue(tmp.startswith(self.dst + '.tmp.'), tmp)
    self.assertNotEqual(self.dst, tmp)
    # 主路径绝不能再直接 adb push 到目标路径（O_TRUNC 会截断映射中的 so）
    self.assertNotIn(self.dst, targets)
    mv_cmds = [cmd for cmd in shell_commands(dev) if cmd.startswith('mv -f ')]
    self.assertEqual(1, len(mv_cmds))
    self.assertIn(tmp, mv_cmds[0])
    self.assertIn(self.dst, mv_cmds[0])
    dev.root_shell.assert_not_called()

  def test_push_shell_temp_mismatch_cleans_and_uses_root(self):
    dev = make_transfer_device(root=True, shell_writable=True)
    # 临时落点内容不完整 → 清理 → root 暂存落点一致 → 最终落点一致
    dev.get_file_md5 = mock.Mock(side_effect=['1' * 32, self.local_md5, self.local_md5])
    self.assertEqual(device.PushStatus.UPDATED, dev.push_file_ex(self.local, self.dst))
    targets = pushed_targets(dev)
    self.assertEqual(2, len(targets))
    tmp, staging = targets
    self.assertTrue(tmp.startswith(self.dst + '.tmp.'), tmp)
    self.assertTrue(staging.startswith('/data/local/tmp/' + self.local_md5), staging)
    self.assertIn('rm -f ' + tmp, shell_commands(dev))
    root_cmd = [cmd for cmd in root_commands(dev) if 'cp -f -p ' + staging in cmd][0]
    self.assertIn('cp -f -p ' + staging + ' ' + self.dst + '.tmp.$$', root_cmd)
    self.assertIn('mv -f ' + self.dst + '.tmp.$$ ' + self.dst, root_cmd)
    # 不允许跨文件系统的最终 mv（会退化成 O_TRUNC copy）
    self.assertNotIn('mv -f ' + staging + ' ' + self.dst, root_cmd)

  def test_push_shell_push_failure_cleans_and_uses_root(self):
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.adb_cmd = mock.Mock(side_effect=[(1, b'failed to copy: Permission denied'),
                                         (0, b'pushed')])
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.UPDATED, dev.push_file_ex(self.local, self.dst))
    tmp, staging = pushed_targets(dev)
    self.assertTrue(tmp.startswith(self.dst + '.tmp.'), tmp)
    self.assertIn('rm -f ' + tmp, shell_commands(dev))
    self.assertTrue(any('cp -f -p ' + staging in cmd for cmd in root_commands(dev)))

  def test_push_shell_mv_failure_cleans_and_uses_root(self):
    dev = make_transfer_device(root=True, shell_writable=True, mv_ok=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.UPDATED, dev.push_file_ex(self.local, self.dst))
    tmp, staging = pushed_targets(dev)
    # shell mv 失败后会先切 root rename；root rename 也失败时应走 root_shell 清理 tmp
    self.assertIn('rm -f ' + tmp, root_commands(dev))
    self.assertNotIn('rm -f ' + tmp, shell_commands(dev))
    self.assertTrue(any('cp -f -p ' + staging in cmd for cmd in root_commands(dev)))

  def test_push_root_only_uses_staging_then_same_dir_rename(self):
    dev = make_transfer_device(root=True, shell_writable=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    status = dev.push_file_ex(self.local, self.dst, mode='644',
                              file_type='system_lib_file', owner='root')
    self.assertEqual(device.PushStatus.UPDATED, status)
    targets = pushed_targets(dev)
    self.assertEqual(1, len(targets))
    staging = targets[0]
    self.assertTrue(staging.startswith('/data/local/tmp/' + self.local_md5), staging)
    cmd = [c for c in root_commands(dev) if 'cp -f -p ' + staging in c][0]
    tmp_expr = self.dst + '.tmp.$$'
    self.assertIn('cp -f -p ' + staging + ' ' + tmp_expr, cmd)
    # 临时名由目标 shell 展开：$$ 不能落在引号里变成字面量
    self.assertIn('.tmp.$$', cmd)
    self.assertNotIn("'" + self.dst + ".tmp.$$'", cmd)
    # chmod/chcon/chown 作用于临时文件，且在 rename 之前
    for prefix in ('chmod 644 ', 'chcon u:object_r:system_lib_file:s0 ', 'chown root:root '):
      self.assertIn(prefix + tmp_expr, cmd)
      self.assertLess(cmd.index(prefix + tmp_expr), cmd.index('mv -f ' + tmp_expr))
    self.assertIn('mv -f ' + tmp_expr + ' ' + self.dst, cmd)
    self.assertNotIn('mv -f ' + staging + ' ' + self.dst, cmd)
    self.assertIn(MARKER, cmd)
    self.assertIn('|| { rm -f ' + tmp_expr + '; exit 1; }', cmd)

  def test_push_root_staging_mismatch_fails_without_replace(self):
    dev = make_transfer_device(root=True, shell_writable=False)
    dev.get_file_md5 = mock.Mock(return_value='1' * 32)
    self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    self.assertEqual(1, len(pushed_targets(dev)))
    # 只清理暂存文件，不执行任何 cp/mv 替换
    self.assertFalse(any('cp -f -p ' in cmd or 'mv -f ' in cmd for cmd in root_commands(dev)))

  def test_push_root_marker_missing_fails(self):
    dev = make_transfer_device(root=True, shell_writable=False, root_ok=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    cmd = [c for c in root_commands(dev) if 'cp -f -p ' in c][0]
    self.assertIn('|| { rm -f ' + self.dst + '.tmp.$$; exit 1; }', cmd)

  def test_push_no_write_no_root_fails_without_pushing(self):
    dev = make_transfer_device(root=False, shell_writable=False)
    self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    dev.adb_cmd.assert_not_called()
    # 只做了可写性探测，没有 mv / rm 目标
    self.assertEqual(['test -w /data/local/tmp'], shell_commands(dev))

  def test_push_unverifiable_temp_fails_closed(self):
    # 临时文件读不到 md5 就不能替换目标：宁可失败，也不把未校验内容 rename 到位
    dev = make_transfer_device(root=False, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=None)
    self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    tmp = pushed_targets(dev)[0]
    self.assertTrue(tmp.startswith(self.dst + '.tmp.'), tmp)
    self.assertIn('rm -f ' + tmp, shell_commands(dev))
    self.assertNotIn(self.dst, pushed_targets(dev))

  def test_push_skipped_when_device_matches(self):
    dev = make_transfer_device(root=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.UNCHANGED, dev.push_file_ex(self.local, self.dst, check=True))
    dev.adb_cmd.assert_not_called()

  def test_push_unchanged_still_applies_mode(self):
    dev = make_transfer_device(root=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.UNCHANGED,
                     dev.push_file_ex(self.local, self.dst, check=True, mode='444'))
    dev.root_shell.assert_called_once_with('chmod 444 ' + self.dst)

  def test_push_dst_trailing_slash_resolved(self):
    dev = make_transfer_device(root=False, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertTrue(dev.push_file(self.local, '/data/local/tmp/', mode='444'))
    tmp = pushed_targets(dev)[0]
    self.assertTrue(tmp.startswith('/data/local/tmp/src.bin.tmp.'), tmp)
    # chmod 在 rename 之前作用于补全后的同目录临时文件路径,消除 mv→chmod 权限窗口
    dev.root_shell.assert_called_once_with('chmod 444 ' + tmp)
    mv_cmd = [cmd for cmd in shell_commands(dev) if cmd.startswith('mv -f ')][0]
    self.assertTrue(mv_cmd.endswith(' /data/local/tmp/src.bin'), mv_cmd)

  def test_push_quotes_dst_with_spaces(self):
    dev = make_transfer_device(root=False, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertTrue(dev.push_file(self.local, '/data/local/tmp/a b.so', mode='444'))
    tmp = pushed_targets(dev)[0]
    commands = root_commands(dev)
    self.assertTrue(any(f"chmod 444 '{tmp}'" == cmd for cmd in commands), commands)
    mv_cmd = [cmd for cmd in shell_commands(dev) if cmd.startswith('mv -f ')][0]
    self.assertIn("'/data/local/tmp/a b.so.tmp.", mv_cmd)


class DeployUnreachableTest(unittest.TestCase):
  """adb 通道错误要和"目录不可写/没有 root"分开（2026-11-30 BeijingO RMX3366 现场：
  WiFi 断 3 秒，三条 no-op 部署被报成"目标目录既不可写也无法 root"，平台据此把
  设备停用 3 分钟）。设备暂时不可达 → DeviceOffline（可重试），不是 FAILED。"""

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.local = os.path.join(self.tmp.name, 'src.bin')
    with open(self.local, 'wb') as fp:
      fp.write(b'payload')
    self.local_md5 = device.file_md5(self.local)
    self.dst = '/data/local/tmp/src.bin'

  def test_transport_error_classification(self):
    cls = device.AlbatrossDevice
    self.assertTrue(cls._is_transport_error(1, b'adb: error: closed'))
    self.assertTrue(cls._is_transport_error(1, b"adb: error: device 'x' not found"))
    self.assertTrue(cls._is_transport_error(1, b'error: device offline'))
    self.assertTrue(cls._is_transport_error(1, b'adb: error: failed to get feature set: closed'))
    self.assertTrue(cls._is_transport_error(1, b'error: no devices/emulators found'))
    self.assertTrue(cls._is_transport_error(device.OUT_TIME_CODE, b''))
    self.assertTrue(cls._is_transport_error(device.FAULT_CODE, b''))
    # 老版 platform-tools（28.x）的措辞：push/sync 中途断链
    self.assertTrue(cls._is_transport_error(
      1, b"adb: error: failed to copy 'a' to 'b': couldn't read from device"))
    self.assertTrue(cls._is_transport_error(
      1, b"adb: error: failed to copy 'a' to 'b': no response: timeout"))
    self.assertTrue(cls._is_transport_error(
      1, b"adb: error: failed to copy 'a' to 'b': received premature success"))
    self.assertTrue(cls._is_transport_error(1, b'error: device still connecting'))
    # 设备上的真实答案不是通道错误
    self.assertFalse(cls._is_transport_error(1, b''))
    self.assertFalse(cls._is_transport_error(1, b'adb: error: failed to copy: Permission denied'))
    self.assertFalse(cls._is_transport_error(
      1, b"adb: error: failed to copy 'a' to 'b': remote No space left on device"))
    self.assertFalse(cls._is_transport_error(
      1, b'rm: /data/local/file_test: No such file or directory'))

  def test_failure_detail_extracts_reason_not_paths(self):
    cls = device.AlbatrossDevice
    # 老 adb 的整句是 "failed to copy '<src>' to '<dst>': <reason>"：日志要的是
    # reason，不是两段长路径（否则一截断就只剩 "couldn't read fr…"）
    self.assertEqual(
      "couldn't read from device",
      cls._failure_detail(1, b"adb: error: failed to copy 'res/a.so' to "
                             b"'/data/local/tmp/5bef.1.2': couldn't read from device"))
    self.assertEqual('Permission denied', cls._failure_detail(
      1, "mv: bad '/data/local/tmp/x.tmp.1': Permission denied"))
    self.assertEqual('remote Permission denied', cls._failure_detail(
      1, "adb: error: failed to copy 'res/a.so' to '/data/x': remote Permission denied"))
    self.assertEqual('exit 1', cls._failure_detail(1, b''))

  def test_push_old_adb_sync_error_reports_unreachable(self):
    # Beijing2 现场（adb 28）：push 中途断链 -> "couldn't read from device"；
    # 以前既不在传输特征里、又被 160 字截断，日志只剩 "couldn't read fr…"
    dev = make_transfer_device(root=True, shell_writable=False)
    dev.adb_cmd = mock.Mock(return_value=(
      1, b"adb: error: failed to copy 'res/a.so' to "
         b"'/data/local/tmp/5bef.1.2': couldn't read from device"))
    with self.assertLogs('albatross', level='ERROR') as logs:
      with self.assertRaises(device.DeviceOffline):
        dev.push_file_ex(self.local, self.dst)
    text = '\n'.join(logs.output)
    self.assertIn('设备暂时不可达', text)
    self.assertIn("couldn't read from device", text)
    self.assertNotIn('既不可写也无法 root', text)

  def test_shell_dir_writable_is_tristate(self):
    dev = make_transfer_device()
    dev.shell = mock.Mock(return_value=(0, ''))
    self.assertIs(True, dev._shell_dir_writable(self.dst))
    dev.shell = mock.Mock(return_value=(1, ''))
    self.assertIs(False, dev._shell_dir_writable(self.dst))
    # 通道错误/超时/异常：答案不可信，既不是可写也不是不可写
    dev.shell = mock.Mock(return_value=(1, 'adb: error: closed'))
    self.assertIsNone(dev._shell_dir_writable(self.dst))
    dev.shell = mock.Mock(side_effect=device.DeviceOffline('x'))
    self.assertIsNone(dev._shell_dir_writable(self.dst))
    dev.shell = mock.Mock(return_value=(device.OUT_TIME_CODE, ''))
    self.assertIsNone(dev._shell_dir_writable(self.dst))

  def test_push_unreachable_raises_device_offline(self):
    # test -w 探测就没有答案（通道断），root 路径的暂存 push 也失败 → 按"暂时
    # 不可达"报，而不是"目录不可写/没有 root"
    dev = make_transfer_device(root=True, shell_writable=False,
                               shell_error='adb: error: closed')
    dev.adb_cmd = mock.Mock(
      return_value=(1, b'adb: error: failed to get feature set: closed'))
    with self.assertLogs('albatross', level='ERROR') as logs:
      with self.assertRaises(device.DeviceOffline):
        dev.push_file_ex(self.local, self.dst)
    text = '\n'.join(logs.output)
    self.assertIn('设备暂时不可达', text)
    self.assertIn('failed to get feature set: closed', text)
    self.assertNotIn('既不可写也无法 root', text)
    # 任何路径都不能直推目标，也不能做替换
    self.assertNotIn(self.dst, pushed_targets(dev))
    self.assertFalse(any('mv -f ' in cmd for cmd in root_commands(dev)))

  def test_push_root_rename_transport_error_raises(self):
    # 暂存 push 成功，root cp+rename 阶段通道断了 → 同样按不可达处理
    dev = make_transfer_device(root=True, shell_writable=False)
    dev.device_file_md5_matches = mock.Mock(return_value=True)
    dev.root_shell = mock.Mock(return_value='adb: error: closed')
    with self.assertLogs('albatross', level='ERROR') as logs:
      with self.assertRaises(device.DeviceOffline):
        dev.push_file_ex(self.local, self.dst)
    text = '\n'.join(logs.output)
    self.assertIn('设备暂时不可达', text)
    self.assertIn('adb: error: closed', text)

  def test_push_permission_failure_still_returns_failed(self):
    # 通道正常、只是没权限：保持 FAILED + 原提示，不抛 DeviceOffline
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.adb_cmd = mock.Mock(
      return_value=(1, b'adb: error: failed to copy: Permission denied'))
    with self.assertLogs('albatross', level='ERROR') as logs:
      self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    text = '\n'.join(logs.output)
    self.assertIn('既不可写也无法 root', text)
    self.assertIn('Permission denied', text)
    self.assertNotIn('暂时不可达', text)

  def test_push_is_root_probe_offline_reports_unreachable(self):
    # is_root 还没缓存时，探测本身要过 adb shell；通道断了它会先抛 DeviceOffline。
    # 这条路径也要按"设备暂时不可达"归并（带日志），而不是把裸异常丢给上层。
    dev = make_transfer_device(root=True, shell_writable=False)
    del dev.__dict__['is_root']
    dev.check_is_root = mock.Mock(side_effect=device.DeviceOffline('x'))
    with self.assertLogs('albatross', level='ERROR') as logs:
      with self.assertRaises(device.DeviceOffline):
        dev.push_file_ex(self.local, self.dst)
    text = '\n'.join(logs.output)
    self.assertIn('设备暂时不可达', text)
    self.assertIn('adb 通道错误', text)

  def test_push_shell_rename_denied_retries_as_root(self):
    # 目标被 chcon 成自定义 SELinux 类型后，shell 的同目录 rename 会被拒
    # （`mv: bad ...: Permission denied`）；临时文件已经推好并校验，直接让 root
    # 原地 rename，不重推、也不落"既不可写也无法 root"。
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)

    def shell_impl(cmd, timeout=None, su_cmd=False, return_code=False):
      if cmd.startswith('test -w '):
        return (0, '')
      if cmd.startswith('mv -f '):
        return (1, "mv: bad 'x': Permission denied")
      return (0, '')

    def root_impl(cmd, timeout=None, **kwargs):
      if 'echo ' + MARKER in cmd:
        return MARKER
      if cmd.startswith('mv -f '):
        return 'ok'
      return ''

    dev.shell = mock.Mock(side_effect=shell_impl)
    dev.root_shell = mock.Mock(side_effect=root_impl)
    with self.assertLogs('albatross', level='INFO') as logs:
      self.assertEqual(device.PushStatus.UPDATED, dev.push_file_ex(self.local, self.dst))
    targets = pushed_targets(dev)
    self.assertEqual(1, len(targets), targets)
    self.assertTrue(targets[0].startswith(self.dst + '.tmp.'), targets)
    root_mv = [c for c in root_commands(dev) if c.startswith('mv -f ')]
    self.assertEqual(1, len(root_mv), root_mv)
    self.assertIn(targets[0], root_mv[0])
    self.assertIn(self.dst, root_mv[0])
    self.assertIn('改用 root rename', '\n'.join(logs.output))

  def test_push_shell_rename_denied_preserves_attrs_as_root_before_mv(self):
    # shell 侧 preserve（如旧目标属 root:root）和 mv 都失败时，root 回退须在 mv 之前
    # 同一条命令内完成 preserve + extras + mv（P1-20）
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)

    def shell_impl(cmd, timeout=None, su_cmd=False, return_code=False):
      if cmd.startswith('test -w '):
        return (0, '')
      if 'stat -c' in cmd:
        return (1, 'chown: Permission denied')
      if cmd.startswith('mv -f '):
        return (1, "mv: bad 'x': Permission denied")
      return (0, '')

    def root_impl(cmd, timeout=None, return_code=False, **kwargs):
      return (0, '') if return_code else 'ok'

    dev.shell = mock.Mock(side_effect=shell_impl)
    dev.root_shell = mock.Mock(side_effect=root_impl)
    self.assertEqual(device.PushStatus.UPDATED,
                     dev.push_file_ex(self.local, self.dst, file_type='u:object_r:app_data_file:s0'))
    root_mv = [c for c in root_commands(dev) if 'mv -f ' in c]
    self.assertEqual(1, len(root_mv), root_mv)
    self.assertIn('stat -c', root_mv[0])
    self.assertIn('chcon ', root_mv[0])
    self.assertLess(root_mv[0].index('stat -c'), root_mv[0].index('mv -f '))
    self.assertLess(root_mv[0].index('chcon '), root_mv[0].index('mv -f '))

  def test_push_staging_md5_transport_error_raises_device_offline(self):
    # staging md5sum 期间 adb 断连必须识别为 unreachable=True 抛 DeviceOffline（P1-20）
    dev = make_transfer_device(root=False, shell_writable=True)

    def shell_impl(cmd, timeout=None, su_cmd=False, return_code=False):
      if cmd.startswith('test -w '):
        return (0, '')
      if cmd.startswith('md5sum '):
        dev.ret_code = 1
        return 'adb: error: closed'
      return (0, '') if return_code else ''

    dev.shell = mock.Mock(side_effect=shell_impl)
    with self.assertRaises(device.DeviceOffline):
      dev.push_file_ex(self.local, self.dst)

  def test_su_shell_single_quote_posix_escape_and_no_retry_mutation(self):
    # su_cmd=True 且 cmd 含单引号+$var 时，必须走单引号 POSIX 转义且重试不二次转义（P1-20）
    dev = make_transfer_device()
    dev.shellcmd_list = ['adb', '-s', 'ser1', 'shell']
    dev.su_file = 'su'
    dev.device_id = 'ser1'
    dev.adb_device_id = 'ser1'
    dev.shell = device.AlbatrossDevice.shell.__get__(dev)
    seen = []

    def fake_run_shell(command, timeout=None, shell=False):
      seen.append(command[-1])
      if len(seen) == 1:
        return (1, b"device 'ser1' not found")
      return (0, b'ok')

    raw = "m=$(stat -c %a '/data/a'); echo \"$m\""
    with mock.patch.object(device, 'run_shell', side_effect=fake_run_shell):
      out = dev.shell(raw, su_cmd=True)
    self.assertEqual('ok', out)
    self.assertEqual(2, len(seen), seen)
    # 两次重试命令必须完全一致（未原地改写 cmd），且外层是单引号（不提前展开 $m / $(...)）
    self.assertEqual(seen[0], seen[1])
    self.assertTrue(seen[0].startswith("su -c '"), seen[0])
    self.assertIn("'\\''/data/a'\\''", seen[0])
    self.assertIn('echo "$m"', seen[0])

  def test_push_shell_with_extras_and_root_mv_failure_cleans_tmp_as_root(self):
    # root 可用 + file_type 时，单次 root 命令先 chcon/chown 再 mv；若 mv 返回非 0，
    # tmp 可能已被 chcon 成自定义 SELinux 类型，必须走 root_shell 清理而非 shell rm -f。
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)

    def root_impl(cmd, timeout=None, return_code=False, **kwargs):
      if 'mv -f ' in cmd:
        return (1, "mv: bad 'x': Permission denied") if return_code else ''
      return (0, '') if return_code else ''

    dev.root_shell = mock.Mock(side_effect=root_impl)
    status, unreachable, detail = dev._push_atomic_shell_writable(
      self.local, self.dst, self.local_md5, timeout=10, file_type='albatross_file')
    self.assertIsNone(status)
    self.assertFalse(unreachable)
    self.assertIn('Permission denied', detail)
    tmp = pushed_targets(dev)[0]
    cmds = root_commands(dev)
    self.assertTrue(any('chcon u:object_r:albatross_file:s0 ' in c and 'mv -f ' in c for c in cmds), cmds)
    self.assertIn('rm -f ' + tmp, cmds)
    self.assertNotIn('rm -f ' + tmp, shell_commands(dev))

  def test_push_shell_with_extras_without_root_mv_failure_cleans_tmp_as_shell(self):
    # 无 root 且带 file_type 时，mv 失败仍走 shell rm -f 清理 tmp，不调用 root_shell 清理。
    dev = make_transfer_device(root=False, shell_writable=True, mv_ok=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    status, unreachable, detail = dev._push_atomic_shell_writable(
      self.local, self.dst, self.local_md5, timeout=10, file_type='albatross_file')
    self.assertIsNone(status)
    self.assertFalse(unreachable)
    self.assertTrue(detail)
    tmp = pushed_targets(dev)[0]
    self.assertIn('rm -f ' + tmp, shell_commands(dev))
    self.assertNotIn('rm -f ' + tmp, root_commands(dev))

  def test_push_shell_preserve_failed_root_mv_failure_cleans_tmp_as_root(self):
    # shell preserve 失败后切 root preserve + mv，若 root mv 返回非 0，tmp 可能已被 root chown，
    # 必须走 root_shell 清理而非 shell rm -f。
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)

    def shell_impl(cmd, timeout=None, su_cmd=False, return_code=False):
      if 'stat -c' in cmd:
        return (1, 'chown: Operation not permitted')
      return (0, '')

    def root_impl(cmd, timeout=None, return_code=False, **kwargs):
      if 'mv -f ' in cmd:
        return (1, "mv: bad 'x': Read-only file system") if return_code else ''
      return (0, '') if return_code else ''

    dev.shell = mock.Mock(side_effect=shell_impl)
    dev.root_shell = mock.Mock(side_effect=root_impl)
    status, unreachable, detail = dev._push_atomic_shell_writable(
      self.local, self.dst, self.local_md5, timeout=10)
    self.assertIsNone(status)
    self.assertFalse(unreachable)
    self.assertIn('Read-only file system', detail)
    tmp = pushed_targets(dev)[0]
    self.assertIn('rm -f ' + tmp, root_commands(dev))
    self.assertNotIn('rm -f ' + tmp, shell_commands(dev))

  def test_push_agent_dex_skips_downgrade_guard_on_namespace_switch(self):
    # 切换命名空间时 _push_agent_dex 必须传 downgrade_guard=False；同命名空间保持 True（P1-20）
    dev = make_transfer_device()
    dev._push_agent_dex = device.AlbatrossDevice._push_agent_dex.__get__(dev)
    dev._agent_dex_dst = mock.Mock(return_value='/data/local/tmp/agent.dex')
    dev.file_type = None
    dev.create_dex_oat_dir = mock.Mock()
    dev._record_agent_namespace = mock.Mock()
    dev.push_file_ex = mock.Mock(return_value=device.PushStatus.UPDATED)
    fake_plan = mock.Mock(app_agent_dex='/tmp/fake-agent.dex')
    with mock.patch.object(device, 'injection_namespace_plan', return_value=fake_plan):
      dev.current_agent_namespace = mock.Mock(return_value='com.old.ns')
      dev._push_agent_dex('com.new.ns')
      self.assertFalse(dev.push_file_ex.call_args.kwargs['downgrade_guard'])
      dev.push_file_ex.reset_mock()
      dev.current_agent_namespace = mock.Mock(return_value='com.same.ns')
      dev._push_agent_dex('com.same.ns')
      self.assertTrue(dev.push_file_ex.call_args.kwargs['downgrade_guard'])

  def test_push_shell_rename_failure_without_root_still_fails(self):
    # 没有 root 时不能凭空"root rename"：保持清理 + 失败（原有语义）
    dev = make_transfer_device(root=False, shell_writable=True, mv_ok=False)
    dev.get_file_md5 = mock.Mock(return_value=self.local_md5)
    self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    tmp = pushed_targets(dev)[0]
    self.assertIn('rm -f ' + tmp, shell_commands(dev))

  def test_push_no_root_message_reports_reason(self):
    # 真的没 root / 目录不可写时，把两条路径各自的失败原因带上
    dev = make_transfer_device(root=False, shell_writable=False)
    with self.assertLogs('albatross', level='ERROR') as logs:
      self.assertEqual(device.PushStatus.FAILED, dev.push_file_ex(self.local, self.dst))
    self.assertIn('root 不可用', '\n'.join(logs.output))


class PluginAssetPushTest(unittest.TestCase):
  """插件 dex/so 是调用方显式选版本的资产，不走"比设备旧"的降级守卫。

  BeijingO 现场：插件重写产物缓存在 ~/.cache/albatross/dex-namespace/<v>/<ns-hash>/，
  其 mtime 是缓存创建时间；设备上的文件可能只是另一个任务用另一个命名空间重写过，
  mtime 更新 —— 按 mtime 比"新旧"会误报"覆盖了更新的文件"并白留 .bak。
  """

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.local = os.path.join(self.tmp.name, 'plugin.dex')
    with open(self.local, 'wb') as fp:
      fp.write(b'plugin-payload')

  def test_plugin_asset_push_skips_downgrade_guard(self):
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.push_file = mock.Mock(return_value=True)
    dev._push_plugin_asset(self.local, '/data/dalvik-cache/p.jar', mode='444',
                           file_type='albatross_file', check=True)
    kwargs = dev.push_file.call_args.kwargs
    self.assertIs(False, kwargs['downgrade_guard'])
    self.assertTrue(kwargs['check'])
    self.assertEqual('444', kwargs['mode'])
    self.assertEqual('albatross_file', kwargs['file_type'])

  def test_plugin_asset_push_skips_downgrade_check(self):
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=device.file_md5(self.local))
    dev._push_plugin_asset(self.local, '/data/local/tmp/p.jar')
    dev.check_deploy_downgrade.assert_not_called()

  def test_framework_payload_push_keeps_downgrade_check(self):
    dev = make_transfer_device(root=True, shell_writable=True)
    dev.get_file_md5 = mock.Mock(return_value=device.file_md5(self.local))
    dev.push_file(self.local, '/data/local/tmp/p.jar')
    dev.check_deploy_downgrade.assert_called_once()


class AtomicIntoDirCmdTest(unittest.TestCase):

  def test_uses_same_dir_temp_and_rename(self):
    cmd = device.AlbatrossDevice._atomic_into_dir_cmd(
      '/data/local/tmp/albatross/lib64/libx.so', '/data/other/lib64/')
    self.assertIn('cp /data/local/tmp/albatross/lib64/libx.so '
                  '/data/other/lib64/.albatross.tmp.$$', cmd)
    self.assertIn('mv -f /data/other/lib64/.albatross.tmp.$$ '
                  '/data/other/lib64/libx.so', cmd)
    self.assertIn('|| { rm -f /data/other/lib64/.albatross.tmp.$$; false; }', cmd)
    # 不能直接覆盖目标文件
    self.assertNotIn('cp /data/local/tmp/albatross/lib64/libx.so '
                     '/data/other/lib64/libx.so', cmd)


class ShellQuotingTest(unittest.TestCase):

  def test_get_file_md5_quotes_path(self):
    dev = make_transfer_device()
    dev.shell = mock.Mock(return_value='d41d8cd98f00b204e9800998ecf8427e  /data/a b\n')
    self.assertEqual('d41d8cd98f00b204e9800998ecf8427e', dev.get_file_md5('/data/a b'))
    self.assertEqual("md5sum '/data/a b'", dev.shell.call_args[0][0])

  def test_delete_file_quotes_path(self):
    dev = make_transfer_device()
    dev.ret_code = 0
    dev.delete_file = device.AlbatrossDevice.delete_file.__get__(dev)
    dev.delete_file('/data/a b')
    self.assertEqual("rm -rf '/data/a b'", dev.root_shell.call_args[0][0])


class PullFileVerifyTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.src = '/data/local/tmp/remote.bin'
    self.local = os.path.join(self.tmp.name, 'remote.bin')
    with open(self.local, 'wb') as fp:
      fp.write(b'pulled')
    self.remote_md5 = device.file_md5(self.local)

  def test_pull_verified(self):
    dev = make_transfer_device()
    dev.pulled_file_matches = mock.Mock(return_value=True)
    self.assertTrue(dev.pull_file(self.src, self.local))

  def test_pull_mismatch_fails_and_keeps_source(self):
    dev = make_transfer_device()
    dev.pulled_file_matches = mock.Mock(return_value=False)
    self.assertFalse(dev.pull_file(self.src, self.local, is_del=True))
    # 失败时不能删设备侧源文件（rm -rf 只在成功且 is_del 时执行）；
    # 之前用 shell.assert_not_called()，现在 pull_file 会先用 stat 估超时，改为按命令断言
    self.assertFalse(any('rm -rf' in str(call) for call in dev.shell.call_args_list))

  def test_pull_unverifiable_keeps_success(self):
    dev = make_transfer_device()
    dev.pulled_file_matches = mock.Mock(return_value=None)
    self.assertTrue(dev.pull_file(self.src, self.local))

  def test_pulled_file_matches_real(self):
    dev = make_transfer_device()
    dev.get_file_md5 = mock.Mock(return_value=self.remote_md5)
    self.assertTrue(dev.pulled_file_matches(self.src, self.local))
    dev.get_file_md5 = mock.Mock(return_value='9' * 32)
    self.assertFalse(dev.pulled_file_matches(self.src, self.local))

  def test_pulled_file_matches_into_dir(self):
    # dst_pc 是已存在目录时,落盘文件是目录内同名文件
    dev = make_transfer_device()
    dev.get_file_md5 = mock.Mock(return_value=self.remote_md5)
    self.assertTrue(dev.pulled_file_matches(self.src, self.tmp.name + '/'))

  def test_pulled_file_matches_skips_directory(self):
    dev = make_transfer_device()
    dev.shell = mock.Mock(return_value=(0, ''))
    self.assertIsNone(dev.pulled_file_matches('/data/dir', self.tmp.name))

  def test_pulled_file_matches_skips_trailing_slash_src(self):
    dev = make_transfer_device()
    self.assertIsNone(dev.pulled_file_matches('/data/dir/', self.tmp.name))
    dev.shell.assert_not_called()


if __name__ == '__main__':
  unittest.main()
