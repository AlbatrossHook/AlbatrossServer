import io
import json
import tempfile
import unittest
from unittest import mock

from albatross.exceptions import PluginInjectionError
from albatross import rpc_console
from albatross.rpc_console import (ConsoleError, RpcConsole, connect_app_client,
                                   connect_and_run_device, describe_method, format_result,
                                   parse_argument)


class FakeClient:
  allow_apis = {
    'add': 1,
    'join': 2,
    'flag': 3,
    'json_arg': 4,
    'bytes_arg': 5,
    'char_arg': 6,
    'getuid': 7,
    'no_sign': 8,
    'void_only': 9,
  }
  allow_signs = {
    'add': 'III',
    'join': 'sIs',
    'flag': 'ZZ',
    'json_arg': 'jj',
    'bytes_arg': 'bb',
    'char_arg': 'CC',
    'getuid': 'I',
    'no_sign': None,
    'void_only': 'V',
  }
  register_apis = {}

  def __init__(self):
    self.calls = []
    self.closed = False

  def _record(self, name, args, kwargs):
    self.calls.append((name, args, kwargs))

  def add(self, a, b, **kwargs):
    self._record('add', (a, b), kwargs)
    return a + b

  def join(self, number, text, **kwargs):
    self._record('join', (number, text), kwargs)
    return f'{number}:{text}'

  def flag(self, value, **kwargs):
    self._record('flag', (value,), kwargs)
    return not value

  def json_arg(self, value, **kwargs):
    self._record('json_arg', (value,), kwargs)
    return value

  def bytes_arg(self, value, **kwargs):
    self._record('bytes_arg', (value,), kwargs)
    return value

  def char_arg(self, value, **kwargs):
    self._record('char_arg', (value,), kwargs)
    return value

  def getuid(self, **kwargs):
    self._record('getuid', (), kwargs)
    return 1000

  def no_sign(self, *args, **kwargs):
    self._record('no_sign', args, kwargs)
    return args

  def raw_call(self, **kwargs):
    self._record('raw_call', (), kwargs)
    return b'\x00\x01'

  def close(self):
    self.closed = True

  def create_subscriber(self, params=None, flags=0):
    self.subscriber = FakeSubscriber()
    return self.subscriber


class FakeSubscriber:
  broadcast_tables = {'send': 1, 'on_lib_load': 2}

  def __init__(self):
    self.handlers = {}
    self.closed = False
    self.sock = True

  def register_broadcast_handler(self, name, handler):
    self.handlers[name] = handler

  def close(self):
    self.closed = True
    self.sock = None


def make_console(lines=None, client=None, **kwargs):
  out, err = io.StringIO(), io.StringIO()
  console = RpcConsole(client or FakeClient(), stream=out, error_stream=err, **kwargs)
  return console, out, err


class ArgumentConversionTest(unittest.TestCase):

  def test_scalars(self):
    self.assertEqual(42, parse_argument('I', '42'))
    self.assertEqual(16, parse_argument('J', '0x10'))
    self.assertTrue(parse_argument('Z', 'true'))
    self.assertFalse(parse_argument('Z', '0'))
    self.assertEqual(1.5, parse_argument('D', '1.5'))
    self.assertEqual(b'abc', parse_argument('b', 'abc'))
    self.assertEqual(b'\x00\xff', parse_argument('b', 'hex:00ff'))
    self.assertEqual({'a': [1]}, parse_argument('j', '{"a": [1]}'))
    self.assertEqual('plain', parse_argument('s', 'plain'))
    self.assertEqual(0x41, parse_argument('C', 'A'))

  def test_bad_values(self):
    for symbol, token in (('I', 'x'), ('Z', 'maybe'), ('F', 'y'), ('j', '{'),
                          ('b', 'hex:zz'), ('C', 'ab'), ('p', '1')):
      with self.assertRaises(ConsoleError, msg=f'{symbol} {token}'):
        parse_argument(symbol, token)


