#!/usr/bin/env python3
"""Releases Mockaroni to this machine: the last step of its CI/CD, run where the release tool can be reached.

GitHub runs the tests. This script, on a timer (mockaroni-release.timer), looks at the main branch:
when it has a new commit whose checks all passed, it asks Vermicelli for the next version, installs
that commit and waits until Vermicelli sees the version and the commit running. GitHub never connects
to this machine, and code from pull requests never runs here.

    release.py install   install a new commit, if there is one
    release.py verify    after a restart: wait until the release is verified

Settings, from the environment (/etc/mockaroni-release.env, see mockaroni-release.service):
    VERMICELLI_URL        address of Vermicelli, like http://127.0.0.1
    VERMICELLI_APP_ID     id of the Mockaroni application there
    VERMICELLI_API_KEY    API key of its increment
    MOCKARONI_REPOSITORY  owner/name on GitHub (default namig7/mockaroni)
    MOCKARONI_BRANCH      default main
    MOCKARONI_DIR         where Mockaroni is installed (default /opt/mockaroni)
    VERIFY_SECONDS        how long verify waits (default 1200: deployments are checked every 15 min)
"""
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

GITHUB = 'https://github.com'
GITHUB_API = 'https://api.github.com'
PASSED = ('success', 'neutral', 'skipped')
POLL_SECONDS = 15


class Settings:
    def __init__(self, env=os.environ):
        missing = [name for name in ('VERMICELLI_URL', 'VERMICELLI_APP_ID', 'VERMICELLI_API_KEY') if not env.get(name)]
        if missing:
            raise SystemExit(f'Not set: {", ".join(missing)}. See the top of {Path(__file__).name}.')
        self.app_url = f'{env["VERMICELLI_URL"].rstrip("/")}/app/{env["VERMICELLI_APP_ID"]}'
        self.key = env['VERMICELLI_API_KEY']
        self.repository = env.get('MOCKARONI_REPOSITORY') or 'namig7/mockaroni'
        self.branch = env.get('MOCKARONI_BRANCH') or 'main'
        self.target = Path(env.get('MOCKARONI_DIR') or '/opt/mockaroni')
        self.wait = int(env.get('VERIFY_SECONDS') or 1200)
        self.build = self.target / 'build.json'             # what is installed; Mockaroni reports it on /version
        self.pending = self.target / '.release-pending'     # a version already handed out for a commit
        self.restart = self.target / '.release-restart'     # installed, not restarted and verified yet


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def ask(url, headers=None, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method='POST' if data else 'GET',
                      headers={'Accept': 'application/json', 'Content-Type': 'application/json', 'User-Agent': 'Mockaroni release', **(headers or {})})
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except HTTPError as error:
        raise SystemExit(f'{url} answered HTTP {error.code}: {error.read(300).decode("utf-8", "replace")}')
    except (URLError, OSError, ValueError) as error:
        raise SystemExit(f'{url}: {error}')


def git(*args, cwd=None):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, timeout=120,
                            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    if result.returncode:
        raise SystemExit(f'git {args[0]}: {result.stderr.strip()[:300]}')
    return result.stdout.strip()


def newest_commit(settings):
    line = git('ls-remote', f'{GITHUB}/{settings.repository}.git', f'refs/heads/{settings.branch}')
    if not line:
        raise SystemExit(f'{settings.repository} has no branch {settings.branch}.')
    return line.split()[0]


def checks_state(settings, commit):
    """passed, failed or pending (still running, or not started yet)."""
    runs = ask(f'{GITHUB_API}/repos/{settings.repository}/commits/{commit}/check-runs?per_page=100').get('check_runs') or []
    if any(run['status'] == 'completed' and run['conclusion'] not in PASSED for run in runs):
        return 'failed'
    return 'passed' if runs and all(run['status'] == 'completed' for run in runs) else 'pending'


def fetch(settings, commit, folder):
    git('init', '-q', cwd=folder)
    git('fetch', '-q', '--depth', '50', f'{GITHUB}/{settings.repository}.git', commit, cwd=folder)
    git('checkout', '-q', 'FETCH_HEAD', cwd=folder)


def release_notes(folder, before):
    """Subjects of the commits since the installed one; only the newest when that one is not known."""
    known = before and subprocess.run(['git', 'cat-file', '-e', f'{before}^{{commit}}'], cwd=folder, capture_output=True).returncode == 0
    subjects = git('log', '--pretty=%s', f'{before}..HEAD', cwd=folder) if known else ''
    subjects = subjects or git('log', '-1', '--pretty=%s', cwd=folder)
    return '\n'.join(f'- {line}' for line in subjects.splitlines()[:30])


def next_version(settings, commit, notes):
    """The version Vermicelli gives this commit. It is remembered, so a failed install does not use up another."""
    pending = read_json(settings.pending)
    if pending.get('commit') == commit and pending.get('version'):
        return pending['version']
    version = ask(f'{settings.app_url}/update_version', {'X-API-Key': settings.key}, {'release_notes': notes, 'commit': commit}).get('new_version')
    if not version:
        raise SystemExit('Vermicelli did not answer with new_version.')
    write_json(settings.pending, {'commit': commit, 'version': version})
    return version


def copy_files(folder, settings, version, commit):
    (settings.target / 'assets').mkdir(exist_ok=True)
    names = ['mockaroni.py', 'README.md'] + [f'assets/{path.name}' for path in sorted((folder / 'assets').iterdir()) if path.is_file()]
    for name in names:
        tmp = settings.target / f'{name}.new'
        shutil.copyfile(folder / name, tmp)
        tmp.replace(settings.target / name)
    write_json(settings.restart, {'version': version, 'commit': commit})
    write_json(settings.build, {'version': version, 'commit': commit})
    settings.pending.unlink(missing_ok=True)


def install(settings):
    commit = newest_commit(settings)
    installed = read_json(settings.build).get('commit')
    if commit == installed:
        print(f'{commit[:8]} is already installed.')
        return False
    state = checks_state(settings, commit)
    if state != 'passed':
        print(f'{commit[:8]} is not released: its checks {"failed" if state == "failed" else "have not finished"}.')
        return False
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        fetch(settings, commit, folder)
        compile((folder / 'mockaroni.py').read_text(), 'mockaroni.py', 'exec')
        version = next_version(settings, commit, release_notes(folder, installed))
        copy_files(folder, settings, version, commit)
    print(f'Installed {version} from {commit[:8]}.')
    return True


def verify(settings):
    release = read_json(settings.restart)
    if not release:
        return True
    settings.restart.unlink()
    version, deadline, last = release['version'], time.monotonic() + settings.wait, None
    while True:
        answer = ask(f'{settings.app_url}/release_status?version={version}', {'X-API-Key': settings.key})
        if answer.get('message') != last:
            last = answer.get('message')
            print(last, flush=True)
        if answer.get('verified') and answer.get('commit_verified'):
            return True
        if time.monotonic() >= deadline:
            raise SystemExit(f'{version} ({release["commit"][:8]}) was not verified in {settings.wait} s.')
        time.sleep(POLL_SECONDS)


if __name__ == '__main__':
    commands = {'install': install, 'verify': verify}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit(__doc__)
    commands[sys.argv[1]](Settings())
