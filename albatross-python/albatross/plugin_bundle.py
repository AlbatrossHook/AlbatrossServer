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
"""Plugin bundle, repository index and local store archive formats.

A repository is a static directory::

    index.json
    plugins/<name>/<version>/<name>-<version>.zip

A bundle is a zip holding ``plugin.json`` plus at least one of ``plugin.dex``
and ``plugin.apk``.  Every artifact is addressed by SHA-256.  Extraction only
writes entries declared in ``plugin.json`` (never archive-controlled paths),
so a hostile bundle cannot escape its target directory.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from .exceptions import PluginRepoError

REPO_SCHEMA = 'albatross-plugin-repo/1'
PLUGIN_SCHEMA = 'albatross-plugin/1'
STORE_SCHEMA = 'albatross-plugin-store/1'

NAME_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
VERSION_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$')
SHA256_PATTERN = re.compile(r'^[0-9a-f]{64}$')
LIB_NAME_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.so$')
ABIS = ('arm64-v8a', 'armeabi-v7a', 'x86_64', 'x86')

MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_ENTRY_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 64
# Fixed timestamp keeps bundle hashes reproducible across publishes.
ZIP_TIMESTAMP = (2020, 1, 1, 0, 0, 0)


def sha256_file(path) -> str:
  digest = hashlib.sha256()
  try:
    with open(path, 'rb') as fp:
      for chunk in iter(lambda: fp.read(1024 * 1024), b''):
        digest.update(chunk)
  except OSError as exc:
    raise PluginRepoError(f'cannot read {path}: {exc}') from exc
  return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def validate_name(name) -> str:
  if not isinstance(name, str) or not NAME_PATTERN.match(name):
    raise PluginRepoError(
      f'invalid plugin name {name!r}: use 1-64 chars of A-Z a-z 0-9 . _ - '
      '(must not start with a separator)')
  return name


def validate_version(version) -> str:
  if not isinstance(version, str) or not VERSION_PATTERN.match(version):
    raise PluginRepoError(
      f'invalid plugin version {version!r}: use 1-64 chars of A-Z a-z 0-9 . _ + -')
  return version


def version_key(version: str):
  """Comparable key: numeric prefixes, release sorts after its pre-releases.

  Semver build metadata (``1.0.0+build``) is ignored for ordering, matching the
  Java client; the version string itself still identifies the artifact.
  """
  core = str(version).split('+', 1)[0]
  parts = re.split(r'[._-]', core)
  numbers: list[int] = []
  suffix: tuple[str, ...] = ()
  for index, part in enumerate(parts):
    if part.isdigit():
      numbers.append(int(part))
      continue
    suffix = tuple(parts[index:])
    break
  return (tuple(numbers), 0 if suffix else 1, suffix)


def read_json(path) -> dict | None:
  try:
    data = json.loads(Path(path).read_text(encoding='utf-8'))
  except (OSError, ValueError):
    return None
  return data if isinstance(data, dict) else None


def atomic_write_json(path, data) -> None:
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=str(path.parent),
                                       prefix=path.name + '.', suffix='.tmp', delete=False)
  try:
    json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)
    handle.write('\n')
    handle.close()
    os.replace(handle.name, path)
  except Exception:
    try:
      handle.close()
    finally:
      try:
        os.unlink(handle.name)
      except OSError:
        pass
    raise


def make_artifact(archive_path: str, source) -> dict:
  source = Path(source)
  try:
    size = source.stat().st_size
  except OSError as exc:
    raise PluginRepoError(f'cannot read {source}: {exc}') from exc
  return {'path': archive_path, 'sha256': sha256_file(source), 'size': size}


def _check_relative_path(value, field: str) -> str:
  if not isinstance(value, str) or not value:
    raise PluginRepoError(f'{field}: artifact path must be a non-empty string')
  normalized = value.replace('\\', '/')
  parts = normalized.split('/')
  if normalized.startswith('/') or any(part in ('', '.', '..') for part in parts):
    raise PluginRepoError(f'{field}: unsafe artifact path {value!r}')
  return normalized


def _artifact(data, field: str) -> dict | None:
  if data is None:
    return None
  if not isinstance(data, dict):
    raise PluginRepoError(f'{field}: expected an object with path/sha256/size')
  path = _check_relative_path(data.get('path'), field)
  digest = data.get('sha256')
  if not isinstance(digest, str) or not SHA256_PATTERN.match(digest):
    raise PluginRepoError(f'{field}: sha256 must be 64 lowercase hex chars')
  size = data.get('size')
  if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_ENTRY_BYTES:
    raise PluginRepoError(f'{field}: size must be an integer between 0 and {MAX_ENTRY_BYTES}')
  return {'path': path, 'sha256': digest, 'size': size}


def _lib_artifact(data, field: str) -> dict:
  entry = _artifact(data, field)
  if entry is None:
    raise PluginRepoError(f'{field}: expected a library artifact')
  abi = data.get('abi')
  if abi not in ABIS:
    raise PluginRepoError(f'{field}: abi must be one of {", ".join(ABIS)}')
  name = entry['path'].rsplit('/', 1)[-1]
  if not LIB_NAME_PATTERN.match(name):
    raise PluginRepoError(f'{field}: library must be a .so file, got {name!r}')
  entry['abi'] = abi
  return entry


def normalize_targets(value) -> tuple[str, ...]:
  if value is None:
    return ()
  if isinstance(value, str):
    items = value.replace(',', ' ').split()
  else:
    items = [str(item) for item in value]
  return tuple(item.strip() for item in items if item and item.strip())


def validate_manifest(data, source: str = 'plugin.json') -> dict:
  """Validate a ``plugin.json``/index version object and normalize defaults."""
  if not isinstance(data, dict):
    raise PluginRepoError(f'{source}: expected a JSON object')
  schema = data.get('schema')
  if schema != PLUGIN_SCHEMA:
    raise PluginRepoError(f'{source}: unsupported schema {schema!r} (expected {PLUGIN_SCHEMA})')
  name = validate_name(data.get('name'))
  version = validate_version(data.get('version'))
  plugin_class = data.get('plugin_class')
  if plugin_class is not None:
    if not isinstance(plugin_class, str) or not plugin_class.strip():
      raise PluginRepoError(f'{source}: plugin_class must be a dotted class name or null')
    plugin_class = plugin_class.strip()
  min_api = data.get('min_api', 26)
  if not isinstance(min_api, int) or isinstance(min_api, bool) or min_api < 1:
    raise PluginRepoError(f'{source}: min_api must be a positive integer')
  artifacts = data.get('artifacts') or {}
  if not isinstance(artifacts, dict):
    raise PluginRepoError(f'{source}: artifacts must be an object')
  dex = _artifact(artifacts.get('dex'), f'{source}.artifacts.dex')
  apk = _artifact(artifacts.get('apk'), f'{source}.artifacts.apk')
  libs = artifacts.get('libs') or []
  if not isinstance(libs, list):
    raise PluginRepoError(f'{source}: artifacts.libs must be a list')
  libs = [_lib_artifact(item, f'{source}.artifacts.libs[{index}]')
          for index, item in enumerate(libs)]
  if dex is None and apk is None:
    raise PluginRepoError(f'{source}: bundle needs plugin.dex or plugin.apk')
  seen = set()
  for item in ([dex] if dex else []) + ([apk] if apk else []) + libs:
    if item['path'] in seen:
      raise PluginRepoError(f'{source}: duplicate artifact path {item["path"]!r}')
    seen.add(item['path'])
  return {
    'schema': PLUGIN_SCHEMA,
    'name': name,
    'version': version,
    'plugin_class': plugin_class,
    'min_api': min_api,
    'description': str(data.get('description') or ''),
    'author': str(data.get('author') or ''),
    'targets': normalize_targets(data.get('targets')),
    'support': str(data.get('support') or ''),
    'artifacts': {'dex': dex, 'apk': apk, 'libs': libs},
  }


@dataclasses.dataclass
class PluginBundle:
  name: str
  version: str
  plugin_class: str | None = None
  min_api: int = 26
  description: str = ''
  author: str = ''
  targets: tuple[str, ...] = ()
  support: str = ''
  dex: dict | None = None
  apk: dict | None = None
  libs: tuple[dict, ...] = ()
  path: str | None = None
  sha256: str | None = None
  size: int = 0

  @classmethod
  def from_manifest(cls, data, source: str = 'plugin.json') -> 'PluginBundle':
    manifest = validate_manifest(data, source)
    artifacts = manifest['artifacts']
    return cls(
      name=manifest['name'],
      version=manifest['version'],
      plugin_class=manifest['plugin_class'],
      min_api=manifest['min_api'],
      description=manifest['description'],
      author=manifest['author'],
      targets=manifest['targets'],
      support=manifest['support'],
      dex=artifacts['dex'],
      apk=artifacts['apk'],
      libs=tuple(artifacts['libs']),
    )

  @property
  def artifacts(self) -> list[dict]:
    items = ([self.dex] if self.dex else []) + ([self.apk] if self.apk else []) + list(self.libs)
    return items

  def injection_artifact(self) -> dict | None:
    return self.dex or self.apk

  def lib_abis(self) -> list[str]:
    return sorted({item['abi'] for item in self.libs})

  def to_dict(self) -> dict:
    return {
      'name': self.name,
      'version': self.version,
      'plugin_class': self.plugin_class,
      'min_api': self.min_api,
      'description': self.description,
      'author': self.author,
      'targets': list(self.targets),
      'support': self.support,
      'artifacts': {
        'dex': self.dex,
        'apk': self.apk,
        'libs': list(self.libs),
      },
      'bundle': {'path': self.path, 'sha256': self.sha256, 'size': self.size},
    }


def is_bundle_zip(path) -> bool:
  """True when the zip has a root plugin.json (a plugin bundle, not a source archive)."""
  try:
    with zipfile.ZipFile(path) as archive:
      return 'plugin.json' in archive.namelist()
  except (OSError, zipfile.BadZipFile):
    return False


def read_bundle(path) -> PluginBundle:
  """Read a bundle zip and verify every declared artifact's SHA-256."""
  path = Path(path)
  try:
    size = path.stat().st_size
  except OSError as exc:
    raise PluginRepoError(f'cannot read bundle {path}: {exc}') from exc
  if size > MAX_BUNDLE_BYTES:
    raise PluginRepoError(f'bundle {path} is too large ({size} bytes)')
  if not zipfile.is_zipfile(path):
    raise PluginRepoError(f'{path} is not a plugin bundle zip')
  try:
    with zipfile.ZipFile(path) as archive:
      names = archive.namelist()
      if len(names) > MAX_ENTRIES:
        raise PluginRepoError(f'bundle {path} has too many entries ({len(names)})')
      if len(set(names)) != len(names):
        raise PluginRepoError(f'bundle {path} has duplicate entries')
      try:
        manifest_bytes = archive.read('plugin.json')
      except KeyError:
        raise PluginRepoError(f'bundle {path} is missing plugin.json') from None
      if len(manifest_bytes) > MAX_ENTRY_BYTES:
        raise PluginRepoError(f'bundle {path}: plugin.json is too large')
      try:
        manifest = json.loads(manifest_bytes.decode('utf-8'))
      except (UnicodeDecodeError, ValueError) as exc:
        raise PluginRepoError(f'bundle {path}: invalid plugin.json: {exc}') from exc
      bundle = PluginBundle.from_manifest(manifest, f'{path}:plugin.json')
      available = set(names)
      for item in bundle.artifacts:
        if item['path'] not in available:
          raise PluginRepoError(f'bundle {path} is missing {item["path"]}')
        data = archive.read(item['path'])
        if len(data) != item['size']:
          raise PluginRepoError(
            f'bundle {path}: {item["path"]} size mismatch '
            f'(manifest {item["size"]}, archive {len(data)})')
        if sha256_bytes(data) != item['sha256']:
          raise PluginRepoError(
            f'bundle {path}: {item["path"]} sha256 mismatch (corrupted or tampered)')
  except zipfile.BadZipFile as exc:
    raise PluginRepoError(f'{path} is not a valid zip: {exc}') from exc
  bundle.path = str(path.resolve())
  bundle.sha256 = sha256_file(path)
  bundle.size = size
  return bundle