class FormattingTest(unittest.TestCase):

  def test_describe_method(self):
    self.assertEqual('add(int, int) -> int', describe_method('add', 'III'))
    self.assertEqual('getuid() -> int', describe_method('getuid', 'I'))
    self.assertEqual('unknown(?)', describe_method('unknown', None))

  def test_format_result(self):
    self.assertEqual('text', format_result('text'))
    self.assertIn('"a": 1', format_result({'a': 1}))
    self.assertEqual('bytes[2]: 0001', format_result(b'\x00\x01'))
    self.assertEqual('True', format_result(True))


class ConsoleCommandTest(unittest.TestCase):

  def run_lines(self, lines, **kwargs):
    console, out, err = make_console(**kwargs)
    code = console.run(lines)
    return console, code, out.getvalue(), err.getvalue()

  def test_rpc_call_converts_arguments_from_signature(self):
    console, code, out, err = self.run_lines(['rpc add 2 3'])
    self.assertEqual(0, code, err)
    self.assertIn('5', out)
    self.assertEqual(('add', (2, 3), {'raw': False, 'silence': True}), console.client.calls[0])

  def test_bare_method_name_is_a_call(self):
    console, code, out, err = self.run_lines(['join 7 hello'])
    self.assertEqual(0, code, err)
    self.assertIn('7:hello', out)

  def test_bool_json_bytes_and_char_arguments(self):
    console, code, out, err = self.run_lines([
      'rpc flag false',
      'rpc json_arg \'{"a": 1}\'',
      'rpc bytes_arg hex:00ff',
      'rpc char_arg A',
    ])
    self.assertEqual(0, code, err)
    self.assertEqual(False, console.client.calls[0][1][0])
    self.assertEqual({'a': 1}, console.client.calls[1][1][0])
    self.assertEqual(b'\x00\xff', console.client.calls[2][1][0])
    self.assertEqual(0x41, console.client.calls[3][1][0])

  def test_raw_and_timeout_options(self):
    console, code, out, err = self.run_lines(['rpc --raw --timeout 5 getuid'])
    self.assertEqual(0, code, err)
    _, args, kwargs = console.client.calls[0]
    self.assertEqual({'raw': True, 'silence': True, 'timeout': 5.0}, kwargs)

  def test_wrong_argument_count_is_reported(self):
    console, code, out, err = self.run_lines(['rpc add 1'])
    self.assertIn('expects 2 argument(s), got 1', err)
    self.assertEqual(1, code)

  def test_unknown_method_is_reported(self):
    console, code, out, err = self.run_lines(['rpc missing'])
    self.assertIn('unknown rpc method: missing', err)
    self.assertEqual(1, code)

  def test_unknown_command_is_reported(self):
    console, code, out, err = self.run_lines(['frobnicate'])
    self.assertIn('unknown command: frobnicate', err)
    self.assertEqual(1, code)

  def test_void_method_without_dynamic_binding_is_reported(self):
    console, code, out, err = self.run_lines(['rpc void_only'])
    self.assertIn('void_only', err)
    self.assertEqual(1, code)

  def test_void_method_with_signature_is_dynamic(self):
    # 'V' 签名也能动态调用（只发包不等响应），describe 不再把它归成不可调用
    out = io.StringIO()
    console = RpcConsole(FakeClient(), stream=out)
    self.assertTrue(console.execute('describe void_only'))
    self.assertIn('dynamic: yes', out.getvalue())

  def test_methods_lists_and_filters(self):
    out = io.StringIO()
    console = RpcConsole(FakeClient(), stream=out)
    self.assertTrue(console.execute('methods'))
    text = out.getvalue()
    self.assertIn('add(int, int) -> int', text)
    self.assertIn('getuid() -> int', text)
    self.assertIn('9 method(s)', text)
    out2 = io.StringIO()
    console = RpcConsole(FakeClient(), stream=out2)
    console.execute('methods getu')
    text2 = out2.getvalue()
    self.assertIn('getuid', text2)
    self.assertNotIn('add(', text2)

  def test_refresh_reloads_runtime_registered_methods(self):
    class DynamicClient(FakeClient):
      def flush_api(self):
        self.allow_apis = dict(self.allow_apis, late=10)
        self.allow_signs = dict(self.allow_signs, late='I')

      def late(self, **kwargs):
        self._record('late', (), kwargs)
        return 7

    out = io.StringIO()
    console = RpcConsole(DynamicClient(), stream=out)
    console.execute('refresh')
    self.assertIn('10 method(s)', out.getvalue())
    console.execute('rpc late')
    self.assertEqual('late', console.client.calls[0][0])
    self.assertIn('7', out.getvalue())

  def test_info_prints_connection_details(self):
    out = io.StringIO()
    console = RpcConsole(FakeClient(), stream=out,
                         info={'target': 'qing.albatross', 'pid': 123, 'port': 4567})
    console.execute('info')
    text = out.getvalue()
    self.assertIn('qing.albatross', text)
    self.assertIn('123', text)
    self.assertIn('1000', text)
    self.assertIn('methods    9', text)

  def test_verbose_controls_rpc_log(self):
    console, out, _ = make_console()
    console.execute('verbose on')
    console.execute('rpc getuid')
    self.assertEqual(False, console.client.calls[0][2]['silence'])

  def test_quit_stops_the_loop(self):
    console, code, out, err = self.run_lines(['quit', 'rpc getuid'])
    self.assertEqual(0, code, err)
    self.assertEqual([], console.client.calls)
    self.assertNotIn('reconnect with', out)

  def test_blank_enter_does_not_exit_and_quit_prints_reattach(self):
    class TTY(io.StringIO):
      def isatty(self):
        return True

    out = io.StringIO()
    console = RpcConsole(
      FakeClient(), stream=out, input_stream=TTY(), no_history=True,
      info={'target': 'qing.albatross', 'pid': 123, 'serial': 'emulator-5554'},
    )
    import builtins
    from unittest import mock
    with mock.patch.object(builtins, 'input', side_effect=['', 'rpc getuid', 'quit']):
      code = console.run()
    self.assertEqual(0, code)
    self.assertEqual('getuid', console.client.calls[0][0])
    text = out.getvalue()
    self.assertIn('detached from qing.albatross:123', text)
    self.assertIn('reconnect with: albatross rpc qing.albatross --pid 123 -s emulator-5554', text)

  def test_eof_prints_reattach_hint(self):
    class TTY(io.StringIO):
      def isatty(self):
        return True

    out = io.StringIO()
    console = RpcConsole(
      FakeClient(), stream=out, input_stream=TTY(), no_history=True,
      info={'target': 'qing.albatross', 'pid': 123},
    )
    import builtins
    from unittest import mock
    with mock.patch.object(builtins, 'input', side_effect=[EOFError()]):
      code = console.run()
    self.assertEqual(0, code)
    self.assertIn('reconnect with: albatross rpc qing.albatross --pid 123', out.getvalue())

  def test_json_exit_event_has_reattach(self):
    class TTY(io.StringIO):
      def isatty(self):
        return True

    out, err = io.StringIO(), io.StringIO()
    console = RpcConsole(
      FakeClient(), stream=out, error_stream=err, input_stream=TTY(),
      no_history=True, json_output=True,
      info={'target': 'qing.albatross', 'pid': 123, 'serial': 'emulator-5554'},
    )
    import builtins
    from unittest import mock
    with mock.patch.object(builtins, 'input', side_effect=['quit']):
      console.run()
    events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    exit_event = next(event for event in events if event.get('command') == 'exit')
    self.assertEqual('albatross rpc qing.albatross --pid 123 -s emulator-5554',
                     exit_event['reattach'])

  def test_blank_and_comment_lines_are_ignored(self):
    console, code, out, err = self.run_lines(['', '   ', '# comment'])
    self.assertEqual(0, code, err)
    self.assertEqual([], console.client.calls)

  def test_old_server_uses_declared_annotations_for_conversion(self):
    class LegacyClient(FakeClient):
      allow_signs = {}
      register_apis = {'add': type('Info', (), {'args': 'II', 'ret': 'I'})()}

    out = io.StringIO()
    console = RpcConsole(LegacyClient(), stream=out)
    console.execute('rpc add 2 3')
    self.assertIn('5', out.getvalue())

  def test_methods_use_base_class_declared_signature(self):
    info = type('Info', (), {'args': '', 'ret': 'I'})()

    class Base:
      register_apis = {'getuid': info}

    class Child(Base):
      allow_apis = {'getuid': 1}
      allow_signs = {'getuid': None}

      def getuid(self, **kwargs):
        return 1

    out = io.StringIO()
    console = RpcConsole(Child(), stream=out)
    console.execute('methods')
    self.assertIn('getuid() -> int', out.getvalue())

  def test_missing_signature_passes_raw_strings(self):
    out = io.StringIO()
    console = RpcConsole(FakeClient(), stream=out)
    console.execute('rpc no_sign a b')
    self.assertEqual(('a', 'b'), console.client.calls[0][1])


