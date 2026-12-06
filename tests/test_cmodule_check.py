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
"""CModule 编译自检（albatross cmodule lint / cmodule_check）的离线测试。

不碰 adb/设备：lint 是纯主机 clang；cmodule compile 只测离线参数路径（无设备
时的报错），真编译链路由设备侧冒烟覆盖。clang 不在 PATH 时整组 lint 用例 skip
（打包闸门机器上必有 clang；CI 环境没有也不算失败）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from albatross import cmodule_check
from albatross.cmodule_check import LintEnvironmentError, lint_files

PACKAGE_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# tests/ 在仓根（开源布局）；resource/cmodule_headers 在仓根下
REPO = PACKAGE_PARENT
# 仓库内同步产物（bundle 布局: common/ + arch/ + manifest.json）。wheel 里同款
# 数据打包在 albatross/_cmodule_headers/，运行测试时 env 指向 repo 的一份即可。
REPO_HEADERS = os.path.join(REPO, 'resource', 'cmodule_headers')

GOOD_SOURCE = 'int alb_main(void) { return 42; }\n'
SYNTAX_BAD = 'int alb_main(void) { return broken( { }\n'
IMPLICIT_DECL = 'int alb_main(void) { return totally_undeclared_fn(1, 2); }\n'


def clang_available() -> bool:
  try:
    cmodule_check.find_clang()
    return True
  except LintEnvironmentError:
    return False


class HeadersLayoutTest(unittest.TestCase):

  def test_repo_headers_bundle_layout(self):
    """同步产物必须就位且 manifest 完整（sync_cmodule_headers.py 的产物）。"""
    self.assertTrue(os.path.isfile(os.path.join(REPO_HEADERS, 'manifest.json')),
                    'resource/cmodule_headers/manifest.json missing - run '
                    'script/sync_cmodule_headers.py after changing framework headers')
    problems = cmodule_check.validate_bundled_headers(REPO_HEADERS)
    self.assertEqual([], problems)

  def test_manifest_covers_arch_syscall_headers(self):
    manifest = cmodule_check.load_headers_manifest(REPO_HEADERS)
    names = {entry['name'] for entry in manifest['files']}
    self.assertIn('cmodule_prelude.h', names)
    self.assertIn('albatross.h', names)
    self.assertIn('bits/syscall.h', names)
    arch_paths = [entry['path'] for entry in manifest['files']
                  if entry['path'].startswith('arch/')]
    for arch_dir in cmodule_check.ARCH_HEADER_DIRS.values():
      self.assertIn('arch/%s/bits/syscall.h' % arch_dir, arch_paths)


def _setup_headers_env(testcase):
  """测试期把虚拟头 env 指到 repo 同步产物；结束恢复原值。"""
  old = os.environ.get(cmodule_check.HEADERS_ENV_VAR)
  os.environ.setdefault(cmodule_check.HEADERS_ENV_VAR, REPO_HEADERS)

  def restore():
    if old is None:
      os.environ.pop(cmodule_check.HEADERS_ENV_VAR, None)
    else:
      os.environ[cmodule_check.HEADERS_ENV_VAR] = old
  testcase.addCleanup(restore)


@unittest.skipUnless(clang_available(), 'clang not on PATH')
class LintFilesTest(unittest.TestCase):

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory(prefix='alb-cmodule-check-test-')
    self.addCleanup(self._tmp.cleanup)
    _setup_headers_env(self)

  def _write(self, name, text):
    path = os.path.join(self._tmp.name, name)
    with open(path, 'w', encoding='utf-8') as f:
      f.write(text)
    return path

  def test_good_source_passes(self):
    report = lint_files([self._write('good.c', GOOD_SOURCE)], arch='arm64')
    self.assertTrue(report.ok, report.files[0].output)
    self.assertEqual([], report.files[0].diagnostics)
    self.assertEqual('aarch64-linux-android24', '%s-linux-android%d' % (
        cmodule_check.ARCH_TARGETS[report.arch], report.api))

  def test_syntax_error_reports_line(self):
    report = lint_files([self._write('bad.c', SYNTAX_BAD)], arch='arm64')
    self.assertFalse(report.ok)
    diagnostics = report.files[0].diagnostics
    self.assertTrue(diagnostics)
    self.assertIn(':1:', diagnostics[0])

  def test_implicit_declaration_is_error_and_names_symbol(self):
    report = lint_files([self._write('impl.c', IMPLICIT_DECL)], arch='arm64')
    self.assertFalse(report.ok)
    joined = '\n'.join(report.files[0].diagnostics)
    self.assertIn('totally_undeclared_fn', joined)
    self.assertIn('implicit declaration', joined)

  def test_missing_file_is_reported(self):
    report = lint_files([os.path.join(self._tmp.name, 'nope.c')], arch='arm64')
    self.assertFalse(report.ok)
    self.assertEqual(66, report.files[0].returncode)

  def test_report_json_shape(self):
    report = lint_files([self._write('good.c', GOOD_SOURCE)], arch='x86_64')
    payload = json.loads(report.json())
    self.assertTrue(payload['ok'])
    self.assertEqual('x86_64', payload['arch'])
    self.assertEqual(['diagnostics', 'name', 'ok', 'returncode'],
                     sorted(payload['files'][0].keys()))


class CliOfflineTest(unittest.TestCase):

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory(prefix='alb-cmodule-cli-test-')
    self.addCleanup(self._tmp.cleanup)
    _setup_headers_env(self)

  def test_lint_json_cli(self):
    from albatross.cli import main
    source = os.path.join(self._tmp.name, 'good.c')
    with open(source, 'w', encoding='utf-8') as f:
      f.write(GOOD_SOURCE)
    import contextlib
    import io
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
      code = main(['cmodule', 'lint', source, '--json'])
    self.assertEqual(0, code, output.getvalue())
    payload = json.loads(output.getvalue())
    self.assertTrue(payload['ok'])

  def test_lint_bad_source_exit_code(self):
    from albatross.cli import main
    source = os.path.join(self._tmp.name, 'bad.c')
    with open(source, 'w', encoding='utf-8') as f:
      f.write(SYNTAX_BAD)
    import contextlib
    import io
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
      code = main(['cmodule', 'lint', source])
    self.assertEqual(1, code)
    self.assertIn('未通过', errors.getvalue())

  def test_lint_stdin_source(self):
    """'-' 从 stdin 读源码（Java 字符串抽取后管道喂入的形态）。"""
    import subprocess
    import sys
    env = dict(os.environ)
    # 开源布局: tests/ 在仓根, 包在 albatross-python/ 下（内部仓 tests 在包目录里,
    # PACKAGE_PARENT 即包父目录——两处布局不同, 这里显式拼）
    env['PYTHONPATH'] = os.path.join(PACKAGE_PARENT, 'albatross-python')
    # 不设 PYTHONNOUSERSITE: 本机 toml 可能装在 user-site（与 test_cli 不同,
    # 打包机是 system-site, 这里跟随父进程环境即可）
    proc = subprocess.run(
        [sys.executable, '-m', 'albatross', 'cmodule', 'lint', '-', '--json'],
        input=GOOD_SOURCE, capture_output=True, text=True, timeout=120, env=env)
    self.assertEqual(0, proc.returncode, proc.stderr or proc.stdout)
    self.assertTrue(json.loads(proc.stdout)['ok'])

  def test_compile_missing_file_is_usage_error(self):
    from albatross.cli import main
    import contextlib
    import io
    errors = io.StringIO()
    with contextlib.redirect_stderr(errors):
      code = main(['cmodule', 'compile', os.path.join(self._tmp.name, 'nope.c')])
    self.assertEqual(2, code)


class SyncScriptCheckTest(unittest.TestCase):
  """sync_cmodule_headers.py --check：快照内容必须与框架头一致。"""

  SCRIPT = os.path.join(REPO, 'script', 'sync_cmodule_headers.py')

  def _framework(self, root: Path, extra_entries=()) -> Path:
    (root / 'include').mkdir(parents=True, exist_ok=True)
    (root / 'include' / 'albatross.h').write_text('#define ONE 1\n', encoding='utf-8')
    for arch in ('aarch64', 'arm', 'i386', 'x86_64'):
      arch_dir = root / 'src' / 'libc_header' / 'arch' / arch / 'bits'
      arch_dir.mkdir(parents=True, exist_ok=True)
      (arch_dir / 'syscall.h').write_text('#define __NR_open 1\n', encoding='utf-8')
    self._write_cmake(root, extra_entries)
    return root

  def _write_cmake(self, root: Path, extra_entries=()) -> None:
    lines = ['set(ALB_CMODULE_HEADER_ENTRIES',
             '    "albatross.h=include/albatross.h"',
             '    "bits/syscall.h=src/libc_header/arch/${ARCH_NAME}/bits/syscall.h"']
    lines.extend('    "%s"' % item for item in extra_entries)
    lines.append(')')
    (root / 'CMakeLists.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')

  def _run(self, *args):
    return subprocess.run([sys.executable, self.SCRIPT, *args],
                          capture_output=True, text=True, timeout=120)

  def test_check_detects_drift_after_sync(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      framework = self._framework(root / 'framework')
      snapshot = root / 'snapshot'
      synced = self._run('--src', str(framework), '--dst', str(snapshot))
      self.assertEqual(0, synced.returncode, synced.stderr)
      self.assertEqual(5, len(json.loads((snapshot / 'manifest.json').read_text(
        encoding='utf-8'))['files']))

      ok = self._run('--check', '--src', str(framework), '--dst', str(snapshot))
      self.assertEqual(0, ok.returncode, ok.stderr)

      # manifest 未登记的文件也会被 wheel 打包：算不同步。
      stray = snapshot / 'common' / 'stray.h'
      stray.write_text('#define STRAY 1\n', encoding='utf-8')
      extra_file = self._run('--check', '--src', str(framework), '--dst', str(snapshot))
      self.assertEqual(1, extra_file.returncode)
      self.assertIn('多余文件 common/stray.h', extra_file.stderr)
      stray.unlink()

      (framework / 'include' / 'albatross.h').write_text('#define ONE 2\n', encoding='utf-8')
      changed = self._run('--check', '--src', str(framework), '--dst', str(snapshot))
      self.assertEqual(1, changed.returncode)
      self.assertIn('旧 common/albatross.h', changed.stderr)

      # CMake 清单新增条目也算不同步（快照缺文件）。
      (framework / 'include' / 'extra.h').write_text('#define EXTRA 1\n', encoding='utf-8')
      self._write_cmake(framework, extra_entries=('extra.h=include/extra.h',))
      added = self._run('--check', '--src', str(framework), '--dst', str(snapshot))
      self.assertEqual(1, added.returncode)
      self.assertIn('缺 common/extra.h', added.stderr)

  def test_check_requires_a_snapshot(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      framework = self._framework(root / 'framework')
      missing = self._run('--check', '--src', str(framework), '--dst', str(root / 'empty'))
      self.assertEqual(1, missing.returncode)
      self.assertIn('manifest.json', missing.stderr)

  def test_check_skips_when_there_is_no_framework_tree(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      # 复制到 <tmp>/server/script/：默认 --src（../../）就落在没有框架树的 <tmp>。
      script_dir = root / 'server' / 'script'
      script_dir.mkdir(parents=True)
      script = script_dir / 'sync_cmodule_headers.py'
      shutil.copy2(self.SCRIPT, script)
      skipped = subprocess.run(
        [sys.executable, str(script), '--check', '--dst', str(root / 'snapshot')],
        capture_output=True, text=True, timeout=60)
      self.assertEqual(0, skipped.returncode, skipped.stderr)
      self.assertIn('跳过检查', skipped.stdout)


if __name__ == '__main__':
  unittest.main()
