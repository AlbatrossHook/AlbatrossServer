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
"""从 canonical resource 生成 `albatross/framework_classes.py`。

类清单只服务"反推/CLI decode/跨命名空间插件重写"：重写判定本身按结构化子包
规则（`class_map.FRAMEWORK_SUBPACKAGES`），清单过期不会造成静默错映射；
`test/dex_namespace_test.py` 会在 resource 可用时校验清单与 dex/jar 一致。

用法：
  python3 script/sync_framework_classes.py          # 重写清单
  python3 script/sync_framework_classes.py --check  # 只校验
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[1]
PACKAGE_HOME = REPO / 'albatross-python'
if str(PACKAGE_HOME) not in sys.path:
  sys.path.insert(0, str(PACKAGE_HOME))

from albatross import dex_namespace as dn  # noqa: E402

CANONICAL = 'qing.albatross'
TARGET = PACKAGE_HOME / 'albatross' / 'framework_classes.py'


def _resource_dirs():
  return [REPO / 'resource']


def _existing(paths):
  for path in paths:
    if Path(path).is_file():
      return Path(path)
  return None


def classes_from_dex(path: Path):
  image = dn.parse_dex(path.read_bytes())
  prefix = 'L' + CANONICAL.replace('.', '/') + '/'
  result = set()
  for descriptor in image.type_descriptors:
    text = descriptor.decode('utf-8', 'replace')
    if text.startswith(prefix) and text.endswith(';'):
      result.add(text[len(prefix):-1])
  return result


def classes_from_zip(path: Path, entry_prefix: str):
  result = set()
  try:
    with zipfile.ZipFile(path) as archive:
      for name in archive.namelist():
        if not name.startswith(entry_prefix) or not name.endswith('.class'):
          continue
        result.add(name[len(entry_prefix):-len('.class')])
  except (OSError, zipfile.BadZipFile):
    pass
  return result


def collect():
  result = set()
  dex_paths = []
  for resource in _resource_dirs():
    dex_paths.extend([resource / 'agent' / 'app_agent.dex',
                      resource / 'agent' / 'system_server.dex'])
  seen = set()
  for path in dex_paths:
    if not path.is_file() or path in seen:
      continue
    seen.add(path)
    result |= classes_from_dex(path)
  prefix = CANONICAL.replace('.', '/') + '/'
  jar_paths = []
  for resource in _resource_dirs():
    jar_paths.append(resource / 'jar' / 'albatross.jar')
    for aar in sorted((resource / 'jar').glob('*.aar')):
      jar_paths.append(aar)
  for path in jar_paths:
    if not path.is_file():
      continue
    if path.suffix == '.aar':
      # AAR 里是 classes.jar；用 zip 内嵌读法最省事：解出临时文件代价大，
      # 这里只按名字扫描（AAR 的 classes.jar 条目名不含 .class 列表）。
      try:
        with zipfile.ZipFile(path) as archive:
          for name in archive.namelist():
            if name != 'classes.jar':
              continue
            import io
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
              for item in inner.namelist():
                if item.startswith(prefix) and item.endswith('.class'):
                  result.add(item[len(prefix):-len('.class')])
      except (OSError, zipfile.BadZipFile):
        continue
    else:
      result |= classes_from_zip(path, prefix)
  # 只保留 canonical 命名空间下、确实在框架包根里的类；`demo`/`manager` 等
  # 目标 app/工具类不属于框架清单。包清单额外包含只有 R/BuildConfig 的包
  # （如 agent/system、system_server），它们参与包段映射/反推。
  from albatross import class_map
  framework_packages = {rel.rsplit('/', 1)[0] for rel in result
                        if rel.rsplit('/', 1)[0].split('/', 1)[0]
                        in class_map.FRAMEWORK_SUBPACKAGES}
  result = {rel for rel in result if class_map.is_framework_relative(rel)}
  return tuple(sorted(result)), tuple(sorted(framework_packages))


def render(classes, packages):
  lines = [
    '# Copyright 2025 QingWan (qingwanmail@foxmail.com)',
    '#',
    '# Licensed under the Apache License, Version 2.0 (the "License");',
    '# you may not use this file except in compliance with the License.',
    '# You may obtain a copy of the License at',
    '#',
    '#     http://www.apache.org/licenses/LICENSE-2.0',
    '#',
    '# Unless required by applicable law or agreed to in writing, software',
    '# distributed under the License is distributed on an "AS IS" BASIS,',
    '# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.',
    '# See the License for the specific language governing permissions and',
    '# limitations under the License.',
    '"""canonical 框架类/包清单（相对包路径）。',
    '',
    '自动生成，勿手改：`python3 script/sync_framework_classes.py`。',
    '只用于反推/CLI decode/跨命名空间插件重写；重写判定按结构化子包规则。',
    '"""',
    '',
    'FRAMEWORK_CLASSES = (',
  ]
  for name in classes:
    lines.append(f'  {name!r},')
  lines.append(')')
  lines.append('')
  lines.append('# 框架类出现过的全部包路径（含只有 R/BuildConfig 的包，供包段映射反推）。')
  lines.append('FRAMEWORK_PACKAGES = (')
  for name in packages:
    lines.append(f'  {name!r},')
  lines.append(')')
  lines.append('')
  return '\n'.join(lines)


def main(argv):
  classes, packages = collect()
  if not classes:
    print('no canonical resource dex/jar found; cannot sync framework_classes.py',
          file=sys.stderr)
    return 2
  if '--check' in argv:
    from albatross import class_map
    current = tuple(class_map.framework_classes())
    current_packages = tuple(class_map.framework_packages())
    if current == classes and current_packages == packages:
      print(f'framework_classes.py ok ({len(classes)} classes, '
            f'{len(packages)} packages)')
      return 0
    missing = sorted(set(classes) - set(current))
    extra = sorted(set(current) - set(classes))
    missing_pkg = sorted(set(packages) - set(current_packages))
    extra_pkg = sorted(set(current_packages) - set(packages))
    print(f'framework_classes.py out of date: missing={missing[:8]} extra={extra[:8]} '
          f'missing_packages={missing_pkg[:8]} extra_packages={extra_pkg[:8]}',
          file=sys.stderr)
    return 1
  TARGET.write_text(render(classes, packages), encoding='utf-8')
  print(f'wrote {TARGET} ({len(classes)} classes, {len(packages)} packages)')
  return 0


if __name__ == '__main__':
  raise SystemExit(main(sys.argv[1:]))
