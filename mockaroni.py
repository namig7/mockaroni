"""Mockaroni: fake services you control from a web page.

Every mock application has fake deployments, one small HTTP server each, that answer GET /, /version
and /health the way a real service would. From the control page (or the shell) you change the version
each deployment reports and how it behaves, cut releases, roll them out and add applications. Point
any monitoring, deploy or release tool at the deployment URLs and watch it react.

    python mockaroni.py serve                       # start the deployments and the control page (:9100)
    python mockaroni.py status                      # what every deployment reports now
    python mockaroni.py set shop-web/prod --version 2.5.0 --mode ok
    python mockaroni.py rollout shop-web 2.5.0 --env staging
    python mockaroni.py release shop-web            # cut the next release (and call its release hook)
    python mockaroni.py add search-api --group Storefront --kind backend --version 1.0.0 --envs staging,production
    python mockaroni.py remove search-api
    python mockaroni.py hook shop-web --url https://tracker.example/api/release --header X-API-Key --value KEY

Only the Python standard library is needed. Mockaroni knows nothing about the tools you test with it.

Releases are Mockaroni's own: each application keeps its release list, and "release" adds the next
patch version. An application can have a release hook: on every release Mockaroni POSTs
{"version", "notes", "releasenotes", "application", "commit"} as JSON to that URL, with one header of your choice
(for an API key). If the answer is JSON with "new_version" or "version", that number is used, so a
tool that hands out version numbers stays in charge of them. A failing hook cancels the release.

Files, in --data-dir (default ./data next to this file, or $MOCKARONI_DATA):
    catalog.json   applications, their releases and deployments (ports are fixed once given)
    state.json     what every deployment reports now and how it behaves
    hooks.json     release hooks, with their header values (secrets: mode 600)

Modes a deployment can be in:
    ok          healthy
    slow        healthy, but answers in about 2.5 s
    flaky       every third /health fails once (a confirmed re-check keeps it up)
    degraded    /health answers 503 {"status": "degraded"}
    no-health   no /health endpoint (404); /version is plain text
    wrong-commit healthy, but /version names another commit than the release
    timeout     never answers in time (12 s)
    down        nothing listens on the port: connection refused
"""
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
import argparse
import hashlib
import itertools
import json
import os
import re
import secrets
import signal
import threading
import time

MODES = ('ok', 'slow', 'flaky', 'degraded', 'no-health', 'wrong-commit', 'timeout', 'down')
ENVIRONMENTS = ('development', 'testing', 'staging', 'production')
ENV_SHORT = {'development': 'dev', 'testing': 'qa', 'staging': 'staging', 'production': 'prod'}
KINDS = ('frontend', 'backend', 'worker', 'library', 'mobile')
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,39}$')
VERSION_RE = re.compile(r'^\d+\.\d+\.\d+$')
HEADER_RE = re.compile(r'^[A-Za-z0-9-]{1,64}$')


class Paths:
    data = Path(__file__).resolve().parent / 'data'

    @classmethod
    def configure(cls, data_dir=None):
        cls.data = Path(data_dir or os.environ.get('MOCKARONI_DATA') or cls.data).resolve()

    @classmethod
    def state(cls): return cls.data / 'state.json'
    @classmethod
    def hooks(cls): return cls.data / 'hooks.json'
    @classmethod
    def catalog(cls): return cls.data / 'catalog.json'


# What a new Mockaroni starts with: group, application, kind, releases (oldest first, days ago),
# deployments: (name, environment, starting version, starting mode)
DEFAULT_CATALOG = [
    ('Storefront', 'shop-web', 'frontend', [('2.3.0', 40), ('2.4.0', 18), ('2.4.1', 3)], [
        ('prod', 'production', '2.4.0', 'ok'),
        ('staging', 'staging', '2.4.1', 'ok'),
        ('dev', 'development', '2.4.1', 'ok'),
    ]),
    ('Storefront', 'checkout-api', 'backend', [('3.7.0', 30), ('3.8.0', 9), ('3.8.1', 1)], [
        ('prod-eu', 'production', '3.8.1', 'ok'),
        ('prod-us', 'production', '3.8.0', 'slow'),
        ('staging', 'staging', '3.8.1', 'ok'),
    ]),
    ('Payments', 'payments-gateway', 'backend', [('5.1.0', 50), ('5.2.0', 12), ('5.2.1', 2)], [
        ('prod', 'production', '5.2.0', 'ok'),
        ('staging', 'staging', '5.2.1', 'ok'),
        ('qa', 'testing', '5.2.1', 'degraded'),
    ]),
    ('Payments', 'fraud-scoring', 'backend', [('0.9.0', 25), ('1.0.0', 6)], [
        ('prod', 'production', '1.0.0', 'ok'),
        ('staging', 'staging', '1.0.0', 'flaky'),
    ]),
    ('Core services', 'auth-service', 'backend', [('4.0.0', 60), ('4.1.0', 14), ('4.2.0', 4)], [
        ('prod', 'production', '4.1.0', 'ok'),
        ('staging', 'staging', '4.2.0', 'ok'),
        ('dev', 'development', '4.2.0', 'timeout'),
    ]),
    # The latest release (1.9.0) is on no deployment yet.
    ('Core services', 'notification-worker', 'worker', [('1.8.0', 20), ('1.8.2', 5), ('1.9.0', 0.25)], [
        ('prod', 'production', '1.8.2', 'ok'),
        ('qa', 'testing', '1.8.2', 'no-health'),
    ]),
]


def now_iso(delta_days=0):
    return (datetime.now(timezone.utc) - timedelta(days=delta_days)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_json(path, data, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2))
    if private:
        os.chmod(tmp, 0o600)
    tmp.replace(path)


def bump(version):
    """The next patch: 2.4.1 -> 2.4.2, 2.4.2-rc.1 -> 2.4.3. A version with no x.y.z (a hook may
    hand out anything) gets .1 appended."""
    match = re.match(r'^(\D*)(\d+)\.(\d+)\.(\d+)', version or '')
    if not match:
        return f'{version or "0.0"}.1'
    prefix, major, minor, patch = match.groups()
    return f'{prefix}{major}.{minor}.{int(patch) + 1}'


def load_catalog(base_port):
    """The applications (catalog.json). A new Mockaroni starts from DEFAULT_CATALOG, with ports
    base port + 1, + 2, ... in catalog order."""
    data = read_json(Paths.catalog()).get('applications')
    if isinstance(data, list):
        return data
    port = base_port
    catalog = []
    for group, name, kind, releases, deployments in DEFAULT_CATALOG:
        entry = {'group': group, 'name': name, 'kind': kind,
                 'releases': [{'version': number, 'at': now_iso(days)} for number, days in releases], 'deployments': []}
        for dep_name, environment, version, mode in deployments:
            port += 1
            entry['deployments'].append({'name': dep_name, 'environment': environment, 'version': version, 'mode': mode, 'port': port})
        catalog.append(entry)
    write_json(Paths.catalog(), {'applications': catalog})
    return catalog


# --- The fake services -------------------------------------------------------------------------

class Deployment:
    def __init__(self, key, port, environment, version, mode, commit=None):
        self.key, self.port, self.environment = key, port, environment
        self.app, self.name = key.split('/', 1)
        self.version, self.mode = version, mode
        self.commit = commit        # the commit its release was made from, when that is known
        self.counter = itertools.count(1)
        self.server = None

    def answer(self, path):
        """(status, content type, body) for a GET of path."""
        if self.mode == 'slow':
            time.sleep(2.5)
        elif self.mode == 'timeout':
            time.sleep(12)
        if path == '/version':
            if self.mode == 'no-health':
                return 200, 'text/plain', self.version
            answer = {'version': self.version, 'environment': self.environment}
            commit = hashlib.sha1(self.key.encode()).hexdigest() if self.mode == 'wrong-commit' else self.commit
            if commit:
                answer['commit'] = commit
            return 200, 'application/json', json.dumps(answer)
        if path == '/health':
            if self.mode == 'no-health':
                return 404, 'text/plain', 'Not Found'
            if self.mode == 'degraded':
                return 503, 'application/json', json.dumps({'status': 'degraded', 'checks': {'database': 'timeout'}})
            if self.mode == 'flaky' and next(self.counter) % 3 == 0:
                return 503, 'application/json', json.dumps({'status': 'down'})
            return 200, 'application/json', json.dumps({'status': 'ok'})
        if path == '/':
            return 200, 'text/html', f'<!doctype html><title>{self.key}</title><h1>{self.app} · {self.name}</h1><p>{self.version}</p>'
        return 404, 'text/plain', 'Not Found'

    def handler(self):
        deployment = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    status, content_type, body = deployment.answer(urlparse(self.path).path.rstrip('/') or '/')
                    data = body.encode('utf-8')
                    self.send_response(status)
                    self.send_header('Content-Type', content_type)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, fmt, *args):
                pass

        return Handler

    def apply(self, host):
        """Listen when the mode needs it, stop listening for 'down'."""
        if self.mode == 'down' and self.server:
            server, self.server = self.server, None
            threading.Thread(target=lambda: (server.shutdown(), server.server_close()), daemon=True).start()
        elif self.mode != 'down' and not self.server:
            for _attempt in range(20):
                try:
                    self.server = ThreadingHTTPServer((host, self.port), self.handler())
                    break
                except OSError:
                    time.sleep(0.25)  # the port may still be closing
            else:
                print(f'{self.key}: port {self.port} is busy', flush=True)
                return
            self.server.daemon_threads = True
            threading.Thread(target=self.server.serve_forever, daemon=True).start()


