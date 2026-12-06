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
"""CModule 脚本的上设备前自检（主机侧，不需要设备）。

设备上的 ``cmodule_run`` 用 tcc 编译，tcc 的诊断很薄（基本只有升级成错误的隐式
声明），类型不匹配/指针宽度/漏声明这类问题经常"编过了，跑起来崩在目标进程里"。
本模块把与设备端同一套虚拟头（清单见 CMakeLists.txt 的
``ALB_CMODULE_HEADER_ENTRIES``，随 wheel 打包在 ``albatross/_cmodule_headers/``）
铺到临时目录，用 clang 按目标架构（``--target <arch>-linux-android<api>``）做
``-fsyntax-only``，拿高得多的诊断质量。

用法（AI 写完 CModule 先跑这一步，再决定要不要上设备）::

    from albatross.cmodule_check import lint_files, LintReport
    report = lint_files(['my_hook.c'], arch='arm64')
    print(report.to_dict())   # --json 输出同款

CLI 等价物是 ``albatross cmodule lint``（见 cli.py）。

边界（与仓库 ``script/cmodule_lint.py`` 一致）：
  * 只做**语法/类型**检查。符号能不能解析（未定义符号）是 tcc 链接期的事——
    有设备时用 ``albatross cmodule compile``（根服务 fork 真编译）兜这一层；
    内置面用设备上的 ``cmodule_capabilities`` 查。
  * 预置头（cmodule_prelude.h）与设备端一致：脚本不写 #include 也能过。
  * ``-D__ANDROID__=1`` 与设备端 tcc 的预定义一致（errno 取址函数分流靠它）。
  * 目标 API 级别默认 24（兼容底线），不影响语法，只影响 clang 的默认宏。

头文件来源（``resolve_headers_dir``）：
  1. 环境变量 ``ALBATROSS_CMODULE_HEADERS_DIR``（自备一份铺好的虚拟头目录）；
  2. 包内 ``albatross/_cmodule_headers/``（wheel 构建时由 script/build_wheel.py
     从 resource/cmodule_headers/ 打包进来，manifest.json 带每文件 sha256）。

退出码约定（供 CLI 使用）：0 = 通过；1 = 有错误（或 strict 下有问题）；
2 = 环境问题（找不到 clang / 找不到虚拟头）。
"""

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

ARCH_TARGETS = {
    'arm64': 'aarch64',
    'arm': 'armv7a',
    'i386': 'i686',
    'x86_64': 'x86_64',
}
# tcc 虚拟头里 bits/syscall.h 按构建架构取（CMake 里 ${ARCH_NAME} 同一套命名）
ARCH_HEADER_DIRS = {
    'arm64': 'aarch64',
    'arm': 'arm',
    'i386': 'i386',
    'x86_64': 'x86_64',
}

HEADERS_ENV_VAR = 'ALBATROSS_CMODULE_HEADERS_DIR'
BUNDLED_DIR_NAME = '_cmodule_headers'

# 与设备端 tcc 对齐/补强的硬错误：隐式声明设备端 tcc 同为编译错误；其余三类
# （指针/整数互转、返回类型）在 tcc 里静默通过但语义已错（64 位截断/野指针）。
HARD_ERROR_FLAGS = (
    '-Werror=implicit-function-declaration',
    '-Werror=incompatible-pointer-types',
    '-Werror=int-conversion',
    '-Werror=return-type',
)

_DIAG_RE = re.compile(r'^(\S+?):(\d+):(\d+): (?:fatal )?(error|warning): (.*)$', re.M)


class LintEnvironmentError(RuntimeError):
  """clang / 虚拟头不可用等环境问题（CLI 按退出码 2 处理）。"""


@dataclasses.dataclass(frozen=True)
class LintFileResult:
  """单份源码的检查结果。``diagnostics`` 是解析出的 `file:line:col: level: msg` 列表。"""

  label: str
  ok: bool
  returncode: int
  output: str
  diagnostics: list

  def to_dict(self) -> dict:
    return {
        'name': self.label,
        'ok': self.ok,
        'returncode': self.returncode,
        'diagnostics': list(self.diagnostics),
    }


@dataclasses.dataclass(frozen=True)
class LintReport:
  """一次 lint_files 的汇总。``ok`` = 全部源码通过。"""

  ok: bool
  arch: str
  api: int
  clang: str
  files: list

  def to_dict(self) -> dict:
    return {
        'ok': self.ok,
        'arch': self.arch,
        'api': self.api,
        'clang': self.clang,
        'files': [f.to_dict() for f in self.files],
    }

  def json(self, indent: int = 2) -> str:
    return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


