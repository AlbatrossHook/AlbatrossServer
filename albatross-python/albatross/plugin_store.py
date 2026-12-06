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
"""Installed plugin store: ``<plugin_home>/<name>/<version>/``.

Installation is atomic (extract into a temporary directory, then rename) and
serialized with a file lock so concurrent CLI sessions cannot corrupt the
index.  The store index records where a plugin came from; the bundle's own
``plugin.json`` remains the authoritative metadata.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import time
from pathlib import Path

from .exceptions import PluginRepoError, PluginStoreError
from .plugin_bundle import (
  MAX_BUNDLE_BYTES,
  PluginBundle,
  STORE_SCHEMA,
  atomic_write_json,
  extract_bundle,
  read_bundle,
  read_json,
  sha256_file,
  validate_name,
  validate_version,
  version_key,
)

HOME_ENV = 'ALBATROSS_PLUGIN_HOME'
INDEX_NAME = 'installed.json'
PLUGIN_PREFIX = 'plugin:'
ORIGIN_NAME = '.origin.json'
_PATH_SUFFIXES = ('.dex', '.apk', '.jar', '.zip', '.java')


def store_root() -> Path:
  explicit = os.environ.get(HOME_ENV)
  if explicit:
    return Path(explicit).expanduser().resolve()
  from .common import Configuration
  return Path(Configuration.plugin_home).expanduser().resolve()


def parse_spec(value: str) -> tuple[str, str | None]:
  """Parse ``name`` / ``name@version`` / ``plugin:name[@version]``."""
  if not isinstance(value, str) or not value.strip():
    raise PluginStoreError('a plugin name is required', code='usage')
  raw = value.strip()
  if raw.startswith(PLUGIN_PREFIX):
    raw = raw[len(PLUGIN_PREFIX):]
  name, separator, version = raw.partition('@')
  try:
    name = validate_name(name)
    if separator:
      version = validate_version(version)
    else:
      version = None
  except PluginRepoError as exc:
    raise PluginStoreError(str(exc), code='usage') from exc
  return name, version


def looks_like_plugin_ref(value: str) -> bool:
  """True when ``--plugin VALUE`` should be resolved through the store."""
  if not isinstance(value, str) or not value:
    return False
  if value.startswith(PLUGIN_PREFIX):
    return True
  if os.path.exists(value) or os.path.isdir(value):
    return False
  if value.lower().endswith(_PATH_SUFFIXES):
    return False
  if '/' in value or '\\' in value or os.sep in value:
    return False
  return True


def _safe_version(value: str) -> str:
  return value.replace('/', '_').replace('\\', '_')


@dataclasses.dataclass(frozen=True)
class InstalledPlugin:
  name: str
  version: str
  root: str
  plugin_class: str | None
  min_api: int
  description: str
  author: str
  targets: tuple[str, ...]
  support: str
  repo: str | None
  origin: str | None
  sha256: str | None
  installed_at: int
  dex: str | None
  apk: str | None
  sidecar: str | None
  libs: tuple[dict, ...]

  def artifact(self) -> str | None:
    return self.dex or self.apk

  def lib_abis(self) -> list[str]:
    return sorted({item['abi'] for item in self.libs if item.get('abi')})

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
      'repo': self.repo,
      'origin': self.origin,
      'sha256': self.sha256,
      'installed_at': self.installed_at,
      'root': self.root,
      'dex': self.dex,
      'apk': self.apk,
      'sidecar': self.sidecar,
      'libs': list(self.libs),
    }

  def pick_lib(self, abi: str) -> str | None:
    if not abi:
      return None
    matches = [item for item in self.libs if item.get('abi') == abi]
    if len(matches) > 1:
      raise PluginStoreError(
        f'{self.name}@{self.version} ships multiple {abi} libraries; '
        'pass --plugin-lib explicitly', code='plugin_ambiguous_lib')
    if not matches:
      return None
    path = Path(self.root) / matches[0]['path']
    return str(path) if path.is_file() else None


def _empty_index() -> dict:
  return {'schema': STORE_SCHEMA, 'plugins': {}}


def _read_index(root: Path) -> dict:
  data = read_json(root / INDEX_NAME)
  if data and data.get('schema') == STORE_SCHEMA and isinstance(data.get('plugins'), dict):
    return data
  # Missing/corrupted index: rebuild from the installed directories instead of
  # treating the store as empty (a later write would otherwise orphan them).
  if root.is_dir():
    return _scan_index(root)
  return _empty_index()


def _write_index(root: Path, data: dict) -> None:
  atomic_write_json(root / INDEX_NAME, data)


@contextlib.contextmanager
def _lock(root: Path):
  root.mkdir(parents=True, exist_ok=True)
  handle = None
  try:
    handle = open(root / '.lock', 'a+b')
    if os.name == 'nt':
      try:
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
      except Exception:
        pass
    else:
      try:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
      except Exception:
        pass
    yield
  finally:
    if handle is not None:
      try:
        if os.name == 'nt':
          try:
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
          except Exception:
            pass
        else:
          try:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
          except Exception:
            pass
      finally:
        handle.close()


def _installed_from_meta(root: Path, name: str, version: str, meta: dict) -> InstalledPlugin | None:
  directory = root / name / _safe_version(version)
  manifest = read_json(directory / 'plugin.json')
  if manifest is None:
    return None
  try:
    bundle = PluginBundle.from_manifest(manifest, str(directory / 'plugin.json'))
  except PluginRepoError:
    return None
  dex = directory / 'plugin.dex'
  apk = directory / 'plugin.apk'
  dex_path = str(dex) if dex.is_file() else None
  apk_path = str(apk) if apk.is_file() else None
  artifact = dex if dex.is_file() else (apk if apk.is_file() else None)
  sidecar = Path(str(artifact) + '.json') if artifact is not None else None
  return InstalledPlugin(
    name=name,
    version=version,
    root=str(directory),
    plugin_class=bundle.plugin_class,
    min_api=bundle.min_api,
    description=bundle.description,
    author=bundle.author,
    targets=bundle.targets,
    support=bundle.support,
    repo=(meta or {}).get('repo'),
    origin=(meta or {}).get('origin'),
    sha256=(meta or {}).get('sha256'),
    installed_at=int((meta or {}).get('installed_at') or 0),
    dex=dex_path,
    apk=apk_path,
    sidecar=str(sidecar) if sidecar and sidecar.is_file() else None,
    libs=bundle.libs,
  )


def _scan_index(root: Path) -> dict:
  """Rebuild an index when installed.json is missing but bundles are present."""
  data = _empty_index()
  if not root.is_dir():
    return data
  for name_dir in sorted(root.iterdir()):
    if not name_dir.is_dir() or name_dir.name.startswith('.'):
      continue
    for version_dir in sorted(name_dir.iterdir()):
      if not version_dir.is_dir() or version_dir.name.startswith('.'):
        continue
      if not (version_dir / 'plugin.json').is_file():
        continue
      origin = read_json(version_dir / ORIGIN_NAME) or {}
      versions = data['plugins'].setdefault(name_dir.name, {'default': None, 'versions': {}})
      versions['versions'][version_dir.name] = {
        'sha256': origin.get('sha256'),
        'repo': origin.get('repo'),
        'origin': origin.get('origin'),
        'installed_at': int(origin.get('installed_at') or 0),
      }
  for entry in data['plugins'].values():
    if entry['versions']:
      entry['default'] = max(entry['versions'], key=version_key)
  return data


def list_installed(root: Path | None = None) -> list[InstalledPlugin]:
  root = Path(root) if root else store_root()
  data = _read_index(root)
  if not data['plugins'] and root.is_dir():
    data = _scan_index(root)
  result = []
  for name, entry in sorted(data['plugins'].items()):
    versions = entry.get('versions') or {}
    for version, meta in sorted(versions.items(), key=lambda item: version_key(item[0])):
      installed = _installed_from_meta(root, name, version, meta or {})
      if installed is not None:
        result.append(installed)
  return result


def default_version(root: Path, name: str) -> str | None:
  data = _read_index(root)
  entry = (data.get('plugins') or {}).get(name)
  if entry is None and root.is_dir():
    data = _scan_index(root)
    entry = (data.get('plugins') or {}).get(name)
  entry = entry or {}
  versions = entry.get('versions') or {}
  if not versions:
    return None
  declared = entry.get('default')
  if declared in versions:
    return declared
  return max(versions, key=version_key)


def resolve(spec: str, root: Path | None = None) -> InstalledPlugin:
  root = Path(root) if root else store_root()
  name, version = parse_spec(spec)
  data = _read_index(root)
  entry = (data.get('plugins') or {}).get(name)
  if entry is None and root.is_dir():
    data = _scan_index(root)
    entry = (data.get('plugins') or {}).get(name)
  if entry is None:
    raise PluginStoreError(
      f'plugin {name!r} is not installed; run `albatross plugin install {name}` '
      'or `albatross plugin list --available`', code='plugin_not_found')
  versions = entry.get('versions') or {}
  if version is None:
    declared = entry.get('default')
    if declared in versions:
      version = declared
    elif versions:
      version = max(versions, key=version_key)
  if not version or version not in versions:
    available = ', '.join(sorted(versions, key=version_key, reverse=True)) or 'none'
    wanted = f'{name}@{version}' if version else name
    raise PluginStoreError(
      f'plugin {wanted} is not installed (installed: {available})',
      code='plugin_not_found')
  installed = _installed_from_meta(root, name, version, versions.get(version) or {})
  if installed is None:
    raise PluginStoreError(
      f'plugin {name}@{version} is incomplete at {root / name / version}; '
      'reinstall it with --force', code='plugin_not_found')
  return installed


def _write_sidecars(directory: Path, bundle: PluginBundle) -> None:
  classes = [bundle.plugin_class] if bundle.plugin_class else []
  for item in (bundle.dex, bundle.apk):
    if item is None:
      continue
    artifact = directory / item['path']
    if not artifact.is_file():
      continue
    # Keep what the bundle's own sidecar recorded (entry classes, the
    # AndroidManifest plugin_* metadata) and only stamp the store fields.
    sidecar_path = Path(str(artifact) + '.json')
    previous = read_json(sidecar_path) or {}
    if not isinstance(previous, dict):
      previous = {}
    sidecar = {
      'schema': 1,
      'tool': 'albatross plugin install',
      'source': bundle.name,
      'output': item['path'],
      'sha256': item['sha256'],
      'size': item['size'],
      'classes': int(previous.get('classes') or 0),
      'plugin_classes': classes or previous.get('plugin_classes') or [],
      'plugin_class': bundle.plugin_class or previous.get('plugin_class'),
      'plugin_class_source': 'store',
      'manifest_plugin_class': previous.get('manifest_plugin_class'),
      'manifest': previous.get('manifest') or {},
    }
    atomic_write_json(sidecar_path, sidecar)


def install_bundle(bundle_path, *, repo: str | None = None, origin: str | None = None,
                   force: bool = False, root: Path | None = None) -> InstalledPlugin:
  """Install a bundle zip into the store (idempotent for identical content)."""
  path = Path(bundle_path).expanduser()
  try:
    if path.stat().st_size > MAX_BUNDLE_BYTES:
      raise PluginStoreError(f'bundle {path} is too large', code='plugin_verify_failed')
  except OSError as exc:
    raise PluginStoreError(f'cannot read bundle {path}: {exc}', code='plugin_not_found') from exc
  bundle = read_bundle(path)
  root = Path(root) if root else store_root()
  name = bundle.name
  version = _safe_version(bundle.version)
  with _lock(root):
    target = root / name / version
    if target.is_dir():
      previous = read_json(target / ORIGIN_NAME) or {}
      if not force and previous.get('sha256') == bundle.sha256:
        installed = _installed_from_meta(root, name, version, previous)
        if installed is not None:
          return installed
      if not force:
        raise PluginStoreError(
          f'{name}@{bundle.version} is already installed with different contents; '
          'pass --force to replace it', code='plugin_exists')
    temporary = root / name / f'.tmp-{os.getpid()}-{time.time_ns()}'
    try:
      extract_bundle(bundle.path, temporary)
      _write_sidecars(temporary, bundle)
      atomic_write_json(temporary / ORIGIN_NAME, {
        'repo': repo,
        'origin': origin,
        'sha256': bundle.sha256,
        'installed_at': int(time.time()),
      })
      if target.exists():
        shutil.rmtree(target)
      os.replace(temporary, target)
    except Exception:
      shutil.rmtree(temporary, ignore_errors=True)
      raise

    data = _read_index(root)
    plugins = data.setdefault('plugins', {})
    entry = plugins.setdefault(name, {'default': None, 'versions': {}})
    entry.setdefault('versions', {})[version] = {
      'sha256': bundle.sha256,
      'repo': repo,
      'origin': origin,
      'installed_at': int(time.time()),
    }
    entry['default'] = max(entry['versions'], key=version_key)
    _write_index(root, data)
    installed = _installed_from_meta(root, name, version, entry['versions'][version])
    if installed is None:
      raise PluginStoreError(f'failed to read back {name}@{version}', code='plugin_store_error')
    return installed


def uninstall(spec: str, *, all_versions: bool = False, root: Path | None = None) -> list[str]:
  root = Path(root) if root else store_root()
  name, version = parse_spec(spec)
  with _lock(root):
    data = _read_index(root)
    entry = (data.get('plugins') or {}).get(name)
    if entry is None:
      raise PluginStoreError(f'plugin {name!r} is not installed', code='plugin_not_found')
    installed_versions = entry.get('versions') or {}
    if all_versions:
      targets = sorted(installed_versions, key=version_key, reverse=True)
    elif version:
      if version not in installed_versions:
        raise PluginStoreError(
          f'plugin {name}@{version} is not installed', code='plugin_not_found')
      targets = [version]
    else:
      default = entry.get('default')
      if not default:
        raise PluginStoreError(f'plugin {name!r} has no installed version',
                               code='plugin_not_found')
      targets = [default]
    for item in targets:
      shutil.rmtree(root / name / _safe_version(item), ignore_errors=True)
      installed_versions.pop(item, None)
    if installed_versions:
      entry['default'] = max(installed_versions, key=version_key)
    else:
      (data.get('plugins') or {}).pop(name, None)
      shutil.rmtree(root / name, ignore_errors=True)
    _write_index(root, data)
    return targets


def sidecar_sha256(installed: InstalledPlugin) -> str | None:
  if not installed.artifact():
    return None
  try:
    return sha256_file(installed.artifact())
  except PluginRepoError:
    return None