class Mockaroni:
    def __init__(self, host, base_port, public_host=None):
        self.host, self.base_port = host, base_port
        # The name in the addresses shown to people. 0.0.0.0 is no address to connect to.
        self.public_host = public_host or ('127.0.0.1' if host in ('0.0.0.0', '::') else host)
        self.lock = threading.RLock()
        self.catalog = load_catalog(base_port)
        saved = read_json(Paths.state()).get('deployments', {})
        self.deployments = {}
        for entry in self.catalog:
            self.add_deployments(entry, saved)

    def entry(self, name):
        found = next((entry for entry in self.catalog if entry['name'] == name), None)
        if found is None:
            raise LookupError(f'No application "{name}". Known: {", ".join(e["name"] for e in self.catalog)}')
        return found

    def add_deployments(self, entry, saved=None):
        """Deployment objects of a catalog entry; saved (state.json at start-up) overrides the catalog's
        starting version and mode."""
        for dep in entry['deployments']:
            key = f'{entry["name"]}/{dep["name"]}'
            last = (saved or {}).get(key, {})
            mode = last.get('mode') if last.get('mode') in MODES else dep['mode']
            version = last.get('version') or dep['version']
            self.deployments[key] = Deployment(key, dep['port'], dep['environment'], version, mode, self.commit_of(entry, version))

    @staticmethod
    def commit_of(entry, version):
        """The commit a release was made from; None for the starting releases and versions typed by hand."""
        return next((release.get('commit') for release in reversed(entry['releases']) if release['version'] == version), None)

    def start(self):
        for deployment in self.deployments.values():
            deployment.apply(self.host)

    def save(self):
        write_json(Paths.state(), {'deployments': {key: {'version': d.version, 'mode': d.mode} for key, d in self.deployments.items()}})

    def save_catalog(self):
        write_json(Paths.catalog(), {'applications': self.catalog})

    # Deployments

    def set(self, key, version=None, mode=None):
        deployment = self.deployments.get(key)
        if deployment is None:
            raise LookupError(f'Unknown deployment "{key}". Known: {", ".join(self.deployments)}')
        if mode is not None and mode not in MODES:
            raise ValueError(f'Unknown mode "{mode}". Use one of: {", ".join(MODES)}')
        with self.lock:
            if version:
                deployment.version = str(version).strip()[:40]
                deployment.commit = self.commit_of(self.entry(deployment.app), deployment.version)
            if mode:
                deployment.mode = mode
                deployment.apply(self.host)
            self.save()
        print(f'{key}: {deployment.version} ({deployment.mode})', flush=True)
        return self.describe(deployment)

    def rollout(self, app_name, version, environment=None):
        changed = [self.set(key, version=version) for key, d in self.deployments.items()
                   if d.app == app_name and (not environment or d.environment == environment or d.name == environment)]
        if not changed:
            raise LookupError(f'No deployments of "{app_name}"' + (f' in {environment}' if environment else ''))
        return changed

    # Releases

    def release(self, app_name, notes=None):
        """Add the next release of an application. With a release hook, the hook is called first and
        may choose the number; if it fails, nothing is released."""
        entry = self.entry(app_name)
        latest = entry['releases'][-1]['version'] if entry['releases'] else '0.0.0'
        version = bump(latest)
        notes = notes or f'Release of {app_name} from Mockaroni.'
        commit = secrets.token_hex(20)      # what a CI system would send: the commit it built
        hook = read_json(Paths.hooks()).get(app_name)
        via = 'Mockaroni'
        if hook and hook.get('url'):
            answer = self.call_hook(hook, {'version': version, 'notes': notes, 'releasenotes': notes, 'application': app_name, 'commit': commit})
            offered = str(answer.get('new_version') or answer.get('version') or '').strip() if isinstance(answer, dict) else ''
            if offered:
                version = offered[:40]
            via = urlparse(hook['url']).netloc or 'hook'
        with self.lock:
            entry['releases'].append({'version': version, 'at': now_iso(), 'via': via, 'commit': commit})
            self.save_catalog()
        print(f'{app_name}: released {version} ({via})', flush=True)
        return {'name': app_name, 'version': version, 'via': via}

    def call_hook(self, hook, payload):
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': 'Mockaroni'}
        if hook.get('header') and hook.get('value'):
            headers[hook['header']] = hook['value']
        request = Request(hook['url'], data=json.dumps(payload).encode(), method='POST', headers=headers)
        try:
            with urlopen(request, timeout=15) as response:
                body = response.read()
        except HTTPError as error:
            try:
                message = json.loads(error.read()).get('error')
            except (ValueError, AttributeError):
                message = None
            raise RuntimeError(f'Release hook answered HTTP {error.code}' + (f': {message}' if message else '') + '. Nothing was released.')
        except (URLError, OSError) as error:
            raise RuntimeError(f'Release hook unreachable ({getattr(error, "reason", error)}). Nothing was released.')
        try:
            return json.loads(body or b'{}')
        except ValueError:
            return {}

    def set_hook(self, app_name, url=None, header=None, value=None):
        """Set or (with no url) clear an application's release hook. An empty value keeps the stored one."""
        self.entry(app_name)
        url = str(url or '').strip()
        with self.lock:
            hooks = read_json(Paths.hooks())
            if not url:
                hooks.pop(app_name, None)
            else:
                parsed = urlparse(url)
                if parsed.scheme not in ('http', 'https') or not parsed.netloc:
                    raise ValueError('Hook URL: an http:// or https:// address.')
                header = str(header or '').strip()
                if header and not HEADER_RE.match(header):
                    raise ValueError('Header name: letters, digits and dashes, like X-API-Key.')
                old = hooks.get(app_name, {})
                value = str(value or '').strip() or (old.get('value') if old.get('header') == header else '')
                hooks[app_name] = {'url': url[:500], 'header': header, 'value': value}
            write_json(Paths.hooks(), hooks, private=True)
        return {'name': app_name, 'hook': self.hook_info(app_name)}

    def hook_info(self, app_name, hooks=None):
        hook = (hooks if hooks is not None else read_json(Paths.hooks())).get(app_name)
        if not hook:
            return None
        return {'url': hook['url'], 'header': hook.get('header') or '', 'has_value': bool(hook.get('value'))}

    # Applications

    def add_application(self, payload):
        name = str(payload.get('name') or '').strip().lower()
        group = ' '.join(str(payload.get('group') or '').split())[:60]
        kind = str(payload.get('kind') or 'backend').strip().lower()
        version = str(payload.get('version') or '1.0.0').strip()
        environments = payload.get('environments') or []
        if isinstance(environments, str):
            environments = [part.strip() for part in environments.split(',') if part.strip()]
        if not NAME_RE.match(name):
            raise ValueError('Name: 2 to 40 lowercase letters, digits and dashes, starting with a letter or digit.')
        if not group:
            raise ValueError('Choose a group or type a new one.')
        if kind not in KINDS:
            raise ValueError(f'Kind: one of {", ".join(KINDS)}.')
        if not VERSION_RE.match(version):
            raise ValueError('First release: like 1.0.0.')
        if not environments or any(env not in ENVIRONMENTS for env in environments):
            raise ValueError(f'Environments: one or more of {", ".join(ENVIRONMENTS)}.')
        with self.lock:
            if any(entry['name'] == name for entry in self.catalog):
                raise ValueError(f'There is already an application "{name}".')
            port = max([self.base_port] + [dep['port'] for entry in self.catalog for dep in entry['deployments']])
            deployments = []
            for env in ENVIRONMENTS:            # promotion order, whatever order they were picked in
                if env in environments:
                    port += 1
                    deployments.append({'name': ENV_SHORT[env], 'environment': env, 'version': version, 'mode': 'ok', 'port': port})
            entry = {'group': group, 'name': name, 'kind': kind, 'releases': [{'version': version, 'at': now_iso()}],
                     'deployments': deployments, 'added': True}
            self.catalog.append(entry)
            self.save_catalog()
            self.add_deployments(entry)
            for dep in deployments:
                self.deployments[f'{name}/{dep["name"]}'].apply(self.host)
            self.save()
        print(f'Added {group} / {name}: {", ".join(d["name"] for d in deployments)}', flush=True)
        return {'name': name, 'deployments': [self.describe(self.deployments[f'{name}/{d["name"]}']) for d in deployments]}

    def remove(self, app_name):
        """Remove an application: its deployments stop answering, its hook is forgotten."""
        self.entry(app_name)
        with self.lock:
            for key in [key for key, d in self.deployments.items() if d.app == app_name]:
                deployment = self.deployments.pop(key)
                deployment.mode = 'down'
                deployment.apply(self.host)
            self.catalog = [entry for entry in self.catalog if entry['name'] != app_name]
            self.save_catalog()
            self.save()
            hooks = read_json(Paths.hooks())
            if hooks.pop(app_name, None) is not None:
                write_json(Paths.hooks(), hooks, private=True)
        print(f'Removed {app_name}', flush=True)
        return {'name': app_name}

    # State for the page

    def describe(self, deployment):
        return {'key': deployment.key, 'name': deployment.name, 'environment': deployment.environment,
                'port': deployment.port, 'url': f'http://{self.public_host}:{deployment.port}',
                'version': deployment.version, 'mode': deployment.mode}

    def state(self):
        hooks = read_json(Paths.hooks())
        applications = []
        for entry in self.catalog:
            deployments = [self.describe(d) for d in self.deployments.values() if d.app == entry['name']]
            latest = entry['releases'][-1] if entry['releases'] else None
            applications.append({
                'group': entry['group'], 'name': entry['name'], 'kind': entry['kind'], 'added': bool(entry.get('added')),
                'deployments': deployments, 'latest': latest, 'releases': entry['releases'][-5:][::-1],
                'on_latest': sum(1 for d in deployments if latest and d['version'] == latest['version']),
                'hook': self.hook_info(entry['name'], hooks),
            })
        applications.sort(key=lambda item: item['group'].lower())   # stable: catalog order inside a group
        return {'applications': applications, 'modes': list(MODES), 'environments': list(ENVIRONMENTS),
                'kinds': list(KINDS), 'groups': sorted({entry['group'] for entry in self.catalog}, key=str.lower)}


