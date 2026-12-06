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
"""Collect git/payload provenance for albatross-server builds.

The wheel is built from three independent repositories:

  * albatross-server  (this checkout: Python/CLI)
  * albatross         (native library/server)
  * albatross-android (agent dex, AARs, albatross.jar)

and may reuse a prebuilt ``resource/`` payload.  A single version string cannot
represent that safely, so this module writes a JSON manifest instead:

  resource/build_info.json          # written by update_resource.py
  albatross/_build_info.json        # written by build_wheel.py / setup.py

The runtime side (``albatross build-info``) reads the packaged copy.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = 1
ENV_PREFIX = {
  'server': 'ALBATROSS_SERVER',
  'framework': 'ALBATROSS_FRAMEWORK',
  'android': 'ALBATROSS_ANDROID',
}
PAYLOAD_PATTERNS = (
  'jniLibs/*/albatross_server',
  'jniLibs/*/libalbatross_base.so',
  'agent/*.dex',
  'jar/albatross.jar',
  'plugins/*',
)
MANIFEST_NAME = 'build_info.json'


def _env(environ=None) -> dict:
  return dict(os.environ if environ is None else environ)


def _env_bool(value) -> bool | None:
  if value is None:
    return None
  return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _git(path: Path, *args: str) -> str | None:
  try:
    proc = subprocess.run(
      ['git', '-C', str(path), *args],
      capture_output=True, text=True, errors='replace',
    )
  except OSError:
    return None
  if proc.returncode != 0:
    return None
  return proc.stdout.strip()


def git_info(path, role: str, environ=None) -> dict:
  """Return commit/describe/branch/dirty for one repository."""
  environ = _env(environ)
  prefix = ENV_PREFIX.get(role, f'ALBATROSS_{role.upper()}')
  info = {
    'repo': Path(path).name if path else None,
    'source': 'unknown',
    'commit': None,
    'describe': None,
    'branch': None,
    'dirty': None,
  }
  root = Path(path).expanduser() if path else None
  if root and (root / '.git').exists():
    commit = _git(root, 'rev-parse', '--short=12', 'HEAD')
    if commit:
      status = _git(root, 'status', '--porcelain', '--untracked-files=normal')
      info.update(
        source='git',
        commit=commit,
        describe=_git(root, 'describe', '--tags', '--always', '--dirty'),
        branch=_git(root, 'rev-parse', '--abbrev-ref', 'HEAD'),
        dirty=bool(status),
      )
  env_commit = environ.get(f'{prefix}_COMMIT')
  if env_commit:
    info.update(
      source='env',
      commit=env_commit.strip(),
      describe=(environ.get(f'{prefix}_DESCRIBE') or '').strip() or env_commit.strip(),
      branch=(environ.get(f'{prefix}_BRANCH') or '').strip() or None,
      dirty=_env_bool(environ.get(f'{prefix}_DIRTY')),
    )
  return info


def sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  with open(path, 'rb') as fp:
    for chunk in iter(lambda: fp.read(1024 * 1024), b''):
      digest.update(chunk)
  return digest.hexdigest()


def payload_files(resource_root, *, include_manifest: bool = False) -> dict:
  root = Path(resource_root)
  files = {}
  if not root.is_dir():
    return {'files': files, 'total_files': 0, 'total_bytes': 0}
  for pattern in PAYLOAD_PATTERNS:
    for path in sorted(root.glob(pattern)):
      if not path.is_file():
        continue
      relative = path.relative_to(root).as_posix()
      if not include_manifest and relative == MANIFEST_NAME:
        continue
      files[relative] = {'sha256': sha256_file(path), 'size': path.stat().st_size}
  return {
    'files': files,
    'total_files': len(files),
    'total_bytes': sum(item['size'] for item in files.values()),
  }


def verify_payload(resource_root, manifest) -> list[str]:
  """Return a list of human-readable mismatches against a manifest."""
  expected = ((manifest or {}).get('payload') or {}).get('files') or {}
  if not expected:
    return []
  actual = payload_files(resource_root)['files']
  errors = []
  for relative, value in sorted(expected.items()):
    if relative not in actual:
      errors.append(f'missing {relative}')
    elif value.get('sha256') and actual[relative]['sha256'] != value['sha256']:
      errors.append(f'changed {relative}')
  for relative in sorted(set(actual) - set(expected)):
    if relative != MANIFEST_NAME:
      errors.append(f'unexpected {relative}')
  return errors


def make_payload_manifest(resource_root, framework_root, android_root, *,
                          build_type: str = 'release', environ=None) -> dict:
  return {
    'schema': SCHEMA,
    'framework': git_info(framework_root, 'framework', environ),
    'android': git_info(android_root, 'android', environ),
    'payload': payload_files(resource_root),
    'build_type': build_type,
    'built_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
  }


def discover_roots(server_root, resource_manifest=None, environ=None) -> tuple[Path | None, Path | None]:
  """Best-effort framework/android roots for internal and open checkouts."""
  environ = _env(environ)
  server_root = Path(server_root).resolve()
  framework = environ.get('ALBATROSS_FRAMEWORK_ROOT')
  if framework:
    framework = Path(framework).expanduser()
  else:
    candidate = server_root.parents[1] if len(server_root.parents) > 1 else None
    if candidate and ((candidate / 'src').is_dir() and (candidate / 'include').is_dir()):
      framework = candidate
  android = environ.get('ALBATROSS_ANDROID_ROOT')
  if android:
    android = Path(android).expanduser()
  else:
    candidates = []
    if framework:
      candidates.append(framework / 'java' / 'albatross-android')
    candidates.append(server_root.parent / 'AlbatrossAndroid')
    for candidate in candidates:
      if candidate.is_dir():
        android = candidate
        break
  return framework, android


def make_wheel_manifest(server_root, version: str, resource_root=None, *,
                        resource_manifest=None, environ=None,
                        build_script: str = 'script/build_wheel.py') -> dict:
  environ = _env(environ)
  server_root = Path(server_root).resolve()
  framework, android = discover_roots(server_root, resource_manifest, environ)
  manifest = resource_manifest or {}
  info = {
    'schema': SCHEMA,
    'distribution': 'albatross-server',
    'version': version,
    'server': git_info(server_root, 'server', environ),
    'framework': manifest.get('framework') or git_info(framework, 'framework', environ),
    'android': manifest.get('android') or git_info(android, 'android', environ),
    'build': {
      'script': build_script,
      'python': sys.version.split()[0],
      'built_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    },
  }
  if resource_root is not None:
    actual = payload_files(resource_root)
    expected = (manifest.get('payload') or {}).get('files') or {}
    info['payload'] = {
      'source': 'resource-manifest' if expected else 'resource',
      'total_files': actual['total_files'],
      'total_bytes': actual['total_bytes'],
      'files': actual['files'],
    }
    if manifest.get('built_at'):
      info['payload']['built_at'] = manifest['built_at']
  return info


def local_version(version: str, info: dict) -> str:
  """PEP 440 local version for development builds (not for PyPI)."""
  parts = []
  dirty = False
  for role, label in (('framework', 'alb'), ('android', 'and'), ('server', 'srv')):
    item = (info.get(role) or {})
    commit = (item.get('commit') or '').strip().lower()
    if commit:
      parts.append(f'{label}.{commit[:7]}')
    dirty = dirty or bool(item.get('dirty'))
  if not parts:
    return version
  if dirty:
    parts.append('dirty')
  return f'{version}+{".".join(parts)}'


def read_json(path) -> dict | None:
  try:
    value = json.loads(Path(path).read_text(encoding='utf-8'))
  except (OSError, ValueError):
    return None
  return value if isinstance(value, dict) else None


def write_json(path, data) -> None:
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_name(path.name + '.tmp')
  temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
  temporary.replace(path)
