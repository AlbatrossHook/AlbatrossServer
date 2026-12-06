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
"""launch 注入的二级过滤规格（进程名 / 组件类型）。

语法与 system_server agent 的 ``LaunchFilter`` 保持一致（两边各自校验，规格字符串
原样下发）：

- ``processes``：逗号分隔。``main`` 只匹配主进程（进程名 == 包名）；``:remote`` /
  ``remote`` 匹配冒号后最后一段；完整进程名或 ``*``/``?`` glob 匹配整名；``!token``
  排除（优先于包含）；只有排除项时默认全过。
- ``component_types``：逗号分隔。分类 ``activity``（含 top-activity/next-*）、
  ``service``、``broadcast``、``provider``（content provider）、``restart``、
  ``system``、``backup``、``added-application``、``link-fail``、``on-hold``、
  ``other``、``*``，也可以写 HostingRecord 原始类型（如 ``content provider``）；
  ``!token`` 排除。Python 侧优先用 :class:`ComponentType` 枚举（可补全、不会拼错），
  字符串写法仍然兼容。

注意：组件类型是「进程创建原因」（attachApplicationLocked 时的 HostingRecord），
不是每次组件启动；被过滤掉的进程之后被 Activity 在同一进程里启动不会补注入。
``restart``（崩溃/被系统拉起）跳过类型判，只按进程名/包名判。
"""
from __future__ import annotations

from enum import Enum

MAX_SPEC_LENGTH = 512
MAX_TOKENS = 32


class LaunchFilterError(ValueError):
  """过滤规格不合法（空 token、裸 `!`、非法字符、超长等）。"""


class ComponentType(str, Enum):
  """launch 过滤的组件类型常量（HostingRecord 分类）。

  枚举只是把常用值变成可补全的常量；``component_types`` 仍然接受普通字符串、
  ``!`` 排除项和 HostingRecord 原始类型（如 ``content provider``）。成员本身是
  ``str``，可以直接和字符串混在同一个列表里，例如::

      [ComponentType.ACTIVITY, ComponentType.SERVICE.exclude()]   # -> ['activity', '!service']
  """

  ACTIVITY = 'activity'
  SERVICE = 'service'
  BROADCAST = 'broadcast'
  PROVIDER = 'provider'
  RESTART = 'restart'
  SYSTEM = 'system'
  BACKUP = 'backup'
  ADDED_APPLICATION = 'added-application'
  LINK_FAIL = 'link-fail'
  ON_HOLD = 'on-hold'
  OTHER = 'other'
  ANY = '*'

  def exclude(self) -> str:
    """作为排除项使用（等价于手写 ``'!service'``）。"""
    return '!' + self.value

  def __str__(self) -> str:
    # Python 3.10 的 ``str, Enum`` 默认 __str__ 是 "ComponentType.ACTIVITY"，
    # f-string 拼进规格会变成匹配不到的类型；这里让 str()/format 都落到规范值。
    return self.value

  @classmethod
  def values(cls) -> tuple[str, ...]:
    """全部规范值（文档/校验/补全用）。"""
    return tuple(item.value for item in cls)


# component_types 参数可接受的类型：枚举、普通字符串、它们的列表/元组。
ComponentTypes = str | ComponentType | list[str | ComponentType] | tuple[str | ComponentType, ...] | None


def _is_ok_char(ch: str, allow_space: bool) -> bool:
  if ('a' <= ch <= 'z') or ('A' <= ch <= 'Z') or ('0' <= ch <= '9'):
    return True
  if ch in '.:_-*?':
    return True
  return allow_space and ch == ' '


def _normalize(value, *, kind: str) -> str | None:
  if value is None:
    return None
  if isinstance(value, (list, tuple)):
    if not value:
      return None
    parts: list[str] = []
    for item in value:
      if not isinstance(item, str):
        raise LaunchFilterError(f'{kind}: list items must be strings, got {type(item).__name__}')
      parts.extend(item.split(','))
  elif isinstance(value, str):
    if not value.strip():
      return None
    parts = value.split(',')
  else:
    raise LaunchFilterError(f'{kind}: expected a string or a list of strings, got {type(value).__name__}')
  tokens: list[str] = []
  for raw in parts:
    token = raw.strip()
    if not token:
      raise LaunchFilterError(f'{kind}: empty token in {value!r} (values are comma separated)')
    body = token[1:].strip() if token.startswith('!') else token
    if not body:
      raise LaunchFilterError(f'{kind}: bare "!" is not a valid token')
    for ch in body:
      if not _is_ok_char(ch, allow_space=(kind == 'component_types')):
        raise LaunchFilterError(f'{kind}: unsupported character {ch!r} in token {token!r}')
    # 只做校验；这里把 trim 后的 token 重新拼回去（保持用户大小写，agent 侧再归一比较）
    tokens.append(token)
  if len(tokens) > MAX_TOKENS:
    raise LaunchFilterError(f'{kind}: too many tokens ({len(tokens)} > {MAX_TOKENS})')
  result = ','.join(tokens)
  if len(result) > MAX_SPEC_LENGTH:
    raise LaunchFilterError(f'{kind}: spec too long ({len(result)} > {MAX_SPEC_LENGTH})')
  return result


def normalize_processes(value) -> str | None:
  """校验并规范化进程过滤规格；None/空串返回 None。"""
  return _normalize(value, kind='processes')


def normalize_component_types(value: ComponentTypes = None) -> str | None:
  """校验并规范化组件类型过滤规格；None/空串返回 None。

  接受 :class:`ComponentType` 枚举、字符串、它们的列表/元组（可混写，排除项用
  ``'!' + 值`` 或 ``ComponentType.X.exclude()``）。
  """
  return _normalize(value, kind='component_types')


def normalize(processes=None, component_types: ComponentTypes = None) -> tuple[str | None, str | None]:
  """一次规范化两个规格，返回 ``(processes, component_types)``。"""
  return normalize_processes(processes), normalize_component_types(component_types)


def has_filter(processes, component_types) -> bool:
  return bool(processes or component_types)
