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

import json
import logging
import socket
import struct
from dataclasses import dataclass
from enum import Enum

from .wrapper import cached_subclass_property
logger = logging.getLogger("albatross")
MSG_APIS = 3
CALL_ID_MASK = 0xffff
BROADCAST_RESULT_NO_HANDLER = -120

old_version = False

STRING_ENCODING = 'utf-8'


class short(int):
  pass


class byte(int):
  pass


class ByteEnum(byte, Enum):
  pass


class double(float):
  pass


class long(int):
  pass


class u32(int):
  pass


@dataclass
class ResultRaw:
  result: int
  datas: bytes

  @staticmethod
  def parse_value(data, result):
    return ResultRaw(result, data)


class ServerReturnResult(ByteEnum):
  ERR_NO_SUPPORT = -123
  NO_HANDLE = -122
  HANDLE_EXCEPTION = -121
  RPC_JOB_TIMEOUT = -118   # 异步 job 超过硬超时仍无结果，服务端代答
  RPC_JOB_OVERLOAD = -117  # 异步工作线程被卡死 job 占住/队列满，拒绝投递
  RPC_SIGN_MISMATCH = -116 # 请求参数与注册签名不符（data 为 handler 名）

MSG_ASYNC_CALL = 23  # 与 server_common.h 的 MsgCommand 枚举序数一致


err_desc = {
  ServerReturnResult.ERR_NO_SUPPORT: "operation not support for method {}",
  ServerReturnResult.NO_HANDLE: "not find register handle method {}",
  ServerReturnResult.HANDLE_EXCEPTION: "occur exception when handle method {}",
  ServerReturnResult.RPC_JOB_TIMEOUT: "async job timeout for method {}",
  ServerReturnResult.RPC_JOB_OVERLOAD: "async job rejected (overloaded) for method {}",
  ServerReturnResult.RPC_SIGN_MISMATCH: "arguments mismatch registered sign for method {}",
}

void = type(None)


def rpc_api(fn=None, *, arm=False, is_async=False):
  """声明一个 RPC 方法。

  arm=True: "武装型"调用（cmodule/hook/trace 等改变目标进程状态的操作），
  开启武装记录后成功调用会被记进 arm_script，进程重启重连后可经 replay_arm
  自动重放。

  is_async=True: 服务端把该 handler 挪出单线程循环到工作线程执行（服务端方法
  需同时标 @AsyncRpc），卡死时只占工作线程并由服务端超时代答，循环与其它
  客户端不受影响。老服务端回 NO_HANDLE 时自动降级同步调用。
  """
  if fn is None:
    def decorator(f):
      f._api = True
      if arm:
        f._arm = True
      if is_async:
        f._async_call = True
      return f
    return decorator
  fn._api = True
  if is_async:
    fn._async_call = True
  return fn


def broadcast_api(fn):
  fn._broadcast = True
  return fn


def rpc_send_data(sock, data, call_id, cmd):
  if cmd is None:
    cmd = 0
  if cmd < 0:
    cmd = 256 + cmd
  if data:
    len_result = len(data) + (cmd << 24)
    head = b'wq' + struct.pack('<HI', call_id, len_result)
    payload = b''.join([head, data])
  else:
    len_result = cmd << 24
    payload = b'wq' + struct.pack('<HI', call_id, len_result)
  total_sent = sock.send(payload)
  data_len = len(payload)
  if total_sent == data_len:
    return
  while total_sent < data_len:
    send = sock.send(payload[total_sent:])
    if send == 0:
      raise ConnectionError()
    total_sent += send


def safe_receive(sock, n):
  chunk = sock.recv(n)
  if not chunk:
    raise socket.error("Socket closed")
  count = len(chunk)
  if count == n:
    return chunk
  buff_list = [chunk]
  while count < n:
    chunk = sock.recv(n - count)
    if not chunk:
      raise socket.error("Socket closed")
    buff_list.append(chunk)
    count += len(chunk)
  return b"".join(buff_list)


