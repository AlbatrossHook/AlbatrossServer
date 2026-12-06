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

from .albatross_client import AlbatrossClient, InjectFlag, AlbatrossInitFlags
from .inject_client import BaseClient
from .rpc_client import rpc_api, broadcast_api, byte
from .rpc_common import void, logger
from .wrapper import cached_class_property


class SystemServerClient(BaseClient):
  albatross_client: AlbatrossClient

  @cached_class_property
  def inject_flags(self):
    return InjectFlag.KEEP | InjectFlag.UNIX

  albatross_init_flags = AlbatrossInitFlags.FLAG_CALL_CHAIN

  @rpc_api
  def init(self) -> bool:
    """
    初始化系统服务器客户端

    Returns:
        bool: 是否初始化成功
    """

  @rpc_api
  def init_intercept(self) -> int:
    """
    初始化拦截功能

    Returns:
        int: 初始化结果
    """

  @rpc_api
  def get_top_activity(self, detail: bool = False) -> str:
    """
    获取顶层Activity信息

    Args:
        detail (bool): 是否获取详细信息，默认为False

    Returns:
        str: Activity信息
    """

  @rpc_api
  def get_front_activity(self) -> list:
    """
    获取前台Activity列表

    Returns:
        list: Activity列表
    """

  @rpc_api
  def get_front_activity_quick(self) -> list:
    """
    快速获取前台Activity列表

    Returns:
        list: Activity列表
    """

  @rpc_api
  def get_all_processes(self) -> dict:
    """
    获取所有进程信息

    Returns:
        dict: 进程信息字典
    """

  @rpc_api
  def start_activity(self, pkg: str, activity: str | None = None, user_id: int = 0) -> str:
    """
    启动Activity

    Args:
        pkg (str): 包名
        activity (str | None): Activity名称
        user_id (int): 用户ID

    Returns:
        str: 启动结果
    """

  @rpc_api
  def set_top_app(self, pkg: str) -> bool:
    """
    设置顶层应用

    Args:
        pkg (str): 包名

    Returns:
        str: 设置结果
    """

  def start_app(self, pkg: str):
    return self.start_activity(pkg, None, 0)

  @rpc_api
  def set_intercept_all(self, v: bool) -> bool:
    pass

  @rpc_api
  def set_intercept_app(self, pkg: str | None, clear: bool = True) -> int:
    """
    设置拦截应用

    Args:
        pkg (str | None): 包名
        clear (bool): 是否清除之前的设置，默认为True

    Returns:
        int: 设置结果
    """

  @rpc_api
  def set_intercept_filter(self, uid: int, pkg: str | None, processes: str | None,
      types: str | None) -> bool:
    """
    launch 注入的二级过滤：uid 命中后按 (包名, 进程名, 组件类型) 收窄。

    Args:
        uid (int): 目标 uid（与 set_intercept_app 返回的 uid 同一个键）
        pkg (str | None): 过滤项挂靠的包名；None 表示对该 uid 的所有包生效
        processes (str | None): 逗号分隔的进程规格（main、:remote、glob、! 排除）
        types (str | None): 逗号分隔的组件类型（activity/service/broadcast/provider/restart/...）

    Returns:
        bool: agent 是否接受该规格（旧 agent 没有这个 RPC 时调用会直接报错）
    """

  @rpc_api
  def force_stop_app(self, pkg: str) -> bool:
    """
    强制停止应用

    Args:
        pkg (str): 包名

    Returns:
        bool: 是否停止成功
    """

  @broadcast_api
  def launch_process(self, uid: int, pid: int, pkg: str, process: str, process_info: dict) -> byte:
    if self.debug:
      logger.info(f'launch process {uid}:{pid}:{process} {process_info}')
    return byte(-1)

  @broadcast_api
  def collect_data(self, data: str) -> void:
    if self.debug:
      logger.info('collect data %s', data)

  @rpc_api
  def add_watch_app(self, pkg: str, clear: bool = False) -> int:
    pass

  @rpc_api
  def set_app_android_id(self, uid: int, android_id: str) -> void:
    pass

  @rpc_api
  def clear_uid(self, uid: int) -> byte:
    pass

  @rpc_api
  def get_version(self) -> int:
    pass

  @rpc_api
  def allow_app_permission(self, pkg: str, permission_name: str, uid: int) -> str:
    pass

  @rpc_api
  def stability_test(self, count: int) -> void:
    pass
