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
"""Interactive RPC console for an injected app process.

After ``albatross inject`` the app_agent exposes its built-in AppApi
RPC surface (plus any method a plugin/CModule registered at runtime).  This
module opens that socket through an adb forward and provides a small REPL whose
main command is ``rpc <method> [args...]``; arguments are converted using the
signature the server reports in MSG_APIS v2.

Only RPC calls are supported for now (no broadcasts, file transfer, etc.).
"""
from __future__ import annotations

import difflib
import json
import os
import shlex
import sys
import threading
import time

from .app_client import AppClient
from .exceptions import PluginInjectionError
from .rpc_common import RpcCloseException

DEFAULT_CONNECT_TIMEOUT = 20.0
DEFAULT_PROMPT = 'albatross> '

_ARG_NAMES = {
  'I': 'int',
  'Z': 'bool',
  's': 'str',
  'B': 'byte',
  'J': 'long',
  'S': 'short',
  'F': 'float',
  'D': 'double',
  'C': 'char',
  'b': 'bytes',
  'j': 'json',
}

_RETURN_NAMES = dict(_ARG_NAMES, V='void')


class ConsoleError(Exception):
  """A command/argument problem that should be reported without leaving."""


def arg_type_name(symbol: str) -> str:
  return _ARG_NAMES.get(symbol, f'?{symbol}')


def return_type_name(symbol: str) -> str:
  return _RETURN_NAMES.get(symbol, f'?{symbol}')


def describe_method(name: str, signature: str | None) -> str:
  """Format ``name(args) -> ret`` from a MSG_APIS v2 "ret+args" signature."""
  if not signature:
    return f'{name}(?)'
  args = ', '.join(arg_type_name(symbol) for symbol in signature[1:])
  return f'{name}({args}) -> {return_type_name(signature[0])}'


_RETRY_SAFE_PREFIXES = ('get_', 'is_', 'has_', 'list_', 'dump_', 'describe_')
_RETRY_SAFE_METHODS = frozenset({
  'ping', 'getuid', 'get_tid', 'get_address', 'class_loaders',
  'trace_status', 'native_trace_status', 'java_method_trace_status',
  'hook_events_status', 'trace_count', 'support_extend_kpm',
})


def retry_is_safe(name: str) -> bool:
  """Read-only-ish methods that may be retried after a dropped connection."""
  return name in _RETRY_SAFE_METHODS or name.startswith(_RETRY_SAFE_PREFIXES) \
      or name.endswith('_status')


def parse_argument(symbol: str, token: str):
  """Convert one command-line token to the value the wire packer expects."""
  if symbol == 'Z':
    lowered = token.lower()
    if lowered in ('1', 'true', 'yes', 'on'):
      return True
    if lowered in ('0', 'false', 'no', 'off'):
      return False
    raise ConsoleError(f'expected a boolean (true/false), got {token!r}')
  if symbol in ('I', 'S', 'J', 'B'):
    try:
      return int(token, 0)
    except ValueError:
      raise ConsoleError(f'expected an integer, got {token!r}') from None
  if symbol in ('F', 'D'):
    try:
      return float(token)
    except ValueError:
      raise ConsoleError(f'expected a floating-point number, got {token!r}') from None
  if symbol == 'C':
    if len(token) == 1:
      return ord(token)
    try:
      return int(token, 0)
    except ValueError:
      raise ConsoleError(f'expected one character or a code point, got {token!r}') from None
  if symbol == 'b':
    if token.startswith('hex:'):
      try:
        return bytes.fromhex(token[4:])
      except ValueError as exc:
        raise ConsoleError(f'invalid hex bytes: {exc}') from None
    return token.encode('utf-8')
  if symbol == 'j':
    try:
      return json.loads(token)
    except json.JSONDecodeError as exc:
      raise ConsoleError(f'invalid JSON: {exc}') from None
  if symbol == 's':
    return token
  raise ConsoleError(f'argument type {symbol!r} is not supported by the console')


def format_result(value) -> str:
  if isinstance(value, str):
    return value
  if isinstance(value, (dict, list)):
    return json.dumps(value, ensure_ascii=False, indent=2, default=repr)
  if isinstance(value, (bytes, bytearray, memoryview)):
    data = bytes(value)
    if data and all(32 <= byte < 127 or byte in b'\t\r\n' for byte in data[:256]):
      text = data.decode('utf-8', 'replace')
      suffix = '...' if len(data) > 256 else ''
      return f'bytes[{len(data)}]: {text[:256]}{suffix}'
    preview = data[:64].hex()
    suffix = '...' if len(data) > 64 else ''
    return f'bytes[{len(data)}]: {preview}{suffix}'
  return repr(value)


JSON_BYTES_LIMIT = 4096


def json_value(value):
  """Turn an RPC result into something json.dumps handles without exploding."""
  if value is None or isinstance(value, (str, int, float, bool)):
    return value
  if isinstance(value, (bytes, bytearray, memoryview)):
    data = bytes(value)
    return {
      'type': 'bytes',
      'length': len(data),
      'hex': data[:JSON_BYTES_LIMIT].hex(),
      'truncated': len(data) > JSON_BYTES_LIMIT,
    }
  if isinstance(value, (dict, list)):
    try:
      json.dumps(value)
      return value
    except (TypeError, ValueError):
      return repr(value)
  return repr(value)


def _owned_forward(device, port) -> bool:
  owned = getattr(device, '_owned_forward_ports', None)
  try:
    return port in owned if owned is not None else False
  except TypeError:
    return False


