import hashlib
import json
import zipfile
from pathlib import Path

from albatross import plugin_bundle


def fake_dex(path, class_name='demo.TinyPlugin', marker=b''):
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  descriptor = 'L' + class_name.replace('.', '/') + ';'
  path.write_bytes(b'dex\n035\x00' + descriptor.encode() + marker)
  return path


def fake_sidecar(dex, class_name='demo.TinyPlugin'):
  dex = Path(dex)
  sidecar = Path(str(dex) + '.json')
  sidecar.write_text(json.dumps({
    'schema': 1,
    'tool': 'test',
    'output': str(dex),
    'sha256': hashlib.sha256(dex.read_bytes()).hexdigest(),
    'size': dex.stat().st_size,
    'classes': 0,
    'plugin_classes': [class_name],
    'plugin_class': class_name,
    'plugin_class_source': 'class-scan',
  }), encoding='utf-8')
  return sidecar


def make_bundle(destination, dex, *, name='tiny-plugin', version='1.0.0',
                class_name='demo.TinyPlugin', apk=None, libs=()):
  """Build a bundle zip around an existing dex file."""
  dex = Path(dex)
  files = {'plugin.dex': dex}
  sidecar = Path(str(dex) + '.json')
  if sidecar.is_file():
    files['plugin.dex.json'] = sidecar
  artifacts = {'dex': plugin_bundle.make_artifact('plugin.dex', dex), 'apk': None, 'libs': []}
  if apk is not None:
    apk = Path(apk)
    files['plugin.apk'] = apk
    artifacts['apk'] = plugin_bundle.make_artifact('plugin.apk', apk)
  for abi, path in libs:
    path = Path(path)
    archive = f'lib/{abi}/{path.name}'
    files[archive] = path
    artifact = plugin_bundle.make_artifact(archive, path)
    artifact['abi'] = abi
    artifacts['libs'].append(artifact)
  manifest = {
    'schema': plugin_bundle.PLUGIN_SCHEMA,
    'name': name,
    'version': version,
    'plugin_class': class_name,
    'min_api': 26,
    'description': f'{name} test bundle',
    'author': 'tests',
    'targets': ['com.example.app'],
    'support': '',
    'artifacts': artifacts,
  }
  info = plugin_bundle.build_bundle(destination, manifest, files)
  return Path(destination), info


def make_plugin_dir(root, *, name='src-plugin', version='1.0.0',
                    class_name='demo.SrcPlugin', marker=b''):
  """A plugin.json + plugin.dex directory (as committed to a plugin repo)."""
  directory = Path(root) / f'{name}-{version}'
  directory.mkdir(parents=True, exist_ok=True)
  dex = fake_dex(directory / 'plugin.dex', class_name=class_name, marker=marker)
  fake_sidecar(dex, class_name=class_name)
  manifest = {
    'schema': plugin_bundle.PLUGIN_SCHEMA,
    'name': name,
    'version': version,
    'plugin_class': class_name,
    'min_api': 26,
    'description': f'{name} source',
    'author': 'tests',
    'targets': ['com.example.app'],
    'support': '',
    'artifacts': {
      'dex': plugin_bundle.make_artifact('plugin.dex', dex),
      'apk': None,
      'libs': [],
    },
  }
  (directory / 'plugin.json').write_text(json.dumps(manifest), encoding='utf-8')
  return directory


def zip_directory(directory, destination, *, prefix='repo-main'):
  """Zip a directory in GitHub-archive layout: <prefix>/<files>."""
  directory = Path(directory)
  destination = Path(destination)
  destination.parent.mkdir(parents=True, exist_ok=True)
  with zipfile.ZipFile(destination, 'w') as archive:
    for path in sorted(directory.rglob('*')):
      if path.is_file():
        archive.write(path, f'{prefix}/{path.relative_to(directory).as_posix()}')
  return destination