def control_handler(mock):
    routes = {
        '/api/set': lambda p: mock.set(p.get('key', ''), p.get('version'), p.get('mode')),
        '/api/rollout': lambda p: mock.rollout(p.get('app', ''), p.get('version', ''), p.get('env')),
        '/api/release': lambda p: mock.release(p.get('app', ''), p.get('notes')),
        '/api/add': lambda p: mock.add_application(p),
        '/api/remove': lambda p: mock.remove(p.get('app', '')),
        '/api/hook': lambda p: mock.set_hook(p.get('app', ''), p.get('url'), p.get('header'), p.get('value')),
    }

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data, content_type='application/json'):
            body = (data if isinstance(data, str) else json.dumps(data)).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', content_type + '; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlparse(self.path).path.rstrip('/') or '/'
            if path == '/':
                return self.reply(200, CONTROL_PAGE, 'text/html')
            if path == '/docs':
                return self.reply(200, DOCS_PAGE, 'text/html')
            if path == '/about':
                return self.reply(200, about_page(mock), 'text/html')
            if path == '/version':      # Mockaroni itself, as a deployment of its own
                return self.reply(200, {'version': VERSION, **({'commit': BUILD['commit']} if BUILD.get('commit') else {})})
            if path == '/health':
                return self.reply(200, {'status': 'ok'})
            if path == '/api/state':
                return self.reply(200, mock.state())
            if path == '/favicon.ico':
                path = '/assets/icon-32.png'
            if path.startswith('/assets/'):
                return self.asset(path[len('/assets/'):])
            self.reply(404, {'error': 'Not found'})

        def asset(self, name):
            """Files of the assets folder next to this file (logo and icons), by plain name only."""
            target = ASSETS_DIR / name
            if '/' in name or name.startswith('.') or target.suffix not in ASSET_TYPES or not target.is_file():
                return self.reply(404, {'error': 'Not found'})
            body = target.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', ASSET_TYPES[target.suffix])
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'public, max-age=86400')
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            url = urlparse(self.path)
            length = int(self.headers.get('Content-Length') or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b'{}') if length else {}
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload.update({key: values[0] for key, values in parse_qs(url.query).items()})
            route = routes.get(url.path)
            if route is None:
                return self.reply(404, {'error': 'Not found'})
            try:
                return self.reply(200, route(payload))
            except LookupError as error:
                return self.reply(404, {'error': str(error)})
            except (ValueError, RuntimeError) as error:
                return self.reply(400, {'error': str(error)})

        def log_message(self, fmt, *args):
            pass

    return Handler


def stop(*_args):
    raise KeyboardInterrupt


def serve(host, base_port, control_host, public_host=None):
    signal.signal(signal.SIGTERM, stop)     # systemd and "docker stop": the same clean end as Ctrl+C
    mock = Mockaroni(host, base_port, public_host)
    mock.start()
    control = ThreadingHTTPServer((control_host, base_port), control_handler(mock))
    control.daemon_threads = True
    for key, deployment in mock.deployments.items():
        print(f'  {key:30} http://{mock.public_host}:{deployment.port}  {deployment.version} ({deployment.mode})', flush=True)
    shown = 'this-server' if control_host in ('0.0.0.0', '::') else control_host
    print(f'Data: {Paths.data}', flush=True)
    print(f'Control page: http://{shown}:{base_port}/   (Ctrl+C stops Mockaroni)', flush=True)
    try:
        control.serve_forever()
    except KeyboardInterrupt:
        pass


# --- Talking to a running Mockaroni ------------------------------------------------------------

def call(base_port, path, payload=None):
    request = Request(f'http://127.0.0.1:{base_port}{path}', data=json.dumps(payload).encode() if payload is not None else None,
                      method='POST' if payload is not None else 'GET', headers={'Content-Type': 'application/json'})
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except HTTPError as error:
        try:
            message = json.loads(error.read()).get('error')
        except (ValueError, AttributeError):
            message = None
        raise SystemExit(message or f'HTTP {error.code}')
    except URLError:
        raise SystemExit(f'Mockaroni is not running on port {base_port}: start it with "mockaroni.py serve".')


