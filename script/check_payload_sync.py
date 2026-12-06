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
"""Pre-release payload consistency checks.

Catches the class of failure where the Java AAR and the native payload were
built separately and drifted apart: an AAR declares a native method that the
bundled ``libalbatross_base.so`` does not export (the caller then dies with
``UnsatisfiedLinkError`` at the first RPC/hook), or ``albatross.jar`` is older
than the AARs it is supposed to merge.

Usage:
  python3 script/check_payload_sync.py                 # check ./resource
  python3 script/check_payload_sync.py --resource DIR
  python3 script/check_payload_sync.py --strict        # cross-repo so mismatch is fatal
"""
import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RESOURCE_DIR = ROOT / 'resource'
DEFAULT_ANDROID_REPO = ROOT.parent / 'AlbatrossAndroid'

AAR_NAMES = ('annotation-release.aar', 'core-release.aar', 'server-release.aar', 'ocean-release.aar')
NATIVE_CLASSES = ('qing.albatross.nativehook.AlbNative', 'qing.albatross.server.UnixRpcServer')


def resource_namespace(root: Path) -> str:
  """发布构建写在 resource/namespace.json 的 Java 包命名空间（缺省 canonical）。"""
  manifest = root / 'namespace.json'
  try:
    value = json.loads(manifest.read_text(encoding='utf-8')).get('namespace')
  except (OSError, ValueError):
    return 'qing.albatross'
  return (value or 'qing.albatross').strip().strip('.') or 'qing.albatross'


def native_classes(root: Path) -> tuple[str, ...]:
  """按 resource 的命名空间派生原生类名：改名构建后 canonical 名字在 jar 里不存在。"""
  namespace = resource_namespace(root)
  return (f'{namespace}.nativehook.AlbNative', f'{namespace}.server.UnixRpcServer')
AGENT_DEXES = ('agent/app_agent.dex', 'agent/system_server.dex')
IGNORED_CLASS_NAMES = ('R.class', 'BuildConfig.class')


def _sha256(path: Path) -> str:
  digest = hashlib.sha256()
  with open(path, 'rb') as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
      digest.update(chunk)
  return digest.hexdigest()


def _is_ignored_class(name: str) -> bool:
  base = name.rsplit('/', 1)[-1]
  return base in IGNORED_CLASS_NAMES or base.startswith('R$')


def _zip_classes(blob: bytes) -> set[str]:
  classes = set()
  with zipfile.ZipFile(io.BytesIO(blob)) as archive:
    for name in archive.namelist():
      if not name.endswith('.class'):
        continue
      if _is_ignored_class(name):
        continue
      classes.add(name)
  return classes


def _aar_classes(path: Path) -> set[str]:
  with zipfile.ZipFile(path) as archive:
    try:
      jar = archive.read('classes.jar')
    except KeyError:
      return set()
  return _zip_classes(jar)


def _jar_classes(path: Path) -> set[str]:
  with open(path, 'rb') as stream:
    return _zip_classes(stream.read())