def connect_app_client(device, *, target=None, pid=None, timeout=DEFAULT_CONNECT_TIMEOUT,
                       poll_interval=0.5, name=None, process=None, first=False,
                       wait_for_process=False, require_injected=True):
  """Select a target process and wait for its RPC socket.

  ``wait_for_process`` is for launch flows (the app is still starting);
  otherwise a missing process fails immediately.  ``require_injected`` fails
  fast when the process exists but has no agent (use ``--inject-if-needed``);
  post-injection/launch flows pass False and wait for the endpoint.

  Returns ``(client, info)``; ``info`` carries serial/target/pid/process/
  address/port.  Raises process selection errors or PluginInjectionError.
  """
  from .processes import (NoRunningProcessError, NotInjectedError,
                          describe_process, list_processes, select_process)

  deadline = time.monotonic() + max(0.0, timeout)
  serial = getattr(device, 'serial_no', None) or getattr(device, 'device_id', None)
  last_error = None
  ports = []
  while True:
    if pid is not None:
      selected = describe_process(device, pid, target)
      candidates = [selected]
    else:
      candidates = list_processes(device, target, include_address=True)
      if not candidates:
        if wait_for_process:
          if time.monotonic() >= deadline:
            raise NoRunningProcessError(
              f'no running Java process for {target} after {timeout:.0f}s; '
              f'start the app or use: albatross inject {target} --mode launch')
          time.sleep(poll_interval)
          continue
        raise NoRunningProcessError(
          f'no running Java process for {target}; start the app, or use '
          f'--inject-if-needed / albatross inject {target} --mode launch')
      selected = select_process(candidates, process, target=target, first=first)

    address = selected.address
    if not address:
      try:
        address = device.client.get_address(selected.pid) or None
      except Exception as exc:
        last_error = exc
    if not address and require_injected:
      where = selected.name or selected.comm or f'pid {selected.pid}'
      raise NotInjectedError(
        f'process {selected.pid} ({where}) is not injected; '
        're-run with --inject-if-needed or use inject first', candidates)
    if address:
      port = None
      try:
        port = device.get_forward_port('localabstract:' + address)
      except Exception as exc:
        last_error = exc
      if port:
        if port not in ports:
          ports.append(port)
        try:
          app_client = AppClient(port, name=name or f'{target or "pid"}:{selected.pid}')
        except Exception as exc:
          last_error = exc
        else:
          return app_client, {
            'target': target,
            'pid': selected.pid,
            'process': selected.name,
            'comm': selected.comm,
            'serial': serial,
            'address': address,
            'port': port,
            'ports': list(ports),
          }
    if time.monotonic() >= deadline:
      detail = f': {last_error}' if last_error else ''
      where = target if target else f'pid {pid}'
      raise PluginInjectionError(
        f'no RPC endpoint for {where} after {timeout:.0f}s{detail}'
      )
    time.sleep(poll_interval)