def print_status(base_port):
    for app in call(base_port, '/api/state')['applications']:
        latest = app['latest']['version'] if app['latest'] else '—'
        hook = f', hook {app["hook"]["url"]}' if app['hook'] else ''
        print(f'{app["group"]} / {app["name"]}  (latest {latest}, on {app["on_latest"]} of {len(app["deployments"])}{hook})')
        for d in app['deployments']:
            print(f'    {d["name"]:10} {d["environment"]:12} {d["version"]:10} {d["mode"]:10} {d["url"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog='Modes: ' + ', '.join(MODES))
    parser.add_argument('command', choices=('serve', 'status', 'set', 'rollout', 'release', 'add', 'remove', 'hook'))
    parser.add_argument('target', nargs='?', help='set: application/deployment; the others: application')
    parser.add_argument('new_version', nargs='?', help='rollout: the version to deploy')
    parser.add_argument('--version', dest='version', help='set: the version the deployment reports; add: its first release')
    parser.add_argument('--mode', choices=MODES, help='set: how the deployment behaves')
    parser.add_argument('--env', help='rollout: only this environment (or deployment name)')
    parser.add_argument('--notes', help='release: release notes')
    parser.add_argument('--group', help='add: group of the new application')
    parser.add_argument('--kind', choices=KINDS, default='backend', help='add: kind of application')
    parser.add_argument('--envs', default='staging,production', help='add: its environments, comma separated')
    parser.add_argument('--url', help='hook: the URL to POST to on each release (empty clears the hook)')
    parser.add_argument('--header', default='', help='hook: name of a header to send, like X-API-Key')
    parser.add_argument('--value', default=os.environ.get('MOCKARONI_HOOK_VALUE', ''), help='hook: its value (or $MOCKARONI_HOOK_VALUE)')
    parser.add_argument('--host', default='127.0.0.1', help='address the fake deployments listen on')
    parser.add_argument('--control-host', default='127.0.0.1', help='address of the control page (0.0.0.0 to open it from another computer)')
    parser.add_argument('--public-host', default=os.environ.get('MOCKARONI_PUBLIC_HOST'),
                        help='name or address shown in deployment addresses (default $MOCKARONI_PUBLIC_HOST or --host)')
    parser.add_argument('--base-port', type=int, default=9100, help='the control page; deployments use the ports right above it')
    parser.add_argument('--data-dir', help='where Mockaroni keeps its files (default $MOCKARONI_DATA or ./data next to this file)')
    args = parser.parse_args()
    Paths.configure(args.data_dir)

    if args.command == 'serve':
        return serve(args.host, args.base_port, args.control_host, args.public_host)
    if args.command == 'status':
        return print_status(args.base_port)
    if not args.target:
        parser.error(f'{args.command} needs an application')
    if args.command == 'set':
        if not (args.version or args.mode):
            parser.error('set needs --version or --mode')
        result = call(args.base_port, '/api/set', {'key': args.target, 'version': args.version, 'mode': args.mode})
        print(f'{result["key"]}: {result["version"]} ({result["mode"]})')
    elif args.command == 'rollout':
        if not args.new_version:
            parser.error('rollout needs a version')
        for item in call(args.base_port, '/api/rollout', {'app': args.target, 'version': args.new_version, 'env': args.env}):
            print(f'{item["key"]}: {item["version"]}')
    elif args.command == 'release':
        result = call(args.base_port, '/api/release', {'app': args.target, 'notes': args.notes})
        print(f'{args.target}: released {result["version"]} ({result["via"]})')
    elif args.command == 'add':
        if not args.group:
            parser.error('add needs --group')
        result = call(args.base_port, '/api/add', {'name': args.target, 'group': args.group, 'kind': args.kind,
                                                   'version': args.version or '1.0.0', 'environments': args.envs})
        print(f'{result["name"]} added. Its deployments:')
        for d in result['deployments']:
            print(f'    {d["name"]:10} {d["environment"]:12} {d["url"]}')
    elif args.command == 'remove':
        call(args.base_port, '/api/remove', {'app': args.target})
        print(f'{args.target} removed.')
    elif args.command == 'hook':
        result = call(args.base_port, '/api/hook', {'app': args.target, 'url': args.url, 'header': args.header, 'value': args.value})
        print(f'{args.target}: ' + (f'release hook {result["hook"]["url"]}' if result['hook'] else 'no release hook'))


# --- Pages -------------------------------------------------------------------------------------------

# build.json, next to this file, is written by whatever installs a release: {"version", "commit"}.
BUILD = read_json(Path(__file__).resolve().parent / 'build.json')
VERSION = str(BUILD.get('version') or 'dev')      # dev: run from the source, not from a release
REPOSITORY_URL = 'https://github.com/namig7/mockaroni'
DOCKER_URL = 'https://hub.docker.com/r/namigg/mockaroni'
ASSETS_DIR = Path(__file__).resolve().parent / 'assets'
ASSET_TYPES = {'.png': 'image/png', '.svg': 'image/svg+xml'}
NAV = (('/', 'Control'), ('/docs', 'Documentation'), ('/about', 'About'))


def page(path, title, main, script=''):
    """A whole page: shared head, header with the logo and the tabs, the content, the footer."""
    tabs = ''.join(f'<a href="{href}"' + (' aria-current="page"' if href == path else '') + f'>{label}</a>' for href, label in NAV)
    commit = escape(str(BUILD.get('commit') or '')[:8])
    return (PAGE_SHELL.replace('__TITLE__', title).replace('__TABS__', tabs).replace('__MAIN__', main)
            .replace('__SCRIPT__', f'<script>\n{script}\n</script>' if script else '')
            .replace('__COMMIT__', f'<span class="commit"> · <span class="num">{commit}</span></span>' if commit else '')
            .replace('__VERSION__', escape(VERSION)).replace('__REPOSITORY__', REPOSITORY_URL).replace('__DOCKER__', DOCKER_URL))


def about_page(mock):
    apps = len(mock.catalog)
    deployments = sum(len(entry['deployments']) for entry in mock.catalog)
    main = (ABOUT_MAIN.replace('__APPS__', str(apps)).replace('__DEPLOYMENTS__', str(deployments))
            .replace('__DATA__', str(Paths.data).replace('&', '&amp;').replace('<', '&lt;')))
    return page('/about', 'About · Mockaroni', main)


PAGE_SHELL = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="icon" type="image/png" sizes="32x32" href="/assets/icon-32.png">
<link rel="icon" type="image/png" sizes="64x64" href="/assets/icon-64.png">
<link rel="apple-touch-icon" href="/assets/icon-180.png">
<style>
  :root { --brand: #d89528; --brand-ink: #7a4f0c; --ink: #1f1d17; --ink-body: #3d3a30; --ink-muted: #75705f;
          --surface: #fff; --surface-muted: #f6f4ee; --page: #faf9f5; --line: #e7e3d7; --line-control: #d3cdbd;
          --success: #3f7a3b; --danger: #b8432c; --danger-soft: #fbebe6; --warning: #91650c; --warning-soft: #fbf1d9;
          --font-sans: system-ui, -apple-system, "Segoe UI", sans-serif; --font-mono: ui-monospace, Menlo, Consolas, monospace; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: flex; flex-direction: column; background: var(--page); color: var(--ink-body); font: 14px/1.45 var(--font-sans); }
  a { color: var(--brand-ink); }
  .topbar { position: sticky; top: 0; z-index: 5; background: var(--surface); border-bottom: 1px solid var(--line); }
  .topbar-in { max-width: 1180px; margin: 0 auto; display: flex; align-items: center; gap: 14px; padding: 10px 28px; }
  .brand { display: inline-flex; align-items: center; gap: 10px; color: var(--ink); text-decoration: none; }
  .brand img { width: 36px; height: 36px; }
  .brand b { font-size: 18px; letter-spacing: -.01em; }
  .brand small { display: block; font-size: 12px; font-weight: 400; color: var(--ink-muted); }
  .release.running { color: var(--ink-body); text-decoration: none; white-space: nowrap; } .release.running i { background: var(--brand); }
  .release.running:hover { border-color: var(--line-control); color: var(--ink); }
  nav.tabs { margin-left: auto; display: flex; gap: 4px; }
  nav.tabs a { padding: 7px 12px; border-radius: 8px; color: var(--ink-muted); font-weight: 500; text-decoration: none; }
  nav.tabs a:hover { color: var(--ink); background: var(--surface-muted); }
  nav.tabs a[aria-current="page"] { color: var(--brand-ink); background: var(--warning-soft); }
  .outside { display: flex; gap: 6px; }
  .outside a { display: grid; place-items: center; width: 34px; height: 34px; border: 1px solid var(--line); border-radius: 8px; color: var(--ink-body); }
  .outside a:hover { color: var(--ink); border-color: var(--line-control); background: var(--surface-muted); }
  .outside svg { width: 18px; height: 18px; } .outside a:last-child svg { width: 20px; height: 20px; }
  .page-head { margin: 4px 0 4px; }
  .page-head h1 { margin: 0; font-size: 22px; color: var(--ink); }
  .page-head p { margin: 4px 0 0; color: var(--ink-muted); }
  footer.foot-site { margin-top: auto; border-top: 1px solid var(--line); background: var(--surface); }
  .foot-in { max-width: 1180px; margin: 0 auto; display: flex; flex-wrap: wrap; align-items: center; gap: 8px 18px; padding: 16px 28px; font-size: 12.5px; color: var(--ink-muted); }
  .foot-in img { width: 20px; height: 20px; }
  .foot-in nav { margin-left: auto; display: flex; flex-wrap: wrap; gap: 6px 16px; }
  .foot-in a { color: var(--ink-muted); text-decoration: none; } .foot-in a:hover { color: var(--ink); }
  .doc { display: grid; grid-template-columns: 200px minmax(0, 1fr); gap: 32px; align-items: start; }
  .doc-toc { position: sticky; top: 76px; display: grid; gap: 2px; font-size: 13px; }
  .doc-toc a { padding: 4px 10px; border-left: 2px solid var(--line); color: var(--ink-muted); text-decoration: none; }
  .doc-toc a:hover { color: var(--ink); border-left-color: var(--brand); }
  .doc-body { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 8px 28px 24px; }
  .doc-body h2 { margin: 26px 0 8px; font-size: 18px; color: var(--ink); scroll-margin-top: 76px; }
  .doc-body h3 { margin: 18px 0 6px; font-size: 14.5px; color: var(--ink); }
  .doc-body p, .doc-body li { max-width: 72ch; }
  .doc-body table { margin: 8px 0 12px; border: 1px solid var(--line); border-radius: 8px; border-collapse: separate; border-spacing: 0; overflow: hidden; }
  .doc-body th { background: var(--surface-muted); padding: 7px 12px; }
  .doc-body td { padding: 7px 12px; }
  pre { margin: 8px 0 14px; padding: 12px 14px; border-radius: 8px; background: #2a2620; color: #f3e9cf; font: 12.5px/1.6 var(--font-mono); overflow-x: auto; }
  .note { padding: 10px 14px; border-left: 3px solid var(--brand); background: var(--warning-soft); border-radius: 0 8px 8px 0; }
  .about { display: grid; grid-template-columns: 200px minmax(0, 1fr); gap: 32px; align-items: start; background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 28px; }
  .about img { width: 200px; height: 200px; }
  .about h2 { margin: 18px 0 6px; font-size: 16px; color: var(--ink); }
  .about h2:first-child { margin-top: 0; }
  .about p, .about li { max-width: 70ch; }
  .facts { display: grid; grid-template-columns: auto minmax(0, 1fr); overflow-wrap: anywhere; gap: 4px 16px; margin: 8px 0 0; }
  .facts dt { color: var(--ink-muted); } .facts dd { margin: 0; color: var(--ink); }
  @media (max-width: 760px) { .doc, .about { grid-template-columns: minmax(0, 1fr); } .doc-body, .about { padding-left: 18px; padding-right: 18px; } .doc-body table { display: block; overflow-x: auto; } .doc-toc { position: static; } .topbar-in, .foot-in { padding-left: 16px; padding-right: 16px; } .brand small { display: none; } }
  @media (max-width: 620px) { .topbar-in { flex-wrap: wrap; } .release .commit { display: none; } nav.tabs { flex: 1 0 auto; margin-left: -12px; } }
  main, #apps { max-width: 1180px; margin: 0 auto; display: grid; gap: 16px; }
  main { width: 100%; padding: 24px 28px 48px; }
  #apps { width: 100%; }
  .group { margin: 12px 0 0; font: 600 11px/16px var(--font-sans); letter-spacing: .05em; text-transform: uppercase; color: var(--ink-muted); }
  .card { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; }
  .card-head { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; padding: 14px 18px; border-bottom: 1px solid var(--line); }
  .card-head h2 { margin: 0; font-size: 16px; color: var(--ink); }
  .tag { padding: 2px 8px; border-radius: 999px; background: var(--surface-muted); color: var(--ink-muted); font-size: 12px; }
  .tag.added { background: var(--warning-soft); color: var(--warning); }
  .release { display: inline-flex; align-items: center; gap: 6px; height: 26px; padding: 0 10px; border: 1px solid var(--line); border-radius: 999px; font-size: 12px; }
  .release i { width: 7px; height: 7px; border-radius: 50%; background: var(--line-control); }
  .release.all { color: var(--success); border-color: #bcd6b9; } .release.all i { background: var(--success); }
  .release.some { color: var(--warning); border-color: #ecd9a8; } .release.some i { background: var(--warning); }
  .release.none { color: var(--danger); border-color: #ebc0b4; background: var(--danger-soft); } .release.none i { background: var(--danger); }
  .release .num { font: 600 12px var(--font-mono); }
  .actions { margin-left: auto; display: flex; flex-wrap: wrap; gap: 8px; }
  button { height: 32px; padding: 0 12px; border: 1px solid var(--line-control); border-radius: 8px; background: var(--surface); color: var(--ink); font: 500 13px var(--font-sans); cursor: pointer; }
  button:hover { background: var(--surface-muted); }
  button.primary { background: var(--brand); border-color: var(--brand); color: #241703; font-weight: 600; }
  button.primary:hover { filter: brightness(.96); }
  button.quiet { border-color: transparent; background: none; color: var(--ink-muted); }
  button:disabled { opacity: .55; cursor: progress; }
  table { width: 100%; border-collapse: collapse; }
  th { padding: 8px 18px; text-align: left; font: 600 11px/16px var(--font-sans); letter-spacing: .04em; text-transform: uppercase; color: var(--ink-muted); }
  td { padding: 8px 18px; border-top: 1px solid var(--line); vertical-align: middle; }
  td.name { font-weight: 600; color: var(--ink); }
  td.env { color: var(--ink-muted); }
  td.url { font: 12px var(--font-mono); color: var(--ink-muted); }
  input, select { height: 32px; padding: 0 10px; border: 1px solid var(--line-control); border-radius: 8px; background: var(--surface); color: var(--ink); font: 13px var(--font-sans); }
  input.version { width: 110px; font-family: var(--font-mono); }
  input:focus, select:focus, button:focus-visible, summary:focus-visible { outline: 2px solid var(--brand); outline-offset: 1px; }
  .row-actions { display: flex; gap: 8px; align-items: center; }
  .foot { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 18px; padding: 12px 18px 14px; border-top: 1px solid var(--line); background: var(--surface-muted); border-radius: 0 0 12px 12px; font-size: 12.5px; }
  .foot h4 { margin: 0 0 6px; font-size: 11px; letter-spacing: .04em; text-transform: uppercase; color: var(--ink-muted); }
  .releases { margin: 0; padding: 0; list-style: none; }
  .releases li { display: flex; gap: 10px; padding: 2px 0; }
  .releases b { min-width: 64px; font: 600 12px var(--font-mono); color: var(--ink); }
  .releases span { color: var(--ink-muted); }
  .hook-form { display: flex; flex-wrap: wrap; gap: 6px; }
  .hook-form input.url { flex: 1 1 100%; font-family: var(--font-mono); }
  .hook-form input.header { width: 130px; } .hook-form input.value { flex: 1 1 140px; font-family: var(--font-mono); }
  .hook-now { margin: 0 0 6px; color: var(--ink-muted); word-break: break-all; }
  .hook-now code { font: 12px var(--font-mono); color: var(--ink); }
  details.panel { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; }
  details.panel summary { display: flex; align-items: center; gap: 8px; padding: 12px 18px; cursor: pointer; font-weight: 600; color: var(--ink); list-style: none; }
  details.panel summary::-webkit-details-marker { display: none; }
  details.panel summary::before { content: "›"; display: inline-block; width: 12px; color: var(--ink-muted); transition: transform .15s; }
  details.panel[open] summary::before { transform: rotate(90deg); }
  details.panel[open] summary { border-bottom: 1px solid var(--line); }
  details.add { border-style: dashed; } details.add[open] { border-style: solid; }
  details.add summary { color: var(--brand-ink); }
  details.add summary::before { content: "+"; display: inline-grid; place-items: center; width: 20px; height: 20px; border-radius: 50%; background: var(--brand); color: #241703; font-weight: 700; transform: none !important; }
  code { font: 12px var(--font-mono); }
  .add-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px 18px; padding: 16px 18px; }
  .add-form label.field { display: grid; gap: 4px; font-size: 12px; font-weight: 600; color: var(--ink-muted); }
  .add-form label.field input, .add-form label.field select { width: 100%; }
  .add-form fieldset { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 8px 18px; margin: 0; padding: 0; border: 0; }
  .add-form legend { width: 100%; margin-bottom: 4px; font-size: 12px; font-weight: 600; color: var(--ink-muted); }
  .add-form fieldset label { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--ink); }
  .add-foot { grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
  .add-foot p { margin: 0; flex: 1 1 280px; color: var(--ink-muted); font-size: 12.5px; }
  #toast { position: fixed; right: 20px; bottom: 20px; max-width: 440px; padding: 12px 14px; border-radius: 10px; background: var(--ink); color: #fff; font-size: 13px; opacity: 0; transition: opacity .2s; pointer-events: none; }
  #toast.show { opacity: 1; } #toast.error { background: var(--danger); }
  @media (max-width: 760px) {
    main, #apps, .foot { grid-template-columns: minmax(0, 1fr); }
    .card thead { display: none; } .card tr { display: grid; grid-template-columns: auto 1fr; border-top: 1px solid var(--line); padding: 8px 18px; gap: 4px 10px; }
    .card tbody tr:first-child { border-top: 0; } .card td { padding: 0; border: 0; } .card td:nth-child(n+3) { grid-column: 1 / -1; }
    .row-actions { flex-wrap: wrap; }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-in">
    <a class="brand" href="/"><img src="/assets/icon-64.png" alt=""><span><b>Mockaroni</b><small>Fake services you control</small></span></a>
    <a class="release running" href="/version" title="The version of Mockaroni that is running, as /version reports it"><i></i><span>Version <span class="num">__VERSION__</span>__COMMIT__</span></a>
    <nav class="tabs" aria-label="Pages">__TABS__</nav>
    <div class="outside">
      <a href="__REPOSITORY__" target="_blank" rel="noopener noreferrer" aria-label="Source code on GitHub" title="GitHub"><svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg></a>
      <a href="__DOCKER__" target="_blank" rel="noopener noreferrer" aria-label="Image on Docker Hub" title="Docker Hub"><svg viewBox="0 0 24.5 24" fill="currentColor" aria-hidden="true"><path d="M11.9 3.6h2.6V6h-2.6zM5.7 6.7h2.6v2.4H5.7zM8.8 6.7h2.6v2.4H8.8zM11.9 6.7h2.6v2.4h-2.6zM2.6 9.8h2.6v2.4H2.6zM5.7 9.8h2.6v2.4H5.7zM8.8 9.8h2.6v2.4H8.8zM11.9 9.8h2.6v2.4h-2.6zM15 9.8h2.6v2.4H15zM.9 13.1h17c1 0 1.8-.2 2.4-.6-.8-1.2-.7-2.7.2-3.9 1 .6 1.6 1.4 1.8 2.4.6-.1 1.2 0 1.7.3-.5 1.3-1.6 2-3.1 2.1-1.9 4.6-5.6 6.9-11.1 6.9C4.3 20.3 1.2 17.9.9 13.1z"/></svg></a>
    </div>
  </div>
</header>
<main>
__MAIN__
</main>
<footer class="foot-site">
  <div class="foot-in">
    <img src="/assets/icon-32.png" alt="">
    <span>Mockaroni __VERSION__ · fake services for test machines · no sign-in, keep it off the internet</span>
    <nav aria-label="Footer"><a href="/">Control</a><a href="/docs">Documentation</a><a href="/about">About</a><a href="__REPOSITORY__" target="_blank" rel="noopener noreferrer">GitHub</a><a href="__DOCKER__" target="_blank" rel="noopener noreferrer">Docker Hub</a><a href="__REPOSITORY__/issues" target="_blank" rel="noopener noreferrer">Report an issue</a></nav>
  </div>
</footer>
__SCRIPT__
</body>
</html>
'''

CONTROL_MAIN = r'''  <div class="page-head"><h1>Control</h1><p>Change what each deployment reports and how it behaves, cut releases and roll them out. New here? Read the <a href="/docs">documentation</a>.</p></div>
  <details class="panel add" id="addApp">
    <summary>Add application</summary>
    <form class="add-form" id="addForm" novalidate>
      <label class="field">Name<input name="name" required pattern="[a-z0-9][a-z0-9-]{1,39}" placeholder="search-api" autocomplete="off"></label>
      <label class="field">Group<input name="group" required list="groupList" placeholder="Storefront or a new one" autocomplete="off"></label>
      <label class="field">Kind<select name="kind" id="kindSelect"></select></label>
      <label class="field">First release<input name="version" class="version" value="1.0.0" required></label>
      <fieldset id="envChoice"><legend>Deployments (one per environment, all start healthy on the first release)</legend></fieldset>
      <div class="add-foot">
        <button type="submit" class="primary" id="addSubmit">Add application</button>
        <p>Its fake deployments start at once on the next free ports. Add their addresses to the tool you are testing.</p>
      </div>
    </form>
    <datalist id="groupList"></datalist>
  </details>
  <div id="apps"><p>Loading…</p></div>

<div id="toast" role="status" aria-live="polite"></div>'''

CONTROL_SCRIPT = r'''(function () {
  var modes = [];
  var busy = false;
  var drafts = {};   // typed hook fields survive the refresh every 5 s


  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      if (key === 'text') node.textContent = attrs[key];
      else if (key.indexOf('on') === 0) node.addEventListener(key.slice(2), attrs[key]);
      else if (attrs[key] !== null && attrs[key] !== undefined) node.setAttribute(key, attrs[key]);
    });
    (children || []).forEach(function (child) { if (child) node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child); });
    return node;
  }

  function toast(text, error) {
    var box = document.getElementById('toast');
    box.textContent = text;
    box.className = 'show' + (error ? ' error' : '');
    clearTimeout(toast.timer);
    toast.timer = setTimeout(function () { box.className = ''; }, 5000);
  }

  function post(path, payload) {
    busy = true;
    return fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) })
      .then(function (response) { return response.json().then(function (body) { if (!response.ok) throw new Error(body.error || 'Failed'); return body; }); })
      .finally(function () { busy = false; });
  }

  function ago(iso) {
    var seconds = (Date.now() - new Date(iso).getTime()) / 1000;
    if (!(seconds >= 0)) return '';
    if (seconds < 90) return 'just now';
    if (seconds < 5400) return Math.round(seconds / 60) + ' min ago';
    if (seconds < 129600) return Math.round(seconds / 3600) + ' h ago';
    return Math.round(seconds / 86400) + ' days ago';
  }

  function releaseChip(app) {
    if (!app.latest) return el('span', { class: 'release' }, [el('i'), 'No releases']);
    var total = app.deployments.length;
    var tone = app.on_latest === total ? 'all' : app.on_latest ? 'some' : 'none';
    return el('span', { class: 'release ' + tone, title: 'Deployments that run the latest release' },
      [el('i'), 'Latest ', el('span', { class: 'num', text: app.latest.version }), ' · on ' + app.on_latest + ' of ' + total]);
  }

  function deploymentRow(app, d) {
    var latest = app.latest && app.latest.version;
    var version = el('input', { class: 'version', value: d.version, 'aria-label': 'Version of ' + d.key });
    var mode = el('select', { 'aria-label': 'Mode of ' + d.key }, modes.map(function (m) {
      var option = el('option', { value: m, text: m });
      if (m === d.mode) option.selected = true;
      return option;
    }));
    var apply = el('button', { type: 'button', text: 'Apply', onclick: function () {
      apply.disabled = true;
      post('/api/set', { key: d.key, version: version.value, mode: mode.value })
        .then(function (r) { toast(r.key + ' now reports ' + r.version + ' (' + r.mode + ').'); load(); })
        .catch(function (e) { toast(e.message, true); apply.disabled = false; });
    } });
    var deployLatest = latest && latest !== d.version ? el('button', { type: 'button', text: 'Deploy ' + latest, onclick: function () {
      version.value = latest; apply.click();
    } }) : null;
    return el('tr', null, [
      el('td', { class: 'name', text: d.name }),
      el('td', { class: 'env', text: d.environment }),
      el('td', null, [el('div', { class: 'row-actions' }, [version, mode, apply, deployLatest])]),
      el('td', { class: 'url', text: d.url }),
    ]);
  }

  function hookPanel(app) {
    var draft = drafts[app.name] = drafts[app.name] || { url: app.hook ? app.hook.url : '', header: app.hook ? app.hook.header : 'X-API-Key', value: '' };
    var url = el('input', { class: 'url', type: 'url', placeholder: 'https://… (empty: no hook)', value: draft.url, 'aria-label': 'Release hook URL of ' + app.name });
    var header = el('input', { class: 'header', placeholder: 'Header name', value: draft.header, 'aria-label': 'Header name' });
    var value = el('input', { class: 'value', type: 'password', autocomplete: 'off', value: draft.value, 'aria-label': 'Header value',
      placeholder: app.hook && app.hook.has_value ? 'Value is set (type to replace)' : 'Header value, e.g. an API key' });
    url.addEventListener('input', function () { draft.url = url.value; });
    header.addEventListener('input', function () { draft.header = header.value; });
    value.addEventListener('input', function () { draft.value = value.value; });
    var save = el('button', { type: 'button', text: 'Save hook', onclick: function () {
      save.disabled = true;
      post('/api/hook', { app: app.name, url: url.value, header: header.value, value: value.value })
        .then(function (r) { delete drafts[app.name]; toast(r.hook ? 'Release hook of ' + app.name + ' saved.' : 'Release hook of ' + app.name + ' removed.'); load(); })
        .catch(function (e) { toast(e.message, true); save.disabled = false; });
    } });
    return el('div', null, [
      el('h4', { text: 'Release hook' }),
      app.hook ? el('p', { class: 'hook-now' }, ['POST ', el('code', { text: app.hook.url }), app.hook.header ? ' with ' + app.hook.header + (app.hook.has_value ? '' : ' (no value)') : '']) :
        el('p', { class: 'hook-now', text: 'None: releases stay inside Mockaroni.' }),
      el('div', { class: 'hook-form' }, [url, header, value, save])
    ]);
  }

  function appCard(app) {
    var latest = app.latest && app.latest.version;
    var releaseButton = el('button', { type: 'button', class: 'primary', text: 'Release next patch',
      title: app.hook ? 'Adds the next release and calls the release hook' : 'Adds the next release', onclick: function () {
        releaseButton.disabled = true;
        post('/api/release', { app: app.name })
          .then(function (r) { toast(app.name + ' ' + r.version + ' released' + (r.via !== 'Mockaroni' ? ' (hook: ' + r.via + ')' : '') + '. Deploy it where you want it.'); load(); })
          .catch(function (e) { toast(e.message, true); releaseButton.disabled = false; });
      } });
    var everywhere = latest && app.on_latest < app.deployments.length ? el('button', { type: 'button', text: 'Deploy ' + latest + ' everywhere', onclick: function () {
      post('/api/rollout', { app: app.name, version: latest })
        .then(function () { toast(app.name + ' ' + latest + ' deployed to every environment.'); load(); })
        .catch(function (e) { toast(e.message, true); });
    } }) : null;
    var removeButton = app.added ? el('button', { type: 'button', class: 'quiet', text: 'Remove', onclick: function () {
      if (!confirm('Remove ' + app.name + '? Its deployments stop answering.')) return;
      post('/api/remove', { app: app.name }).then(function () { toast(app.name + ' removed.'); load(); }).catch(function (e) { toast(e.message, true); });
    } }) : null;
    return el('section', { class: 'card' }, [
      el('div', { class: 'card-head' }, [el('h2', { text: app.name }), el('span', { class: 'tag', text: app.kind }),
        app.added ? el('span', { class: 'tag added', text: 'added' }) : null, releaseChip(app),
        el('div', { class: 'actions' }, [everywhere, releaseButton, removeButton])]),
      el('table', null, [
        el('thead', null, [el('tr', null, ['Deployment', 'Environment', 'Reports', 'Address'].map(function (h) { return el('th', { text: h }); }))]),
        el('tbody', null, app.deployments.map(function (d) { return deploymentRow(app, d); })),
      ]),
      el('div', { class: 'foot' }, [
        el('div', null, [el('h4', { text: 'Recent releases' }), el('ul', { class: 'releases' }, app.releases.map(function (r) {
          return el('li', null, [el('b', { text: r.version }), el('span', { text: ago(r.at) + (r.via && r.via !== 'Mockaroni' ? ' · via ' + r.via : '') })]);
        }))]),
        hookPanel(app)
      ])
    ]);
  }

  var ENV_TEXT = { development: 'Development (dev)', testing: 'Testing (qa)', staging: 'Staging', production: 'Production (prod)' };
  var formReady = false;
  function setupForm(state) {
    var list = document.getElementById('groupList');
    list.textContent = '';
    state.groups.forEach(function (g) { list.appendChild(el('option', { value: g })); });
    if (formReady) return;
    formReady = true;
    var kinds = document.getElementById('kindSelect');
    state.kinds.forEach(function (k) { kinds.appendChild(el('option', { value: k, text: k })); });
    kinds.value = 'backend';
    var envs = document.getElementById('envChoice');
    state.environments.forEach(function (env) {
      var box = el('input', { type: 'checkbox', name: 'env', value: env });
      box.checked = env === 'staging' || env === 'production';
      envs.appendChild(el('label', null, [box, ENV_TEXT[env] || env]));
    });
    var form = document.getElementById('addForm');
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var data = new FormData(form);
      var submit = document.getElementById('addSubmit');
      submit.disabled = true;
      post('/api/add', { name: (data.get('name') || '').trim().toLowerCase(), group: data.get('group'), kind: data.get('kind'),
                         version: (data.get('version') || '').trim(), environments: data.getAll('env') })
        .then(function (r) {
          toast(r.name + ' added: ' + r.deployments.map(function (d) { return d.url; }).join(', '));
          form.reset(); kinds.value = 'backend'; document.getElementById('addApp').open = false;
          load();
        })
        .catch(function (e) { toast(e.message, true); })
        .finally(function () { submit.disabled = false; });
    });
  }

  function render(state) {
    modes = state.modes;
    setupForm(state);
    var root = document.getElementById('apps');
    if (root.contains(document.activeElement) && document.activeElement.tagName !== 'BUTTON') return; // do not wipe what is being typed
    root.textContent = '';
    var group = null;
    state.applications.forEach(function (app) {
      if (app.group !== group) { group = app.group; root.appendChild(el('h3', { class: 'group', text: group })); }
      root.appendChild(appCard(app));
    });
  }

  function load() {
    if (busy) return;
    fetch('/api/state').then(function (r) { return r.json(); }).then(render).catch(function () { toast('Mockaroni is not answering.', true); });
  }
  load();
  setInterval(function () { if (!document.hidden) load(); }, 5000);
})();'''

DOCS_MAIN = r'''  <div class="page-head"><h1>Documentation</h1><p>Everything Mockaroni does, on one page.</p></div>
  <div class="doc">
    <nav class="doc-toc" aria-label="On this page">
      <a href="#start">Quick start</a><a href="#docker">Docker</a><a href="#deployments">Fake deployments</a><a href="#modes">Modes</a>
      <a href="#releases">Releases</a><a href="#hooks">Release hooks</a><a href="#apps">Adding applications</a>
      <a href="#shell">From the shell</a><a href="#options">Options</a><a href="#data">Data</a><a href="#service">Running as a service</a><a href="#ci">In a CI pipeline</a><a href="#itself">Mockaroni itself</a><a href="#releasing">How it is released</a>
    </nav>
    <article class="doc-body">
      <h2 id="start">Quick start</h2>
      <pre>python3 mockaroni.py serve --control-host 0.0.0.0</pre>
      <p>Open port 9100 of this machine in a browser. Mockaroni starts with six applications in three groups, each with two or three deployments on <code>http://127.0.0.1:9101</code> and up. Add those addresses to the tool you want to test.</p>
      <p class="note"><b>Test machines only.</b> The control page has no sign-in: anyone who can reach it can change the mocks and set their release hooks.</p>

      <h2 id="docker">Docker</h2>
      <p>The <a href="__DOCKER__">image</a> is built for amd64 and arm64. It runs as an ordinary user and keeps its files in <code>/data</code>:</p>
      <pre>docker run -d --name mockaroni \
  -p 127.0.0.1:9100-9130:9100-9130 \
  -v mockaroni-data:/data \
  namigg/mockaroni</pre>
      <p>Then open <code>http://127.0.0.1:9100</code>. The deployments use the ports above it; publish more of them if you add many applications.</p>
      <p>A tool in another container cannot use <code>127.0.0.1</code>. Put both in one Docker network and use <code>http://mockaroni:9101</code> and up. Set <code>MOCKARONI_PUBLIC_HOST=mockaroni</code>, and these pages show the addresses that way. <code>deploy/docker-compose.yaml</code> in the <a href="__REPOSITORY__">repository</a> does this.</p>
      <p>The shell commands work inside the container:</p>
      <pre>docker exec mockaroni python mockaroni.py set shop-web/prod --mode down</pre>

      <h2 id="deployments">Fake deployments</h2>
      <p>Every deployment is a small web server on its own port. It answers like a real service, so a tool that checks URLs cannot tell the difference:</p>
      <table><thead><tr><th>Path</th><th>Answer</th></tr></thead><tbody>
        <tr><td><code>/version</code></td><td><code>{"version": "2.4.1", "environment": "production", "commit": "4f9c2d1…"}</code></td></tr>
        <tr><td><code>/health</code></td><td><code>{"status": "ok"}</code>, or a failure, depending on the mode</td></tr>
        <tr><td><code>/</code></td><td>A small HTML page</td></tr>
      </tbody></table>
      <p>A change on the Control page applies at once: the next request sees it.</p>

      <h2 id="modes">Modes</h2>
      <table><thead><tr><th>Mode</th><th>Behavior</th></tr></thead><tbody>
        <tr><td><code>ok</code></td><td>Healthy</td></tr>
        <tr><td><code>slow</code></td><td>Healthy, but answers in about 2.5 s</td></tr>
        <tr><td><code>flaky</code></td><td>Every third <code>/health</code> fails once; a re-check passes</td></tr>
        <tr><td><code>degraded</code></td><td><code>/health</code> answers 503 <code>{"status": "degraded"}</code></td></tr>
        <tr><td><code>no-health</code></td><td>No <code>/health</code> (404); <code>/version</code> is plain text</td></tr>
        <tr><td><code>wrong-commit</code></td><td>Healthy, but <code>/version</code> names another commit than the release</td></tr>
        <tr><td><code>timeout</code></td><td>Never answers in time (12 s)</td></tr>
        <tr><td><code>down</code></td><td>Nothing listens on the port: connection refused</td></tr>
      </tbody></table>

      <h2 id="releases">Releases</h2>
      <p>Every application keeps its own list of releases.</p>
      <ul>
        <li><b>Release next patch</b> adds the next patch version, for example 2.4.1 → 2.4.2.</li>
        <li><b>Deploy 2.4.2</b> on a row puts the latest release on that deployment; <b>Deploy … everywhere</b> on all of them.</li>
        <li>Each release gets a made-up commit SHA. It goes to the release hook, and deployments of that release return it in <code>/version</code>.</li>
        <li>The chip in the card head shows how many deployments run the latest release: green for all, amber for some, red for none.</li>
      </ul>
      <p>You can also type any version into a row and press <b>Apply</b>, for example an older one to try a rollback.</p>

      <h2 id="hooks">Release hooks</h2>
      <p>A release hook connects a Mockaroni application to the tool you are testing. It is optional and set per application, at the bottom of its card. On every release Mockaroni sends:</p>
      <pre>POST &lt;hook URL&gt;
