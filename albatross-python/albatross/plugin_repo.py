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
"""Static plugin repositories (``index.json`` + bundle zips).

Repositories are plain directories served by any static file host::

    index.json
    plugins/<name>/<version>/<name>-<version>.zip

The CLI accepts HTTP(S) URLs, ``file://`` URLs and plain local directories, so
the same code path covers a local staging directory and a remote "repository
center".  Indexes are cached with a short TTL and fall back to the cache when
the network is unavailable.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import toml

from .exceptions import PluginRepoError
from .plugin_store import install_bundle
from .plugin_bundle import (
  MAX_BUNDLE_BYTES,
  PLUGIN_SCHEMA,
  REPO_SCHEMA,
  PluginBundle,
  atomic_write_json,
  build_bundle,
  make_artifact,
  read_json,
  sha256_file,
  validate_manifest,
  validate_name,
  validate_version,
  version_key,
)

CONFIG_ENV = 'ALBATROSS_PLUGIN_REPO'
CACHE_ENV = 'ALBATROSS_PLUGIN_REPO_CACHE'
MAX_INDEX_BYTES = 8 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0


def _warn(message: str) -> None:
  print(f'albatross: warning: {message}', file=sys.stderr)


def _now_iso() -> str:
  return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def cache_root() -> Path:
  explicit = os.environ.get(CACHE_ENV)
  if explicit:
    return Path(explicit).expanduser().resolve()
  base = os.environ.get('XDG_CACHE_HOME') or (Path.home() / '.cache')
  return (Path(base) / 'albatross' / 'plugin-repos').resolve()


@dataclasses.dataclass(frozen=True)
class Repository:
  name: str
  url: str
  priority: int = 0

  def to_dict(self) -> dict:
    return {'name': self.name, 'url': self.url, 'priority': self.priority}


# ---------------------------------------------------------------------------
# repository configuration ([[repositories]] in the client TOML config)


def _config_path() -> Path:
  from .common import Configuration
  return Path(Configuration.config_path)


def _load_config() -> dict:
  path = _config_path()
  if not path.is_file():
    return {}
  try:
    data = toml.load(path)
  except Exception as exc:
    raise PluginRepoError(f'cannot parse {path}: {exc}', code='plugin_repo_config') from exc
  return data if isinstance(data, dict) else {}


@contextlib.contextmanager
def _file_lock(path):
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  handle = None
  try:
    handle = open(path, 'a+b')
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


def _config_lock():
  path = _config_path()
  return _file_lock(path.with_name(path.name + '.lock'))


def _save_config(data: dict) -> None:
  path = _config_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=str(path.parent),
                                       prefix=path.name + '.', suffix='.tmp', delete=False)
  try:
    toml.dump(data, handle)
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


def list_repositories(extra_urls=()) -> list[Repository]:
  """Configured repositories, env URLs and explicit URLs (higher priority first)."""
  config = _load_config()
  entries = config.get('repositories') or []
  result: list[Repository] = []
  if isinstance(entries, list):
    for index, item in enumerate(entries):
      if isinstance(item, str):
        result.append(Repository(name=f'repo{index + 1}', url=item, priority=0))
      elif isinstance(item, dict) and item.get('url'):
        name = str(item.get('name') or f'repo{index + 1}')
        result.append(Repository(name=name, url=str(item['url']),
                                 priority=int(item.get('priority') or 0)))
  explicit = os.environ.get(CONFIG_ENV) or ''
  for index, url in enumerate(part.strip() for part in explicit.split(',')):
    if url:
      result.append(Repository(name=f'env{index + 1}' if index else 'env', url=url,
                               priority=1000 - index))
  for index, url in enumerate(extra_urls or ()):
    result.append(Repository(name=f'cli{index + 1}' if index else 'cli', url=url,
                             priority=2000 - index))
  deduped: list[Repository] = []
  seen_urls = set()
  for repo in result:
    key = repo.url.rstrip('/')
    if key in seen_urls:
      continue
    seen_urls.add(key)
    deduped.append(repo)
  return sorted(deduped, key=lambda repo: (-repo.priority, repo.name))


def add_repository(name: str, url: str, priority: int = 0) -> Repository:
  try:
    name = validate_name(name)
  except PluginRepoError as exc:
    raise PluginRepoError(str(exc), code='plugin_repo_config') from exc
  if not isinstance(url, str) or not url.strip():
    raise PluginRepoError('repository url is required', code='plugin_repo_config')
  with _config_lock():
    config = _load_config()
    entries = config.get('repositories')
    if not isinstance(entries, list):
      entries = []
    entries = [item for item in entries
               if not (isinstance(item, dict) and item.get('name') == name)]
    entries.append({'name': name, 'url': url.strip(), 'priority': int(priority)})
    config['repositories'] = entries
    _save_config(config)
  return Repository(name=name, url=url.strip(), priority=int(priority))


def remove_repository(name: str) -> bool:
  with _config_lock():
    config = _load_config()
    entries = config.get('repositories')
    if not isinstance(entries, list):
      return False
    remaining = [item for item in entries
                 if not (isinstance(item, dict) and item.get('name') == name)]
    if len(remaining) == len(entries):
      return False
    config['repositories'] = remaining
    _save_config(config)
  return True


# ---------------------------------------------------------------------------
# locations / fetching


def _is_http(url: str) -> bool:
  return urllib.parse.urlparse(url).scheme in ('http', 'https')


BUNDLE_URL_SCHEMES = ('http', 'https', 'file')


def is_absolute_bundle_url(value: str) -> bool:
  """True when a bundle.url is an absolute URL (hosted outside the repository)."""
  return urllib.parse.urlparse(str(value)).scheme.lower() in BUNDLE_URL_SCHEMES


def _local_path(url: str) -> Path | None:
  parsed = urllib.parse.urlparse(url)
  if parsed.scheme == 'file':
    path = urllib.request.url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc not in ('', 'localhost'):
      path = f'//{parsed.netloc}{path}'
    return Path(path)
  if parsed.scheme in ('http', 'https'):
    return None
  if parsed.scheme and len(parsed.scheme) > 1:
    raise PluginRepoError(f'unsupported repository scheme {parsed.scheme!r}')
  return Path(url).expanduser()


def index_location(url: str) -> str:
  """Resolve a repository root/URL to its index.json location."""
  if _is_http(url):
    path = urllib.parse.urlparse(url).path
    if path.endswith('.json'):
      return url
    return url.rstrip('/') + '/index.json'
  path = _local_path(url)
  if path is None:
    raise PluginRepoError(f'unsupported repository url {url!r}')
  if path.is_dir() or (not path.exists() and path.suffix != '.json'):
    path = path / 'index.json'
  return str(path.resolve())


def _base_location(location: str) -> str:
  if _is_http(location):
    return location
  return str(Path(location).parent)


def _join(base: str, relative: str) -> str:
  relative = str(relative).replace('\\', '/')
  if is_absolute_bundle_url(relative):
    # The bundle lives outside the repository (releases/CDN): use it as-is so a
    # git-hosted index.json does not have to carry built zips.
    return relative
  if relative.startswith('/') or any(part in ('', '.', '..') for part in relative.split('/')):
    raise PluginRepoError(f'unsafe relative repository path {relative!r}')
  if _is_http(base):
    return urllib.parse.urljoin(base, relative)
  return str((Path(base) / relative).resolve())


def _user_agent() -> str:
  try:
    from . import __version__
    return f'albatross/{__version__}'
  except Exception:
    return 'albatross'


def _read_limited(handle, limit: int, what: str) -> bytes:
  data = handle.read(limit + 1)
  if len(data) > limit:
    raise PluginRepoError(f'{what} is larger than {limit} bytes')
  return data


def _fetch_http(url: str, timeout: float, etag: str | None = None) -> tuple[bytes | None, str | None]:
  request = urllib.request.Request(url, headers={
    'User-Agent': _user_agent(),
    'Accept': 'application/json',
  })
  if etag:
    request.add_header('If-None-Match', etag)
  try:
    with urllib.request.urlopen(request, timeout=timeout) as response:
      if getattr(response, 'status', 200) == 304:
        return None, etag
      return _read_limited(response, MAX_INDEX_BYTES, f'index {url}'), response.headers.get('ETag')
  except urllib.error.HTTPError as exc:
    if exc.code == 304:
      return None, etag
    raise PluginRepoError(f'cannot fetch {url}: HTTP {exc.code} {exc.reason}') from exc
  except (urllib.error.URLError, TimeoutError, OSError) as exc:
    raise PluginRepoError(f'cannot fetch {url}: {exc}') from exc


def _read_index_bytes(location: str, timeout: float, etag: str | None):
  if _is_http(location):
    return _fetch_http(location, timeout, etag)
  path = Path(location)
  try:
    size = path.stat().st_size
    if size > MAX_INDEX_BYTES:
      raise PluginRepoError(f'index {path} is larger than {MAX_INDEX_BYTES} bytes')
    return path.read_bytes(), None
  except OSError as exc:
    raise PluginRepoError(f'cannot read index {path}: {exc}') from exc


def validate_index(data, source: str = 'index.json') -> dict:
  if not isinstance(data, dict):
    raise PluginRepoError(f'{source}: expected a JSON object')
  if data.get('schema') != REPO_SCHEMA:
    raise PluginRepoError(f'{source}: unsupported schema {data.get("schema")!r} '
                          f'(expected {REPO_SCHEMA})')
  plugins = data.get('plugins')
  if not isinstance(plugins, list):
    raise PluginRepoError(f'{source}: plugins must be a list')
  normalized = []
  for index, plugin in enumerate(plugins):
    if not isinstance(plugin, dict):
      raise PluginRepoError(f'{source}: plugins[{index}] must be an object')
    name = validate_name(plugin.get('name'))
    versions = plugin.get('versions')
    if not isinstance(versions, list) or not versions:
      raise PluginRepoError(f'{source}: plugin {name} has no versions')
    normalized_versions = []
    for item in versions:
      if not isinstance(item, dict):
        raise PluginRepoError(f'{source}: {name} has a non-object version entry')
      payload = dict(item)
      payload.setdefault('schema', PLUGIN_SCHEMA)
      payload.setdefault('name', name)
      manifest = validate_manifest(payload, f'{source}:{name}')
      bundle = item.get('bundle')
      if not isinstance(bundle, dict):
        raise PluginRepoError(f'{source}: {name}@{manifest["version"]} is missing bundle')
      url = bundle.get('url')
      if not isinstance(url, str) or not url:
        raise PluginRepoError(f'{source}: {name}@{manifest["version"]} bundle.url is required')
      digest = bundle.get('sha256')
      if not isinstance(digest, str) or len(digest) != 64:
        raise PluginRepoError(f'{source}: {name}@{manifest["version"]} bundle.sha256 is invalid')
      size = bundle.get('size')
      if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise PluginRepoError(f'{source}: {name}@{manifest["version"]} bundle.size is invalid')
      normalized_versions.append({
        'version': manifest['version'],
        'plugin_class': manifest['plugin_class'],
        'min_api': manifest['min_api'],
        'description': manifest['description'],
        'author': manifest['author'],
        'targets': list(manifest['targets']),
        'support': manifest['support'],
        'artifacts': manifest['artifacts'],
        'bundle': {'url': url, 'sha256': digest, 'size': size},
        'published_at': str(item.get('published_at') or ''),
      })
    versions_seen = [item['version'] for item in normalized_versions]
    if len(set(versions_seen)) != len(versions_seen):
      raise PluginRepoError(f'{source}: plugin {name} has duplicate versions')
    normalized_versions.sort(key=lambda item: version_key(item['version']), reverse=True)
    latest = plugin.get('latest')
    if latest not in [item['version'] for item in normalized_versions]:
      latest = normalized_versions[0]['version']
    normalized.append({
      'name': name,
      'summary': str(plugin.get('summary') or normalized_versions[0]['description'] or ''),
      'description': str(plugin.get('description') or normalized_versions[0]['description'] or ''),
      'author': str(plugin.get('author') or normalized_versions[0]['author'] or ''),
      'latest': latest,
      'versions': normalized_versions,
    })
  names = [item['name'] for item in normalized]
  if len(set(names)) != len(names):
    raise PluginRepoError(f'{source}: duplicate plugin names')
  return {
    'schema': REPO_SCHEMA,
    'name': str(data.get('name') or ''),
    'description': str(data.get('description') or ''),
    'generated_at': str(data.get('generated_at') or ''),
    'plugins': sorted(normalized, key=lambda item: item['name']),
  }


@dataclasses.dataclass
class IndexResult:
  data: dict
  repository: Repository
  location: str
  from_cache: bool = False
  fetched_at: float = 0.0
  etag: str | None = None


def fetch_index(repository: Repository, *, refresh: bool = False, offline: bool = False,
                timeout: float = DEFAULT_TIMEOUT) -> IndexResult:
  location = index_location(repository.url)
  key = hashlib.sha256(location.encode('utf-8')).hexdigest()[:32]
  directory = cache_root() / 'repos' / key
  cached = read_json(directory / 'index.json')
  meta = read_json(directory / 'meta.json') or {}
  configured_ttl = os.environ.get('ALBATROSS_PLUGIN_REPO_TTL')
  ttl = float(configured_ttl) if configured_ttl not in (None, '') else 300.0
  if offline:
    if cached is None:
      raise PluginRepoError(
        f'no cached index for {repository.name} ({location}); run `albatross repo refresh`')
    return IndexResult(validate_index(cached, location), repository, location,
                       from_cache=True, fetched_at=float(meta.get('fetched_at') or 0))
  if cached is not None and not refresh and time.time() - float(meta.get('fetched_at') or 0) < ttl:
    try:
      return IndexResult(validate_index(cached, location), repository, location,
                         from_cache=True, fetched_at=float(meta.get('fetched_at') or 0))
    except PluginRepoError:
      pass
  try:
    payload, etag = _read_index_bytes(location, timeout, meta.get('etag'))
    if payload is None and cached is not None:
      return IndexResult(validate_index(cached, location), repository, location,
                         from_cache=True, fetched_at=float(meta.get('fetched_at') or 0))
    if payload is None:
      raise PluginRepoError(f'{location} returned not-modified without a cached index')
    try:
      data = json.loads(payload.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
      raise PluginRepoError(f'{location}: invalid JSON: {exc}') from exc
    data = validate_index(data, location)
    atomic_write_json(directory / 'index.json', data)
    atomic_write_json(directory / 'meta.json', {
      'url': location,
      'repository': repository.name,
      'fetched_at': time.time(),
      'etag': etag,
    })
    return IndexResult(data, repository, location, from_cache=False,
                       fetched_at=time.time(), etag=etag)
  except PluginRepoError as exc:
    if cached is not None:
      _warn(f'{exc}; using the cached index for {repository.name}')
      return IndexResult(validate_index(cached, location), repository, location,
                         from_cache=True, fetched_at=float(meta.get('fetched_at') or 0))
    raise


@dataclasses.dataclass(frozen=True)
class CatalogEntry:
  name: str
  version: str
  plugin_class: str | None
  min_api: int
  description: str
  author: str
  targets: tuple[str, ...]
  support: str
  artifacts: dict
  bundle_url: str
  bundle_sha256: str
  bundle_size: int
  repo: str
  repo_priority: int
  index_url: str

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
      'artifacts': self.artifacts,
      'bundle': {'url': self.bundle_url, 'sha256': self.bundle_sha256,
                 'size': self.bundle_size},
      'repo': self.repo,
      'repo_priority': self.repo_priority,
    }

  def bundle_location(self) -> str:
    return _join(_base_location(self.index_url), self.bundle_url)


def catalog(repositories: list[Repository] | None = None, *, offline: bool = False,
            refresh: bool = False, timeout: float = DEFAULT_TIMEOUT,
            strict: bool = False) -> list[CatalogEntry]:
  repositories = list_repositories() if repositories is None else repositories
  entries: list[CatalogEntry] = []
  for repository in repositories:
    try:
      result = fetch_index(repository, refresh=refresh, offline=offline, timeout=timeout)
    except PluginRepoError as exc:
      if strict or len(repositories) == 1:
        raise
      _warn(f'repository {repository.name}: {exc}')
      continue
    for plugin in result.data['plugins']:
      for version in plugin['versions']:
        entries.append(CatalogEntry(
          name=plugin['name'],
          version=version['version'],
          plugin_class=version['plugin_class'],
          min_api=version['min_api'],
          description=version['description'] or plugin['description'],
          author=version['author'] or plugin['author'],
          targets=tuple(version['targets']),
          support=version['support'],
          artifacts=version['artifacts'],
          bundle_url=version['bundle']['url'],
          bundle_sha256=version['bundle']['sha256'],
          bundle_size=version['bundle']['size'],
          repo=repository.name,
          repo_priority=repository.priority,
          index_url=result.location,
        ))
  return entries


def find_entry(name: str, version: str | None = None, *, repo: str | None = None,
               entries: list[CatalogEntry] | None = None, **kwargs) -> CatalogEntry:
  name = validate_name(name)
  entries = catalog(**kwargs) if entries is None else entries
  if repo:
    entries = [item for item in entries if item.repo == repo]
    if not entries:
      raise PluginRepoError(f'repository {repo!r} is not configured or has no plugins',
                            code='plugin_not_found')
  candidates = [item for item in entries if item.name == name]
  if version:
    candidates = [item for item in candidates if item.version == version]
  if not candidates:
    available = sorted({item.version for item in entries if item.name == name},
                       key=version_key, reverse=True)
    hint = f' (available: {", ".join(available)})' if available else ''
    raise PluginRepoError(
      f'plugin {name}{"@" + version if version else ""} was not found in the '
      f'configured repositories{hint}', code='plugin_not_found')
  if version is None:
    best = max(version_key(item.version) for item in candidates)
    candidates = [item for item in candidates if version_key(item.version) == best]
  digests = {item.bundle_sha256 for item in candidates}
  if len(digests) > 1:
    repos = ', '.join(f'{item.repo}={item.bundle_sha256[:12]}' for item in candidates)
    raise PluginRepoError(
      f'{name}@{candidates[0].version} resolves to different bundles in different '
      f'repositories ({repos}); pass --repo NAME', code='plugin_conflict')
  return max(candidates, key=lambda item: item.repo_priority)


def download_bundle(entry: CatalogEntry, destination_dir, *, timeout: float = DEFAULT_TIMEOUT) -> str:
  destination_dir = Path(destination_dir)
  destination_dir.mkdir(parents=True, exist_ok=True)
  destination = destination_dir / f'{entry.name}-{entry.version}.zip'
  location = entry.bundle_location()
  temporary = destination.with_name(destination.name + '.part')
  try:
    if _is_http(location):
      request = urllib.request.Request(location, headers={'User-Agent': _user_agent()})
      try:
        with urllib.request.urlopen(request, timeout=timeout) as response, \
            open(temporary, 'wb') as handle:
          remaining = MAX_BUNDLE_BYTES
          while True:
            chunk = response.read(min(1024 * 1024, remaining + 1))
            if not chunk:
              break
            remaining -= len(chunk)
            if remaining < 0:
              raise PluginRepoError(f'bundle {location} exceeds {MAX_BUNDLE_BYTES} bytes')
            handle.write(chunk)
      except urllib.error.HTTPError as exc:
        raise PluginRepoError(f'cannot download {location}: HTTP {exc.code} {exc.reason}') from exc
      except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PluginRepoError(f'cannot download {location}: {exc}') from exc
    else:
      source = _local_path(location)
      if source is None:
        raise PluginRepoError(f'cannot download {location}: unsupported URL scheme')
      try:
        shutil.copyfile(source, temporary)
      except OSError as exc:
        raise PluginRepoError(f'cannot read bundle {source}: {exc}') from exc
    size = temporary.stat().st_size
    if size != entry.bundle_size:
      raise PluginRepoError(
        f'{entry.name}@{entry.version} bundle size mismatch '
        f'(expected {entry.bundle_size}, got {size})', code='plugin_verify_failed')
    digest = sha256_file(temporary)
    if digest != entry.bundle_sha256:
      raise PluginRepoError(
        f'{entry.name}@{entry.version} bundle sha256 mismatch; refusing to install',
        code='plugin_verify_failed')
    os.replace(temporary, destination)
    return str(destination)
  except Exception:
    try:
      os.unlink(temporary)
    except OSError:
      pass
    raise


def _download_to(url: str, destination, timeout: float = DEFAULT_TIMEOUT,
                 max_bytes: int = MAX_BUNDLE_BYTES) -> str:
  destination = Path(destination)
  destination.parent.mkdir(parents=True, exist_ok=True)
  temporary = destination.with_name(destination.name + '.part')
  try:
    if _is_http(url):
      request = urllib.request.Request(url, headers={'User-Agent': _user_agent()})
      try:
        with urllib.request.urlopen(request, timeout=timeout) as response, \
            open(temporary, 'wb') as handle:
          total = 0
          while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
              break
            total += len(chunk)
            if total > max_bytes:
              raise PluginRepoError(f'download {url} exceeds {max_bytes} bytes')
            handle.write(chunk)
      except urllib.error.HTTPError as exc:
        raise PluginRepoError(f'cannot download {url}: HTTP {exc.code} {exc.reason}') from exc
      except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PluginRepoError(f'cannot download {url}: {exc}') from exc
    else:
      source = _local_path(url)
      if source is None or not source.is_file():
        raise PluginRepoError(f'bundle not found: {url}')
      shutil.copyfile(source, temporary)
    os.replace(temporary, destination)
    return str(destination)
  except Exception:
    try:
      os.unlink(temporary)
    except OSError:
      pass
    raise


def download_url(url: str, destination_dir, *, timeout: float = DEFAULT_TIMEOUT,
                 max_bytes: int = MAX_BUNDLE_BYTES) -> str:
  """Download a standalone bundle/archive URL (or copy a local file)."""
  name = Path(urllib.parse.urlparse(url).path).name or 'plugin.zip'
  return _download_to(url, Path(destination_dir) / name, timeout, max_bytes)


# ---------------------------------------------------------------------------
# single-plugin sources: local directories, HTTP zip / git archives

GIT_PREFIXES = ('git+https://', 'git+http://', 'git+ssh://', 'git@')
ARCHIVE_MAX_BYTES = 256 * 1024 * 1024
ARCHIVE_MAX_ENTRY_BYTES = 64 * 1024 * 1024
ARCHIVE_MAX_ENTRIES = 20000
ARCHIVE_SKIP_DIRS = {'.git', 'build', 'node_modules', '.gradle', '.idea', '__pycache__',
                     '.venv', 'venv'}


def looks_like_url(value: str) -> bool:
  return isinstance(value, str) and value.startswith(('http://', 'https://', 'file://'))


def looks_like_git_url(value: str) -> bool:
  """True for git+…/git@… and for GitHub/GitLab repository roots (not files)."""
  if not isinstance(value, str):
    return False
  if value.startswith(GIT_PREFIXES):
    return True
  if not value.startswith(('http://', 'https://')):
    return False
  parsed = urllib.parse.urlsplit(value)
  path = parsed.path.rstrip('/')
  if path.endswith('.git'):
    return True
  host = parsed.netloc.lower()
  if host in ('github.com', 'www.github.com'):
    return path.count('/') == 2 and not any(
      part in path for part in ('/releases/', '/archive/', '/raw/', '/blob/', '/tree/'))
  if host in ('gitlab.com', 'www.gitlab.com'):
    return path.count('/') >= 1 and '/-/' not in path and not path.endswith('.zip')
  return False


def _normalize_git_url(value: str) -> tuple[str, str | None]:
  raw = value.strip()
  if raw.startswith('git+ssh://'):
    raw = 'https://' + raw[len('git+ssh://'):]
    if raw.startswith('https://git@'):
      raw = 'https://' + raw[len('https://git@'):]
  elif raw.startswith('git+'):
    raw = raw[len('git+'):]
  elif raw.startswith('git@'):
    rest = raw[len('git@'):]
    if ':' not in rest:
      raise PluginRepoError(f'unsupported git url {value!r}')
    host, path = rest.split(':', 1)
    raw = f'https://{host}/{path}'
  fragment = None
  if '#' in raw:
    raw, fragment = raw.split('#', 1)
  if raw.endswith('.git'):
    raw = raw[:-4]
  return raw.rstrip('/'), (fragment.strip() or None) if fragment else None


def git_archive_candidates(value: str, ref: str | None = None) -> list[str]:
  """HTTP(S) archive URLs for a GitHub/GitLab/Gitea-style repository URL."""
  raw, fragment = _normalize_git_url(value)
  target_ref = (ref or fragment or '').strip() or None
  parsed = urllib.parse.urlsplit(raw)
  host = parsed.netloc.lower()
  path = parsed.path.strip('/')
  scheme = parsed.scheme or 'https'
  quoted = urllib.parse.quote(target_ref, safe='/') if target_ref else None
  candidates: list[str] = []
  if host in ('github.com', 'www.github.com'):
    if path.count('/') != 1:
      raise PluginRepoError(f'unsupported github repository url {value!r}')
    if target_ref:
      candidates += [
        f'{scheme}://github.com/{path}/archive/refs/heads/{quoted}.zip',
        f'{scheme}://github.com/{path}/archive/refs/tags/{quoted}.zip',
        f'{scheme}://github.com/{path}/archive/{quoted}.zip',
      ]
    else:
      candidates += [
        f'{scheme}://github.com/{path}/archive/HEAD.zip',
        f'{scheme}://github.com/{path}/archive/refs/heads/main.zip',
        f'{scheme}://github.com/{path}/archive/refs/heads/master.zip',
      ]
    return candidates
  if host in ('gitlab.com', 'www.gitlab.com'):
    repo_name = path.rsplit('/', 1)[-1]
    refs = [target_ref] if target_ref else ['HEAD', 'main', 'master']
    for item in refs:
      encoded = urllib.parse.quote(item, safe='/')
      candidates.append(
        f'{scheme}://gitlab.com/{path}/-/archive/{encoded}/{repo_name}-{encoded}.zip')
    return candidates
  if target_ref:
    candidates += [
      f'{scheme}://{host}/{path}/archive/{quoted}.zip',
      f'{scheme}://{host}/{path}/archive/refs/heads/{quoted}.zip',
    ]
  else:
    candidates += [
      f'{scheme}://{host}/{path}/archive/HEAD.zip',
      f'{scheme}://{host}/{path}/archive/main.zip',
      f'{scheme}://{host}/{path}/archive/master.zip',
    ]
  return candidates


def fetch_git_archive(value: str, destination_dir, *, ref: str | None = None,
                      timeout: float = DEFAULT_TIMEOUT) -> str:
  candidates = git_archive_candidates(value, ref)
  errors = []
  total = len(candidates)
  for index, url in enumerate(candidates):
    destination = Path(destination_dir) / f'git-archive-{index}.zip'
    try:
      return _download_to(url, destination, timeout, max_bytes=ARCHIVE_MAX_BYTES)
    except PluginRepoError as exc:
      errors.append(str(exc))
  raise PluginRepoError(
    f'cannot download a git archive for {value}: ' + '; '.join(errors),
    code='plugin_repo_error')


def _extract_archive(zip_path, destination) -> Path:
  destination = Path(destination)
  destination.mkdir(parents=True, exist_ok=True)
  root = destination.resolve()
  total = 0
  count = 0
  try:
    archive = zipfile.ZipFile(zip_path)
  except (OSError, zipfile.BadZipFile) as exc:
    raise PluginRepoError(f'{zip_path} is not a zip archive: {exc}') from exc
  with archive:
    for info in archive.infolist():
      if info.is_dir():
        continue
      name = info.filename.replace('\\', '/')
      parts = name.split('/')
      if name.startswith('/') or any(part in ('', '.', '..') for part in parts):
        raise PluginRepoError(f'unsafe archive entry {name!r}')
      if info.file_size > ARCHIVE_MAX_ENTRY_BYTES:
        raise PluginRepoError(f'archive entry {name} is too large')
      total += info.file_size
      if total > ARCHIVE_MAX_BYTES:
        raise PluginRepoError('archive expands beyond the size limit')
      if count >= ARCHIVE_MAX_ENTRIES:
        raise PluginRepoError('archive has too many entries')
      count += 1
      target = destination / name
      if not str(target.resolve()).startswith(str(root) + os.sep):
        raise PluginRepoError(f'archive entry escapes the target directory: {name}')
      target.parent.mkdir(parents=True, exist_ok=True)
      with archive.open(info) as source, open(target, 'wb') as output:
        shutil.copyfileobj(source, output)
  return destination


def _archive_root(directory: Path) -> Path:
  entries = [item for item in directory.iterdir() if item.name != '__MACOSX']
  if len(entries) == 1 and entries[0].is_dir():
    return entries[0]
  return directory


def _scan_plugin_candidates(root: Path) -> tuple[list[Path], list[Path]]:
  directories: list[Path] = []
  bundles: list[Path] = []
  from .plugin_bundle import is_bundle_zip
  for dirpath, dirnames, filenames in os.walk(root):
    current = Path(dirpath)
    try:
      depth = len(current.relative_to(root).parts)
    except ValueError:
      depth = 0
    if depth > 2:
      dirnames[:] = []
      continue
    dirnames[:] = sorted(name for name in dirnames if name not in ARCHIVE_SKIP_DIRS)
    if 'plugin.json' in filenames:
      directories.append(current)
    for name in sorted(filenames):
      if name.lower().endswith('.zip'):
        path = current / name
        if is_bundle_zip(path):
          bundles.append(path)
  # A bundle living inside a plugin directory is that plugin's own artifact.
  bundles = [path for path in bundles
             if not any(path.resolve().is_relative_to(directory.resolve())
                        for directory in directories)]
  return directories, bundles


def find_plugin_in_archive(archive_path, work_dir, subpath: str | None = None) -> tuple[str, Path]:
  """Extract a source archive and pick ('dir', plugin_dir) or ('bundle', zip)."""
  from .plugin_bundle import is_bundle_zip
  extracted = _extract_archive(archive_path, Path(work_dir) / 'extract')
  root = _archive_root(extracted)
  if subpath:
    selected = (root / subpath).resolve()
    if not str(selected).startswith(str(root.resolve()) + os.sep) and selected != root.resolve():
      raise PluginRepoError(f'--path {subpath!r} escapes the archive')
    if not selected.is_dir():
      raise PluginRepoError(f'--path {subpath!r} is not a directory in the archive')
    if (selected / 'plugin.json').is_file():
      return 'dir', selected
    root = selected
  if (root / 'plugin.json').is_file():
    return 'dir', root
  directories, bundles = _scan_plugin_candidates(root)
  if len(directories) == 1 and not bundles:
    return 'dir', directories[0]
  if len(bundles) == 1 and not directories:
    return 'bundle', bundles[0]
  if not directories and not bundles:
    raise PluginRepoError(
      'no plugin.json or plugin bundle found in the archive; '
      'pass --path <subdir> or publish the plugin with `albatross plugin publish`')
  found = [str(item.relative_to(root)) for item in directories + bundles]
  raise PluginRepoError(
    'multiple plugin candidates found (' + ', '.join(found) + '); pass --path <subdir>')


def _has_java_sources(directory: Path) -> bool:
  from .plugin_builder import JAVA_SOURCE_EXCLUDES
  if (directory / 'src' / 'main' / 'java').is_dir():
    return True
  for _dirpath, dirnames, filenames in os.walk(directory):
    dirnames[:] = [name for name in dirnames if name not in JAVA_SOURCE_EXCLUDES]
    if any(name.endswith('.java') for name in filenames):
      return True
  return False


def default_plugin_name(value) -> str:
  """Filesystem- and store-safe default plugin name for a source dir / dex / apk."""
  path = Path(value).expanduser()
  raw = path.stem if (path.is_file() or path.suffix.lower() in ('.dex', '.apk')) else path.name
  name = re.sub(r'[^A-Za-z0-9._-]+', '-', raw or '').strip('._-')
  if not name:
    return 'plugin'
  if not name[0].isalnum():
    name = 'plugin-' + name
  return name[:64]


def _install_manifest(manifest: dict, files: dict[str, Path], *, repo: str, origin: str,
                      force: bool = False, root=None):
  """Verify *files* against *manifest* and install the resulting bundle."""
  bundle = PluginBundle.from_manifest(manifest)
  for item in bundle.artifacts:
    path = files.get(item['path'])
    if path is None or not Path(path).is_file():
      raise PluginRepoError(f'{bundle.name}@{bundle.version} is missing {item["path"]}')
    path = Path(path)
    if path.stat().st_size != item['size'] or sha256_file(path) != item['sha256']:
      raise PluginRepoError(f'{item["path"]} does not match plugin.json (size/sha256)',
                            code='plugin_verify_failed')
  with tempfile.TemporaryDirectory(prefix='albatross-plugin-') as temporary:
    destination = Path(temporary) / f'{bundle.name}-{bundle.version}.zip'
    build_bundle(destination, manifest, files)
    return install_bundle(destination, repo=repo, origin=origin, force=force, root=root)


def install_from_plugin_dir(directory, *, origin: str, repo: str = 'dir',
                            force: bool = False, root=None):
  """Package a directory with plugin.json (+ artifacts) and install it."""
  directory = Path(directory).expanduser()
  manifest = read_json(directory / 'plugin.json')
  if manifest is None:
    raise PluginRepoError(f'{directory}/plugin.json is missing or invalid')
  normalized = validate_manifest(manifest, str(directory / 'plugin.json'))
  bundle = PluginBundle.from_manifest(normalized)
  files: dict[str, Path] = {}
  for item in bundle.artifacts:
    path = directory / item['path']
    if not path.is_file():
      raise PluginRepoError(f'{bundle.name}@{bundle.version} is missing {item["path"]}')
    files[item['path']] = path
  for extra in ('plugin.dex.json', 'plugin.apk.json'):
    candidate = directory / extra
    if candidate.is_file():
      files[extra] = candidate
  return _install_manifest(normalized, files, repo=repo, origin=origin, force=force, root=root)


def install_from_local(value, *, name: str | None = None, version: str | None = None,
                       plugin_class: str | None = None, description: str = '',
                       author: str = '', targets=(), support: str = '', min_api: int = 26,
                       build_options=None, rebuild: bool = False, use_cache: bool = True,
                       force: bool = False, root=None, repo: str | None = None):
  """Install from a plugin dir, a Java source dir/module, or a bare .dex / .apk.

  A directory with ``plugin.json`` installs as-is.  A Java source tree is built
  first (same cached ``build-plugin`` pipeline as ``inject --plugin <dir>``) and
  gets a synthesized manifest, using ``name``/``version`` when given and
  ``<dir>`` / ``1.0.0`` otherwise.  A ``.dex``/``.apk`` is installed with the
  entry class taken from its sidecar (``<artifact>.json``).
  """
  from .plugin_bundle import normalize_targets
  from .plugin_source import is_plugin_source, prepare_plugin

  path = Path(value).expanduser()
  default_repo = 'dir' if path.is_dir() else 'artifact'
  artifact: Path | None = None
  dex_mode = True
  metadata: dict = {}
  if path.is_dir():
    if (path / 'plugin.json').is_file():
      if name or version:
        raise PluginRepoError(
          f'--name/--version do not apply to {path}: plugin.json already declares them',
          code='usage')
      return install_from_plugin_dir(path, origin=str(path.resolve()),
                                     repo=repo or default_repo, force=force, root=root)
    if not is_plugin_source(path) or not _has_java_sources(path):
      raise PluginRepoError(
        f'{path} contains neither plugin.json nor Java sources; build the plugin first '
        "(`albatross build-plugin`) or add a plugin.json", code='usage')
    from .plugin_builder import manifest_plugin_metadata
    metadata = manifest_plugin_metadata(path)
    prepared = prepare_plugin(path, plugin_class, build_options=build_options,
                             rebuild=rebuild, use_cache=use_cache)
    artifact = Path(prepared.dex)
    plugin_class = plugin_class or prepared.plugin_class
  elif path.is_file() and path.suffix.lower() in ('.dex', '.apk'):
    artifact = path
    dex_mode = path.suffix.lower() == '.dex'
    from .plugin_builder import read_plugin_sidecar
    data = read_plugin_sidecar(artifact) or {}
    metadata = data.get('manifest') if isinstance(data.get('manifest'), dict) else {}
    if not plugin_class:
      plugin_class = data.get('effective_class') or data.get('plugin_class')
      if not plugin_class:
        classes = [item for item in (data.get('plugin_classes') or []) if item]
        if len(classes) == 1:
          plugin_class = classes[0]
  else:
    raise PluginRepoError(
      f'cannot install {value}: expected a plugin directory (plugin.json), a Java source '
      'directory/module, a .dex or a .apk', code='usage')
  if not plugin_class:
    raise PluginRepoError(
      'cannot determine the plugin entry class; pass --plugin-class', code='usage')
  # An explicit value wins; otherwise the plugin_* meta-data describes it.
  description = description or str(metadata.get('description') or '')
  author = author or str(metadata.get('author') or '')
  support = support or str(metadata.get('support') or '')

  archive = 'plugin.dex' if dex_mode else 'plugin.apk'
  files = {archive: Path(artifact)}
  sidecar = Path(str(artifact) + '.json')
  if sidecar.is_file():
    files['plugin.dex.json' if dex_mode else 'plugin.apk.json'] = sidecar
  version_value = (version or '').strip()
  if not version_value and path.is_dir():
    # Source installs pick up the module's versionName / project version.
    from .plugin_builder import gradle_module_version
    candidate = gradle_module_version(path)
    if candidate:
      try:
        version_value = validate_version(candidate)
      except PluginRepoError:
        version_value = ''
  manifest = {
    'schema': PLUGIN_SCHEMA,
    'name': validate_name(name or default_plugin_name(path)),
    'version': validate_version(version_value or '1.0.0'),
    'plugin_class': plugin_class,
    'min_api': min_api,
    'description': description,
    'author': author,
    'targets': normalize_targets(targets),
    'support': support,
    'artifacts': {
      'dex': make_artifact(archive, artifact) if dex_mode else None,
      'apk': None if dex_mode else make_artifact(archive, artifact),
      'libs': [],
    },
  }
  return _install_manifest(manifest, files, repo=repo or default_repo,
                           origin=str(path.resolve()), force=force, root=root)


def install_from_archive(archive_path, *, origin: str, subpath: str | None = None,
                         repo: str = 'archive', force: bool = False, root=None):
  with tempfile.TemporaryDirectory(prefix='albatross-plugin-') as temporary:
    kind, selected = find_plugin_in_archive(archive_path, temporary, subpath)
    if kind == 'bundle':
      return install_bundle(selected, repo=repo, origin=origin, force=force, root=root)
    return install_from_plugin_dir(selected, origin=origin, repo=repo, force=force, root=root)


def install_from_url(url: str, *, subpath: str | None = None, force: bool = False,
                     root=None, timeout: float = DEFAULT_TIMEOUT):
  from .plugin_bundle import is_bundle_zip
  with tempfile.TemporaryDirectory(prefix='albatross-plugin-') as temporary:
    downloaded = download_url(url, temporary, timeout=timeout,
                              max_bytes=ARCHIVE_MAX_BYTES)
    if is_bundle_zip(downloaded):
      if subpath:
        raise PluginRepoError('--path only applies to archive sources', code='usage')
      return install_bundle(downloaded, repo='url', origin=url, force=force, root=root)
    return install_from_archive(downloaded, origin=url, subpath=subpath,
                                repo='url', force=force, root=root)


def install_from_git(value: str, *, ref: str | None = None, subpath: str | None = None,
                     force: bool = False, root=None, timeout: float = DEFAULT_TIMEOUT):
  with tempfile.TemporaryDirectory(prefix='albatross-plugin-') as temporary:
    archive = fetch_git_archive(value, temporary, ref=ref, timeout=timeout)
    return install_from_archive(archive, origin=value, subpath=subpath,
                                repo='git', force=force, root=root)


# ---------------------------------------------------------------------------
# publishing


def _read_sidecar(path: Path) -> dict | None:
  return read_json(path) if path.is_file() else None


def publish(source=None, *, name: str, version: str, repo_dir, plugin_class: str | None = None,
            description: str = '', author: str = '', targets=(), support: str = '',
            min_api: int = 26, dex=None, apk=None, libs=(), build_options=None,
            rebuild: bool = False, use_cache: bool = True, dry_run: bool = False,
            bundle_url: str | None = None, bundle_out=None) -> dict:
  """Build a bundle and write it (or only its URL) into ``repo_dir``'s index.json.

  With ``bundle_url`` (an absolute http(s)/file URL) the zip is *not* copied into
  the repository: the index entry points at the external location and the built
  bundle is written to ``bundle_out`` (default ``./<name>-<version>.zip``) for
  upload.  That keeps a git-hosted repository down to a single index.json.
  """
  from .plugin_source import is_plugin_source, prepare_plugin

  name = validate_name(name)
  version = validate_version(version)
  repo_dir = Path(repo_dir).expanduser()
  if bundle_url is not None:
    bundle_url = str(bundle_url).strip()
    if not is_absolute_bundle_url(bundle_url):
      raise PluginRepoError(
        f'--bundle-url must be an absolute URL with one of {", ".join(BUNDLE_URL_SCHEMES)}',
        code='usage')
  dex_path = Path(dex).expanduser() if dex else None
  apk_path = Path(apk).expanduser() if apk else None
  sidecar_path: Path | None = None
  prepared = None
  if source:
    source_path = Path(str(source)).expanduser()
    if is_plugin_source(source_path):
      prepared = prepare_plugin(
        source_path, plugin_class, build_options=build_options,
        rebuild=rebuild, use_cache=use_cache)
      dex_path = Path(prepared.dex)
      if prepared.build is not None and prepared.build.sidecar:
        sidecar_path = Path(prepared.build.sidecar)
      plugin_class = plugin_class or prepared.plugin_class
    elif source_path.suffix.lower() == '.dex':
      dex_path = source_path
    elif source_path.suffix.lower() == '.apk':
      apk_path = source_path
    else:
      raise PluginRepoError(
        f'cannot publish {source}: expected a Java source directory, .dex or .apk')
  for label, path in (('dex', dex_path), ('apk', apk_path)):
    if path is not None and not path.is_file():
      raise PluginRepoError(f'{label} artifact not found: {path}')
  if dex_path is None and apk_path is None:
    raise PluginRepoError('publish needs a dex or an apk (use --dex/--apk or a source path)')
  artifact_path = dex_path or apk_path
  from .plugin_builder import manifest_plugin_metadata, read_plugin_sidecar
  metadata: dict = {}
  if source and Path(str(source)).expanduser().is_dir():
    metadata = manifest_plugin_metadata(Path(str(source)).expanduser())
  sidecar_data = read_plugin_sidecar(artifact_path) or {}
  if isinstance(sidecar_data.get('manifest'), dict):
    for key, value in sidecar_data['manifest'].items():
      if value:
        metadata.setdefault(key, value)
  description = description or str(metadata.get('description') or '')
  author = author or str(metadata.get('author') or '')
  support = support or str(metadata.get('support') or '')
  if plugin_class is None:
    plugin_class = sidecar_data.get('effective_class') or sidecar_data.get('plugin_class')
    if not plugin_class:
      classes = sidecar_data.get('plugin_classes') or []
      if len(classes) == 1:
        plugin_class = classes[0]
  if not plugin_class:
    raise PluginRepoError(
      'cannot determine the plugin entry class; pass --plugin-class')
  if sidecar_path is None:
    candidate = Path(str(artifact_path) + '.json')
    if candidate.is_file():
      sidecar_path = candidate

  staging = Path(tempfile.mkdtemp(prefix='albatross-plugin-'))
  try:
    files: dict[str, Path] = {}
    if dex_path is not None:
      files['plugin.dex'] = dex_path
      if sidecar_path is not None and sidecar_path.is_file():
        files['plugin.dex.json'] = sidecar_path
    if apk_path is not None:
      files['plugin.apk'] = apk_path
      apk_sidecar = Path(str(apk_path) + '.json')
      if 'plugin.dex.json' not in files and apk_sidecar.is_file():
        files['plugin.apk.json'] = apk_sidecar
    lib_entries = []
    for item in libs:
      if isinstance(item, (tuple, list)) and len(item) == 2:
        abi, path = item
      else:
        abi, path = None, item
      path = Path(str(path)).expanduser()
      if not path.is_file():
        raise PluginRepoError(f'library not found: {path}')
      abi = abi or path.parent.name
      from .plugin_bundle import ABIS
      if abi not in ABIS:
        raise PluginRepoError(
          f'cannot infer an ABI for {path}; pass --lib ABI:PATH (one of {", ".join(ABIS)})')
      archive = f'lib/{abi}/{path.name}'
      files[archive] = path
      lib_entries.append((abi, archive))
    artifacts = {
      'dex': make_artifact('plugin.dex', dex_path) if dex_path is not None else None,
      'apk': make_artifact('plugin.apk', apk_path) if apk_path is not None else None,
      'libs': [],
    }
    for abi, archive in lib_entries:
      artifact = make_artifact(archive, files[archive])
      artifact['abi'] = abi
      artifacts['libs'].append(artifact)
    manifest = {
      'schema': PLUGIN_SCHEMA,
      'name': name,
      'version': version,
      'plugin_class': plugin_class,
      'min_api': int(min_api),
      'description': description,
      'author': author,
      'targets': list(targets),
      'support': support,
      'artifacts': artifacts,
      'built_at': _now_iso(),
    }
    validate_manifest(manifest, f'{name}@{version}')
    relative = f'plugins/{name}/{version}/{name}-{version}.zip'
    if bundle_url:
      # Index-only publish: the zip is hosted elsewhere, keep the repo small.
      planned_path = Path(bundle_out).expanduser() if bundle_out else (
        Path.cwd() / f'{name}-{version}.zip')
      build_path = Path(staging) / f'{name}-{version}.zip' if dry_run else planned_path
    else:
      planned_path = repo_dir / relative
      build_path = Path(staging) / f'{name}-{version}.zip' if dry_run else planned_path
    bundle_info = build_bundle(build_path, manifest, files)
  finally:
    shutil.rmtree(staging, ignore_errors=True)

  result = {
    'name': name,
    'version': version,
    'plugin_class': plugin_class,
    'bundle': str(planned_path),
    'bundle_url': bundle_url or relative,
    'sha256': bundle_info['sha256'],
    'size': bundle_info['size'],
    'artifacts': artifacts,
    'dry_run': bool(dry_run),
  }
  if dry_run:
    return result

  index_path = repo_dir / 'index.json'
  with _file_lock(repo_dir / '.publish.lock'):
    index = read_json(index_path)
    if index is None:
      index = {'schema': REPO_SCHEMA, 'name': repo_dir.name, 'plugins': []}
    elif index.get('schema') != REPO_SCHEMA:
      raise PluginRepoError(f'{index_path}: unsupported schema {index.get("schema")!r}')
    plugins = index.setdefault('plugins', [])
    plugin_entry = next((item for item in plugins if item.get('name') == name), None)
    if plugin_entry is None:
      plugin_entry = {'name': name, 'versions': []}
      plugins.append(plugin_entry)
    versions = [item for item in plugin_entry.get('versions', [])
                if item.get('version') != version]
    versions.append({
      'version': version,
      'plugin_class': plugin_class,
      'min_api': int(min_api),
      'description': description,
      'author': author,
      'targets': list(targets),
      'support': support,
      'artifacts': artifacts,
      'bundle': {'url': bundle_url or relative, 'sha256': bundle_info['sha256'],
                 'size': bundle_info['size']},
      'published_at': _now_iso(),
    })
    versions.sort(key=lambda item: version_key(item['version']), reverse=True)
    plugin_entry['versions'] = versions
    plugin_entry['latest'] = versions[0]['version']
    plugin_entry['summary'] = description or plugin_entry.get('summary') or ''
    plugin_entry['description'] = description or plugin_entry.get('description') or ''
    plugin_entry['author'] = author or plugin_entry.get('author') or ''
    index['plugins'] = sorted(plugins, key=lambda item: str(item.get('name')))
    index['schema'] = REPO_SCHEMA
    index['generated_at'] = _now_iso()
    validate_index(index, str(index_path))
    atomic_write_json(index_path, index)
  result['index'] = str(index_path)
  result['latest'] = plugin_entry['latest']
  return result