def rpc_receive_data(sock):
  bs = safe_receive(sock, 8)
  if bs[:2] != b'wq':
    raise struct.error('wrong head:' + str(bs))
  idx, len_result = struct.unpack('<HI', bs[2:])
  data_len_expect = len_result & 0xffffff
  result = len_result >> 24
  if data_len_expect:
    data_len = data_len_expect
    buff_list = []
    while data_len > 0:
      bs = sock.recv(data_len)
      if not bs:
        raise socket.error('socket close')
      data_len -= len(bs)
      buff_list.append(bs)
    if len(buff_list) == 1:
      data = buff_list[0]
    else:
      data = b''.join(buff_list)
    if len(data) != data_len_expect:
      logger.info(f"expect get data {data_len},but get {len(data)}")
  else:
    data = None
  if result >= 128:
    result -= 256
  return idx, result, data


def read_string(data, idx):
  str_len = data[idx + 0] + (data[idx + 1] << 8)
  if str_len == 0:
    return None, idx + 2
  if str_len == 0xffff:
    assert len(data) - idx > 0xffff
    for i in range(idx + 2 + 0xffff, len(data)):
      if data[i] == 0:
        str_len = i - idx - 2
        break
  s = data[idx + 2:idx + str_len + 2]
  try:
    s = s.decode(STRING_ENCODING)
  except UnicodeDecodeError:
    # 数据里混入非法 UTF-8（如孤立代理产生的 CESU-8）时替换坏字节，保证返回 str 且后续 json 仍可解析
    s = s.decode(STRING_ENCODING, errors='replace')
  return s, idx + 2 + str_len + 1


def read_json(data, idx):
  s, idx = read_string(data, idx)
  try:
    return json.loads(s), idx
  except Exception as e:
    logger.error('decode json fail %s %s', s, e)
  return s, idx


def read_bytes(data, idx):
  i, = struct.unpack('<i', data[idx:idx + 4])
  idx += 4
  bs = data[idx:idx + i]
  return bs, idx + i


def read_int(data, idx):
  i, = struct.unpack('<i', data[idx:idx + 4])
  return i, idx + 4


def read_u32(data, idx):
  i, = struct.unpack('<I', data[idx:idx + 4])
  return i, idx + 4


def read_bool(data, idx):
  return True if data[idx] != 0 else False, idx + 1


def read_byte(data, idx):
  return data[idx], idx + 1


def put_byte(data):
  if isinstance(data, bytes):
    return data
  if isinstance(data, str):
    d = data.encode()
    assert len(d) == 1, d
    return d
  return bytes([data])


def read_float(data, idx):
  return struct.unpack('<f', data[idx:idx + 4])[0], idx + 4


def put_float(v: float):
  return struct.pack('<f', v)


def read_double(data, idx):
  return struct.unpack('<d', data[idx:idx + 8])[0], idx + 8


def put_double(v: float):
  return struct.pack('<d', v)


def read_long(data, idx):
  return struct.unpack('<q', data[idx:idx + 8])[0], idx + 8


def put_long(data):
  return struct.pack('<q', data)


def put_u32(data):
  return struct.pack('<I', data)


def put_dict(data):
  return put_string(json.dumps(data, ensure_ascii=False))


def nop(data):
  return b''


def read_short(data, idx):
  return struct.unpack('<h', data[idx:idx + 2])[0], idx + 2


def put_int(i: int):
  return struct.pack('<i', i)


def put_short(i: int):
  return struct.pack('<h', i)


def put_bool(b: bool):
  if b:
    return b'\1'
  else:
    return b'\0'


def put_string(s: str):
  if s:
    bs = s.encode(STRING_ENCODING)
    s_len = len(bs)
    if s_len > 0xffff:
      s_len = 0xffff
    b_len = struct.pack('<H', s_len)
    return b''.join([b_len, bs, b'\0'])
  return b'\0\0'


def convert_int(cmd, idx, i: int):
  return cmd, idx, struct.pack('<i', i)


def convert_short(cmd, idx, i: int):
  return cmd, idx, struct.pack('<h', i)


def convert_bool(cmd, idx, b: bool):
  if b:
    return 1, idx, None
  else:
    return 0, idx, None


def convert_byte(cmd, idx, b: byte):
  return b, idx, None


def convert_bytes(cmd, idx, b: bytes):
  return cmd, idx, b