&lt;header name&gt;: &lt;header value&gt;
Content-Type: application/json

{"version": "2.4.2", "notes": "…", "releasenotes": "…", "application": "shop-web", "commit": "4f9c2d1…"}</pre>
      <ul>
        <li>If the answer is JSON with <code>new_version</code> or <code>version</code>, Mockaroni uses that number. A tool that hands out version numbers stays in charge of them.</li>
        <li>If the hook cannot be reached or answers with an error, nothing is released, so both sides stay in step.</li>
        <li>The header value is stored in <code>data/hooks.json</code>, readable only by Mockaroni, and is never shown again. Leave the field empty to keep the stored value; clear the URL to remove the hook.</li>
      </ul>

      <h2 id="apps">Adding applications</h2>
      <p>Open <b>Add application</b> on the Control page and enter a name, a group (an existing one or a new one), the kind, the first release and the environments. Mockaroni starts one deployment per environment, all healthy on the first release, on the next free ports. Add their addresses to your tool.</p>
      <p><b>Remove</b> is shown on applications you added. It stops their deployments and forgets their hook.</p>

      <h2 id="shell">From the shell</h2>
      <p>These commands talk to a running Mockaroni:</p>
      <pre>python3 mockaroni.py status
python3 mockaroni.py set shop-web/prod --version 2.4.1 --mode ok
python3 mockaroni.py rollout shop-web 2.4.1 --env production
python3 mockaroni.py release shop-web --notes "Fix checkout totals"
python3 mockaroni.py add search-api --group Storefront --kind backend --version 1.0.0 --envs staging,production
python3 mockaroni.py hook search-api --url https://tracker.example/api/release --header X-API-Key --value KEY
python3 mockaroni.py hook search-api --url ""     # remove the hook
python3 mockaroni.py remove search-api</pre>
      <p>Pass the header value in <code>$MOCKARONI_HOOK_VALUE</code> instead of <code>--value</code> to keep it out of your shell history.</p>

      <h2 id="options">Options</h2>
      <table><thead><tr><th>Option</th><th>Default</th><th>Meaning</th></tr></thead><tbody>
        <tr><td><code>--host</code></td><td><code>127.0.0.1</code></td><td>Address the deployments listen on</td></tr>
        <tr><td><code>--control-host</code></td><td><code>127.0.0.1</code></td><td>Address of these pages; <code>0.0.0.0</code> opens them to other computers</td></tr>
        <tr><td><code>--public-host</code></td><td>same as <code>--host</code></td><td>Name shown in deployment addresses (or <code>$MOCKARONI_PUBLIC_HOST</code>)</td></tr>
        <tr><td><code>--base-port</code></td><td><code>9100</code></td><td>Port of these pages; deployments use the ports above it</td></tr>
        <tr><td><code>--data-dir</code></td><td><code>./data</code></td><td>Where Mockaroni keeps its files (or <code>$MOCKARONI_DATA</code>)</td></tr>
      </tbody></table>

      <h2 id="data">Data</h2>
      <table><thead><tr><th>File</th><th>What it holds</th></tr></thead><tbody>
        <tr><td><code>catalog.json</code></td><td>Applications, their releases and their deployments, with fixed ports</td></tr>
        <tr><td><code>state.json</code></td><td>The version each deployment reports now and its mode</td></tr>
        <tr><td><code>hooks.json</code></td><td>Release hooks with their header values (secrets; mode 600)</td></tr>
      </tbody></table>
      <p>Everything survives a restart. Stop Mockaroni and delete the folder to start again from the six default applications.</p>

      <h2 id="service">Running as a service</h2>
      <p><code>deploy/mockaroni.service</code> in the repository runs Mockaroni with systemd under its own user, <code>mockaroni</code>, with only <code>/opt/mockaroni/data</code> writable:</p>
      <pre>sudo useradd --system --no-create-home --shell /usr/sbin/nologin mockaroni
