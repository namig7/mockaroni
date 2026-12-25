"""Tests for deploy/release.py: no network, GitHub and Vermicelli are replaced."""
from pathlib import Path
from unittest import mock
import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release', ROOT / 'deploy' / 'release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def run(conclusion='success', status='completed'):
    return {'status': status, 'conclusion': conclusion if status == 'completed' else None}


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.source, self.target = base / 'github' / 'me' / 'mockaroni.git', base / 'opt'
        self.target.mkdir()
        self.git('init', '-q', '-b', 'main', str(self.source), cwd=base, make=self.source)
        (self.source / 'assets').mkdir()
        (self.source / 'assets' / 'logo.png').write_bytes(b'png')
        (self.source / 'README.md').write_text('readme')
        self.first = self.commit('First')
        self.settings = release.Settings({'VERMICELLI_URL': 'http://v/', 'VERMICELLI_APP_ID': '7', 'VERMICELLI_API_KEY': 'k',
                                          'MOCKARONI_REPOSITORY': 'me/mockaroni', 'MOCKARONI_DIR': str(self.target), 'VERIFY_SECONDS': '0'})
        self.checks, self.sent, self.status = [run()], [], {}
        for patcher in (mock.patch.object(release, 'GITHUB', (base / 'github').as_uri()), mock.patch.object(release, 'ask', self.ask)):
            patcher.start()
            self.addCleanup(patcher.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def git(self, *args, cwd=None, make=None):
        if make:
            make.parent.mkdir(parents=True)
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args], cwd=cwd or self.source,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, subject, code='X = 1\n'):
        (self.source / 'mockaroni.py').write_text(f'# {subject}\n{code}')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', subject)
        return self.git('rev-parse', 'HEAD')

    def ask(self, url, headers=None, payload=None):
        if 'check-runs' in url:
            return {'check_runs': self.checks}
        self.assertEqual(headers, {'X-API-Key': 'k'})
        if url.endswith('/app/7/update_version'):
            self.sent.append(payload)
            return {'new_version': f'1.1.{len(self.sent)}'}
        return self.status

    def build(self):
        return json.loads((self.target / 'build.json').read_text())

    def test_a_green_commit_gets_its_version_and_is_installed_once(self):
        self.assertTrue(release.install(self.settings))
        self.assertEqual(self.build(), {'version': '1.1.1', 'commit': self.first})
        self.assertEqual(self.sent, [{'release_notes': '- First', 'commit': self.first}])
        self.assertEqual((self.target / 'assets' / 'logo.png').read_bytes(), b'png')
        self.assertFalse(release.install(self.settings))
        self.commit('Second')
        third = self.commit('Third')
        self.assertTrue(release.install(self.settings))
        self.assertEqual(self.build(), {'version': '1.1.2', 'commit': third})
        self.assertEqual(self.sent[-1]['release_notes'], '- Third\n- Second')

    def test_a_commit_without_passed_checks_is_not_released(self):
        for checks in ([], [run(), run(status='in_progress')], [run(), run('failure')]):
            with self.subTest(checks=checks):
                self.checks = checks
                self.assertFalse(release.install(self.settings))
        self.assertEqual((self.sent, list(self.target.iterdir())), ([], []))

    def test_a_failed_install_does_not_use_up_another_version(self):
        with mock.patch.object(release, 'copy_files', side_effect=OSError('disk full')), self.assertRaises(OSError):
            release.install(self.settings)
        self.assertTrue(release.install(self.settings))
        self.assertEqual((len(self.sent), self.build()['version']), (1, '1.1.1'))

    def test_broken_code_asks_for_no_version(self):
        self.commit('Broken', 'def (\n')
        with self.assertRaises(SyntaxError):
            release.install(self.settings)
        self.assertEqual(self.sent, [])

    def test_verify_needs_the_version_and_the_commit(self):
        self.assertTrue(release.verify(self.settings))      # nothing was installed: nothing to wait for
        release.install(self.settings)
        self.status = {'verified': True, 'commit_verified': False, 'message': 'only the version'}
        with self.assertRaisesRegex(SystemExit, 'not verified'):
            release.verify(self.settings)
        self.commit('Second')
        release.install(self.settings)
        self.status = {'verified': True, 'commit_verified': True, 'message': 'ok'}
        self.assertTrue(release.verify(self.settings))
        self.assertFalse((self.target / '.release-restart').exists())

    def test_settings_are_required(self):
        with self.assertRaisesRegex(SystemExit, 'VERMICELLI_API_KEY'):
            release.Settings({'VERMICELLI_URL': 'http://v', 'VERMICELLI_APP_ID': '7'})


if __name__ == '__main__':
    unittest.main()
