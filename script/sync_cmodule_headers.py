#!/usr/bin/env python3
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
"""把框架仓的 CModule 虚拟头同步进本仓 resource/cmodule_headers/。

数据源是框架仓 CMakeLists.txt 的 ``ALB_CMODULE_HEADER_ENTRIES``（albatross.h、
cmodule*.h、src/public/cmodule_include/ 下的最小 libc 头、android/log.h、按
架构的 bits/syscall.h、tinycc 编译器头）。同步产物随 wheel 打包进
``albatross/_cmodule_headers/``（script/build_wheel.py），供 ``albatross
cmodule lint`` 在装了 wheel 的环境里离线做 clang 语法/类型自检。

打包布局（与 albatross/cmodule_check.materialize_headers 对应）::

    resource/cmodule_headers/
      manifest.json                     # {files:[{name,path,sha256}], source_commit}
      common/<include 名>               # 普通虚拟头（相对 CMake 清单展开）
      arch/<aarch64|arm|i386|x86_64>/bits/syscall.h   # ${ARCH_NAME} 条目按架构展开

框架仓路径默认取 ``ROOT/../../``（本仓嵌在框架仓 binding/ 下的固定布局），开源
仓 checkout 没有框架树、不运行本脚本——开源侧的 resource/cmodule_headers 是随
resource/ 同步过去的产物。头文件在框架仓变动后（例如改了 albatross.h、新增
虚拟头）需要重跑本脚本并提交产物，否则 wheel 里的 lint 用的是旧头。

用法::

    script/sync_cmodule_headers.py [--src <框架仓根>] [--dst <输出目录>]
    script/sync_cmodule_headers.py --check    # 只比对快照与框架头（回归闸门）

``--check`` 在读不到框架树（开源 checkout，只带快照）时打印跳过并返回 0；
显式给了 ``--src`` 却指错则以非 0 退出。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 与 albatross/cmodule_check.py、仓库 script/cmodule_lint.py 同一套命名
ARCH_HEADER_DIRS = {
    'aarch64': 'aarch64',
    'arm': 'arm',
    'i386': 'i386',
    'x86_64': 'x86_64',
}


def parse_header_entries(src_root: str) -> list:
  """从框架仓 CMakeLists.txt 解析 name=path 清单（含 ${ARCH_NAME} 原样保留）。"""
  cmake = os.path.join(src_root, 'CMakeLists.txt')
  with open(cmake, 'r', encoding='utf-8') as f:
    text = f.read()
  m = re.search(r'set\(ALB_CMODULE_HEADER_ENTRIES(.*?)\n\)', text, re.S)
  if not m:
    raise SystemExit('sync_cmodule_headers: CMakeLists.txt 里找不到 ALB_CMODULE_HEADER_ENTRIES')
  entries = []
  for line in m.group(1).splitlines():
    line = line.strip()
    if not line.startswith('"'):
      continue
    mm = re.match(r'"([^"]+)"', line)
    if mm:
      entries.append(mm.group(1))
  if not entries:
    raise SystemExit('sync_cmodule_headers: ALB_CMODULE_HEADER_ENTRIES 解析为空')
  return entries


def sha256_of(path: str) -> str:
  with open(path, 'rb') as f:
    return hashlib.sha256(f.read()).hexdigest()


def source_commit(src_root: str) -> str:
  try:
    out = subprocess.run(['git', '-C', src_root, 'rev-parse', '--short', 'HEAD'],
                         capture_output=True, text=True, timeout=10)
    if out.returncode == 0:
      return out.stdout.strip()
  except (OSError, subprocess.TimeoutExpired):
    pass
  return 'unknown'


def expand_entries(entries):
  """按 CMake 清单展开成 (bundle_rel, include_name, source_rel)。

  ``${ARCH_NAME}`` 条目按四个目标架构各展开一份。同步与 ``--check`` 共用这一
  处，保证两边对"应该有哪些文件"的判断一致。
  """
  for entry in entries:
    name, _, rel = entry.partition('=')
    if not name or not rel:
      continue
    if '${ARCH_NAME}' in rel:
      for arch_dir in sorted(ARCH_HEADER_DIRS.values()):
        include_name = name.replace('${ARCH_NAME}', arch_dir)
        yield (os.path.join('arch', arch_dir, include_name), include_name,
               rel.replace('${ARCH_NAME}', arch_dir))
      continue
    yield os.path.join('common', name), name, rel


def check_sync(src_root: str, dst_root: str) -> int:
  """只读比对快照与框架头（run_host_tests.sh 的新鲜度闸门用）。"""
  expected = {}
  for bundle_rel, include_name, rel in expand_entries(parse_header_entries(src_root)):
    src = os.path.join(src_root, rel)
    if not os.path.isfile(src):
      print('sync_cmodule_headers: 清单里的头不存在: %s (%s)' % (include_name, src),
            file=sys.stderr)
      return 1
    expected[bundle_rel] = (include_name, sha256_of(src))

  manifest_path = os.path.join(dst_root, 'manifest.json')
  try:
    with open(manifest_path, 'r', encoding='utf-8') as f:
      manifest = json.load(f)
  except (OSError, ValueError):
    print('sync_cmodule_headers: 缺 %s（先跑本脚本生成快照）' % manifest_path,
          file=sys.stderr)
    return 1
  recorded = {}
  for entry in manifest.get('files') or []:
    if isinstance(entry, dict) and entry.get('path'):
      recorded[entry['path']] = entry

  problems = []
  for path in sorted(expected):
    include_name, digest = expected[path]
    entry = recorded.get(path)
    if entry is None:
      problems.append('缺 %s（CMake 清单里有 %s）' % (path, include_name))
      continue
    if entry.get('sha256') != digest:
      problems.append('旧 %s（源头内容已变）' % path)
    actual = os.path.join(dst_root, path)
    if not os.path.isfile(actual):
      problems.append('缺文件 %s' % path)
    elif sha256_of(actual) != digest:
      problems.append('内容不符 %s（快照被改动）' % path)
  for path in sorted(set(recorded) - set(expected)):
    problems.append('多余 %s（CMake 清单已无对应条目）' % path)
  # 快照目录里 manifest 未登记的文件也会被 wheel 原样打包，一并报出来。
  known = {os.path.normpath(path) for path in expected}
  known.update(os.path.normpath(path) for path in recorded)
  for dirpath, _dirnames, filenames in os.walk(dst_root):
    for name in filenames:
      relative = os.path.relpath(os.path.join(dirpath, name), dst_root)
      if os.path.normpath(relative) == 'manifest.json':
        continue
      if os.path.normpath(relative) not in known:
        problems.append('多余文件 %s（manifest 未登记）' % relative)

  if problems:
    print('sync_cmodule_headers: %s 与框架头不同步:' % dst_root, file=sys.stderr)
    for problem in problems:
      print('  - ' + problem, file=sys.stderr)
    print('  修复: 重跑 script/sync_cmodule_headers.py 并提交产物', file=sys.stderr)
    return 1
  print('sync_cmodule_headers: 同步 OK（%d 个头, source=%s）'
        % (len(expected), os.path.basename(src_root)))
  return 0


def main() -> int:
  parser = argparse.ArgumentParser(
      description='同步框架仓 CModule 虚拟头到本仓 resource/cmodule_headers/')
  parser.add_argument('--src', default=None,
                      help='框架仓根(默认 ../../, 即本仓嵌在框架仓 binding/ 下的布局)')
  parser.add_argument('--dst', default=os.path.join(ROOT, 'resource', 'cmodule_headers'),
                      help='输出目录(默认 resource/cmodule_headers)')
  parser.add_argument('--check', action='store_true',
                      help='只校验 --dst 快照与框架头是否一致（不写文件）；'
                           '默认 --src 没有框架树（开源 checkout）时自动跳过')
  args = parser.parse_args()

  # 只有显式 --src 才把"找不到框架树"当错误；默认路径缺失说明这是开源 checkout，
  # 它本来就只携带快照、不跑同步。
  explicit_src = args.src is not None
  src_root = os.path.abspath(
      args.src or os.path.normpath(os.path.join(ROOT, '..', '..')))
  dst_root = os.path.abspath(args.dst)
  if not os.path.isfile(os.path.join(src_root, 'CMakeLists.txt')):
    if args.check and not explicit_src:
      print('sync_cmodule_headers: 跳过检查（没有框架树: %s）' % src_root)
      return 0
    raise SystemExit('sync_cmodule_headers: 框架仓根不对(没有 CMakeLists.txt): %s --src 指一下' % src_root)

  if args.check:
    return check_sync(src_root, dst_root)

  entries = parse_header_entries(src_root)
  if os.path.isdir(dst_root):
    shutil.rmtree(dst_root)
  os.makedirs(dst_root)

  files = []
  for bundle_rel, include_name, rel in expand_entries(entries):
    src = os.path.join(src_root, rel)
    if not os.path.isfile(src):
      raise SystemExit('sync_cmodule_headers: 清单里的头不存在: %s' % src)
    dst = os.path.join(dst_root, bundle_rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    files.append({'name': include_name, 'path': bundle_rel, 'sha256': sha256_of(dst)})

  manifest = {
      'files': files,
      'source_commit': source_commit(src_root),
  }
  # 故意不带时间戳: 相同输入必须产出逐字节相同的 manifest（重跑零 diff，否则
  # 每次同步都产生提交噪声）; 溯源靠 source_commit 与每文件 sha256。
  with open(os.path.join(dst_root, 'manifest.json'), 'w', encoding='utf-8') as f:
    json.dump(manifest, f, ensure_ascii=False, indent=2)
    f.write('\n')
  print('sync_cmodule_headers: %d 个虚拟头 -> %s (source=%s@%s)'
        % (len(files), dst_root, os.path.basename(src_root), manifest['source_commit']))
  return 0


if __name__ == '__main__':
  sys.exit(main())
