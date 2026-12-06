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
"""Build the raw (merged) agent dexes that ship in ``resource/agent``.

Why raw dex: the agent modules are ``android.application`` modules, so gradle
emits APKs whose ``classes*.dex`` entries are deflated. Copying such an APK to
``resource/agent/app_agent.dex`` still *loads* (ART accepts zip/APK input), but
ART inflates the entries into anonymous memory: the injected process then has
no file-backed mapping of the deployed dex, so any sha256/``/proc/<pid>/maps``
based verification (e.g. the Manager's ``script/test_inject.py``) cannot see
it. A raw dex is mmapped from the file, so both the mapping and the content
check work.

This script extracts the APK's ``classes*.dex`` and merges them into a single
raw dex with d8 (the SDK's build-tools). Run it after rebuilding the agent
modules, before packing a core zip / wheel / module.

Usage:
  python3 script/build_agent_dex.py                 # both agents, debug APKs
  python3 script/build_agent_dex.py --module app_agent
  python3 script/build_agent_dex.py --apk app_agent=/path/to/app_agent-debug.apk
  python3 script/build_agent_dex.py --check         # fail if resource dexes are not raw dex
  python3 script/build_agent_dex.py --min-api 24 --release
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JAVA_ROOT = ROOT / 'albatross-java'
DEFAULT_RESOURCE = ROOT / 'resource' / 'agent'
DEFAULT_MIN_API = 26

# module 名 → resource 里的文件名
MODULES = {
  'app_agent': 'app_agent.dex',
  'system_agent': 'system_server.dex',
}


def info(message):
  print('[agent-dex] %s' % message)


def die(message):
  print('[agent-dex] 错误: %s' % message, file=sys.stderr)
  raise SystemExit(1)


def sha256_file(path):
  import hashlib
  digest = hashlib.sha256()
  with open(path, 'rb') as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
      digest.update(chunk)
  return digest.hexdigest()


def read_local_properties_sdk():
  candidates = [
    JAVA_ROOT / 'local.properties',
    ROOT / 'local.properties',
    ROOT.parent / 'AlbatrossAndroid' / 'local.properties',
    ROOT.parent / 'AlbatrossManager' / 'local.properties',
    Path.cwd() / 'local.properties',
  ]
  for path in candidates:
    if not path.is_file():
      continue
    with open(path, encoding='utf-8', errors='replace') as stream:
      for line in stream:
        line = line.strip()
        if line.startswith('sdk.dir'):
          return line.split('=', 1)[1].strip().replace('\\\\', '\\')
  return None


def find_sdk(explicit):
  candidates = []
  if explicit:
    candidates.append(explicit)
  for env in ('ANDROID_SDK_ROOT', 'ANDROID_HOME'):
    if os.environ.get(env):
      candidates.append(os.environ[env])
  local = read_local_properties_sdk()
  if local:
    candidates.append(local)
  candidates.extend([
    os.path.expanduser('~/Android/Sdk'),
    os.path.expanduser('~/Library/Android/sdk'),
    '/opt/android-sdk',
    '/usr/lib/android-sdk',
  ])
  for sdk in candidates:
    if sdk and os.path.isdir(os.path.join(sdk, 'platforms')) and os.path.isdir(
        os.path.join(sdk, 'build-tools')):
      return os.path.abspath(sdk)
  die('找不到 Android SDK（要有 platforms/ 与 build-tools/）。设 ANDROID_SDK_ROOT，'
      '或用 --sdk 指定；albatross-java/local.properties 的 sdk.dir 也会被读到。')


def version_key(name):
  parts = re.findall(r'\d+', name)
  return tuple(int(p) for p in parts[:3]) + (0 if 'rc' not in name else -1, name)


def find_build_tools(sdk, explicit):
  root = os.path.join(sdk, 'build-tools')
  if explicit:
    path = os.path.join(root, explicit)
    if not os.path.exists(os.path.join(path, 'd8')):
      die('--build-tools %s 下没有 d8（%s）' % (explicit, root))
    return path
  versions = [d for d in os.listdir(root) if os.path.exists(os.path.join(root, d, 'd8'))]
  if not versions:
    die('SDK %s 的 build-tools 里没有 d8（用 sdkmanager 装一个 build-tools）' % sdk)
  return os.path.join(root, sorted(versions, key=version_key)[-1])


def find_android_jar(sdk, explicit, min_api):
  if explicit:
    if not os.path.isfile(explicit):
      die('--android-jar 不存在: %s' % explicit)
    return explicit
  root = os.path.join(sdk, 'platforms')
  available = {}
  for name in os.listdir(root):
    match = re.match(r'android-(\d+)$', name)
    jar = os.path.join(root, name, 'android.jar')
    if match and os.path.isfile(jar):
      available[int(match.group(1))] = jar
  if not available:
    die('SDK %s 下没有可用平台（platforms/android-XX/android.jar）' % sdk)
  # d8 的 --lib 只用来解析 java.*/android.* 引用：取不低于 min-api 的最高平台
  ok = [api for api in available if api >= min_api]
  api = max(ok) if ok else max(available)
  return available[api]


def is_raw_dex(path):
  try:
    with open(path, 'rb') as stream:
      return stream.read(4) == b'dex\n'
  except OSError:
    return False


def extract_dex_entries(apk, workdir):
  """按 classes.dex / classes2.dex / ... 顺序解出 APK 里的 dex 条目。"""
  try:
    with zipfile.ZipFile(apk) as archive:
      names = [n for n in archive.namelist() if re.match(r'classes\d*\.dex$', n)]
      if not names:
        die('%s 里没有 classes*.dex 条目（不是 APK/AAR？）' % apk)
      names.sort(key=lambda n: 1 if n == 'classes.dex' else int(re.findall(r'\d+', n)[0]))
      paths = []
      for name in names:
        out = Path(workdir) / name
        out.write_bytes(archive.read(name))
        paths.append(str(out))
      return paths
  except zipfile.BadZipFile:
    die('%s 不是 zip（gradle 的 agent 产物应是 APK）' % apk)


def merge_to_raw_dex(apk, out_path, d8, android_jar, min_api):
  """APK 的 classes*.dex → 单个裸 dex；内容与现有文件一致时不重写。"""
  with tempfile.TemporaryDirectory(prefix='agent-dex-') as tmp:
    dexes = extract_dex_entries(apk, tmp)
    out_dir = Path(tmp) / 'out'
    # d8 要求输出目录已存在（"Output must be ... an existing directory"）
    out_dir.mkdir()
    command = [d8, '--min-api', str(min_api), '--lib', android_jar, '--output', str(out_dir)] + dexes
    proc = subprocess.run(command, capture_output=True, text=True)
    if proc.returncode != 0:
      sys.stderr.write(proc.stdout)
      sys.stderr.write(proc.stderr)
      die('d8 合并失败: %s' % apk)
    produced = sorted(out_dir.glob('classes*.dex'))
    if len(produced) != 1:
      die('d8 合并出 %d 个 dex（%s），需要单个裸 dex：目标类需要 dex 合并或缩小 --min-api'
          % (len(produced), ', '.join(p.name for p in produced)))
    merged = produced[0]
    if not is_raw_dex(merged):
      die('d8 产物不是裸 dex: %s' % merged)
    old_sha = sha256_file(out_path) if out_path.is_file() else None
    new_sha = sha256_file(merged)
    if old_sha == new_sha:
      info('%s 已是最新（sha256=%s）' % (out_path, new_sha[:16]))
      return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = out_path.with_name(out_path.name + '.tmp')
    shutil.copyfile(merged, tmp_dst)
    os.replace(tmp_dst, out_path)
    info('%s ← %s（%d B，raw dex，sha256=%s）'
         % (out_path.relative_to(ROOT), apk.name, out_path.stat().st_size, new_sha[:16]))
    return True


def apk_path(module, release, explicit):
  variant = 'release' if release else 'debug'
  suffix = '-release-unsigned.apk' if release else '-debug.apk'
  return Path(explicit) if explicit else (
    JAVA_ROOT / module / 'build' / 'outputs' / 'apk' / variant / ('%s%s' % (module, suffix)))


def cmd_check(targets):
  bad = []
  for module, out in targets:
    path = Path(out)
    if not path.is_file():
      bad.append('%s: 不存在（先跑 python3 script/build_agent_dex.py）' % path)
    elif not is_raw_dex(path):
      magic = path.open('rb').read(4)
      bad.append('%s: 不是裸 dex（magic=%r）。agent 模块的 gradle 产物是 APK，不要直接拷成 '
                 '.dex——ART 会把压缩的 classes*.dex 解进匿名内存，注入进程里没有该 dex 的'
                 '文件映射，按 maps/sha256 的加载校验必然失败' % (path, magic))
  if bad:
    print('[agent-dex] 校验失败:', file=sys.stderr)
    for item in bad:
      print('  ' + item, file=sys.stderr)
    return 1
  info('校验通过：%s 都是裸 dex' % ', '.join(str(out) for _, out in targets))
  return 0


def parse_args(argv=None):
  parser = argparse.ArgumentParser(
    description='把 agent APK 合并成 resource/agent 下的裸 dex（d8）',
    formatter_class=argparse.RawDescriptionHelpFormatter,
    epilog=__doc__)
  parser.add_argument('--module', choices=sorted(MODULES) + ['both'], default='both',
                      help='只处理某个 agent（默认两个都做）')
  parser.add_argument('--resource', type=Path, default=DEFAULT_RESOURCE,
                      help='输出目录（默认 resource/agent）')
  parser.add_argument('--apk', action='append', default=[], metavar='MODULE=PATH',
                      help='覆盖某个模块的 APK 路径（可多次）')
  parser.add_argument('--release', action='store_true', help='用 release 变体的 APK')
  parser.add_argument('--min-api', type=int, default=DEFAULT_MIN_API,
                      help='d8 --min-api（默认 %d）' % DEFAULT_MIN_API)
  parser.add_argument('--sdk', help='Android SDK 根目录（默认读环境变量/local.properties）')
  parser.add_argument('--build-tools', help='build-tools 版本目录名（默认最高版本）')
  parser.add_argument('--android-jar', help='d8 --lib 用的 android.jar（默认最高平台）')
  parser.add_argument('--check', action='store_true',
                      help='只校验现有 resource dex 是不是裸 dex（不构建、不写文件）')
  parser.add_argument('--dry-run', action='store_true', help='只打印将要做什么')
  return parser.parse_args(argv)


def main(argv=None):
  args = parse_args(argv)
  overrides = {}
  for item in args.apk:
    if '=' not in item:
      die('--apk 需要 MODULE=PATH 形式: %s' % item)
    module, path = item.split('=', 1)
    if module not in MODULES:
      die('--apk 的模块名只能是 %s: %s' % (', '.join(sorted(MODULES)), module))
    overrides[module] = path

  selected = sorted(MODULES) if args.module == 'both' else [args.module]
  targets = [(module, args.resource / MODULES[module]) for module in selected]

  if args.check:
    return cmd_check(targets)

  d8 = android_jar = None
  planned = []
  for module, out in targets:
    apk = apk_path(module, args.release, overrides.get(module))
    if not Path(apk).is_file():
      die('找不到 %s 的 APK: %s（先构建该模块，或用 --apk %s=PATH）' % (module, apk, module))
    planned.append((module, Path(apk), out))

  if args.dry_run:
    for module, apk, out in planned:
      info('would build %s ← %s (%s)' % (out.relative_to(ROOT), apk,
                                         'raw dex' if is_raw_dex(out) else 'NOT raw dex'))
    return 0

  sdk = find_sdk(args.sdk)
  d8 = os.path.join(find_build_tools(sdk, args.build_tools), 'd8')
  android_jar = find_android_jar(sdk, args.android_jar, args.min_api)
  info('d8=%s  android.jar=%s  min-api=%d' % (d8, android_jar, args.min_api))
  for module, apk, out in planned:
    merge_to_raw_dex(apk, out, d8, android_jar, args.min_api)
  return 0


if __name__ == '__main__':
  sys.exit(main())