def find_clang() -> str:
  """按 clang / clang-18..14 顺序探测；找不到抛 LintEnvironmentError。"""
  for cand in ('clang', 'clang-18', 'clang-17', 'clang-16', 'clang-15', 'clang-14'):
    path = shutil.which(cand)
    if path:
      return path
  raise LintEnvironmentError(
      '找不到 clang(装一个 clang 再来; 或直接用设备端 tcc 编: albatross cmodule compile)')


def bundled_headers_dir() -> str:
  """虚拟头目录：env ALBATROSS_CMODULE_HEADERS_DIR -> 包内 _cmodule_headers。"""
  env_dir = os.environ.get(HEADERS_ENV_VAR)
  if env_dir:
    if os.path.isdir(env_dir):
      return os.path.abspath(env_dir)
    raise LintEnvironmentError(
        '%s 指向的目录不存在: %s' % (HEADERS_ENV_VAR, env_dir))
  bundled = os.path.join(os.path.dirname(os.path.abspath(__file__)), BUNDLED_DIR_NAME)
  if os.path.isdir(bundled):
    return bundled
  raise LintEnvironmentError(
      '找不到 CModule 虚拟头: 包内无 %s 且 %s 未设置 —— '
      '重装完整版 wheel 或用仓库内 script/cmodule_lint.py' % (BUNDLED_DIR_NAME, HEADERS_ENV_VAR))


def load_headers_manifest(headers_dir: str) -> dict:
  """读打包头的 manifest.json；缺失/损坏抛 LintEnvironmentError。"""
  manifest_path = os.path.join(headers_dir, 'manifest.json')
  if not os.path.isfile(manifest_path):
    raise LintEnvironmentError(
        '虚拟头目录缺 manifest.json: %s (重装完整版 wheel 或用 script/cmodule_lint.py)' % headers_dir)
  with open(manifest_path, 'r', encoding='utf-8') as f:
    manifest = json.load(f)
  if not manifest.get('files'):
    raise LintEnvironmentError('虚拟头 manifest.json 为空: %s' % manifest_path)
  return manifest


def validate_bundled_headers(headers_dir: str) -> list:
  """按 manifest.json 校验打包头的完整性（每文件 sha256）；返回不符文件列表。"""
  manifest = load_headers_manifest(headers_dir)
  import hashlib
  problems = []
  for entry in manifest['files']:
    rel = entry.get('path')
    expected = entry.get('sha256')
    path = os.path.join(headers_dir, rel)
    if not os.path.isfile(path):
      problems.append(rel)
    elif expected:
      with open(path, 'rb') as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
      if digest != expected:
        problems.append(rel)
  return problems


def materialize_headers(headers_dir: str, arch: str, dest: str) -> int:
  """把打包头按 include 布局铺进 dest（bits/syscall.h 取 arch 对应那份）。

  打包布局: common/ 下是普通虚拟头（相对路径即 include 名），arch/<dir>/ 下是
  各架构的 bits/syscall.h —— 对应 CMake 清单里 ${ARCH_NAME} 的展开。架构条目
  只铺选中架构那份，其余跳过。"""
  manifest = load_headers_manifest(headers_dir)
  arch_dir = ARCH_HEADER_DIRS[arch]
  arch_prefix = 'arch/' + arch_dir + '/'
  count = 0
  for entry in manifest['files']:
    rel = entry['path']
    if rel.startswith('arch/') and not rel.startswith(arch_prefix):
      continue
    name = entry['name']
    src = os.path.join(headers_dir, rel)
    if not os.path.isfile(src):
      raise LintEnvironmentError('打包虚拟头缺文件: %s (在 %s)' % (rel, headers_dir))
    dst = os.path.join(dest, name)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    count += 1
  return count


def build_clang_args(clang: str, headers: str, arch: str, api: int, strict: bool) -> list:
  """clang 参数（与设备端 tcc 对齐的一处定义，仓库 script/cmodule_lint.py 也引用）。"""
  target = '%s-linux-android%d' % (ARCH_TARGETS[arch], api)
  args = [
      clang,
      '--target=' + target,
      '-fsyntax-only',
      '-nostdinc',
      '-isystem', headers,
      '-include', 'cmodule_prelude.h',
      '-D__ANDROID__=1',
      '-std=gnu11',
      '-Wall',
      # 入口函数签名里 out/out_size 常常用不到, 别让噪声盖住真问题
      '-Wno-unused-parameter',
  ]
  args.extend(HARD_ERROR_FLAGS)
  if strict:
    args.append('-Werror')
  return args