class ConsoleFriendlyTest(unittest.TestCase):

  def run_lines(self, lines, **kwargs):
    console, out, err = make_console(**kwargs)
    code = console.run(lines)
    return console, code, out.getvalue(), err.getvalue()

  def test_prompt_includes_target_and_pid(self):
    console = RpcConsole(FakeClient(), info={'target': 'qing.albatross', 'pid': 123})
    self.assertEqual('alb[qing.albatross:123]> ', console.prompt)
    self.assertEqual('alb[123]> ', RpcConsole(FakeClient(), info={'pid': 123}).prompt)

  def test_describe_prints_signature_and_usage(self):
    console, code, out, err = self.run_lines(['describe add'])
    self.assertEqual(0, code, err)
    self.assertIn('add(int, int) -> int', out)
    self.assertIn('usage: rpc add <int> <int>', out)

  def test_help_accepts_a_method_name(self):
    console, code, out, err = self.run_lines(['help add'])
    self.assertEqual(0, code, err)
    self.assertIn('usage: rpc add <int> <int>', out)

  def test_ping_uses_a_cheap_method(self):
    console, code, out, err = self.run_lines(['ping'])
    self.assertEqual(0, code, err)
    self.assertIn('pong: getuid', out)
    self.assertEqual('getuid', console.client.calls[0][0])

  def test_methods_limit_and_pattern(self):
    console, code, out, err = self.run_lines(['methods --limit 2'])
    self.assertEqual(0, code, err)
    self.assertIn('2 method(s)', out)
    console, code, out, err = self.run_lines(['methods getu'])
    self.assertIn('getuid() -> int', out)
    self.assertNotIn('add(', out)

  def test_rpc_args_json(self):
    console, code, out, err = self.run_lines(['rpc --args \'[2, 3]\' add'])
    self.assertEqual(0, code, err)
    self.assertIn('5', out)
    self.assertEqual((2, 3), console.client.calls[0][1])

  def test_rpc_args_json_type_error(self):
    console, code, out, err = self.run_lines(['rpc --args \'{"a":1}\' add'])
    self.assertIn('must be a JSON array', err)
    self.assertEqual(1, code)

  def test_timing_suffix_on_human_output(self):
    console, code, out, err = self.run_lines(['rpc getuid'], timing=True)
    self.assertEqual(0, code, err)
    self.assertRegex(out.strip(), r'^1000  \(\d+\.\d ms\)$')

  def test_fail_fast_stops_batch(self):
    console, code, out, err = self.run_lines(['rpc missing', 'rpc add 1 2'], fail_fast=True)
    self.assertEqual(1, code)
    self.assertEqual([], console.client.calls)
    self.assertIn('unknown', err)

  def test_unknown_method_is_refreshed_before_failing(self):
    class LateClient(FakeClient):
      def flush_api(self):
        self.allow_apis = dict(self.allow_apis, late=10)
        self.allow_signs = dict(self.allow_signs, late='I')

      def late(self, **kwargs):
        self._record('late', (), kwargs)
        return 9

    console, code, out, err = self.run_lines(['late'], client=LateClient())
    self.assertEqual(0, code, err)
    self.assertIn('9', out)

  def test_json_output_is_line_delimited_and_structured(self):
    console, code, out, err = self.run_lines(
      ['rpc add 2 3', 'info', 'ping', 'describe add', 'methods getu'],
      json_output=True)
    self.assertEqual(0, code, err)
    self.assertEqual('', err)
    events = [json.loads(line) for line in out.splitlines()]
    self.assertEqual('connect', events[0]['command'])
    rpc_event = next(event for event in events if event['command'] == 'rpc')
    self.assertEqual('add', rpc_event['method'])
    self.assertTrue(rpc_event['ok'])
    self.assertEqual(5, rpc_event['value'])
    self.assertIn('ms', rpc_event)
    info = next(event for event in events if event['command'] == 'info')
    self.assertEqual(1000, info['getuid'])
    ping = next(event for event in events if event['command'] == 'ping')
    self.assertEqual('getuid', ping['method'])
    describe = next(event for event in events if event['command'] == 'describe')
    self.assertEqual(['int', 'int'], describe['args'])
    methods = next(event for event in events if event['command'] == 'methods')
    self.assertEqual(1, methods['count'])
    self.assertEqual('getuid', methods['methods'][0]['name'])

  def test_json_error_event_includes_method(self):
    console, code, out, err = self.run_lines(['rpc missing'], json_output=True)
    self.assertEqual(1, code)
    events = [json.loads(line) for line in out.splitlines()]
    error = events[-1]
    self.assertFalse(error['ok'])
    self.assertEqual('rpc', error['command'])
    self.assertEqual('missing', error['method'])
    self.assertIn('unknown rpc method', error['error'])

  def test_json_connect_only_event(self):
    console, out, err = make_console(json_output=True)
    console.report_connected()
    event = json.loads(out.getvalue())
    self.assertEqual('connect', event['command'])
    self.assertTrue(event['ok'])
    self.assertEqual(9, event['methods'])

  def test_manual_reconnect_replaces_client_and_prompt(self):
    first, second = FakeClient(), FakeClient()
    infos = iter([{'target': 'qing.albatross', 'pid': 1},
                  {'target': 'qing.albatross', 'pid': 2}])
    console, out, err = make_console(
      client=first, info=next(infos),
      reconnect=lambda: (second, next(infos)))
    console.execute('reconnect')
    self.assertIs(second, console.client)
    self.assertTrue(first.closed)
    self.assertEqual('alb[qing.albatross:2]> ', console.prompt)
    self.assertIn('reconnected to qing.albatross (pid 2)', out.getvalue())

  def test_reconnect_without_factory_is_reported(self):
    console, code, out, err = self.run_lines(['reconnect'])
    self.assertEqual(1, code)
    self.assertIn('reconnect is unavailable', err)

  def test_auto_reconnect_retries_the_call_once(self):
    class FlakyClient(FakeClient):
      def __init__(self):
        super().__init__()
        self.fail = True

      def add(self, a, b, **kwargs):
        self._record('add', (a, b), kwargs)
        if self.fail:
          raise OSError('socket closed')
        return a + b

    first, second = FlakyClient(), FakeClient()
    console, out, err = make_console(
      client=first, auto_reconnect=True, retry_unsafe=True,
      reconnect=lambda: (second, {'target': 'qing.albatross', 'pid': 2}))
    console.execute('rpc add 2 3')
    self.assertIn('reconnected', out.getvalue())
    self.assertIn('5', out.getvalue())
    self.assertEqual(('add', (2, 3), {'raw': False, 'silence': True}), second.calls[0])

  def test_reconnect_json_event(self):
    first, second = FakeClient(), FakeClient()
    console, out, err = make_console(
      client=first, json_output=True,
      reconnect=lambda: (second, {'target': 'pkg', 'pid': 9, 'port': 1234}))
    console.execute('reconnect')
    event = json.loads(out.getvalue().splitlines()[-1])
    self.assertEqual('reconnect', event['command'])
    self.assertTrue(event['ok'])
    self.assertEqual(9, event['pid'])
    self.assertEqual(1234, event['port'])

  def test_subscribe_streams_broadcasts_as_events(self):
    console, out, err = make_console(json_output=True)
    console.execute('subscribe')
    subscriber = console.subscriber
    self.assertIsNotNone(subscriber)
    subscriber.handlers['send']('hello', '')
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    self.assertEqual('subscribe', events[0]['command'])
    self.assertEqual(['on_lib_load', 'send'], events[0]['broadcasts'])
    broadcast = events[-1]
    self.assertEqual('broadcast', broadcast['command'])
    self.assertEqual('send', broadcast['name'])
    self.assertEqual(['hello', ''], broadcast['args'])
    console.execute('unsubscribe')
    self.assertTrue(subscriber.closed)

  def test_subscribe_human_output(self):
    console, out, err = make_console()
    console.execute('subscribe')
    console.subscriber.handlers['send']('hello', '')
    text = out.getvalue()
    self.assertIn('subscribed (2 broadcast(s): on_lib_load, send)', text)
    self.assertIn('[broadcast] send: hello', text)

  def test_listen_emits_start_and_end_events(self):
    console, out, err = make_console(json_output=True)
    console.execute('listen 0.05')
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    self.assertEqual('subscribe', events[0]['command'])
    starts = [event for event in events if event.get('phase') == 'start']
    ends = [event for event in events if event.get('phase') == 'end']
    self.assertEqual(1, len(starts))
    self.assertEqual(1, len(ends))
    self.assertEqual(0, ends[0]['broadcasts'])

  def test_subscribe_in_constructor(self):
    console, out, err = make_console(json_output=True, subscribe=True)
    console.report_connected()
    console.subscribe_if_requested()
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    self.assertEqual(['connect', 'subscribe'], [event['command'] for event in events])
    self.assertIsNotNone(console.subscriber)
    console.close()
    self.assertIsNone(console.subscriber)

  def test_processes_command_lists_and_marks_current(self):
    from albatross.processes import ProcessInfo
    processes = [ProcessInfo(1, 'pkg', 'pkg'), ProcessInfo(2, 'pkg:remote', 'pkg:rem', address='a')]
    console, out, err = make_console(
      json_output=True, info={'pid': 2, 'target': 'pkg'},
      list_processes=lambda: processes)
    console.execute('processes')
    event = json.loads(out.getvalue())
    self.assertEqual('processes', event['command'])
    self.assertEqual(2, event['selected'])
    self.assertEqual(2, event['count'])
    self.assertEqual('pkg:remote', event['processes'][1]['name'])

  def test_connect_switches_process(self):
    first, second = FakeClient(), FakeClient()
    infos = iter([{'target': 'pkg', 'pid': 1}, {'target': 'pkg', 'pid': 2}])
    console, out, err = make_console(
      client=first, info=next(infos), json_output=True,
      connect_process=lambda spec: (second, next(infos)))
    console.execute('connect #2')
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    self.assertEqual('connect', events[-1]['command'])
    self.assertEqual(2, events[-1]['pid'])
    self.assertIs(second, console.client)
    self.assertTrue(first.closed)
    self.assertEqual('alb[pkg:2]> ', console.prompt)

  def test_unsafe_call_is_not_retried_by_default(self):
    class FlakyClient(FakeClient):
      def add(self, a, b, **kwargs):
        self._record('add', (a, b), kwargs)
        raise OSError('socket closed')

    calls = []
    console, out, err = make_console(
      client=FlakyClient(), auto_reconnect=True,
      reconnect=lambda: calls.append(1) or (FakeClient(), {'target': 'pkg', 'pid': 2}))
    code = console.run(['rpc add 1 2'])
    self.assertEqual(1, code)
    self.assertIn('not retried automatically', err.getvalue())
    self.assertEqual([], calls)

  def test_retry_unsafe_retries_mutating_calls(self):
    class FlakyClient(FakeClient):
      def add(self, a, b, **kwargs):
        self._record('add', (a, b), kwargs)
        raise OSError('socket closed')

    console, out, err = make_console(
      client=FlakyClient(), auto_reconnect=True, retry_unsafe=True,
      reconnect=lambda: (FakeClient(), {'target': 'pkg', 'pid': 2}))
    console.execute('rpc add 1 2')
    self.assertIn('reconnected', out.getvalue())
    self.assertIn('3', out.getvalue())

  def test_broadcast_filter(self):
    console, out, err = make_console(json_output=True)
    console.execute('subscribe send')
    subscriber = console.subscriber
    subscriber.handlers['send']('hello', '')
    subscriber.handlers['on_lib_load']('/lib/x.so', 'tid')
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    self.assertEqual(['subscribe'], [event['command'] for event in events[:1]])
    names = [event['name'] for event in events if event['command'] == 'broadcast']
    self.assertEqual(['send'], names)

  def test_events_file_records_all_broadcasts(self):
    with tempfile.NamedTemporaryFile(suffix='.jsonl', delete=False) as fp:
      path = fp.name
    try:
      console, out, err = make_console(json_output=True, events_file=path)
      console.execute('subscribe')
      console.subscriber.handlers['on_lib_load']('/lib/x.so', 'tid')
      console.close()
      with open(path, encoding='utf-8') as fp:
        event = json.loads(fp.readline())
      self.assertEqual('broadcast', event['command'])
      self.assertEqual('on_lib_load', event['name'])
      self.assertIn('ts', event)
    finally:
      import os
      try:
        os.unlink(path)
      except OSError:
        pass

  def test_methods_offset_and_names_only(self):
    console, code, out, err = self.run_lines(['methods --offset 1 --limit 2 --names-only'])
    self.assertEqual(0, code, err)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    self.assertEqual(2, len(lines) - 1)  # two names + summary
    self.assertIn('total 9, offset 1', out)

  def test_describe_shows_id_and_dynamic(self):
    console, code, out, err = self.run_lines(['describe add'])
    self.assertEqual(0, code, err)
    self.assertIn('id: 1', out)
    self.assertIn('dynamic:', out)

  def test_json_prompt_goes_to_stderr(self):
    class TTY(io.StringIO):
      def isatty(self):
        return True

    out, err = io.StringIO(), io.StringIO()
    console = RpcConsole(FakeClient(), stream=out, error_stream=err,
                         input_stream=TTY(), json_output=True)
    import builtins
    from unittest import mock
    with mock.patch.object(builtins, 'input', return_value='quit'):
      console.run()
    self.assertIn('albatross> ', err.getvalue())
    self.assertNotIn('albatross> ', out.getvalue())


