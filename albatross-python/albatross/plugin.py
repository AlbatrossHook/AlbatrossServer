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

import os.path

from .wrapper import cached_class_property


class Plugin(object):
  dex_device_dst = None
  plugin_updated = False
  generate_id = False
  nil_plugin_id = -100

  @cached_class_property
  def plugin_tables(self):
    return {}

  @classmethod
  def create(cls, plugin_dex: str, plugin_class: str, plugin_lib: str | None = None, plugin_params: str = None,
      plugin_flags: int = 0):
    file_path_abs = os.path.abspath(plugin_dex)
    plugin_tables = cls.plugin_tables
    # 一个 dex 可以承载多个插件 entry（同一个 plugin_dex + 不同 plugin_class），
    # 所以缓存键必须是 (dex, class)，不能只用 dex 路径——否则第二个插件会命中
    # 第一个 Plugin 对象并把它的 class/lib/params 覆盖掉。
    cache_key = (file_path_abs, plugin_class)
    if cache_key in plugin_tables:
      plugin = plugin_tables[cache_key]
      plugin.plugin_dex = plugin_dex
      plugin.plugin_class = plugin_class
      plugin.plugin_lib = plugin_lib
      plugin.plugin_params = plugin_params
      plugin.plugin_flags = plugin_flags
    else:
      if cls.generate_id:
        plugin_id = len(plugin_tables)
      else:
        plugin_id = cls.nil_plugin_id
      plugin = Plugin(plugin_id, plugin_dex, plugin_class, plugin_lib, plugin_params, plugin_flags)
      plugin_tables[cache_key] = plugin
    return plugin

  def __init__(self, plugin_id, plugin_dex: str, plugin_class: str, plugin_lib: str | None, plugin_params: str,
      plugin_flags: int):
    self.plugin_id = plugin_id
    self.plugin_dex = plugin_dex
    self.plugin_class = plugin_class
    self.plugin_lib = plugin_lib
    self.plugin_params = plugin_params
    self.plugin_flags = plugin_flags

  def __repr__(self):
    return f'<Plugin: {self.plugin_class}>'


def clear_plugin():
  plugin_tables: dict = cached_class_property.pop(Plugin, "plugin_tables")
  if plugin_tables is not cached_class_property.nil_value:
    plugin_tables.clear()
