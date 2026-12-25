"""Tests for Mockaroni. Standard library only:  python3 -m unittest discover -b -s tests"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock as patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mockaroni as m  # noqa: E402


def free_base_port(span=40):
    """A port with the next `span` ports free too, so the fake deployments can bind."""
    for base in range(23100, 60000, 97):
        sockets = []
        try:
            for port in range(base, base + span):
                s = socket.socket()
                s.bind(('127.0.0.1', port))
                sockets.append(s)
            return base
        except OSError:
            continue
        finally:
            for s in sockets:
                s.close()
    raise RuntimeError('no free ports')


class HookServer:
    """A release hook to call: records what it got and answers with `reply` and `status`."""

    def __init__(self, reply=None, status=200):
        received = self.received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                received.append({'key': self.headers.get('X-API-Key'), 'body': json.loads(body)})
                out = json.dumps(reply or {}).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/release'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class MockaroniTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        m.Paths.configure(self.tmp.name)
        self.base = free_base_port()
        self.mock = m.Mockaroni('127.0.0.1', self.base)

    def tearDown(self):
        for deployment in self.mock.deployments.values():
            if deployment.server:
                deployment.server.shutdown()
                deployment.server.server_close()
        self.tmp.cleanup()

    # Versions

    def test_bump(self):
        self.assertEqual(m.bump('2.4.1'), '2.4.2')
        self.assertEqual(m.bump('2.4.2-rc.1'), '2.4.3')
        self.assertEqual(m.bump('v1.0.9'), 'v1.0.10')
        self.assertEqual(m.bump('2025.1'), '2025.1.1')
        self.assertEqual(m.bump(''), '0.0.1')

    # Catalog and state

    def test_default_catalog_has_fixed_ports_in_order(self):
        ports = [dep['port'] for entry in self.mock.catalog for dep in entry['deployments']]
        self.assertEqual(ports, list(range(self.base + 1, self.base + 1 + len(ports))))
        self.assertEqual(len(self.mock.catalog), len(m.DEFAULT_CATALOG))
        self.assertTrue((Path(self.tmp.name) / 'catalog.json').exists())

    def test_changes_survive_a_restart(self):
        self.mock.set('shop-web/prod', version='9.9.9', mode='degraded')
        again = m.Mockaroni('127.0.0.1', self.base)
        deployment = again.deployments['shop-web/prod']
        self.assertEqual((deployment.version, deployment.mode), ('9.9.9', 'degraded'))

    def test_set_rejects_unknown_deployment_and_mode(self):
        with self.assertRaises(LookupError):
            self.mock.set('nope/prod', version='1.0.0')
        with self.assertRaises(ValueError):
            self.mock.set('shop-web/prod', mode='melted')

    def test_rollout_by_environment(self):
        changed = self.mock.rollout('checkout-api', '3.9.0', 'production')
        self.assertEqual(sorted(d['name'] for d in changed), ['prod-eu', 'prod-us'])
        self.assertEqual(self.mock.deployments['checkout-api/staging'].version, '3.8.1')

    # What a deployment answers

    def test_answers_per_mode(self):
        d = m.Deployment('app/prod', 0, 'production', '1.2.3', 'ok')
        status, kind, body = d.answer('/version')
        self.assertEqual((status, json.loads(body)), (200, {'version': '1.2.3', 'environment': 'production'}))
        self.assertEqual(d.answer('/health')[0], 200)
        d.mode = 'degraded'
        self.assertEqual(d.answer('/health')[0], 503)
        d.mode = 'no-health'
        self.assertEqual(d.answer('/health')[0], 404)
        self.assertEqual(d.answer('/version')[1:], ('text/plain', '1.2.3'))
        d.mode = 'flaky'
        self.assertEqual([d.answer('/health')[0] for _ in range(6)], [200, 200, 503, 200, 200, 503])
        with patch.patch.object(m.time, 'sleep') as sleep:
            d.mode = 'slow'
            self.assertEqual(d.answer('/health')[0], 200)
            sleep.assert_called_once_with(2.5)
        self.assertEqual(d.answer('/missing')[0], 404)

    def test_addresses_name_the_public_host(self):
        for host, public, shown in (('0.0.0.0', None, '127.0.0.1'), ('0.0.0.0', 'mockaroni', 'mockaroni'), ('10.0.0.5', None, '10.0.0.5')):
            with self.subTest(host=host, public=public):
                mock = m.Mockaroni(host, self.base, public)
                self.assertEqual(mock.state()['applications'][0]['deployments'][0]['url'].rsplit(':', 1)[0], f'http://{shown}')

    # Applications

    def test_add_and_remove(self):
        result = self.mock.add_application({'name': 'search-api', 'group': 'Storefront', 'kind': 'backend',
                                            'version': '1.0.0', 'environments': ['production', 'testing']})
        self.assertEqual([d['name'] for d in result['deployments']], ['qa', 'prod'])   # promotion order
        url = result['deployments'][0]['url']
        self.assertEqual(json.loads(urlopen(url + '/version', timeout=5).read())['version'], '1.0.0')
        self.mock.remove('search-api')
        self.assertNotIn('search-api/qa', self.mock.deployments)
        self.assertFalse(any(e['name'] == 'search-api' for e in self.mock.catalog))

    def test_add_validates(self):
        good = {'name': 'search-api', 'group': 'G', 'kind': 'backend', 'version': '1.0.0', 'environments': ['staging']}
        for change in ({'name': 'Bad_Name'}, {'group': ' '}, {'kind': 'toaster'}, {'version': 'one'},
                       {'environments': []}, {'environments': ['moon']}, {'name': 'shop-web'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.mock.add_application(dict(good, **change))

    def test_readded_application_starts_fresh(self):
        payload = {'name': 'temp-app', 'group': 'G', 'kind': 'backend', 'version': '1.0.0', 'environments': ['staging']}
        self.mock.add_application(payload)
        self.mock.save()                                  # as if Mockaroni restarted with it in state.json
        self.mock = m.Mockaroni('127.0.0.1', self.base)
        self.mock.set('temp-app/staging', version='7.7.7', mode='down')
        self.mock.remove('temp-app')
        self.mock.add_application(payload)
        deployment = self.mock.deployments['temp-app/staging']
        self.assertEqual((deployment.version, deployment.mode), ('1.0.0', 'ok'))

    # Releases and hooks

    def test_release_without_hook(self):
        result = self.mock.release('shop-web')
        self.assertEqual((result['version'], result['via']), ('2.4.2', 'Mockaroni'))
        shop = next(a for a in self.mock.state()['applications'] if a['name'] == 'shop-web')
        self.assertEqual((shop['latest']['version'], shop['on_latest']), ('2.4.2', 0))

    def test_release_hook_sends_header_and_takes_its_number(self):
        hook = HookServer(reply={'new_version': '2.5.0'})
        self.addCleanup(hook.close)
        self.mock.set_hook('shop-web', hook.url, 'X-API-Key', 'secret')
        result = self.mock.release('shop-web', 'notes here')
        self.assertEqual(result['version'], '2.5.0')
        got = hook.received[0]
        self.assertEqual(got['key'], 'secret')   # header names are case-insensitive
        self.assertEqual(got['body'], {'version': '2.4.2', 'notes': 'notes here', 'releasenotes': 'notes here', 'application': 'shop-web',
                                       'commit': self.mock.entry('shop-web')['releases'][-1]['commit']})

    def test_deployments_report_the_commit_of_their_release(self):
        prod = self.mock.deployments['shop-web/prod']
        self.assertNotIn('commit', json.loads(prod.answer('/version')[2]))      # a starting release
        version = self.mock.release('shop-web')['version']
        commit = self.mock.entry('shop-web')['releases'][-1]['commit']
        self.assertRegex(commit, '^[0-9a-f]{40}$')
        self.mock.set('shop-web/prod', version=version)
        self.assertEqual(json.loads(prod.answer('/version')[2])['commit'], commit)
        prod.mode = 'wrong-commit'
        self.assertNotEqual(json.loads(prod.answer('/version')[2])['commit'], commit)
        self.assertEqual(prod.answer('/health')[0], 200)
        prod.mode = 'ok'
        again = m.Mockaroni('127.0.0.1', self.base)
        self.assertEqual(again.deployments['shop-web/prod'].commit, commit)

    def test_failing_hook_releases_nothing(self):
        hook = HookServer(reply={'error': 'Invalid API key.'}, status=401)
        self.addCleanup(hook.close)
        self.mock.set_hook('shop-web', hook.url, 'X-API-Key', 'wrong')
        with self.assertRaisesRegex(RuntimeError, 'HTTP 401: Invalid API key'):
            self.mock.release('shop-web')
        self.assertEqual(self.mock.entry('shop-web')['releases'][-1]['version'], '2.4.1')

    def test_hook_value_is_kept_secret_and_kept_when_left_empty(self):
        self.mock.set_hook('shop-web', 'https://tracker.example/r', 'X-API-Key', 'secret')
        info = self.mock.set_hook('shop-web', 'https://tracker.example/r2', 'X-API-Key', '')['hook']
        self.assertEqual(info, {'url': 'https://tracker.example/r2', 'header': 'X-API-Key', 'has_value': True})
        self.assertNotIn('secret', json.dumps(self.mock.state()))
        hooks = Path(self.tmp.name) / 'hooks.json'
        self.assertEqual(json.loads(hooks.read_text())['shop-web']['value'], 'secret')
        self.assertEqual(hooks.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            self.mock.set_hook('shop-web', 'ftp://x', '', '')
        self.mock.set_hook('shop-web', '')
        self.assertIsNone(self.mock.hook_info('shop-web'))

    # The control server

    def test_pages_assets_and_api(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), m.control_handler(self.mock))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        root = f'http://127.0.0.1:{server.server_port}'
        for path in ('/', '/docs', '/about', '/assets/logo.png', '/favicon.ico', '/api/state', '/version', '/health'):
            with self.subTest(path=path):
                self.assertEqual(urlopen(root + path, timeout=5).status, 200)
        for path in ('/', '/docs', '/about'):
            body = urlopen(root + path, timeout=5).read().decode()
            self.assertIn(f'href="{m.REPOSITORY_URL}"', body)
            self.assertIn(f'href="{m.DOCKER_URL}"', body)
            self.assertNotRegex(body, '__[A-Z]+__')
        changed = urlopen(Request(root + '/api/set?key=shop-web/prod&mode=degraded', method='POST'), timeout=5)
        self.assertEqual(json.loads(changed.read())['mode'], 'degraded')
        own = json.loads(urlopen(root + '/version', timeout=5).read())
        self.assertEqual(own['version'], m.VERSION)
        with patch.patch.object(m, 'BUILD', {'version': '1.2.0', 'commit': 'a' * 40}):
            self.assertIn(f'<span class="num">{"a" * 8}</span>', m.page('/', 'Mockaroni', ''))     # and the header names it
            self.assertEqual(json.loads(urlopen(root + '/version', timeout=5).read())['commit'], 'a' * 40)
        for path in ('/assets/../mockaroni.py', '/assets/x.py', '/assets/.hidden.png', '/nope'):
            with self.subTest(path=path), self.assertRaises(HTTPError) as caught:
                urlopen(root + path, timeout=5)
            self.assertEqual(caught.exception.code, 404)


if __name__ == '__main__':
    unittest.main()