def convert_string(cmd, idx, s: str):
  if s:
    b_len = struct.pack('<H', len(s))
    return cmd, idx, b''.join([b_len, s.encode(STRING_ENCODING), b'\0'])
  return cmd, idx, b'\0\0'


def convert_json(cmd, idx, o):
  return convert_string(cmd, idx, json.dumps(o, ensure_ascii=False, indent=1))


def put_bytes(b: bytes):
  if b:
    return struct.pack('<i', len(b)) + b
  return b'\0\0\0\0'


arg_convert_tables = {int: put_int, str: put_string, str | None: put_string, bytes: put_bytes, bool: put_bool,
  float: put_float, double: put_double, byte: put_byte, long: put_long, u32: put_u32, socket.socket: nop,
  dict: put_dict}

arg_read_tables = {int: read_int, str: read_string, str | None: read_string, byte: read_byte, bool: read_bool,
  float: read_float, double: read_double, short: read_short, long: read_long, u32: read_u32, dict: read_json,
  list: read_json, bytes: read_bytes, socket.socket: socket.socket}
type_symbol_maps = {int: 'I', str: 's', byte: 'B', bool: 'Z', float: 'F', double: 'D', short: 'S', long: 'J', u32: 'I',
  bytes: 'b', void: 'V', dict: 'j', list: 'j'}  # dict/list 对齐 Java端ARG_STR


def read_char(data, idx):
  v, idx = read_byte(data, idx)
  return chr(v), idx


# 广播参数类型符号 → 接收端解析器。符号即 native ArgType 枚举值本身（见 include/albatross.h，
# ARG_INT='I'/ARG_JSON='j'/ARG_CHAR='C'...），服务端按注册时的参数类型逐字符下发。
broadcast_arg_readers = {'I': read_int, 'Z': read_bool, 's': read_string, 'B': read_byte,
  'J': read_long, 'j': read_json, 'S': read_short, 'F': read_float, 'D': read_double,
  'C': read_char, 'b': read_bytes}


def type_to_arg_desc(ts):
  return ''.join([type_symbol_maps[t] for t in ts])


class RpcException(Exception):
  pass


class WrongAnnotation(Exception):
  pass


class RpcCallException(RpcException):
  pass


class RpcCloseException(RpcException):
  pass


class RpcSendException(RpcException):
  pass


class BanRequestException(RpcException):
  pass


class JustReturn(object):
  def __init__(self, result):
    self.result = result


def create_call_function(arg_list, default_args, arg_index: dict = None):
  def __wrapper(client, *args, **kwargs):
    bs = []
    len_args = len(args)
    if len_args != len(arg_list):
      if len_args > len(arg_list):
        raise RuntimeError('too many arguments')
      if not default_args or len(default_args) + len_args < len(arg_list):
        raise RuntimeError('too few arguments')
      new_args = []
      new_args.extend(args)
      new_args.extend(default_args[(len_args - len(arg_list)):])
      if kwargs:
        for k, v in kwargs.items():
          if k not in arg_index:
            raise RuntimeError(f'{k} is not supported argument')
          idx = arg_index[k]
          new_args[idx] = v
      args = new_args
    for i, arg in enumerate(args):
      bs.append(arg_list[i](arg))
    return b''.join(bs)

  return __wrapper


def create_receive_function(arg_list):
  def __wrapper(client, sock_data: bytes, sock):
    args = []
    idx = 0
    for parser in arg_list:
      if parser == socket.socket:
        args.append(sock)
        continue
      arg, idx = parser(sock_data, idx)
      args.append(arg)
    return args

  return __wrapper


def parse_bool(data, result):
  return result > 0


def parse_byte(data, result):
  return result


def parse_int(data, result):
  if result == -1:
    raise Exception
  return struct.unpack('<i', data)[0]


def parse_long(data, result):
  if result == -1:
    raise Exception
  return struct.unpack('<q', data)[0]


def parse_str(data, result):
  return read_string(data, 0)[0]


def parse_bytes(data, result):
  return data


def parse_dict(data, result):
  if not data:
    return {}
  d, _ = read_json(data, 0)
  assert isinstance(d, dict)
  return d