class FakeDevice:
  serial_no = 'fake-device'

  def __init__(self, addresses, pids=(321,), uid=10123, names=None, address_map=None):
    self.addresses = list(addresses)
    self.pids = list(pids)
    self.uid = uid
    self.names = names or {}
    self.address_map = address_map
    self.forwards = []
    self.removed = []
    self._owned_forward_ports = set()
    self.client = self

  def get_package_uid(self, target):
    return self.uid

  def get_java_processes_by_uid(self, uid):
    return self.pids

  def uid_processes(self, uid, only_java):
    return [{'pid': pid, 'name': self.names.get(pid, f'demo{pid}'), 'is_java': 1}
            for pid in self.pids]

  def shell(self, command, *args, **kwargs):
    for pid, name in self.names.items():
      if f'/proc/{pid}/cmdline' in command:
        return name + '\x00'
    return 'demo\x00'

  def get_address(self, pid):
    if self.address_map is not None:
      return self.address_map.get(pid, '')
    if len(self.addresses) > 1:
      return self.addresses.pop(0)
    return self.addresses[0]

  def get_forward_port(self, remote):
    port = 45000 + len(self.forwards)
    self.forwards.append((port, remote))
    self._owned_forward_ports.add(port)
    return port

  def remove_forward_port(self, port, timeout=10):
    self.removed.append(port)
    return True