def extract_bundle(path, destination) -> PluginBundle:
  """Extract only the artifacts recorded in plugin.json, verifying each one.

  ``<artifact>.json`` sidecars travel with the bundle but are not part of the
  verified artifact list: they are copied as-is (size-capped) so the plugin_*
  metadata recorded at build time survives installation.
  """
  bundle = read_bundle(path)
  destination = Path(destination)
  destination.mkdir(parents=True, exist_ok=True)
  with zipfile.ZipFile(bundle.path) as archive:
    names = set(archive.namelist())
    manifest_bytes = archive.read('plugin.json')
    for item in bundle.artifacts:
      data = archive.read(item['path'])
      if sha256_bytes(data) != item['sha256']:
        raise PluginRepoError(f'{bundle.path}: {item["path"]} sha256 mismatch')
      target = destination / item['path']
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_bytes(data)
      sidecar = item['path'] + '.json'
      if sidecar in names:
        raw = archive.read(sidecar)
        if len(raw) <= MAX_ENTRY_BYTES:
          (destination / sidecar).write_bytes(raw)
  (destination / 'plugin.json').write_bytes(manifest_bytes)
  return bundle


def build_bundle(destination, manifest: dict, files: dict[str, Path]) -> dict:
  """Write a reproducible bundle zip; ``manifest`` must already carry artifacts."""
  destination = Path(destination)
  destination.parent.mkdir(parents=True, exist_ok=True)
  normalized = validate_manifest(manifest, str(destination))
  declared = {item['path'] for item in
              ([normalized['artifacts']['dex']] if normalized['artifacts']['dex'] else []) +
              ([normalized['artifacts']['apk']] if normalized['artifacts']['apk'] else []) +
              normalized['artifacts']['libs']}
  missing = declared - set(files)
  if missing:
    raise PluginRepoError(f'bundle is missing artifact files: {", ".join(sorted(missing))}')
  temporary = destination.with_name(destination.name + f'.tmp-{os.getpid()}')
  try:
    with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
      handle = zipfile.ZipInfo('plugin.json', date_time=ZIP_TIMESTAMP)
      handle.compress_type = zipfile.ZIP_DEFLATED
      handle.external_attr = 0o644 << 16
      archive.writestr(handle, json.dumps(manifest, indent=2, sort_keys=True,
                                          ensure_ascii=False) + '\n')
      for name in sorted(files):
        info = zipfile.ZipInfo(name, date_time=ZIP_TIMESTAMP)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        archive.writestr(info, Path(files[name]).read_bytes())
    if temporary.stat().st_size > MAX_BUNDLE_BYTES:
      raise PluginRepoError(f'bundle is too large ({temporary.stat().st_size} bytes)')
    os.replace(temporary, destination)
  except Exception:
    try:
      os.unlink(temporary)
    except OSError:
      pass
    raise
  return {'sha256': sha256_file(destination), 'size': destination.stat().st_size}
