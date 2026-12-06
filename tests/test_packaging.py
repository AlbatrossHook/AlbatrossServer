import contextlib
import io
import unittest
from pathlib import Path

import toml

import albatross

REPO = Path(__file__).resolve().parents[1]


class ProjectMetadataTest(unittest.TestCase):

  def setUp(self):
    self.pyproject = toml.load(REPO / 'pyproject.toml')
    self.project = self.pyproject['project']

  def test_distribution_metadata(self):
    self.assertEqual('albatross-server', self.project['name'])
    self.assertEqual('>=3.10', self.project['requires-python'])
    self.assertEqual(['version'], self.project['dynamic'])
    self.assertIn('README.md', self.project['readme'])

  def test_runtime_dependencies(self):
    joined = ' '.join(self.project['dependencies'])
    self.assertIn('toml', joined)
    self.assertIn('watchdog', joined)

  def test_console_script(self):
    self.assertEqual('albatross.cli:main', self.project['scripts']['albatross'])

  def test_package_location_and_data(self):
    setuptools = self.pyproject['tool']['setuptools']
    self.assertEqual({'': 'albatross-python'}, setuptools['package-dir'])
    find = setuptools['packages']['find']
    self.assertEqual(['albatross-python'], find['where'])
    self.assertIn('albatross', find['include'])
    self.assertIn('albatross_config.toml', setuptools['package-data']['albatross'])
    self.assertEqual(['VERSION'], self.pyproject['tool']['setuptools']['dynamic']['version']['file'])

  def test_version_is_consistent(self):
    version_file = (REPO / 'VERSION').read_text(encoding='utf-8').strip()
    self.assertEqual(version_file, albatross.__version__)
    self.assertRegex(version_file, r'^\d+\.\d+\.\d+$')

  def test_cli_version_flag(self):
    from albatross.cli import main
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
      code = main(['--version'])
    self.assertEqual(0, code)
    self.assertIn(albatross.__version__, output.getvalue())


  def test_cmodule_check_packaged_and_registered(self):
    """cmodule lint/compile 的模块必须随 wheel 打包、CLI 必须注册。"""
    from albatross.cli import build_parser
    build_wheel = REPO / 'script' / 'build_wheel.py'
    text = build_wheel.read_text(encoding='utf-8')
    self.assertIn("'albatross/cmodule_check.py'", text)
    parser = build_parser()
    choices = parser._subparsers._group_actions[0].choices
    self.assertIn('cmodule', choices)
    self.assertIn('lint', choices['cmodule']._subparsers._group_actions[0].choices)
    self.assertIn('compile', choices['cmodule']._subparsers._group_actions[0].choices)


if __name__ == '__main__':
  unittest.main()
