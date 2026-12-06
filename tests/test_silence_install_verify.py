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

"""silence_install 的 native lib 校验/有限重装（安装期损坏自愈）。

背景（2026-11-18 机队）：`pm install` 返回 Success，但设备在解包 native lib 时被打断
（重启/存储抖动），`/data/app/.../lib/<abi>/*.so` 变成全零——实测过整段 so 全零
与 `bad ELF magic: 00000000` 两种形态，
直到 app 崩溃才暴露。`silence_install` 现在安装成功后对照 APK 条目校验这些 lib，
命中就有限次重装，仍坏则返回 Failure。
"""
import io
import os
import struct
import tempfile
import unittest
import zipfile

from albatross import device

APK_PKG = 'com.foo'
CODE_DIR = '/data/app/~~abc/com.foo-xyz=='


def _alignment_extra(pad):
  """构造一段 zip extra field，把随后的条目数据偏移撑到 4K 边界。

  ``zipalign -p 4`` 就是这么做的（0xD935 是它的对齐扩展字段 ID）；zipfile 原样
  写进 local header，不校验内容。pad < 4 拼不出完整记录时退化成裸填充。
  """
  if pad <= 0:
    return b''
  if pad < 4:
    return b'\x00' * pad
  return struct.pack('<HH', 0xD935, pad - 4) + b'\x00' * (pad - 4)


def make_apk(path, libs=None, abi='arm64-v8a', compressed=False, aligned=False):
  """写一个最小 APK：libs 是 {文件名: 内容}，放在 lib/<abi>/ 下；附一个 classes.dex。

  ``compressed=True`` 写 ZIP_DEFLATED 条目（extractNativeLibs=true 的普通包）；
  ``aligned=True`` 写 ZIP_STORED 条目并把**数据偏移**对齐到 4K（zipalign -p 4，
  extractNativeLibs=false 的直载形态）。两者都不传 = 未对齐的 STORED（旧行为）。
  """
  with zipfile.ZipFile(path, 'w') as zf:
    zf.writestr('classes.dex', b'dex\n035\x00' + b'\x00' * 32)
    for name, data in (libs or {}).items():
      arcname = f'lib/{abi}/{name}'
      info = zipfile.ZipInfo(arcname)
      if aligned:
        # zipfile 在当前位置写 local header（30 + 文件名 + extra），用 extra 补齐
        pad = (-(zf.fp.tell() + 30 + len(arcname.encode('utf-8')))) % 4096
        info.extra = _alignment_extra(pad)
        info.compress_type = zipfile.ZIP_STORED
      elif compressed:
        info.compress_type = zipfile.ZIP_DEFLATED
      zf.writestr(info, data)


class FakeShell:

  def __init__(self, reports, pkg=APK_PKG, lib_dir_exists=True,
      snapshots=None, snapshots_after=None, probe_sentinel=True):
    self.reports = list(reports)       # 每次安装后 lib 探测的输出（按尝试号取）
    self.pkg = pkg
    self.lib_dir_exists = lib_dir_exists
    self.snapshots = snapshots         # pm list packages 的脚本化输出（按调用号）
    self.snapshots_after = snapshots_after
    # True：探测输出带首尾哨兵（命令完整执行）；False：原样返回 reports，
    # 模拟超时/被 su 拒绝/输出截断（探测不可信，调用方应跳过校验）。
    self.probe_sentinel = probe_sentinel
    self.installs = 0
    self.commands = []
    self.timeouts = []                 # 与 commands 一一对应，用于断言超时估算
    self.probes = 0

  def __call__(self, cmd, timeout=None):
    self.commands.append(cmd)
    self.timeouts.append(timeout)
    if cmd.startswith('pm list packages'):
      if self.snapshots is not None:
        return self.snapshots.pop(0) if self.snapshots else ''
      return ''
    if cmd.startswith('pm install-create'):
      self.installs += 1
      return 'Success: created install session [123]'
    if cmd.startswith('pm install-write'):
      return 'Success: streamed'
    if cmd.startswith('pm install-commit'):
      return 'Success'
    if cmd.startswith('pm install'):
      self.installs += 1
      return 'Success'
    if cmd.startswith('pm path'):
      return f'package:{CODE_DIR}/base.apk'
    if cmd.startswith('if [ -d'):
      if not self.lib_dir_exists:
        return '__NO_LIB_DIR__'
      idx = min(self.probes, len(self.reports) - 1) if self.reports else 0
      self.probes += 1
      body = self.reports[idx] if self.reports else ''
      if self.probe_sentinel:
        return f'__LIB_PROBE_OK__\n{body}\n__LIB_PROBE_END__'
      return body
    if cmd.startswith('rm -f'):
      return ''
    raise AssertionError(f'unexpected shell command: {cmd}')