class RpcConsole:
  """Line-oriented console over an app_agent RPC connection."""

  prompt = DEFAULT_PROMPT

  def __init__(self, client, *, info=None, stream=None, output_stream=None,
               input_stream=None, error_stream=None, prompt=None, verbose=False,
               json_output=False, fail_fast=False, timing=False,
               reconnect=None, auto_reconnect=False, subscribe=False,
               retry_unsafe=False, no_history=False, list_processes=None,
               connect_process=None, events_file=None):
    self.client = client
    self.info = dict(info or {})
    # stream= is the historical alias for the output stream (tests use it).
    if output_stream is None:
      output_stream = stream
    self.output = output_stream if output_stream is not None else sys.stdout
    self.input = input_stream if input_stream is not None else sys.stdin
    self.error_stream = error_stream if error_stream is not None else sys.stderr
    self.verbose = verbose
    self.json_output = json_output
    self.fail_fast = fail_fast
    self.timing = timing
    self.retry_unsafe = retry_unsafe
    self.no_history = no_history
    self.list_processes = list_processes
    self.connect_process = connect_process
    self.broadcast_filter = None
    self._events_fp = None
    if events_file:
      try:
        self._events_fp = open(events_file, 'a', encoding='utf-8')
        try:
          os.chmod(events_file, 0o600)
        except OSError:
          pass
      except OSError:
        self._events_fp = None
    self.reconnect = reconnect
    self.auto_reconnect = bool(auto_reconnect and reconnect is not None)
    self.subscriber = None
    self._auto_subscribe = bool(subscribe)
    self.broadcast_count = 0
    self._write_lock = threading.RLock()
    self._bind_client(self.client)
    self._update_prompt(prompt)
    self.exit_requested = False
    self.failed = False
    self.current_command = None
    self.current_method = None
    self.commands = {
      'help': self._cmd_help,
      '?': self._cmd_help,
      'methods': self._cmd_methods,
      'apis': self._cmd_methods,
      'describe': self._cmd_describe,
      'ping': self._cmd_ping,
      'refresh': self._cmd_refresh,
      'flush': self._cmd_refresh,
      'info': self._cmd_info,
      'verbose': self._cmd_verbose,
      'rpc': self._cmd_rpc,
      'call': self._cmd_rpc,
      'subscribe': self._cmd_subscribe,
      'unsubscribe': self._cmd_unsubscribe,
      'listen': self._cmd_listen,
      'processes': self._cmd_processes,
      'pids': self._cmd_processes,
      'connect': self._cmd_connect,
      'reconnect': self._cmd_reconnect,
      'quit': self._cmd_quit,
      'exit': self._cmd_quit,
    }

  def subscribe_if_requested(self, silent=True):
    if self._auto_subscribe:
      self._auto_subscribe = False
      try:
        self._subscribe(silent=silent)
      except Exception as exc:
        self.error(f'error: {exc}')

  def _bind_client(self, client):
    if self.json_output:
      # Verbose request/response logs must not corrupt the JSONL stdout stream.
      def _json_log(*args, **kwargs):
        print(*args, file=self.error_stream, **kwargs)
      client.log = _json_log
      client.rpc_log = _json_log

  def _update_prompt(self, prompt=None):
    if prompt is not None:
      self.prompt = prompt
      return
    target = self.info.get('target')
    pid = self.info.get('pid')
    if target and pid:
      self.prompt = f'alb[{target}:{pid}]> '
    elif target or pid:
      self.prompt = f'alb[{target or pid}]> '

  # ---- output helpers ----

  def write(self, text=''):
    if not self.json_output:
      with self._write_lock:
        print(text, file=self.output, flush=True)

  def emit(self, event):
    """Emit one structured event (JSON Lines) when --json is active."""
    if self.json_output:
      with self._write_lock:
        print(json.dumps(event, ensure_ascii=False, default=repr),
              file=self.output, flush=True)

  def error(self, text):
    if self.json_output:
      event = {'ok': False, 'command': self.current_command, 'error': text}
      if self.current_method:
        event['method'] = self.current_method
      self.emit(event)
    else:
      with self._write_lock:
        print(text, file=self.error_stream, flush=True)

  def banner(self):
    target = self.info.get('target') or '?'
    pid = self.info.get('pid') or '?'
    process = self.info.get('process')
    serial = self.info.get('serial')
    detail = f'connected to {target} (pid {pid})'
    if process and process != target:
      detail += f' process={process}'
    if serial:
      detail += f' on {serial}'
    self.write(detail)
    self.write("type 'help' for commands, 'quit' to exit; a blank line is ignored")

  def report_connected(self):
    if self.json_output:
      event = {'command': 'connect', 'ok': True}
      for key in ('serial', 'target', 'pid', 'process', 'comm', 'address', 'port'):
        if self.info.get(key) is not None:
          event[key] = self.info[key]
      event['methods'] = len(self.client.allow_apis or {})
      self.emit(event)
    else:
      self.banner()

  def _reattach_command(self) -> str:
    target = self.info.get('target')
    pid = self.info.get('pid')
    serial = self.info.get('serial')
    parts = ['albatross', 'rpc']
    if target:
      parts.append(shlex.quote(str(target)))
    if pid is not None:
      parts.extend(['--pid', str(pid)])
    if serial:
      parts.extend(['-s', shlex.quote(str(serial))])
    return ' '.join(parts)

  def report_detached(self, reason: str = 'quit') -> None:
    """Print a reconnect hint after an interactive console exits."""
    target = self.info.get('target')
    pid = self.info.get('pid')
    serial = self.info.get('serial')
    where = f'{target}:{pid}' if target and pid else (str(pid) if pid else str(target or '?'))
    command = self._reattach_command()
    if self.json_output:
      self.emit({
        'command': 'exit',
        'reason': reason,
        'target': target,
        'pid': pid,
        'serial': serial,
        'reattach': command,
      })
      return
    try:
      self.write('')
      self.write(f'detached from {where}')
      if command:
        self.write(f'reconnect with: {command}')
    except Exception:
      pass

  # ---- command dispatch ----

  def execute(self, line: str) -> bool:
    """Run one line; returns False when the console should exit."""
    try:
      tokens = shlex.split(line)
    except ValueError as exc:
      raise ConsoleError(f'cannot parse the command line: {exc}') from None
    if not tokens or tokens[0].startswith('#'):
      return True
    name, rest = tokens[0], tokens[1:]
    self.current_command = name
    self.current_method = None
    handler = self.commands.get(name)
    if handler is not None:
      return handler(rest)
    if name in (self.client.allow_apis or {}):
      self.current_method = name
      self._call(name, rest, raw=False, timeout=None)
      return True
    if name.startswith('-'):
      raise ConsoleError(f'unknown option: {name}')
    # A method registered at runtime (CModule/plugin) only shows up after the
    # API table is re-read; do that once before reporting an unknown command.
    self._refresh_api()
    if name in (self.client.allow_apis or {}):
      self.current_method = name
      self._call(name, rest, raw=False, timeout=None)
      return True
    raise ConsoleError(
      f'unknown command: {name}{self._suggest(name)} '
      f'(try help, methods or rpc {name} ...)')

  def _suggest(self, name):
    candidates = list(self.commands) + list(self.client.allow_apis or {})
    matches = difflib.get_close_matches(name, candidates, n=3, cutoff=0.5)
    return f'; did you mean: {", ".join(matches)}?' if matches else ''

  def _refresh_api(self):
    try:
      self.client.flush_api()
    except Exception:
      pass

  def _setup_readline(self):
    """History + tab completion for the interactive prompt (best effort)."""
    try:
      import readline
    except ImportError:
      return None
    self._history_path = os.path.expanduser('~/.albatross/console_history')
    if not self.no_history:
      try:
        os.makedirs(os.path.dirname(self._history_path), exist_ok=True)
        readline.read_history_file(self._history_path)
      except OSError:
        pass
      readline.set_history_length(1000)
    try:
      readline.parse_and_bind('tab: complete')
    except Exception:
      pass
    readline.set_completer(self._complete)
    return readline

  def _save_history(self, readline_module):
    if self.no_history:
      return
    try:
      readline_module.write_history_file(self._history_path)
    except OSError:
      pass

  def _complete(self, text, state):
    names = list(self.commands) + sorted(self.client.allow_apis or {})
    try:
      import readline
      before = readline.get_line_buffer()
      words = before.split()
    except ImportError:
      before, words = '', []
    if words and words[0] in ('rpc', 'call', 'describe', 'help') \
        and (len(words) > 1 or before.endswith(' ')):
      names = sorted(self.client.allow_apis or {})
    matches = [name for name in names if name.startswith(text)]
    if state < len(matches):
      return matches[state]
    return None

  def run(self, lines=None) -> int:
    """Read and execute lines; ``lines`` replaces stdin for scripted runs."""
    interactive = lines is None and getattr(self.input, 'isatty', lambda: False)()
    readline_module = None
    exit_reason = 'eof'
    if lines is None:
      if interactive:
        self.report_connected()
        readline_module = self._setup_readline()
      else:
        try:
          lines = [line for line in self.input.read().splitlines() if line.strip()]
        except Exception:
          lines = []
    if self.json_output and not interactive:
      self.report_connected()
    self.subscribe_if_requested(silent=not interactive)
    pending = iter(lines) if lines is not None else None
    try:
      while True:
        if pending is None:
          try:
            if self.json_output:
              # Keep stdout a pure JSONL stream: the prompt goes to stderr.
              self.error_stream.write(self.prompt)
              self.error_stream.flush()
              line = input()
            else:
              line = input(self.prompt)
          except KeyboardInterrupt:
            self.write('^C')
            continue
          except EOFError:
            exit_reason = 'eof'
            break
          if not line:
            # A bare Enter must not detach the session; only quit/exit/EOF do.
            continue
        else:
          try:
            line = next(pending)
          except StopIteration:
            break
        if not line.strip():
          continue
        try:
          if not self.execute(line):
            exit_reason = 'quit'
            break
        except ConsoleError as exc:
          self.failed = True
          self.error(f'error: {exc}')
          if self.fail_fast:
            exit_reason = 'error'
            break
        except KeyboardInterrupt:
          self.failed = True
          self.error('interrupted')
          if self.fail_fast:
            exit_reason = 'error'
            break
        except Exception as exc:  # RPC/connection errors must not kill the console
          self.failed = True
          self.error(f'error: {type(exc).__name__}: {exc}')
          if self.fail_fast:
            exit_reason = 'error'
            break
    finally:
      self._unsubscribe(silent=True)
      if readline_module is not None:
        self._save_history(readline_module)
      if interactive:
        self.report_detached(exit_reason)
    return 1 if (self.failed and (pending is not None or self.fail_fast)) else 0

  # ---- commands ----

  def _cmd_help(self, args):
    topic = args[0] if args else None
    if topic in (self.client.allow_apis or {}):
      self._describe(topic)
      return True
    text = self._help_text(topic)
    if self.json_output:
      self.emit({'command': 'help', 'topic': topic, 'text': text})
    else:
      self.write(text)
    return True

  def _help_text(self, topic=None):
    if topic == 'rpc':
      return '\n'.join((
        'usage: rpc [--raw] [--timeout SECONDS] [--args JSON] <method> [arg ...]',
        '  --raw            print the raw response bytes instead of decoding',
        '  --timeout SECS   per-call timeout (default: client default)',
        "  --args JSON      pass arguments as a JSON array, e.g. --args '[1, \"text\"]'",
      ))
    if topic in ('methods', 'apis'):
      return 'usage: methods [--limit N] [pattern]   list RPC methods (optionally filtered/limited)'
    if topic in ('refresh', 'flush'):
      return 'usage: refresh   re-read the server API table (after a CModule/plugin registers RPC)'
    if topic == 'verbose':
      return 'usage: verbose on|off'
    if topic in ('describe', 'ping', 'info', 'reconnect'):
      return f'usage: {topic}' + (' <method>' if topic == 'describe' else '')
    if topic in ('processes', 'pids'):
      return 'usage: processes   list target Java processes; mark * is the current one'
    if topic == 'connect':
      return 'usage: connect <pid|#index|name>   switch the console to another target process'
    if topic == 'listen':
      return 'usage: listen [SECONDS]   subscribe (if needed) and print broadcasts for up to SECONDS (0 = until Ctrl-C)'
    if topic in ('subscribe', 'unsubscribe'):
      return f'usage: {topic}   {"start" if topic == "subscribe" else "stop"} listening for app broadcasts'
    if topic in self.commands:
      return f'{topic}: no detailed help, try help'
    if topic:
      raise ConsoleError(f'unknown command: {topic}')
    return '\n'.join((
      'commands:',
      '  help [command|method]     this help, or usage/signature of one command/method',
      '  methods [--limit N] [pat] list the RPC methods the server exposes',
      '  describe <method>         signature, argument types and a ready-to-run usage line',
      '  ping                      round-trip a cheap RPC and print the latency',
      '  refresh                   re-read the API table (runtime-registered methods)',
      '  rpc [--raw] [--timeout S] [--args JSON] <method> [arg ...]',
      '                            call an RPC method (call is an alias)',
      '  <method> [arg ...]        shorthand for rpc <method> ...',
      '  subscribe | unsubscribe   stream app broadcasts as events',
      '  listen [SECONDS]          subscribe and keep printing broadcasts (default 30s)',
      '  processes                 list the target Java processes (pids is an alias)',
      '  connect <pid|#index|name> switch the console to another process',
      '  reconnect                 reconnect to the app after it restarted',
      '  info                      connection details',
      '  verbose on|off            show the client request/response log',
      '  quit                      close the console',
      '',
      'Arguments are converted using the signature reported by the server:',
      '  int/long/short/byte: 42, -1, 0x10    bool: true/false    float/double: 1.5',
      '  string: plain text                    json: \'{"k": 1}\'',
      '  bytes: text or hex:0102ff             char: x or 0x78',
      "For a method whose name collides with a command use 'rpc <method>'.",
    ))

  def _cmd_methods(self, args):
    pattern = None
    limit = None
    offset = 0
    names_only = False
    index = 0
    while index < len(args):
      arg = args[index]
      if arg in ('--limit', '-n'):
        if index + 1 >= len(args):
          raise ConsoleError('--limit requires a number')
        try:
          limit = int(args[index + 1])
        except ValueError:
          raise ConsoleError('--limit requires a number') from None
        index += 2
      elif arg in ('--offset', '-o'):
        if index + 1 >= len(args):
          raise ConsoleError('--offset requires a number')
        try:
          offset = int(args[index + 1])
        except ValueError:
          raise ConsoleError('--offset requires a number') from None
        index += 2
      elif arg == '--names-only':
        names_only = True
        index += 1
      elif arg.startswith('-'):
        raise ConsoleError(f'unknown methods option: {arg}')
      elif pattern is None:
        pattern = arg.lower()
        index += 1
      else:
        raise ConsoleError('usage: methods [--offset N] [--limit N] [--names-only] [pattern]')
    names = sorted((self.client.allow_apis or {}).keys())
    all_items = [self._method_info(name) for name in names
                 if not pattern or pattern in name.lower()]
    total = len(all_items)
    items = all_items[max(0, offset):]
    if limit is not None:
      items = items[:max(0, limit)]
    if self.json_output:
      self.emit({'command': 'methods', 'count': len(items), 'total': total,
                 'offset': offset, 'methods': items})
      return True
    for item in items:
      if names_only:
        self.write('  ' + item['name'])
      else:
        self.write('  ' + describe_method(item['name'], item['signature']))
    if not items:
      self.write(f'  (no RPC method matches {pattern!r})' if pattern else '  (no RPC methods)')
    else:
      self.write(f'{len(items)} method(s) (total {total}, offset {offset})')
    return True

  def _method_info(self, name):
    signature = self._signature(name)
    args = [arg_type_name(symbol) for symbol in signature[1:]] if signature else []
    ret = return_type_name(signature[0]) if signature else None
    declared = self._is_declared(name)
    return {
      'name': name,
      'id': (self.client.allow_apis or {}).get(name),
      'signature': signature,
      'args': args,
      'returns': ret,
      'declared': declared,
      # 有签名就能动态调用（void 只发包不等响应）；无签名的老服务端方法只能靠声明
      'dynamic': (not declared and bool(signature)),
      'callable': bool(declared or signature),
    }

  def _is_declared(self, name):
    getter = getattr(self.client, '_get_own_attr', None)
    if callable(getter):
      try:
        return getter('call_' + name) is not None
      except Exception:
        return False
    for cls in type(self.client).__mro__:
      if name in (cls.__dict__.get('register_apis') or {}):
        return True
    return False

  def _describe(self, name):
    item = self._method_info(name)
    if self.json_output:
      self.emit(dict(item, command='describe'))
      return
    self.write(describe_method(name, item['signature']))
    self.write(f"  id: {item['id']}  declared: {'yes' if item['declared'] else 'no'}"
               f"  dynamic: {'yes' if item['dynamic'] else 'no'}")
    if item['args']:
      usage = ' '.join(f'<{arg}>' for arg in item['args'])
      self.write(f'  usage: rpc {name} {usage}')
    else:
      self.write(f'  usage: rpc {name}')

  def _cmd_describe(self, args):
    if not args:
      raise ConsoleError('usage: describe <method>')
    name = args[0]
    if name not in (self.client.allow_apis or {}):
      self._refresh_api()
    if name not in (self.client.allow_apis or {}):
      raise ConsoleError(f'unknown rpc method: {name}{self._suggest(name)}')
    self._describe(name)
    return True

  def _cmd_ping(self, args):
    apis = self.client.allow_apis or {}
    candidates = [name for name in ('ping', 'getuid', 'get_package_name') if name in apis]
    if not candidates:
      raise ConsoleError('no cheap RPC method available for ping')
    method = None
    elapsed_ms = 0.0
    last_error = None
    for candidate in candidates:
      try:
        start = time.perf_counter()
        self._resolve(candidate)(silence=True)
        elapsed_ms = (time.perf_counter() - start) * 1000
        method = candidate
        break
      except Exception as exc:
        last_error = exc
    if method is None:
      raise ConsoleError(f'ping failed: {last_error}')
    if self.json_output:
      self.emit({'command': 'ping', 'ok': True, 'method': method,
                 'ms': round(elapsed_ms, 1)})
    else:
      self.write(f'pong: {method} ({elapsed_ms:.1f} ms)')
    return True

  def _cmd_refresh(self, args):
    sock = getattr(self.client, 'sock', True)
    if sock is False or sock is None:
      raise ConsoleError('connection is closed')
    self.client.flush_api()
    count = len(self.client.allow_apis or {})
    if self.json_output:
      self.emit({'command': 'refresh', 'count': count})
    else:
      self.write(f'{count} method(s)')
    return True

  def _cmd_info(self, args):
    data = {'command': 'info', 'methods': len(self.client.allow_apis or {})}
    for key in ('serial', 'target', 'pid', 'process', 'comm', 'address', 'port'):
      if self.info.get(key) is not None:
        data[key] = self.info[key]
    for method in ('get_package_name', 'getuid'):
      if method not in (self.client.allow_apis or {}):
        continue
      try:
        data[method] = self._resolve(method)(silence=True)
      except Exception as exc:
        data[method] = f'<{type(exc).__name__}: {exc}>'
    if self.json_output:
      self.emit(data)
      return True
    for key in ('serial', 'target', 'pid', 'process', 'comm', 'address', 'port'):
      if key in data:
        self.write(f'  {key:<10} {data[key]}')
    for method in ('get_package_name', 'getuid'):
      if method in data:
        self.write(f'  {method:<10} {data[method]}')
    self.write(f"  methods    {data['methods']}")
    return True

  def _cmd_verbose(self, args):
    if not args or args[0].lower() in ('on', '1', 'true', 'yes'):
      self.verbose = True
    elif args[0].lower() in ('off', '0', 'false', 'no'):
      self.verbose = False
    else:
      raise ConsoleError('usage: verbose on|off')
    if self.json_output:
      self.emit({'command': 'verbose', 'enabled': self.verbose})
    else:
      self.write(f'verbose: {"on" if self.verbose else "off"}')
    return True

  def _make_broadcast_handler(self, name):
    def handler(*args):
      self.broadcast_count += 1
      values = [json_value(value) for value in args]
      event = {'command': 'broadcast', 'name': name, 'args': values,
               'ts': int(time.time() * 1000)}
      if self._events_fp is not None:
        try:
          self._events_fp.write(json.dumps(event, ensure_ascii=False, default=repr) + '\n')
          self._events_fp.flush()
        except OSError:
          pass
      if self.broadcast_filter:
        needle = self.broadcast_filter
        haystack = name + ' ' + ' '.join(str(value) for value in values)
        if needle not in haystack.lower():
          return None
      if self.json_output:
        self.emit(event)
      else:
        text = ', '.join(value if isinstance(value, str) else repr(value) for value in args)
        self.write(f'[broadcast] {name}' + (f': {text}' if text else ''))
      return None
    # Behave like the auto-discovered fallback handler: no return value means
    # "no handler" for broadcasts that expect a reply.
    handler._auto_broadcast = True
    return handler

  def _subscribe(self, silent=False):
    if self.subscriber is not None:
      if not silent:
        self.write('already subscribed')
      return
    try:
      subscriber = self.client.create_subscriber()
    except Exception as exc:
      raise ConsoleError(f'cannot subscribe: {exc}') from exc
    names = sorted((getattr(subscriber, 'broadcast_tables', None) or {}).keys())
    for name in names:
      subscriber.register_broadcast_handler(name, self._make_broadcast_handler(name))
    self.subscriber = subscriber
    if self.json_output:
      self.emit({'command': 'subscribe', 'ok': True, 'broadcasts': names})
    elif not silent:
      if names:
        self.write(f'subscribed ({len(names)} broadcast(s): {", ".join(names)})')
      else:
        self.write('subscribed (server declares no broadcasts)')

  def _unsubscribe(self, silent=False):
    subscriber = self.subscriber
    self.subscriber = None
    if subscriber is None:
      if not silent:
        self.write('not subscribed')
      return
    try:
      subscriber.close()
    except Exception:
      pass
    if self.json_output and not silent:
      self.emit({'command': 'unsubscribe', 'ok': True})
    elif not silent:
      self.write('unsubscribed')

  def _cmd_subscribe(self, args):
    if args:
      self.broadcast_filter = args[0].lower()
    self._subscribe()
    return True

  def _cmd_unsubscribe(self, args):
    self._unsubscribe()
    return True

  def _cmd_listen(self, args):
    seconds = 30.0
    if args:
      try:
        seconds = float(args[0])
      except ValueError:
        raise ConsoleError('usage: listen [SECONDS]') from None
    self._subscribe(silent=True)
    if self.json_output:
      self.emit({'command': 'listen', 'ok': True, 'phase': 'start', 'seconds': seconds})
    else:
      self.write(f'listening for up to {seconds:g}s (Ctrl-C to stop)')
    start = time.monotonic()
    before = self.broadcast_count
    try:
      while True:
        if seconds > 0 and time.monotonic() - start >= seconds:
          break
        subscriber = self.subscriber
        if subscriber is None:
          break
        sock = getattr(subscriber, 'sock', True)
        if sock is False or sock is None:
          break
        time.sleep(0.2)
    except KeyboardInterrupt:
      pass
    received = self.broadcast_count - before
    elapsed = time.monotonic() - start
    if self.json_output:
      self.emit({'command': 'listen', 'ok': True, 'phase': 'end',
                 'seconds': round(elapsed, 1), 'broadcasts': received})
    else:
      self.write(f'listened {elapsed:.1f}s, {received} broadcast(s)')
    return True

  @staticmethod
  def _process_dict(item):
    if hasattr(item, 'to_dict'):
      return item.to_dict()
    if isinstance(item, dict):
      return dict(item)
    return {'pid': int(item), 'name': '', 'comm': '', 'is_java': True,
            'address': None, 'injected': False}

  @staticmethod
  def _process_label(item):
    if hasattr(item, 'label'):
      return item.label()
    data = RpcConsole._process_dict(item)
    name = data.get('name') or data.get('comm') or '?'
    suffix = ' (injected)' if data.get('injected') or data.get('address') else ''
    return f"{data.get('pid')} {name}{suffix}"

  def _cmd_processes(self, args):
    if self.list_processes is None:
      raise ConsoleError('process listing is unavailable for this session')
    try:
      processes = list(self.list_processes() or [])
    except Exception as exc:
      raise ConsoleError(f'cannot list processes: {exc}') from exc
    selected = self.info.get('pid')
    if self.json_output:
      self.emit({'command': 'processes', 'count': len(processes),
                 'selected': selected,
                 'processes': [self._process_dict(item) for item in processes]})
      return True
    if not processes:
      self.write('  (no Java processes)')
      return True
    for index, item in enumerate(processes, 1):
      mark = '*' if self._process_dict(item).get('pid') == selected else ' '
      self.write(f' {mark} [#{index}] {self._process_label(item)}')
    return True

  def _cmd_connect(self, args):
    if not args:
      raise ConsoleError('usage: connect <pid|#index|name>')
    if self.connect_process is None:
      raise ConsoleError('process switching is unavailable for this session')
    try:
      new_client, info = self.connect_process(args[0])
    except Exception as exc:
      raise ConsoleError(f'connect failed: {exc}') from exc
    self._replace_client(new_client, info, command='connect')
    return True

  def _replace_client(self, new_client, info, *, command, reason=None):
    was_subscribed = self.subscriber is not None
    if was_subscribed:
      self._unsubscribe(silent=True)
    old_client = self.client
    try:
      new_client.quiet = old_client.quiet
    except Exception:
      pass
    try:
      old_client.close()
    except Exception:
      pass
    self.client = new_client
    self.info = dict(info)
    self._bind_client(new_client)
    self._update_prompt()
    if self.json_output:
      event = {'command': command, 'ok': True}
      if reason:
        event['reason'] = reason
      for key in ('serial', 'target', 'pid', 'process', 'comm', 'address', 'port'):
        if self.info.get(key) is not None:
          event[key] = self.info[key]
      self.emit(event)
    else:
      what = 'reconnected to' if command == 'reconnect' else 'connected to'
      self.write(f"{what} {self.info.get('target') or '?'} "
                 f"(pid {self.info.get('pid')})")
    if was_subscribed:
      try:
        self._subscribe(silent=True)
      except Exception as exc:
        self.error(f'error: resubscribe failed: {exc}')

  def _cmd_reconnect(self, args):
    if self.reconnect is None:
      raise ConsoleError('reconnect is unavailable for this session (no target package)')
    try:
      new_client, info = self.reconnect()
    except Exception as exc:
      raise ConsoleError(f'reconnect failed: {exc}') from exc
    self._replace_client(new_client, info, command='reconnect', reason='manual')
    return True

  def _cmd_quit(self, args):
    return False

  def _cmd_rpc(self, args):
    raw = False
    timeout = None
    values = None
    rest = list(args)
    while rest and rest[0].startswith('--'):
      option = rest.pop(0)
      if option == '--raw':
        raw = True
      elif option == '--timeout':
        if not rest:
          raise ConsoleError('--timeout requires a number of seconds')
        try:
          timeout = float(rest.pop(0))
        except ValueError:
          raise ConsoleError('--timeout requires a number of seconds') from None
      elif option == '--args':
        if not rest:
          raise ConsoleError('--args requires a JSON array')
        try:
          values = json.loads(rest.pop(0))
        except json.JSONDecodeError as exc:
          raise ConsoleError(f'--args is not valid JSON: {exc}') from None
        if not isinstance(values, list):
          raise ConsoleError('--args must be a JSON array')
      elif option == '--':
        break
      else:
        raise ConsoleError(f'unknown rpc option: {option}')
    if not rest:
      raise ConsoleError('usage: rpc [--raw] [--timeout SECONDS] [--args JSON] <method> [arg ...]')
    name, call_args = rest[0], rest[1:]
    if values is not None and call_args:
      raise ConsoleError('use either --args or positional arguments, not both')
    self._call(name, call_args, raw=raw, timeout=timeout, values=values)
    return True

  # ---- RPC call ----

  def _declared_signature(self, name):
    # register_apis is per-class (RpcMeta does not merge base tables), so walk
    # the MRO; this covers AppClient methods inherited from BaseClient (getuid).
    for cls in type(self.client).__mro__:
      table = cls.__dict__.get('register_apis') or {}
      info = table.get(name)
      if info is not None and getattr(info, 'ret', None):
        return (info.ret or '') + (info.args or '')
    return None

  def _signature(self, name):
    signature = (self.client.allow_signs or {}).get(name)
    if signature:
      return signature
    # Declared APIs on a server that omits the signature: the client-side
    # annotation carries the same wire symbols, so conversion still works.
    return self._declared_signature(name)

  def _resolve(self, name):
    """Resolve an API name to its RPC wrapper.

    ``RpcClient.__getattr__`` checks ``allow_apis`` before class attributes, so
    calling it explicitly keeps API names that collide with client helpers
    (e.g. ``close``) usable; plain fake clients just fall back to getattr.
    """
    getter = getattr(self.client, '__getattr__', None)
    if getter is not None:
      try:
        return getter(name)
      except AttributeError:
        pass
    return getattr(self.client, name)

  @staticmethod
  def _is_disconnect(exc):
    if isinstance(exc, (RpcCloseException, ConnectionError, OSError)):
      return True
    text = str(exc).lower()
    return ('socket closed' in text or 'connection is closed' in text
            or 'broken pipe' in text)

  def _reconnect(self, reason):
    if self.reconnect is None:
      raise ConsoleError('reconnect is unavailable for this session (no target package)')
    try:
      new_client, info = self.reconnect()
    except Exception as exc:
      raise ConsoleError(f'reconnect failed: {exc}') from exc
    self._replace_client(new_client, info, command='reconnect', reason=reason)

  def close(self):
    self._unsubscribe(silent=True)
    if self._events_fp is not None:
      try:
        self._events_fp.close()
      except OSError:
        pass
      self._events_fp = None

  def _call(self, name, tokens, *, raw=False, timeout=None, values=None):
    self.current_method = name
    if name not in (self.client.allow_apis or {}):
      self._refresh_api()
    if name not in (self.client.allow_apis or {}):
      raise ConsoleError(
        f'unknown rpc method: {name}{self._suggest(name)} '
        '(try "refresh" if it was registered at runtime)')
    signature = self._signature(name)
    if values is not None:
      if not isinstance(values, list):
        raise ConsoleError('--args must be a JSON array')
      if signature and len(values) != len(signature) - 1:
        expected = describe_method(name, signature)
        raise ConsoleError(f'{expected} expects {len(signature) - 1} argument(s), got {len(values)}')
      call_values = values
    elif signature:
      arg_signs = signature[1:]
      if len(tokens) != len(arg_signs):
        expected = describe_method(name, signature)
        raise ConsoleError(f'{expected} expects {len(arg_signs)} argument(s), got {len(tokens)}')
      call_values = [parse_argument(symbol, token) for symbol, token in zip(arg_signs, tokens)]
    else:
      call_values = list(tokens)
    try:
      method = self._resolve(name)
    except AttributeError as exc:
      raise ConsoleError(str(exc)) from None
    kwargs = {'raw': raw, 'silence': not self.verbose}
    if timeout is not None:
      kwargs['timeout'] = timeout
    start = time.perf_counter()
    try:
      result = self._resolve(name)(*call_values, **kwargs)
    except Exception as exc:
      if not (self.auto_reconnect and self._is_disconnect(exc)):
        raise
      # The app process may have restarted. Retry read-only methods by default;
      # a mutating call may already have run before the socket died, so it
      # needs --retry-unsafe.
      if not self.retry_unsafe and not retry_is_safe(name):
        raise ConsoleError(
          f'connection lost during {name}; not retried automatically '
          '(use --retry-unsafe to allow it)') from exc
      self._reconnect(f'connection lost: {exc}')
      start = time.perf_counter()
      result = self._resolve(name)(*call_values, **kwargs)
    elapsed_ms = (time.perf_counter() - start) * 1000
    if self.json_output:
      event = {'command': 'rpc', 'method': name, 'ok': True,
               'ms': round(elapsed_ms, 1), 'value': json_value(result)}
      if raw:
        event['raw'] = True
      self.emit(event)
    else:
      suffix = f'  ({elapsed_ms:.1f} ms)' if self.timing else ''
      self.write(format_result(result) + suffix)
    return result