sudo install -d -o mockaroni -g mockaroni /opt/mockaroni
sudo cp -r mockaroni.py assets /opt/mockaroni/
sudo cp deploy/mockaroni.service /etc/systemd/system/
sudo systemctl daemon-reload &amp;&amp; sudo systemctl enable --now mockaroni</pre>

      <h2 id="ci">In a CI pipeline</h2>
      <p>Mockaroni can stand in for real services while your tool's own tests run. In GitHub Actions, start it as a service container:</p>
      <pre>services:
  mockaroni:
    image: namigg/mockaroni
    ports: ["9100-9130:9100-9130"]
steps:
  - run: |
      curl -f -X POST "http://127.0.0.1:9100/api/set?key=shop-web/prod&amp;mode=down"
      ./run-my-tests          # your tool must notice that http://127.0.0.1:9101 is down</pre>
      <p>The control page uses the same addresses: <code>/api/state</code> (GET) and <code>/api/set</code>, <code>/api/rollout</code>, <code>/api/release</code>, <code>/api/add</code>, <code>/api/remove</code>, <code>/api/hook</code> (POST, with JSON or query parameters).</p>

      <h2 id="itself">Mockaroni itself</h2>
      <p>The control port answers for Mockaroni itself, so it can be monitored like any other service: <code>/version</code> returns its own version and, for an installed release, the commit; <code>/health</code> returns <code>{"status": "ok"}</code>. Add <code>http://127.0.0.1:9100</code> to your tool as a deployment.</p>
      <p>The version and commit come from <code>build.json</code> next to <code>mockaroni.py</code>, written by whatever installs it: <code>{"version": "1.2.0", "commit": "4f9c2d1…"}</code>. The Docker image has it inside. Without that file the version is <code>dev</code>.</p>

      <h2 id="releasing">How it is released</h2>
      <ol>
        <li>Every push runs the tests on two Python versions, builds the image, starts it and checks that it answers.</li>
        <li>A version tag such as <code>v1.3.0</code> builds the image for both platforms, with that version and the commit inside, and publishes it on Docker Hub and GitHub Packages.</li>
        <li>The same tag opens a release on GitHub with the list of changes.</li>
      </ol>
      <p>The <a href="__REPOSITORY__#readme">README</a> also describes a job that installs new commits on a server.</p>
    </article>
  </div>'''

ABOUT_MAIN = r'''  <div class="page-head"><h1>About</h1></div>
  <section class="about">
    <img src="/assets/logo.png" alt="Mockaroni logo: a ring of macaroni">
    <div>
      <h2>Fake services, real reactions</h2>
      <p>Mockaroni pretends to be your services. Each application gets deployments in the environments you choose, and every deployment answers <code>/version</code> and <code>/health</code> the way you tell it to: healthy, slow, flaky, degraded, timing out or gone.</p>
      <p>It is made for trying the tools around services, such as uptime monitors, deploy dashboards and release trackers, without real servers and without waiting for something to break. Move a version forward, take a deployment down, cut a release, and watch what your tool does.</p>
      <h2>Small on purpose</h2>
      <ul>
        <li>One Python file and the standard library: nothing to install, no database. Or one small container.</li>
        <li>Knows nothing about the tools you test. The only way out is a release hook you set yourself.</li>
        <li>Keeps its state in three JSON files, so a restart changes nothing.</li>
      </ul>
      <h2>Facts</h2>
      <dl class="facts">
        <dt>Version</dt><dd>__VERSION__</dd>
        <dt>Applications</dt><dd>__APPS__</dd>
        <dt>Deployments</dt><dd>__DEPLOYMENTS__</dd>
        <dt>Source code</dt><dd><a href="__REPOSITORY__" target="_blank" rel="noopener noreferrer">github.com/namig7/mockaroni</a></dd>
        <dt>Docker image</dt><dd><a href="__DOCKER__" target="_blank" rel="noopener noreferrer">namigg/mockaroni</a></dd>
        <dt>License</dt><dd><a href="__REPOSITORY__/blob/main/LICENSE" target="_blank" rel="noopener noreferrer">MIT</a></dd>
        <dt>Data folder</dt><dd><code>__DATA__</code></dd>
      </dl>
      <p class="note" style="margin-top:16px"><b>Test machines only.</b> These pages have no sign-in.</p>
    </div>
  </section>'''

CONTROL_PAGE = page('/', 'Mockaroni', CONTROL_MAIN, CONTROL_SCRIPT)
DOCS_PAGE = page('/docs', 'Documentation · Mockaroni', DOCS_MAIN)


if __name__ == '__main__':
    main()