def parse_diagnostics(text: str) -> list:
  """从 clang 输出解析结构化诊断（file:line:col: level: msg）。"""
  return ['%s:%s:%s: %s: %s' % (m.group(1), m.group(2), m.group(3), m.group(4), m.group(5))
          for m in _DIAG_RE.finditer(text)]


def lint_files(sources, arch: str = 'arm64', api: int = 24, strict: bool = False,
               analyze: bool = False, headers_dir: str = None) -> LintReport:
  """对一份或多份 CModule 源码做 clang 语法/类型检查。

  ``sources``: 文件路径列表，元素为 ``'-'`` 表示从 stdin 读。
  ``arch``: arm64/arm/i386/x86_64（默认 arm64；32 位设备的指针宽度与 64 位
  不同，按目标选）。``strict``: 警告也当失败（-Werror）。``analyze``: 语法过
  后加跑 clang 静态分析（慢一些，抓空指针路径/未初始化）。
  ``headers_dir``: 显式给一份**已按 include 布局铺好**的虚拟头目录（repo 模式/
  测试自备，跳过 manifest 校验与物化）；缺省走 :func:`bundled_headers_dir`
  并按目标架构物化。环境问题（无 clang/无头文件）抛 :class:`LintEnvironmentError`。
  """
  if arch not in ARCH_TARGETS:
    raise ValueError('unknown arch %r (expect one of %s)' % (arch, ', '.join(sorted(ARCH_TARGETS))))
  clang = find_clang()
  keep_tmp = tempfile.mkdtemp(prefix='albatross-cmodule-lint-')
  try:
    if headers_dir:
      headers = os.path.abspath(headers_dir)
    else:
      resolved_headers = bundled_headers_dir()
      problems = validate_bundled_headers(resolved_headers)
      if problems:
        raise LintEnvironmentError('打包虚拟头与 manifest 不符(重装 wheel): %s'
                                   % ', '.join(problems[:5]))
      # 头目录按目标架构物化（bits/syscall.h 每架构一份），与设备端 tcc 的
      # 取头方式一致；物化目录用后即删。
      headers = os.path.join(keep_tmp, 'include')
      os.makedirs(headers, exist_ok=True)
      materialize_headers(resolved_headers, arch, headers)
    args_base = build_clang_args(clang, headers, arch, api, strict)
    results = []
    for source in sources:
      if source == '-':
        data = sys.stdin.read()
        tmp_src = os.path.join(keep_tmp, '__cmodule_lint_stdin.c')
        with open(tmp_src, 'w', encoding='utf-8') as f:
          f.write(data)
        path = tmp_src
        label = '<stdin>'
      else:
        path = os.path.abspath(source)
        label = source
        if not os.path.exists(path):
          results.append(LintFileResult(label=label, ok=False, returncode=66,
                                        output='文件不存在: %s' % source, diagnostics=[]))
          continue
      run = subprocess.run(args_base + [path], capture_output=True, text=True)
      output = (run.stdout + run.stderr).rstrip()
      ok = run.returncode == 0
      returncode = run.returncode
      if ok and analyze:
        # 静态分析: 在语法检查通过后跑(它也会报语法错, 但这里已过一遍)
        analyze_args = [a for a in args_base if a != '-fsyntax-only']
        analyze_args += ['--analyze', '-Xanalyzer', '-analyzer-output=text', path]
        run2 = subprocess.run(analyze_args, capture_output=True, text=True)
        out2 = (run2.stdout + run2.stderr).rstrip()
        if out2:
          output = (output + '\n' + out2).strip()
        ok = run2.returncode == 0
        returncode = run2.returncode  # analyze 失败时 rc 报这一阶段的, 别报语法段的 0
      results.append(LintFileResult(label=label, ok=ok,
                                    returncode=0 if ok else returncode,
                                    output=output, diagnostics=parse_diagnostics(output)))
    return LintReport(ok=all(r.ok for r in results), arch=arch, api=api,
                      clang=os.path.basename(clang), files=results)
  finally:
    shutil.rmtree(keep_tmp, ignore_errors=True)