def _native_methods(jar: Path, javap: str, classes=NATIVE_CLASSES) -> dict[str, list[str]]:
  """Return {class: [native method names]} using javap (JDK required)."""
  result = {}
  for class_name in classes:
    try:
      output = subprocess.check_output(
          [javap, '-p', '-classpath', str(jar), class_name],
          stderr=subprocess.STDOUT, text=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
      continue
    names = []
    for line in output.splitlines():
      if ' native ' not in line:
        continue
      match = re.search(r'\bnative\b[^(;]*?\b(\w+)\s*\(', line)
      if match:
        names.append(match.group(1))
    if names:
      result[class_name] = names
  return result


def find_javap() -> str | None:
  javap = shutil.which('javap')
  if javap:
    return javap
  java_home = Path(sys.prefix)
  candidate = java_home / 'bin' / 'javap'
  return str(candidate) if candidate.is_file() else None


def check_payload(root: Path, android_repo: Path | None = None, strict: bool = False,
                  javap: str | None = None, check_native: bool = True):
  """Return (errors, warnings) for one resource directory."""
  errors = []
  warnings = []
  jar_dir = root / 'jar'
  jar = jar_dir / 'albatross.jar'

  if not jar.is_file():
    errors.append(f'missing merged compile artifact: {jar}')
    return errors, warnings

  jar_classes = _jar_classes(jar)

  # 1. albatross.jar must contain every class from the AARs it claims to merge.
  for name in AAR_NAMES:
    aar = jar_dir / name
    if not aar.is_file():
      continue
    classes = _aar_classes(aar)
    missing = sorted(classes - jar_classes)
    if missing:
      preview = ', '.join(missing[:5]) + (' ...' if len(missing) > 5 else '')
      errors.append(f'{name}: {len(missing)} class(es) missing from albatross.jar: {preview}')

  # 2. Every native method declared by the AAR must exist in every bundled .so.
  if check_native:
    javap_path = javap or find_javap()
    if javap_path is None:
      warnings.append('javap not found; skipped AAR↔so native method check')
    else:
      natives = _native_methods(jar, javap_path, native_classes(root))
      if not natives:
        warnings.append('no native methods found via javap; AAR↔so check skipped')
      for so in sorted((root / 'jniLibs').glob('*/libalbatross_base.so')):
        blob = so.read_bytes()
        missing = [(cls, method) for cls, methods in natives.items()
                   for method in methods if method.encode() not in blob]
        if missing:
          preview = ', '.join(f'{cls.rsplit(".", 1)[-1]}.{method}' for cls, method in missing[:5])
          errors.append(f'{so.relative_to(root)}: native method(s) not found in so: {preview}')

  # 3. Agent payloads must be raw dex files. The agent modules build APKs; copying one
  #    over agent/app_agent.dex still loads (ART accepts zip input), but ART inflates the
  #    deflated classes*.dex entries into anonymous memory -- the injected process then has
  #    no file-backed mapping of the deployed dex, so sha256/maps based verification
  #    (Manager script/test_inject.py) cannot see it. Generate with build_agent_dex.py.
  for relative in AGENT_DEXES:
    dex = root / relative
    if not dex.is_file():
      continue
    with open(dex, 'rb') as stream:
      magic = stream.read(4)
    if magic != b'dex\n':
      errors.append(f'{relative}: not a raw dex (magic={magic!r}); an APK/zip still loads, '
                    'but ART inflates its classes*.dex into anonymous memory, so the target '
                    'process has no file-backed mapping and maps/sha256 based verification '
                    'fails. Build it with script/build_agent_dex.py')

  # 4. Open-source repos must ship the same AAR payload. Different so build flags
  #    are allowed unless --strict; the JNI-surface check above is the hard gate.
  if android_repo is not None and android_repo.is_dir():
    release = android_repo / 'release'
    # 改名载荷（resource/namespace.json 不是 canonical）与 canonical 构建的
    # AlbatrossAndroid release 资产天然不同：跨仓字节比较降级为告警，不能当失败。
    namespaced = resource_namespace(root) != 'qing.albatross'
    for name in AAR_NAMES:
      ours = jar_dir / name
      theirs = release / name
      if ours.is_file() and theirs.is_file() and _sha256(ours) != _sha256(theirs):
        message = (f'{name}: AlbatrossServer and AlbatrossAndroid ship different AARs '
                   f'({_sha256(ours)[:12]} != {_sha256(theirs)[:12]})')
        if namespaced:
          warnings.append(message + ' (namespaced payload vs canonical AlbatrossAndroid)')
        else:
          errors.append(message)
    for so in sorted((root / 'jniLibs').glob('*/libalbatross_base.so')):
      relative = so.relative_to(root / 'jniLibs')
      theirs = release / 'jniLibs' / relative
      if theirs.is_file() and _sha256(so) != _sha256(theirs):
        message = (f'{relative}: so differs between AlbatrossServer and AlbatrossAndroid '
                   f'({_sha256(so)[:12]} != {_sha256(theirs)[:12]}); build flags may differ')
        if namespaced:
          warnings.append(message + ' (namespaced payload)')
        else:
          (errors if strict else warnings).append(message)

  return errors, warnings


def parse_args(argv=None):
  parser = argparse.ArgumentParser(description='Check Java AAR / native so payload consistency.')
  parser.add_argument('--resource', type=Path,
                      default=Path(DEFAULT_RESOURCE_DIR),
                      help='resource directory to check')
  parser.add_argument('--android-repo', type=Path, default=DEFAULT_ANDROID_REPO,
                      help='sibling AlbatrossAndroid checkout (cross-repo payload comparison)')
  parser.add_argument('--strict', action='store_true',
                      help='treat a cross-repo .so byte mismatch as an error')
  parser.add_argument('--no-native', action='store_true',
                      help='skip the javap AAR↔so native method check')
  parser.add_argument('--quiet', action='store_true', help='only print problems')
  return parser.parse_args(argv)


def main(argv=None) -> int:
  args = parse_args(argv)
  errors, warnings = check_payload(args.resource, args.android_repo, args.strict,
                                   check_native=not args.no_native)
  if not args.quiet:
    print(f'payload: {args.resource}')
  for warning in warnings:
    print(f'[warn] {warning}')
  for error in errors:
    print(f'[error] {error}')
  if errors:
    print(f'payload consistency: FAILED ({len(errors)} error(s))')
    return 1
  if not args.quiet:
    print('payload consistency: OK')
  return 0


if __name__ == '__main__':
  sys.exit(main())