def make_device(apk_path, shell, abi='arm64-v8a'):
  dev = device.AlbatrossDevice.__new__(device.AlbatrossDevice)
  dev.__dict__['device_id'] = 'fake-device'
  dev.__dict__['cpu_abi'] = abi
  dev.__dict__['root_shell'] = shell
  dev.__dict__['shell'] = shell
  dev._push_apks_for_install = lambda apk_files, timeout: ['/data/local/tmp/base.apk']
  return dev


def lib_line(name, size, magic='7f454c46'):
  return f'{name}|{size}|{magic}'


class SilenceInstallLibVerifyTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.apk = os.path.join(self.tmp.name, 'base.apk')
    self.lib_bytes = b'\x7fELF' + b'\x01' * 60
    make_apk(self.apk, {'libfoo.so': self.lib_bytes})

  def test_healthy_install_single_attempt(self):
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    res = dev.silence_install(self.apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(1, shell.installs)

  def test_corrupt_then_reinstall_succeeds(self):
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size, '00000000'),
                       lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    with self.assertLogs('albatross', level='WARNING') as logs:
      res = dev.silence_install(self.apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(2, shell.installs)
    self.assertIn('native lib corrupt', '\n'.join(logs.output))

  def test_corrupt_forever_fails_after_retries(self):
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size, '00000000')])
    dev = make_device(self.apk, shell)
    res = dev.silence_install(self.apk, package=APK_PKG, verify_retries=2)
    self.assertIn('Failure', res)
    self.assertIn('native lib corrupt after 3 installs', res)
    self.assertEqual(3, shell.installs)

  def test_missing_lib_is_corrupt(self):
    # 探测成功（哨兵齐全）但目录里没有期望的 .so -> 仍判 corrupt 并重装
    size = len(self.lib_bytes)
    shell = FakeShell(['', lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    res = dev.silence_install(self.apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(2, shell.installs)

  def test_probe_failure_skips_verification(self):
    # 探测超时/被 su 拒绝/输出被截断：空串或没有完整哨兵 -> 探测不可信，
    # 跳过校验而不是把期望的 lib 全判 missing（那会误杀正常安装、多杀 app 两次）
    cases = (
      ('empty output (timeout/su denied)', ['']),
      ('truncated (only opening sentinel)', ['__LIB_PROBE_OK__\nlibfoo.so|']),
    )
    for name, reports in cases:
      with self.subTest(name):
        shell = FakeShell(reports, probe_sentinel=False)
        dev = make_device(self.apk, shell)
        # 跳过校验是刻意的（不误杀正常安装），但不能静默：默认级别必须能看见
        # 「本次没做全零 lib 校验」这条痕迹。
        with self.assertLogs('albatross', level='INFO') as logs:
          res = dev.silence_install(self.apk, package=APK_PKG)
        self.assertIn('Success', res)
        self.assertEqual(1, shell.installs)
        out = '\n'.join(logs.output)
        self.assertIn('skip native lib verify', out)
        self.assertIn('probe report unavailable', out)
        self.assertIn('zeroed-lib check not performed', out)
        self.assertIn('fake-device', out)
        self.assertIn('base.apk', out)
        self.assertIn(APK_PKG, out)

  def test_probe_command_quotes_lib_paths(self):
    # lib 名含空格/glob 字符时裸 $p 会漏读；命令里也不能出现单引号（su -c '<cmd>' 约束）
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    dev.silence_install(self.apk, package=APK_PKG)
    probe = next(cmd for cmd in shell.commands if cmd.startswith('if [ -d'))
    self.assertIn('echo __LIB_PROBE_OK__;', probe)
    self.assertGreaterEqual(probe.count('"$p"'), 3)  # od / basename / stat
    self.assertNotIn("'", probe)
    self.assertIn('__LIB_PROBE_END__', probe)

  def test_truncated_lib_is_corrupt(self):
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size - 10), lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    res = dev.silence_install(self.apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(2, shell.installs)

  def test_no_lib_dir_skips_verification(self):
    # extractNativeLibs=false / 包没装成：没有 lib 目录 -> 不判失败、不重装
    shell = FakeShell([''], lib_dir_exists=False)
    dev = make_device(self.apk, shell)
    res = dev.silence_install(self.apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(1, shell.installs)

  def test_no_native_libs_skips_verification(self):
    apk = os.path.join(self.tmp.name, 'nolibs.apk')
    make_apk(apk, {})
    shell = FakeShell([''])
    dev = make_device(apk, shell)
    res = dev.silence_install(apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(1, shell.installs)
    self.assertFalse(any(cmd.startswith('pm path') for cmd in shell.commands))

  def test_explicit_package_skips_snapshot(self):
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    dev.silence_install(self.apk, package=APK_PKG)
    self.assertFalse(any(cmd.startswith('pm list packages') for cmd in shell.commands))

  def test_package_inferred_from_path_diff(self):
    size = len(self.lib_bytes)
    other = 'package:/data/app/~~z/com.other-z==/base.apk=com.other\n'
    before = f'package:/data/app/~~old/com.foo-old==/base.apk={APK_PKG}\n' + other
    after = f'package:{CODE_DIR}/base.apk={APK_PKG}\n' + other
    shell = FakeShell([lib_line('libfoo.so', size)], snapshots=[before, after])
    dev = make_device(self.apk, shell)
    res = dev.silence_install(self.apk)  # 不传 package
    self.assertIn('Success', res)
    self.assertTrue(any(cmd.startswith('pm list packages') for cmd in shell.commands))
    self.assertTrue(any(cmd.startswith('pm path') for cmd in shell.commands))

  def test_split_apk_retry_reruns_session(self):
    apk2 = os.path.join(self.tmp.name, 'split_config.arm64_v8a.apk')
    make_apk(apk2, {'libbar.so': self.lib_bytes})
    size = len(self.lib_bytes)
    reports = [
      lib_line('libfoo.so', size) + '\n' + lib_line('libbar.so', size, '00000000'),
      lib_line('libfoo.so', size) + '\n' + lib_line('libbar.so', size),
    ]
    shell = FakeShell(reports)
    dev = make_device(self.apk, shell)
    dev._push_apks_for_install = lambda apk_files, timeout: [
      '/data/local/tmp/base.apk', '/data/local/tmp/split.apk']
    res = dev.silence_install([self.apk, apk2], package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(2, shell.installs)  # 两次 install-create/commit

  def test_clear_cache_deletes_after_retries(self):
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size, '00000000'),
                       lib_line('libfoo.so', size)])
    dev = make_device(self.apk, shell)
    dev.silence_install(self.apk, package=APK_PKG, clear_cache=True)
    rm = [cmd for cmd in shell.commands if cmd.startswith('rm -f')]
    self.assertEqual(1, len(rm))
    # 删除发生在两次安装之后（重试期间 APK 不能丢）
    self.assertGreater(shell.commands.index(rm[0]), 0)


class DirectLoadApkVerifyTest(unittest.TestCase):
  """extractNativeLibs=false 的包：lib 直接从 APK mmap，设备上 lib/<abi>/ 为空。

  现场（2026-11-22 机队）：baidu.input 定制包是直载形态，安装后
  ``<codedir>/lib/arm64/`` 存在但为空 ⇒ 探测返回"成功 + 空报告"，旧逻辑按
  "期望的 lib 全部 missing" 判坏，重装 3 次后返回 Failure，4 台设备装不上。
  空报告 + 直载形态必须是"跳过校验"，不能是 corrupt。
  """

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.lib_bytes = b'\x7fELF' + b'\x01' * 60
    # A：ZIP_STORED + 数据偏移 4K 对齐 = extractNativeLibs=false 直载形态
    self.direct_apk = os.path.join(self.tmp.name, 'direct.apk')
    make_apk(self.direct_apk, {'libfoo.so': self.lib_bytes}, aligned=True)
    # B：ZIP_DEFLATED = 普通包（安装后 lib 必须被解包出来）
    self.packed_apk = os.path.join(self.tmp.name, 'packed.apk')
    make_apk(self.packed_apk, {'libfoo.so': self.lib_bytes}, compressed=True)

  def test_direct_load_empty_report_skips_verification(self):
    shell = FakeShell([''])  # 目录存在但为空：直载包的正常形态
    dev = make_device(self.direct_apk, shell)
    with self.assertLogs('albatross', level='INFO') as logs:
      res = dev.silence_install(self.direct_apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(1, shell.installs)  # 不重装
    out = '\n'.join(logs.output)
    self.assertIn('libs loaded from APK (extractNativeLibs=false), verify skipped', out)
    self.assertIn('fake-device', out)
    self.assertIn('direct.apk', out)
    self.assertIn(APK_PKG, out)
    self.assertNotIn('native lib corrupt', out)

  def test_packed_apk_empty_report_still_corrupt(self):
    # 非直载形态的空报告仍是"全部 missing"（真正的未解包/全零损坏要抓住）
    shell = FakeShell([''])
    dev = make_device(self.packed_apk, shell)
    with self.assertLogs('albatross', level='WARNING') as logs:
      res = dev.silence_install(self.packed_apk, package=APK_PKG)
    self.assertIn('Failure [native lib corrupt after 3 installs', res)
    self.assertIn('libfoo.so(missing)', res)
    self.assertEqual(3, shell.installs)
    self.assertIn('native lib corrupt', '\n'.join(logs.output))

  def test_packed_apk_partial_report_still_corrupt(self):
    # 部分缺失（只探测到一个条目）不走直载豁免，缺的那个仍判 missing
    apk = os.path.join(self.tmp.name, 'two.apk')
    make_apk(apk, {'libfoo.so': self.lib_bytes, 'libbar.so': self.lib_bytes},
      compressed=True)
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size)])
    dev = make_device(apk, shell)
    res = dev.silence_install(apk, package=APK_PKG)
    self.assertIn('Failure [native lib corrupt after 3 installs', res)
    self.assertIn('libbar.so(missing)', res)
    self.assertNotIn('libfoo.so(', res)
    self.assertEqual(3, shell.installs)

  def test_no_lib_dir_still_skips(self):
    shell = FakeShell([''], lib_dir_exists=False)
    dev = make_device(self.direct_apk, shell)
    res = dev.silence_install(self.direct_apk, package=APK_PKG)
    self.assertIn('Success', res)
    self.assertEqual(1, shell.installs)

  def test_direct_load_with_entries_keeps_original_checks(self):
    # 直载形态但解包目录里真有条目（旧版本残留）：不整包豁免，仍按原判据校验
    size = len(self.lib_bytes)
    shell = FakeShell([lib_line('libfoo.so', size, '00000000')])
    dev = make_device(self.direct_apk, shell)
    res = dev.silence_install(self.direct_apk, package=APK_PKG)
    self.assertIn('Failure [native lib corrupt after 3 installs', res)
    self.assertIn('libfoo.so(zeroed)', res)
    self.assertEqual(3, shell.installs)

  def test_split_apk_mixed_direct_and_packed_is_not_direct(self):
    # 任一 split 的 lib 被压缩/未对齐就不能豁免（base 直载、config 普通包）
    shell = FakeShell([''])
    dev = make_device(self.direct_apk, shell)
    dev._push_apks_for_install = lambda apk_files, timeout: [
      '/data/local/tmp/base.apk', '/data/local/tmp/split.apk']
    res = dev.silence_install([self.direct_apk, self.packed_apk], package=APK_PKG)
    self.assertIn('Failure [native lib corrupt after 3 installs', res)
    self.assertEqual(3, shell.installs)


class DirectLoadDetectionTest(unittest.TestCase):
  """``_apk_native_libs_loaded_directly`` 的纯函数判据（不造设备）。"""

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.lib_bytes = b'\x7fELF' + b'\x01' * 60

  def apk(self, name, **kwargs):
    path = os.path.join(self.tmp.name, name)
    libs = kwargs.pop('libs', {'libfoo.so': self.lib_bytes})
    make_apk(path, libs, **kwargs)
    return path

  def test_stored_and_aligned_is_direct(self):
    apk = self.apk('direct.apk', aligned=True)
    self.assertTrue(device._apk_native_libs_loaded_directly([apk], 'arm64-v8a'))

  def test_deflated_is_not_direct(self):
    apk = self.apk('packed.apk', compressed=True)
    self.assertFalse(device._apk_native_libs_loaded_directly([apk], 'arm64-v8a'))

  def test_stored_but_unaligned_is_not_direct(self):
    apk = self.apk('plain.apk')  # 旧行为：STORED 但数据偏移未对齐
    self.assertFalse(device._apk_native_libs_loaded_directly([apk], 'arm64-v8a'))

  def test_alignment_follows_data_offset_not_header_offset(self):
    # 真实 zipalign 产物对齐的是数据偏移；local header 偏移不是 4K 对齐。
    apk = self.apk('direct.apk', aligned=True)
    with zipfile.ZipFile(apk) as zf:
      info = next(i for i in zf.infolist() if i.filename.endswith('libfoo.so'))
    self.assertNotEqual(0, info.header_offset % 4096)
    self.assertEqual(0, device._zip_entry_data_offset(apk, info) % 4096)

  def test_wrong_abi_is_not_direct(self):
    apk = self.apk('direct.apk', aligned=True)
    self.assertFalse(device._apk_native_libs_loaded_directly([apk], 'x86'))

  def test_split_requires_every_apk_direct(self):
    direct = self.apk('direct.apk', aligned=True)
    direct2 = self.apk('direct2.apk', aligned=True,
      libs={'libbar.so': self.lib_bytes})
    packed = self.apk('packed.apk', compressed=True)
    # 不带 lib 的 split（纯资源/配置包）不影响结论
    nolibs = self.apk('nolibs.apk', libs={})
    self.assertTrue(device._apk_native_libs_loaded_directly(
      [direct, direct2], 'arm64-v8a'))
    self.assertTrue(device._apk_native_libs_loaded_directly(
      [direct, nolibs], 'arm64-v8a'))
    self.assertFalse(device._apk_native_libs_loaded_directly(
      [direct, packed], 'arm64-v8a'))

  def test_apk_without_libs_is_not_direct(self):
    apk = self.apk('nolibs.apk', libs={})
    self.assertFalse(device._apk_native_libs_loaded_directly([apk], 'arm64-v8a'))

  def test_unreadable_apk_is_not_direct(self):
    missing = os.path.join(self.tmp.name, 'missing.apk')
    self.assertFalse(device._apk_native_libs_loaded_directly([missing], 'arm64-v8a'))
    garbage = os.path.join(self.tmp.name, 'garbage.apk')
    with open(garbage, 'wb') as fp:
      fp.write(b'not a zip')
    self.assertFalse(device._apk_native_libs_loaded_directly([garbage], 'arm64-v8a'))


class NativeLibHelpersTest(unittest.TestCase):

  def test_apk_native_lib_sizes_filters_abi(self):
    with tempfile.TemporaryDirectory() as tmp:
      apk = os.path.join(tmp, 'a.apk')
      make_apk(apk, {'libfoo.so': b'x' * 10}, abi='arm64-v8a')
      with zipfile.ZipFile(apk, 'a') as zf:
        zf.writestr('lib/armeabi-v7a/libfoo.so', b'y' * 7)
        zf.writestr('lib/arm64-v8a/libbar.so', b'z' * 20)
      self.assertEqual({'libfoo.so': 10, 'libbar.so': 20},
                       device._apk_native_lib_sizes([apk], 'arm64-v8a'))
      self.assertEqual({'libfoo.so': 7}, device._apk_native_lib_sizes([apk], 'armeabi-v7a'))
      self.assertEqual({}, device._apk_native_lib_sizes([apk], 'x86'))

  def test_parse_installed_lib_report(self):
    text = 'liba.so|123|7f454c46\nlibb.so|0|00000000\nbad line\n|x|\n'
    self.assertEqual({'liba.so': (123, '7f454c46'), 'libb.so': (0, '00000000')},
                     device._parse_installed_lib_report(text))

  def test_corrupt_reasons(self):
    expected = {'ok.so': 10, 'zero.so': 10, 'empty.so': 10, 'short.so': 10, 'gone.so': 10}
    report = {
      'ok.so': (10, '7f454c46'),
      'zero.so': (10, '00000000'),
      'empty.so': (0, ''),
      'short.so': (4, '7f454c46'),
    }
    bad = dict(device._corrupt_native_libs(expected, report))
    self.assertNotIn('ok.so', bad)
    self.assertEqual('zeroed', bad['zero.so'])
    self.assertEqual('empty', bad['empty.so'])
    self.assertEqual('truncated 4!=10', bad['short.so'])
    self.assertEqual('missing', bad['gone.so'])


class InstallTimeoutEstimateTest(unittest.TestCase):
  """silence_install 默认超时按 apk 体积估算（timeout=None）。

  固定 120s 对机队的 1~2GB split 包一定不够：正常推送就要几分钟到几十分钟，
  超时被触发时 push 会被 kill，安装直接失败。默认值必须随体积放大，同时保留
  小包的固定预算，显式 timeout 仍原样使用。
  """

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)

  def make_apk_file(self, size):
    apk = os.path.join(self.tmp.name, f'base-{size}.apk')
    with open(apk, 'wb') as fp:
      fp.truncate(size)  # 稀疏文件：只占大小，不真写数据
    return apk

  def pm_install_timeout(self, shell):
    index = next(i for i, cmd in enumerate(shell.commands) if cmd.startswith('pm install'))
    return shell.timeouts[index]

  def test_transfer_timeout_arithmetic(self):
    self.assertEqual(120, device._transfer_timeout(0, 2))
    self.assertEqual(120, device._transfer_timeout(None, 2))
    self.assertEqual(120, device._transfer_timeout('not-a-size', 2))
    # 2 MiB @ 2 MiB/s = 1s，向上取整
    self.assertEqual(121, device._transfer_timeout(2 * device._MIB, 2))
    self.assertEqual(122, device._transfer_timeout(3 * device._MIB, 2))

  def test_small_apk_keeps_fixed_budget(self):
    apk = self.make_apk_file(1024)
    shell = FakeShell([''])
    dev = make_device(apk, shell)
    dev.silence_install(apk, package=APK_PKG)
    # 固定预算 120s + 不足 1s 的传输时间（ceil 到 1）
    self.assertEqual(device._transfer_timeout(1024, device._PUSH_RATE_USB_MIB_S),
      self.pm_install_timeout(shell))
    self.assertLessEqual(self.pm_install_timeout(shell), device._INSTALL_TIMEOUT_FIXED + 1)

  def test_large_apk_scales_timeout(self):
    size = 512 * device._MIB  # 512MiB
    apk = self.make_apk_file(size)
    shell = FakeShell([''])
    dev = make_device(apk, shell)
    dev.__dict__['usb_mode'] = True
    dev.silence_install(apk, package=APK_PKG)
    # USB 保守吞吐 2 MiB/s：120 + 256 = 376s，远大于旧的固定 120s
    self.assertEqual(120 + size // (2 * device._MIB), self.pm_install_timeout(shell))

  def test_tcp_device_gets_longer_timeout(self):
    size = 256 * device._MIB
    apk = self.make_apk_file(size)
    shell = FakeShell([''])
    dev = make_device(apk, shell)
    dev.__dict__['usb_mode'] = False  # 无线 adb 慢一个量级
    dev.silence_install(apk, package=APK_PKG)
    self.assertEqual(120 + size // device._MIB, self.pm_install_timeout(shell))

  def test_split_apks_use_total_size(self):
    size = 128 * device._MIB
    apk = self.make_apk_file(size)
    apk2 = os.path.join(self.tmp.name, 'split.apk')
    with open(apk2, 'wb') as fp:
      fp.truncate(size)
    shell = FakeShell([''])
    dev = make_device(apk, shell)
    dev.__dict__['usb_mode'] = True
    dev._push_apks_for_install = lambda apk_files, timeout: [
      '/data/local/tmp/base.apk', '/data/local/tmp/split.apk']
    dev.silence_install([apk, apk2], package=APK_PKG)
    self.assertEqual(120 + 2 * size // (2 * device._MIB), self.pm_install_timeout(shell))

  def test_explicit_timeout_is_honored(self):
    apk = self.make_apk_file(512 * device._MIB)
    shell = FakeShell([''])
    dev = make_device(apk, shell)
    dev.silence_install(apk, package=APK_PKG, timeout=300)
    self.assertEqual(300, self.pm_install_timeout(shell))

  def test_push_floor_never_below_fragment_size(self):
    # 安装超时被人为设小（120）时，大分片的推送仍按体积估值兜底
    apk = self.make_apk_file(1024 * device._MIB)
    dev = make_device(apk, FakeShell(['']))
    dev.__dict__['usb_mode'] = True
    dev._push_apks_for_install = device.AlbatrossDevice._push_apks_for_install.__get__(dev)
    seen = []

    def fake_push(file, dst, **kwargs):
      seen.append(kwargs.get('timeout'))
      return device.PushStatus.UPDATED

    dev.push_file_ex = fake_push
    paths = dev._push_apks_for_install([apk], 120)
    self.assertEqual(['/data/local/tmp/base-1073741824.apk'], paths)
    # max(120+120, 120 + 1024/2) = 632
    self.assertEqual(120 + 1024 // 2, seen[0])


if __name__ == '__main__':
  unittest.main()
