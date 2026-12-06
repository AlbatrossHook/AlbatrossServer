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
"""Prepare a Java plugin from a source file/directory (compile + cache).

``prepare_plugin`` is the shared entry point used by the CLI, ``InjectOptions``
and the Python ``device`` methods.  It compiles with :mod:`albatross.plugin_builder`
and reuses a dex when the source tree, classpath, resource jar and toolchain are
byte-identical (``--rebuild`` forces a rebuild).
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from .exceptions import PluginBuildError
from .plugin_builder import (
  BuildOptions,
  BuildResult,
  JAVA_SOURCE_EXCLUDES,
  _iter_sources_with_suffix,
  _manifest_paths,
  active_namespace,
  build_plugin,
  collect_java_sources,
  default_resource_dir,
  dex_contains_class,
  find_framework_sources,
  gradle_declared_java_versions,
  java_source_root,
  read_plugin_sidecar,
  resolve_gradle_project_deps,
  resolve_toolchain,
  split_classpath,
)

CACHE_ENV = 'ALBATROSS_PLUGIN_CACHE'
CACHE_KEEP_ENV = 'ALBATROSS_PLUGIN_CACHE_KEEP'
CACHE_MIN_AGE_ENV = 'ALBATROSS_PLUGIN_CACHE_MIN_AGE'
# Bumped to 2 when --plugin-class stopped being part of the dex fingerprint.
CACHE_SCHEMA = 2
DEFAULT_CACHE_KEEP = 5
DEFAULT_CACHE_MIN_AGE = 3600


@dataclasses.dataclass(frozen=True)
class PluginSource:
  """A Java plugin source tree plus build options."""

  path: str
  plugin_class: str | None = None
  classpath: tuple[str, ...] = ()
  resource_dir: str | None = None
  framework_sources: tuple[str, ...] = ()
  min_api: int = 26
  java_version: int = 8
  debug: bool = False
  use_resource_jars: bool = True
  use_cache: bool = True
  rebuild: bool = False
  cwd: str | None = None
  android_sdk: str | None = None
  android_platform: str | None = None
  build_tools: str | None = None
  android_jar: str | None = None
  javac: str | None = None
  d8: str | None = None
  java_home: str | None = None
  keep_intermediate: bool = False
  write_metadata: bool = True
  require_plugin_class: bool = False
  use_gradle_deps: bool = True
  gradle_settings: str | None = None
  # 目标框架命名空间（None = Configuration.namespace / canonical）；发布构建把
  # qing.albatross 换名后，源码仍按 canonical 写，编译前自动改写。
  namespace: str | None = None

  def __fspath__(self):
    return str(self.path)


@dataclasses.dataclass
class PreparedPlugin:
  dex: str
  plugin_class: str | None
  source: str
  plugin_class_source: str | None = None
  cached: bool = False
  fingerprint: str | None = None
  build: BuildResult | None = None

  def to_dict(self) -> dict:
    build = self.build
    return {
      # Keep dex for backwards compatibility; output matches BuildResult.
      'dex': self.dex,
      'output': self.dex,
      'plugin_class': self.plugin_class,
      'plugin_class_source': self.plugin_class_source,
      'plugin_classes': list(build.plugin_classes) if build else [],
      'manifest_plugin_class': build.manifest_plugin_class if build else None,
      'source': self.source,
      'cached': self.cached,
      'fingerprint': self.fingerprint,
      'classes': build.classes if build else 0,
      'size': build.size if build else 0,
      'tools': build.tools if build else {},
      'commands': [list(command) for command in build.commands] if build else [],
      'classpath': list(build.classpath) if build else [],
      'support_sources': list(build.support_sources) if build else [],
      'dry_run': build.dry_run if build else False,
      'work_dir': build.work_dir if build else None,
      'sidecar': build.sidecar if build else None,
      'gradle': build.gradle_deps if build else {},
      'manifest': build.manifest_metadata if build else {},
    }


def is_plugin_source(value) -> bool:
  if isinstance(value, PluginSource):
    return True
  if value is None:
    return False
  try:
    path = Path(value).expanduser()
  except TypeError:
    return False
  return path.is_dir() or path.suffix.lower() == '.java'


def cache_root() -> Path:
  explicit = os.environ.get(CACHE_ENV)
  if explicit:
    return Path(explicit).expanduser().resolve()
  base = os.environ.get('XDG_CACHE_HOME') or (Path.home() / '.cache')
  return (Path(base) / 'albatross' / 'plugin-dex').resolve()


def _source_name(source: Path) -> str:
  name = source.stem if source.is_file() else source.name
  name = re.sub(r'[^A-Za-z0-9_.-]+', '_', name or '').strip('._')
  return name or 'plugin'


def _sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  try:
    with open(path, 'rb') as fp:
      for chunk in iter(lambda: fp.read(1024 * 1024), b''):
        digest.update(chunk)
  except OSError as exc:
    raise PluginBuildError(f'cannot read {path}: {exc}') from exc
  return digest.hexdigest()


def _file_stamp(path: Path) -> dict:
  try:
    stat = path.stat()
  except OSError:
    return {'path': str(path), 'missing': True}
  return {
    'path': str(path.resolve()),
    'size': stat.st_size,
    'mtime_ns': stat.st_mtime_ns,
  }


def _entry_digest(path: Path) -> dict:
  """Content digest of a file or a directory tree (never its mtime).

  Content-only on purpose: ``touch`` must not invalidate the plugin cache, but
  the file body must.  A single ``.java`` source is a file, so it has to go
  through the ``is_file`` branch -- walking it like a directory yields an empty
  digest and an edited plugin would silently reuse the stale dex.
  """
  path = path.resolve()
  if path.is_file():
    return {'path': str(path), 'sha256': _sha256_file(path)}
  if not path.is_dir():
    return {'path': str(path), 'missing': True}
  digest = hashlib.sha256()
  count = 0
  for dirpath, dirnames, filenames in os.walk(path):
    dirnames[:] = sorted(name for name in dirnames if name not in JAVA_SOURCE_EXCLUDES)
    for name in sorted(filenames):
      file_path = Path(dirpath) / name
      try:
        relative = file_path.relative_to(path).as_posix()
      except ValueError:
        relative = file_path.as_posix()
      digest.update(relative.encode('utf-8'))
      digest.update(b'\0')
      digest.update(_sha256_file(file_path).encode('ascii'))
      digest.update(b'\n')
      count += 1
  return {'path': str(path), 'tree_sha256': digest.hexdigest(), 'files': count}


def _unsupported_source_markers(root: Path) -> list[str]:
  """Kotlin/AIDL files the source-dir builder rejects (presence is the signal).

  A cache hit must not hide a newly added ``.kt``/``.aidl`` file: the build would
  fail while any exist, so their *paths* (not contents) belong in the fingerprint.
  """
  markers = []
  for suffix in ('.kt', '.aidl'):
    for path in _iter_sources_with_suffix(root, suffix):
      markers.append(str(path.resolve()))
  return sorted(markers)


def _module_sources_digest(module_dir: Path) -> dict:
  """Fingerprint the inputs javac actually takes from a Gradle project dependency.

  ``implementation`` modules are compiled into the plugin dex and ``compileOnly``
  modules are compiled to a classpath-only directory; both contribute only their
  Java sources (and, for precheck purposes, the Kotlin/AIDL paths).  Hashing the
  whole module tree made an edit to its README/tests/resources force a full
  plugin rebuild even though javac never sees those files.
  """
  module_dir = module_dir.resolve()
  try:
    sources = collect_java_sources(module_dir)
  except PluginBuildError:
    sources = []
  return {
    'path': str(module_dir),
    'sources': [_entry_digest(path) for path in sources],
    'unsupported': _unsupported_source_markers(module_dir),
  }


def _flat_dir_digest(directory: Path) -> dict:
  """Fingerprint the jars/AARs a ``flatDir`` repository contributes to javac."""
  directory = Path(directory)
  entries = []
  if directory.is_dir():
    for pattern in ('*.jar', '*.aar'):
      for path in sorted(directory.glob(pattern)):
        if path.is_file():
          entries.append(_entry_digest(path))
  return {'path': str(directory), 'entries': entries}


def _tool_stamp(path: str | None) -> dict:
  if not path:
    return {}
  return _file_stamp(Path(path))


def source_fingerprint(source: Path, options: BuildOptions) -> str:
  """Stable content fingerprint of every input that can change the dex."""
  cwd = Path(options.cwd or os.getcwd()).resolve()
  root = java_source_root(source)
  # Every manifest the metadata reader may consult is an input (module root and
  # src/main can both exist; the reader merges all of them).
  manifests = [path for path in _manifest_paths(source) if path.is_file()]
  payload = {
    'schema': CACHE_SCHEMA,
    'source': str(source.resolve()),
    'source_root': str(root.resolve()),
    # _entry_digest handles both a source directory and a single .java file.
    'source_tree': _entry_digest(root),
    # Adding a Kotlin/AIDL file must not hit a stale cache (the builder rejects
    # the tree while any exist, so only their presence matters).
    'unsupported_sources': _unsupported_source_markers(
      source if source.is_dir() else source.parent),
    'manifest': [_entry_digest(path) for path in manifests] or None,
    # plugin_class is deliberately absent: it selects the entry point at
    # injection time and never changes the compiled dex.
    'min_api': options.min_api,
    'java_version': options.java_version,
    'debug': bool(options.debug),
    'use_resource_jars': bool(options.use_resource_jars),
    'write_metadata': bool(options.write_metadata),
    'java_home_env': (options.environ if options.environ is not None else os.environ).get('JAVA_HOME'),
    # 命名空间决定插件源码是否被改写、classpath 是哪一套 AAR，必须进缓存键。
    'namespace': options.namespace or active_namespace(),
  }
  classpath = split_classpath(options.classpath, cwd)
  payload['classpath'] = [_entry_digest(Path(item)) for item in classpath]
  resource_dir = options.resource_dir or default_resource_dir()
  payload['resource_dir'] = str(Path(resource_dir).resolve()) if resource_dir else None
  if resource_dir:
    jar_dir = Path(resource_dir) / 'jar'
    payload['resource_entries'] = [
      _entry_digest(path) for path in sorted(jar_dir.glob('*')) if path.is_file()
    ] if jar_dir.is_dir() else []
  support_sources, _ = find_framework_sources(options.framework_sources, cwd, source)
  if support_sources:
    payload['support_sources'] = [_entry_digest(path) for path in support_sources]
  # Project dependencies resolved from build.gradle(.kts): only the Java sources
  # javac consumes are inputs (a README/test edit must not force a rebuild).
  gradle = resolve_gradle_project_deps(
    source, options.gradle_settings, options.use_gradle_deps,
  )
  payload['gradle'] = {
    'enabled': gradle.enabled,
    'settings': gradle.settings,
    'bundled': [_module_sources_digest(Path(directory))
                for _project, directory in gradle.bundled],
    'classpath': [_module_sources_digest(Path(directory))
                  for _project, directory in gradle.classpath],
    # build.gradle 不在源码树摘要里，但它声明了 javac 语言级别（框架模块是 17）：
    # 改了 sourceCompatibility 必须让缓存的 dex 失效。
    'java_versions': gradle_declared_java_versions(source, gradle),
    # flatDir 仓库里的 jar/AAR 也是 javac 输入（工程自己的框架 AAR）。
    'flat_dirs': [_flat_dir_digest(Path(directory)) for directory in gradle.flat_dirs],
  }
  tools = resolve_toolchain(options)
  payload['tools'] = {
    'javac': _tool_stamp(tools.javac),
    'd8': _tool_stamp(tools.d8),
    'android_jar': _tool_stamp(tools.android_jar),
  }
  encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
  return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _plugin_source_defaults(spec: PluginSource, source: Path) -> dict:
  """BuildOptions fields carried by a PluginSource, for *source*."""
  return dict(
    source=str(source),
    plugin_class=spec.plugin_class,
    classpath=spec.classpath,
    resource_dir=spec.resource_dir,
    framework_sources=spec.framework_sources,
    min_api=spec.min_api,
    java_version=spec.java_version,
    debug=spec.debug,
    use_resource_jars=spec.use_resource_jars,
    cwd=spec.cwd,
    android_sdk=spec.android_sdk,
    android_platform=spec.android_platform,
    build_tools=spec.build_tools,
    android_jar=spec.android_jar,
    javac=spec.javac,
    d8=spec.d8,
    java_home=spec.java_home,
    keep_intermediate=spec.keep_intermediate,
    write_metadata=spec.write_metadata,
    require_plugin_class=spec.require_plugin_class,
    use_gradle_deps=spec.use_gradle_deps,
    gradle_settings=spec.gradle_settings,
    namespace=spec.namespace,
  )


def _source_options(value, plugin_class, build_options) -> tuple[Path, BuildOptions]:
  explicit = build_options if isinstance(build_options, PluginSource) else None
  if isinstance(value, PluginSource):
    source = Path(value.path).expanduser()
    defaults = _plugin_source_defaults(value, source)
    if build_options is None or explicit is not None:
      options = BuildOptions(**defaults)
    elif isinstance(build_options, BuildOptions):
      options = dataclasses.replace(build_options, **defaults)
    else:
      extra = {key: item for key, item in dict(build_options).items()
               if key not in ('source', 'output', 'plugin_class')}
      options = BuildOptions(**{**defaults, **extra})
  else:
    source = Path(value).expanduser()
    if explicit is not None:
      # A PluginSource passed alongside a plain path still supplies its build settings.
      options = BuildOptions(**_plugin_source_defaults(explicit, source))
    elif build_options is None:
      options = BuildOptions(source=str(source))
    elif isinstance(build_options, BuildOptions):
      options = dataclasses.replace(build_options, source=str(source))
    else:
      extra = {key: item for key, item in dict(build_options).items()
               if key not in ('source', 'output', 'plugin_class')}
      options = BuildOptions(source=str(source), **extra)
  if plugin_class is not None:
    options.plugin_class = plugin_class
  return source, options


@contextlib.contextmanager
def _cache_lock(fingerprint: str):
  lock_dir = cache_root() / 'locks'
  try:
    lock_dir.mkdir(parents=True, exist_ok=True)
  except OSError:
    yield
    return
  path = lock_dir / f'{fingerprint}.lock'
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


def _read_cache_meta(path: Path) -> dict | None:
  try:
    data = json.loads(path.read_text(encoding='utf-8'))
  except (OSError, ValueError):
    return None
  return data if isinstance(data, dict) else None


def _env_int(name: str, default: int) -> int:
  try:
    return max(0, int(os.environ.get(name, default)))
  except (TypeError, ValueError):
    return default


def _touch_cache_meta(path: Path) -> None:
  """Mark a cache entry as used (pruning ranks by mtime)."""
  try:
    os.utime(path, None)
  except OSError:
    pass


def _prune_cache(source: Path, keep_dir: Path) -> None:
  """Drop old fingerprints of *source*, keeping the newest entries.

  Only entries older than ``ALBATROSS_PLUGIN_CACHE_MIN_AGE`` are removed beyond
  ``ALBATROSS_PLUGIN_CACHE_KEEP`` so a concurrent process reading a cached dex
  is not surprised by a just-deleted file.  ``KEEP=0`` disables pruning.
  """
  keep = _env_int(CACHE_KEEP_ENV, DEFAULT_CACHE_KEEP)
  if keep <= 0:
    return
  min_age = _env_int(CACHE_MIN_AGE_ENV, DEFAULT_CACHE_MIN_AGE)
  root = cache_root()
  try:
    children = [child for child in root.iterdir() if child.is_dir()]
  except OSError:
    return
  keep_dir = keep_dir.resolve()
  entries = []
  for child in children:
    if child.name in ('locks', 'dry-run'):
      continue
    meta_path = child / 'cache.json'
    meta = _read_cache_meta(meta_path)
    if not meta or meta.get('source') != str(source):
      continue
    try:
      mtime = meta_path.stat().st_mtime
    except OSError:
      continue
    entries.append((mtime, child.resolve()))
  entries.sort(key=lambda item: item[0], reverse=True)
  now = time.time()
  for index, (mtime, child) in enumerate(entries):
    # keep_dir counts towards KEEP but is never removed, even when its mtime
    # is not the newest one (mixed clocks/parallel builds).
    if child == keep_dir or index < keep:
      continue
    if min_age and now - mtime < min_age:
      continue
    shutil.rmtree(child, ignore_errors=True)


def _cached_plugin(source: Path, options: BuildOptions, dex: Path, sidecar: Path,
                   meta_path: Path, fingerprint: str) -> PreparedPlugin | None:
  if not dex.is_file():
    return None
  try:
    with open(dex, 'rb') as fp:
      if fp.read(4) != b'dex\n':
        return None
  except OSError:
    return None
  meta = _read_cache_meta(meta_path)
  side = read_plugin_sidecar(dex)
  if not meta or meta.get('fingerprint') != fingerprint:
    return None
  plugin_class = (meta or {}).get('plugin_class') or (side or {}).get('plugin_class')
  plugin_class_source = (meta or {}).get('plugin_class_source') or (side or {}).get('plugin_class_source')
  expected = (options.plugin_class or '').strip() or None
  if expected:
    # --plugin-class only selects an entry point; it never changes the dex.
    # Verify the descriptor instead of rebuilding an identical dex.
    if dex_contains_class(dex, expected) is False:
      raise PluginBuildError(
        f'class {expected} is not in the cached dex for {source}; '
        'check --plugin-class (or pass --rebuild if the source changed)'
      )
    plugin_class, plugin_class_source = expected, 'explicit'
  else:
    if options.require_plugin_class and not plugin_class:
      raise PluginBuildError(
        'no AlbatrossPlugin entry class found in the cached dex; '
        'rebuild with --rebuild or drop --require-plugin-class'
      )
    if plugin_class and dex_contains_class(dex, plugin_class) is False:
      return None
  expected_sha = (meta or {}).get('sha256') or (side or {}).get('sha256')
  if expected_sha and _sha256_file(dex) != expected_sha:
    return None
  if not options.write_metadata:
    try:
      sidecar.unlink()
    except OSError:
      pass
  build = BuildResult(
    output=str(dex),
    source=str(source),
    classes=int((meta or {}).get('classes') or (side or {}).get('classes') or 0),
    size=dex.stat().st_size,
    dry_run=False,
    tools=(meta or {}).get('tools') or {},
    plugin_classes=tuple((side or {}).get('plugin_classes') or ()),
    plugin_class=plugin_class,
    plugin_class_source=plugin_class_source,
    manifest_plugin_class=(side or {}).get('manifest_plugin_class'),
    sidecar=str(sidecar) if options.write_metadata and sidecar.is_file() else None,
    gradle_deps=(meta or {}).get('gradle') or {},
    manifest_metadata=(meta or {}).get('manifest') or {},
  )
  return PreparedPlugin(
    dex=str(dex),
    plugin_class=plugin_class,
    source=str(source),
    plugin_class_source=plugin_class_source,
    cached=True,
    fingerprint=fingerprint,
    build=build,
  )


def _write_cache_meta(meta_path: Path, fingerprint: str, result: BuildResult,
                      source: Path, options: BuildOptions) -> None:
  data = {
    'schema': CACHE_SCHEMA,
    'fingerprint': fingerprint,
    'source': str(source),
    'dex': result.output,
    'sha256': _sha256_file(Path(result.output)),
    'size': result.size,
    'classes': result.classes,
    'plugin_class': result.plugin_class,
    'plugin_class_source': result.plugin_class_source,
    'tools': result.tools,
    'built_at': int(time.time()),
    'min_api': options.min_api,
    'java_version': options.java_version,
    'debug': bool(options.debug),
    'gradle': result.gradle_deps,
    'manifest': result.manifest_metadata,
  }
  try:
    meta_path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + '\n',
                         encoding='utf-8')
  except OSError as exc:
    raise PluginBuildError(f'cannot write cache metadata {meta_path}: {exc}') from exc


def _resolve_source_output(source: Path, output: str) -> Path:
  path = Path(output).expanduser()
  raw = str(output)
  if path.is_dir() or raw.endswith(('/', os.sep)):
    return (path / f'{_source_name(source)}.dex').resolve()
  return path.resolve()


def _deliver_prepared(prepared: PreparedPlugin, source: Path, output: str | None,
                      options: BuildOptions) -> PreparedPlugin:
  """When an explicit output is requested, copy the (cached) dex there."""
  if not output:
    return prepared
  destination = _resolve_source_output(source, output)
  if Path(prepared.dex).resolve() == destination:
    return prepared
  destination.parent.mkdir(parents=True, exist_ok=True)
  shutil.copy2(prepared.dex, destination)
  src_sidecar = Path(str(prepared.dex) + '.json')
  dst_sidecar = Path(str(destination) + '.json')
  if options.write_metadata and src_sidecar.is_file():
    shutil.copy2(src_sidecar, dst_sidecar)
  elif not options.write_metadata:
    try:
      dst_sidecar.unlink()
    except OSError:
      pass
  build = prepared.build
  if build is not None:
    build = dataclasses.replace(
      build,
      output=str(destination),
      size=destination.stat().st_size,
      sidecar=str(dst_sidecar) if options.write_metadata and dst_sidecar.is_file() else None,
    )
  return PreparedPlugin(
    dex=str(destination),
    plugin_class=prepared.plugin_class,
    source=prepared.source,
    plugin_class_source=prepared.plugin_class_source,
    cached=prepared.cached,
    fingerprint=prepared.fingerprint,
    build=build,
  )


def prepare_plugin(value, plugin_class: str | None = None, *, build_options=None,
                   output: str | None = None, dry_run: bool = False,
                   rebuild: bool = False, use_cache: bool = True) -> PreparedPlugin:
  """Compile a plugin source tree (or pass a prebuilt artifact through)."""
  if not is_plugin_source(value):
    path = Path(str(value)).expanduser()
    if not path.is_file():
      raise PluginBuildError(f'plugin source not found: {value}')
    return PreparedPlugin(
      dex=str(path.resolve()),
      plugin_class=plugin_class,
      source=str(path.resolve()),
      plugin_class_source='cli' if plugin_class else None,
    )

  source, options = _source_options(value, plugin_class, build_options)
  if not source.exists():
    raise PluginBuildError(f'plugin source not found: {source}')
  source = source.resolve()
  if isinstance(value, PluginSource):
    rebuild = rebuild or value.rebuild
    use_cache = use_cache and value.use_cache

  if dry_run:
    planned = Path(output).expanduser().resolve() if output else (
      (cache_root() / 'dry-run' / f'{_source_name(source)}.dex').resolve())
    options = dataclasses.replace(options, source=str(source), output=str(planned),
                                  dry_run=True, write_metadata=False)
    result = build_plugin(options)
    return PreparedPlugin(
      dex=str(planned),
      plugin_class=result.plugin_class,
      source=str(source),
      plugin_class_source=result.plugin_class_source,
      fingerprint=None,
      build=result,
    )

  fingerprint = source_fingerprint(source, options)
  directory = cache_root() / fingerprint
  dex = directory / f'{_source_name(source)}.dex'
  sidecar = Path(str(dex) + '.json')
  meta_path = directory / 'cache.json'

  with _cache_lock(fingerprint):
    if use_cache and not rebuild:
      cached = _cached_plugin(source, options, dex, sidecar, meta_path, fingerprint)
      if cached is not None:
        _touch_cache_meta(meta_path)
        return _deliver_prepared(cached, source, output, options)
    directory.mkdir(parents=True, exist_ok=True)
    options = dataclasses.replace(options, source=str(source), output=str(dex))
    result = build_plugin(options)
    _write_cache_meta(meta_path, fingerprint, result, source, options)
    # Keep the cache bounded; prune runs under its own cross-process lock.
    with _cache_lock('_prune'):
      _prune_cache(source, directory)
    prepared = PreparedPlugin(
      dex=result.output,
      plugin_class=result.plugin_class,
      source=str(source),
      plugin_class_source=result.plugin_class_source,
      cached=False,
      fingerprint=fingerprint,
      build=result,
    )
    return _deliver_prepared(prepared, source, output, options)
