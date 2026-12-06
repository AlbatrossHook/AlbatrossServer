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
"""Build resource/jar/albatross.jar from all plugin compileOnly dependencies.

Plugins only need one compile-only artifact.  The jar merges:

  * annotation/core/server/ocean release AARs from resource/jar
  * agent_lib_common + app_agent_lib release AARs produced by albatross-java

It contains only ``.class`` files under the framework packages (no R,
BuildConfig or META-INF), and is used by ``albatross build-plugin``
and by plugin Gradle projects via ``compileOnly(files(".../albatross.jar"))``.

Usage:
  python3 script/build_albatross_jar.py                 # build deps + jar
  python3 script/build_albatross_jar.py --no-build      # merge existing outputs
  python3 script/build_albatross_jar.py --output /tmp/albatross.jar
  cd albatross-java && ./gradlew albatrossJar           # Gradle wrapper task
"""
import argparse
import io
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RESOURCE = ROOT / 'resource'
DEFAULT_JAVA_DIR = ROOT / 'albatross-java'
JAR_NAME = 'albatross.jar'

RESOURCE_MODULES = ('annotation', 'core', 'server', 'ocean')
AGENT_MODULES = ('agent_lib_common', 'app_agent_lib')
REQUIRED_CLASSES = (
  'qing/albatross/agent/AlbatrossPlugin.class',
  'qing/albatross/core/Albatross.class',
  'qing/albatross/server/UnixRpcInstance.class',
)
EXCLUDED_CLASS = re.compile(r'(^|/)(R(\$[^/]*)?|BuildConfig)\.class$')


def log(message: str) -> None:
  print(f'[albatross-jar] {message}', flush=True)


def fail(message: str) -> None:
  print(f'[albatross-jar] error: {message}', file=sys.stderr, flush=True)
  raise SystemExit(1)


def run(cmd, cwd: Path) -> None:
  log('$ ' + ' '.join(str(item) for item in cmd))
  proc = subprocess.run(cmd, cwd=str(cwd))
  if proc.returncode != 0:
    fail(f'command failed ({proc.returncode}): {" ".join(str(item) for item in cmd)}')


def build_agent_modules(java_dir: Path, gradlew: Path) -> None:
  if not gradlew.is_file():
    fail(f'gradlew not found: {gradlew}')
  run([str(gradlew), ':agent_lib_common:assembleRelease', ':app_agent_lib:assembleRelease',
       '--console=plain'], java_dir)


def _aar_classes(aar: Path) -> bytes:
  try:
    with zipfile.ZipFile(aar) as archive:
      if 'classes.jar' not in archive.namelist():
        fail(f'{aar} has no classes.jar')
      return archive.read('classes.jar')
  except (OSError, zipfile.BadZipFile) as exc:
    fail(f'cannot read {aar}: {exc}')


def _find_agent_jar(java_dir: Path, module: str) -> Path:
  candidates = [
    java_dir / module / 'build' / 'outputs' / 'aar' / f'{module}-release.aar',
    java_dir / module / 'build' / 'intermediates' / 'compile_library_classes_jar' / 'release'
    / 'bundleLibCompileToJarRelease' / 'classes.jar',
    java_dir / module / 'build' / 'intermediates' / 'compile_library_classes_jar' / 'debug'
    / 'bundleLibCompileToJarDebug' / 'classes.jar',
  ]
  for path in candidates:
    if path.is_file():
      return path
  fail(f'no compiled classes for {module} under {java_dir / module / "build"}; '
       'run without --no-build (or ./gradlew :%s:assembleRelease)' % module)


def _resource_aar(resource: Path, module: str) -> Path:
  jar_dir = resource / 'jar'
  candidates = sorted(jar_dir.glob(f'{module}*.aar'))
  if not candidates:
    fail(f'resource AAR not found for {module} under {jar_dir}')
  return candidates[0]


def _add_classes(entries: dict, data: bytes, label: str, conflicts: list) -> None:
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      for info in archive.infolist():
        name = info.filename
        if info.is_dir() or not name.endswith('.class'):
          continue
        if name.startswith('META-INF/') or EXCLUDED_CLASS.search(name):
          continue
        content = archive.read(info)
        previous = entries.get(name)
        if previous is not None:
          if previous != content:
            conflicts.append((name, label))
          continue
        entries[name] = content
  except zipfile.BadZipFile as exc:
    fail(f'cannot read classes from {label}: {exc}')


def merge_inputs(inputs) -> dict:
  entries = {}
  conflicts = []
  for label, data in inputs:
    _add_classes(entries, data, label, conflicts)
  if conflicts:
    detail = ', '.join(f'{name} ({label})' for name, label in conflicts[:8])
    fail(f'conflicting duplicate classes: {detail}')
  missing = [name for name in REQUIRED_CLASSES if name not in entries]
  if missing:
    fail(f'merged jar is missing required classes: {missing}')
  if not any(name.startswith('qing/albatross/annotation/') for name in entries):
    fail('merged jar has no annotation classes')
  return entries


def write_jar(entries: dict, output: Path) -> None:
  output.parent.mkdir(parents=True, exist_ok=True)
  fd, temporary = tempfile.mkstemp(prefix='.albatross-jar-', dir=str(output.parent))
  os.close(fd)
  temporary = Path(temporary)
  try:
    with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
      for name in sorted(entries):
        info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        archive.writestr(info, entries[name])
    temporary.replace(output)
    os.chmod(output, 0o644)
  finally:
    temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(
    description='Build resource/jar/albatross.jar with all plugin compileOnly dependencies.',
  )
  parser.add_argument('--resource', type=Path, default=DEFAULT_RESOURCE,
                      help='resource directory containing jar/*.aar (default: %(default)s)')
  parser.add_argument('--java-dir', type=Path, default=DEFAULT_JAVA_DIR,
                      help='albatross-java Gradle project (default: %(default)s)')
  parser.add_argument('--output', type=Path,
                      help='output jar (default: <resource>/jar/albatross.jar)')
  parser.add_argument('--gradlew', type=Path,
                      help='gradlew executable (default: <java-dir>/gradlew)')
  parser.add_argument('--no-build', action='store_true',
                      help='reuse the existing albatross-java build outputs')
  args = parser.parse_args(argv)

  resource = args.resource.expanduser().resolve()
  java_dir = args.java_dir.expanduser().resolve()
  output = (args.output.expanduser().resolve()
            if args.output else resource / 'jar' / JAR_NAME)
  gradlew = (args.gradlew.expanduser().resolve()
             if args.gradlew else java_dir / 'gradlew')
  if not args.no_build:
    build_agent_modules(java_dir, gradlew)

  inputs = []
  for module in RESOURCE_MODULES:
    aar = _resource_aar(resource, module)
    inputs.append((str(aar), _aar_classes(aar)))
  for module in AGENT_MODULES:
    compiled = _find_agent_jar(java_dir, module)
    if compiled.suffix == '.aar':
      data = _aar_classes(compiled)
    else:
      data = compiled.read_bytes()
    inputs.append((str(compiled), data))

  entries = merge_inputs(inputs)
  write_jar(entries, output)
  size = output.stat().st_size
  log(f'wrote {output} ({len(entries)} classes, {size / (1024 * 1024):.1f} MiB)')
  log('inputs: ' + ', '.join(label for label, _ in inputs))
  log('plugin Gradle: compileOnly(files(".../resource/jar/albatross.jar"))')
  log('CLI: albatross build-plugin ... (uses albatross.jar automatically)')
  return 0


if __name__ == '__main__':
  sys.exit(main())