def connect_and_run_device(device, *, target=None, pid=None, timeout=DEFAULT_CONNECT_TIMEOUT,
                           output_stream=None, input_stream=None, error_stream=None,
                           commands=None, verbose=False, json_output=False,
                           fail_fast=False, timing=False, interactive=True,
                           reconnect=None, auto_reconnect=False, subscribe=False,
                           process=None, first=False, wait_for_process=False,
                           require_injected=True, retry_unsafe=False,
                           no_history=False, keep_forward=False, events_file=None):
  """Connect to the injected app and run the console; returns the exit code.

  ``commands=None, interactive=False`` only opens and reports the connection
  (useful as a health check); otherwise the commands run, or the prompt starts.
  """
  from .processes import list_processes as _list_processes
  from .processes import select_process

  if not keep_forward:
    try:
      device.keep_forwards = False
    except Exception:
      pass
  client, info = connect_app_client(
    device, target=target, pid=pid, timeout=timeout,
    process=process, first=first, wait_for_process=wait_for_process,
    require_injected=require_injected)

  list_callback = None
  connect_callback = None
  if target:
    def list_callback():
      return _list_processes(device, target, include_address=True)

    def connect_callback(spec):
      processes = _list_processes(device, target, include_address=True)
      selected = select_process(processes, spec, target=target)
      return connect_app_client(device, target=target, pid=selected.pid,
                                timeout=timeout, require_injected=True)

  console = RpcConsole(client, info=info, output_stream=output_stream,
                       input_stream=input_stream, error_stream=error_stream,
                       verbose=verbose, json_output=json_output,
                       fail_fast=fail_fast, timing=timing,
                       reconnect=reconnect, auto_reconnect=auto_reconnect,
                       subscribe=subscribe, retry_unsafe=retry_unsafe,
                       no_history=no_history,
                       list_processes=list_callback,
                       connect_process=connect_callback,
                       events_file=events_file)
  try:
    if commands is None and not interactive:
      console.report_connected()
      console.subscribe_if_requested()
      return 0
    return console.run(commands)
  finally:
    console.close()
    try:
      console.client.close()
    except Exception:
      pass
    ports = set()
    for source in (info, getattr(console, 'info', None)):
      if isinstance(source, dict):
        ports |= set(source.get('ports') or ())
    if keep_forward:
      # Keep adb forwards alive after exit; the next run reuses them. Give up
      # ownership so destroy()/close_all() does not remove them either.
      try:
        device.keep_forwards = True
      except Exception:
        pass
      owned = getattr(device, '_owned_forward_ports', None)
      if owned is not None:
        for port in ports:
          owned.discard(port)
    else:
      for port in ports:
        if _owned_forward(device, port):
          try:
            device.remove_forward_port(port)
          except Exception:
            pass