def parse_list(data, result):
  if not data:
    return []
  d, _ = read_json(data, 0)
  assert isinstance(d, list)
  return d


class EnumResultParser(object):
  def __init__(self, enum_type, parser):
    self.enum_type = enum_type
    self.parser = parser

  def __call__(self, data, result):
    return self.enum_type(self.parser(data, result))


class EnumResultReader(object):
  def __init__(self, enum_type, parser):
    self.enum_type = enum_type
    self.parser = parser

  def __call__(self, cmd, idx, data):
    return self.enum_type(self.parser(cmd, idx, data))


return_type_mappings = {bool: staticmethod(parse_bool), int: staticmethod(parse_int),
                        str: staticmethod(parse_str), bytes: staticmethod(parse_bytes),
                        dict: staticmethod(parse_dict), list: staticmethod(parse_list),
                        byte: staticmethod(parse_byte), long: staticmethod(parse_long),
                        void: void}

return_convert_mappings = {bool: staticmethod(convert_bool), int: staticmethod(convert_int),
                           str: staticmethod(convert_string), bytes: staticmethod(convert_bytes),
                           dict: staticmethod(convert_json), list: staticmethod(convert_json),
                           void: None, short: staticmethod(convert_short), byte: staticmethod(convert_byte), None: None,
                           }

# 广播返回类型符号（ArgType 字符）→ 回包打包器：自动发现的广播（客户端未声明
# @broadcast_api）没有 RpcMeta 生成的 result_<name>，按 v2 下发签名的返回类型
# 字符就地合成；void/未知类型不登记（无回包预期）。
broadcast_result_packagers = {}
for _t, _sym in type_symbol_maps.items():
  _packager = return_convert_mappings.get(_t)
  if _packager is not None and _sym not in broadcast_result_packagers:
    broadcast_result_packagers[_sym] = _packager


# ---------------------------------------------------------------------------
# 动态 RPC：服务端在 MSG_APIS v2 里下发 "ret+args" 签名（ArgType 字符）后，
# 客户端无需预先写 @rpc_api 声明即可按签名编码参数、解码返回值。用于
# **运行时注册** 的方法（CModule 脚本里 AlbatrossRegisterRpcServer 注册的
# 方法，或服务端有而客户端还没声明的方法）。
#
# void 返回（'V'）按 parser=void 处理：与声明式 void 方法完全一致，只发包、
# 不等响应帧，调用返回 None（服务端对 void 不回帧；旧服务端多回的空响应由
# `while idx < method_id` 当孤儿帧丢弃）。
# ---------------------------------------------------------------------------

def parse_char(data, result):
  return chr(result & 0xff)


def parse_dynamic_int(data, result):
  return read_int(data, 0)[0]


def parse_dynamic_short(data, result):
  return read_short(data, 0)[0]


def parse_dynamic_long(data, result):
  return read_long(data, 0)[0]


def parse_dynamic_float(data, result):
  return read_float(data, 0)[0]


def parse_dynamic_double(data, result):
  return read_double(data, 0)[0]


def parse_dynamic_json(data, result):
  if not data:
    return None
  s, _ = read_string(data, 0)
  if not s:
    return None
  try:
    return json.loads(s)
  except Exception as e:
    logger.error('decode json fail %s %s', s, e)
    return s


def parse_dynamic_bytes(data, result):
  return read_bytes(data, 0)[0]


def put_bytes_arg(value):
  if isinstance(value, (bytearray, memoryview)):
    value = bytes(value)
  return put_bytes(value)


# ArgType 字符（见 include/albatross.h 的 ARG_*）→ 参数打包器 / 返回值解析器。
# 与 arg_convert_tables / return_type_mappings 不同，这两张表按 **wire 符号**
# 索引，且覆盖动态 handler 能注册的全部类型；'p'（ARG_PTR）不在
# registerDynamicHandler 的合法类型里，不支持。
dynamic_arg_packers = {
  'I': put_int,
  'Z': put_bool,
  's': put_string,
  'B': put_byte,
  'J': put_long,
  'S': put_short,
  'F': put_float,
  'D': put_double,
  'C': put_byte,
  'b': put_bytes_arg,
  'j': put_dict,
}