class ConnectTest(unittest.TestCase):

  def test_connect_waits_for_the_address(self):
    device = FakeDevice(['', 'albatross_321'])
    created = []

    class FakeAppClient:
      def __init__(self, port, name=None):
        self.port = port
        self.name = name
        self.closed = False
        created.append(self)

      def close(self):
        self.closed = True

    with mock.patch.object(rpc_console, 'AppClient', FakeAppClient):
      client, info = connect_app_client(device, target='qing.albatross', timeout=5,
                                        poll_interval=0, require_injected=False)
    self.assertEqual(321, info['pid'])
    self.assertEqual('albatross_321', info['address'])
    self.assertEqual([(45000, 'localabstract:albatross_321')], device.forwards)
    client.close()
    self.assertTrue(created[0].closed)

  def test_connect_times_out(self):
    device = FakeDevice([''])
    with mock.patch.object(rpc_console, 'AppClient', object):
      with self.assertRaises(PluginInjectionError) as ctx:
        connect_app_client(device, target='qing.albatross', timeout=0, poll_interval=0,
                           require_injected=False)
    self.assertIn('no RPC endpoint', str(ctx.exception))

  def test_no_process_fails_fast(self):
    from albatross.processes import NoRunningProcessError
    device = FakeDevice([], pids=[])
    with self.assertRaises(NoRunningProcessError) as ctx:
      connect_app_client(device, target='pkg', timeout=30)
    self.assertIn('no running Java process', str(ctx.exception))
    self.assertEqual('no_process', ctx.exception.code)

  def test_not_injected_fails_fast(self):
    from albatross.processes import NotInjectedError
    device = FakeDevice([], pids=(1,), names={1: 'pkg'}, address_map={1: ''})
    with self.assertRaises(NotInjectedError) as ctx:
      connect_app_client(device, target='pkg', timeout=30)
    self.assertEqual('not_injected', ctx.exception.code)

  def test_selects_process_by_suffix(self):
    device = FakeDevice([], pids=(1, 2), names={1: 'pkg', 2: 'pkg:remote'},
                        address_map={1: '', 2: 'albatross_2'})
    created = []

    class FakeAppClient:
      def __init__(self, port, name=None):
        created.append((port, name))

      def close(self):
        pass

    with mock.patch.object(rpc_console, 'AppClient', FakeAppClient):
      client, info = connect_app_client(device, target='pkg', process='remote',
                                        timeout=5, poll_interval=0,
                                        require_injected=True)
    self.assertEqual(2, info['pid'])
    self.assertEqual('pkg:remote', info['process'])
    self.assertEqual('albatross_2', info['address'])

  def test_connect_and_run_removes_owned_forward(self):
    device = FakeDevice(['albatross_321'])

    class FakeAppClient:
      def __init__(self, port, name=None):
        self.port = port

      def close(self):
        pass

    console = mock.Mock()
    console.run.return_value = 0
    with mock.patch.object(rpc_console, 'AppClient', FakeAppClient), \
        mock.patch.object(rpc_console, 'RpcConsole', return_value=console):
      code = connect_and_run_device(device, target='qing.albatross', timeout=1,
                                    commands=['rpc getuid'])
    self.assertEqual(0, code)
    console.run.assert_called_once_with(['rpc getuid'])
    self.assertEqual([45000], device.removed)


if __name__ == '__main__':
  unittest.main()