dynamic_result_parsers = {
  'Z': parse_bool,
  'B': parse_byte,
  'C': parse_char,
  'I': parse_dynamic_int,
  'S': parse_dynamic_short,
  'J': parse_dynamic_long,
  'F': parse_dynamic_float,
  'D': parse_dynamic_double,
  's': parse_str,
  'j': parse_dynamic_json,
  'b': parse_dynamic_bytes,
}


def create_dynamic_call_functions(name, signature):
  """按服务端下发的 "ret+args" 签名生成 (handler, parser)。

  handler(*args) 把位置参数按签名逐字符编码成 wire payload；parser(data, result)
  按返回类型解码。签名缺失、含未知符号或参数个数不符时抛 RpcCallException
  （在发包前失败，不会把错 shape 的 payload 发出去）。

  void 返回（'V'）的 parser 是 `void`：与声明式 void 一致，调用方只发包、不
  接收响应（旧服务端多回的空响应按孤儿帧丢弃）。约束：只支持位置参数（签名
  不带参数名）。
  """
  if not signature:
    raise RpcCallException(
      f'dynamic rpc {name}: server did not report a signature (MSG_APIS v2); '
      f'declare it with @rpc_api or pass signature="ret+args"')
  ret_symbol = signature[0]
  if ret_symbol == 'V':
    result_parser = void
  else:
    result_parser = dynamic_result_parsers.get(ret_symbol)
    if result_parser is None:
      raise RpcCallException(
        f'dynamic rpc {name}: unsupported return type {ret_symbol!r} in signature {signature!r}')
  packers = []
  for idx, symbol in enumerate(signature[1:]):
    packer = dynamic_arg_packers.get(symbol)
    if packer is None:
      raise RpcCallException(
        f'dynamic rpc {name}: unsupported argument type {symbol!r} '
        f'(arg {idx + 1}) in signature {signature!r}')
    packers.append(packer)
  arg_count = len(packers)

  def handler(*args, **kwargs):
    if kwargs:
      raise RpcCallException(
        f'dynamic rpc {name}: only positional arguments are supported '
        f'(signature {signature!r}), got {sorted(kwargs)}')
    if len(args) != arg_count:
      raise RpcCallException(
        f'dynamic rpc {name}: expects {arg_count} positional argument(s) for '
        f'signature {signature!r}, got {len(args)}')
    try:
      return b''.join(packer(arg) for packer, arg in zip(packers, args))
    except (TypeError, ValueError, AttributeError, AssertionError, struct.error) as e:
      raise RpcCallException(
        f'dynamic rpc {name}: cannot encode arguments for signature '
        f'{signature!r}: {e}') from e

  return handler, result_parser


class api_getter(object):

  def __init__(self, api_name):
    self.__doc__ = api_name
    self.api_name = api_name

  def __get__(self, obj, cls):
    method = self.api_name
    if obj is None:
      return self
    return obj.__getattr__(method)


def get_enum_real_type(t):
  while True:
    bases = t.__bases__
    for base in bases:
      if base in return_type_mappings:
        return base
    t = bases[0]
    if not issubclass(t, Enum):
      return t


class RpcApi(object):
  apis: dict
  broadcasts: dict

  @cached_subclass_property
  def apis(self):
    apis = {}
    broadcasts = {}
    for key, attr_value in self.__dict__.items():
      if callable(attr_value):
        is_api = hasattr(attr_value, '_api')
        if is_api:
          apis[key] = attr_value
        elif hasattr(attr_value, '_broadcast'):
          broadcasts[key] = attr_value
    self.broadcasts = broadcasts
    return apis

  @classmethod
  def mark_subclass(cls, attrs, api_list: list):
    apis = cls.apis
    if apis:
      for key, v in apis.items():
        fn = attrs.get(key)
        if callable(fn):
          fn._api = True
      api_list.append(apis)
    broadcasts = cls.broadcasts
    if broadcasts:
      for key, v in broadcasts.items():
        fn = attrs.get(key)
        if callable(fn):
          fn._broadcast = True
      api_list.append(broadcasts)
    for p in cls.__bases__:
      if p != RpcApi and issubclass(p, RpcApi):
        p.mark_subclass(attrs, api_list)
