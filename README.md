<p align="center"><img src="assets/logo.png" width="140" alt="Mockaroni logo"></p>

# Mockaroni

Fake services you control from a web page.

Every mock application has fake deployments, one small HTTP server each. They answer `/version`, `/health` and `/` the way a real service would. From the control page you change the version each deployment reports and how it behaves, cut releases, roll them out and add applications. Point any monitoring, deploy or release tool at the deployment addresses and watch how it reacts.

It needs only Python 3.10 or newer, with no packages, and it does not depend on any other tool. `assets/` holds the logo and icons; keep it next to `mockaroni.py`.

> **Test machines only.** The control page has no sign-in: anyone who can reach port 9100 can change the mocks and set their release hooks.

## Quick start

```bash
python3 mockaroni.py serve --control-host 0.0.0.0
```

Open `http://<this-machine>:9100/`. It has three pages: **Control** (the mocks), **Documentation** (everything on this page and more) and **About**. It starts with six applications in three groups (Storefront, Payments, Core services), each with two or three deployments on `http://127.0.0.1:9101` and up.

## How it works

### Fake deployments

Each deployment listens on its own port and answers:

| Path | Answer |
| --- | --- |
| `/version` | `{"version": "2.4.1", "environment": "production", "commit": "4f9c2d1…"}` |
| `/health` | `{"status": "ok"}`, or a failure, depending on the mode |
| `/` | A small HTML page |

Changes take effect immediately: the next request sees them.

### Modes

| Mode | Behavior |
| --- | --- |
| `ok` | Healthy |
| `slow` | Healthy, but answers in about 2.5 s |
| `flaky` | Every third `/health` fails once; a re-check passes |
| `degraded` | `/health` answers 503 `{"status": "degraded"}` |
| `no-health` | No `/health` (404); `/version` is plain text |
| `wrong-commit` | Healthy, but `/version` names another commit than the release |
| `timeout` | Never answers in time (12 s) |
| `down` | Nothing listens on the port: connection refused |

### Releases

Every application keeps its own list of releases. **Release next patch** adds the next patch version, for example 2.4.1 → 2.4.2. **Deploy** puts the latest release on one deployment, and **Deploy … everywhere** puts it on all of them. The chip in the card head shows how many deployments run the latest release.

Each release gets a made-up commit SHA. It goes to the release hook, and deployments of that release return it in `/version`. The starting releases have none.

### Release hook

A release hook connects a Mockaroni application to the tool you are testing. It is optional, set per application.

On every release, Mockaroni sends a `POST` to the hook URL with this JSON:

```json
{"version": "2.4.2", "notes": "…", "releasenotes": "…", "application": "shop-web", "commit": "4f9c2d1…"}
```

It also sends one header of your choice, for example `X-API-Key`.

- If the answer is JSON with `new_version` or `version`, Mockaroni uses that number. This way a tool that hands out version numbers stays in charge of them.
- If the hook cannot be reached or answers with an error, nothing is released, so Mockaroni and the tool stay in step.

Header values are kept in `data/hooks.json`, which only Mockaroni can read (mode 600). The page never shows them again.

### Adding applications

Open **Add application** on the control page. Enter a name, a group, the kind, the first release and the environments. Mockaroni starts one deployment per environment on the next free ports. Then add those addresses to your tool.

**Remove** is shown on applications you added. It stops their deployments and forgets their hook.

## From the shell

These commands talk to a running Mockaroni:

```bash
python3 mockaroni.py status
python3 mockaroni.py set shop-web/prod --version 2.4.1 --mode ok
python3 mockaroni.py rollout shop-web 2.4.1 --env production
python3 mockaroni.py release shop-web --notes "Fix checkout totals"
python3 mockaroni.py add search-api --group Storefront --kind backend --version 1.0.0 --envs staging,production
python3 mockaroni.py hook search-api --url https://tracker.example/api/release --header X-API-Key --value KEY
python3 mockaroni.py hook search-api --url ""        # remove the hook
python3 mockaroni.py remove search-api
```

Instead of `--value`, you can pass the header value in `$MOCKARONI_HOOK_VALUE`. Then it does not end up in your shell history.

### Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--host` | `127.0.0.1` | Address the deployments listen on |
| `--control-host` | `127.0.0.1` | Address of the control page; `0.0.0.0` opens it to other computers |
| `--base-port` | `9100` | Port of the control page; deployments use the ports above it |
| `--data-dir` | `./data` or `$MOCKARONI_DATA` | Where Mockaroni keeps its files |

## Data

| File | What it holds |
| --- | --- |
| `catalog.json` | Applications, their releases and their deployments, with fixed ports |
| `state.json` | The version each deployment reports now and its mode |
| `hooks.json` | Release hooks with their header values (secrets; never commit it) |

## Tests

The tests use only the standard library:

```bash
python3 -m unittest discover -b -s tests
```

They start fake deployments on free local ports and remove them afterwards. GitHub Actions runs them on Python 3.10 and 3.14 ([`.github/workflows/tests.yml`](.github/workflows/tests.yml)).

## Running it as a service

[`deploy/mockaroni.service`](deploy/mockaroni.service) runs Mockaroni under its own system user, `mockaroni`, with only `/opt/mockaroni/data` writable. The install steps are in that file.

## Mockaroni as a monitored service

The control port also answers for Mockaroni itself: `http://<this-machine>:9100/version` returns its own version and commit, `/health` returns `{"status": "ok"}`. Add that address as a deployment to monitor Mockaroni like any other service. The values come from `build.json` next to `mockaroni.py`, written when a release is installed.

### Releasing it with Vermicelli

[`deploy/release.py`](deploy/release.py) is the last step of Mockaroni's own CI/CD. It is optional, and nothing else in Mockaroni needs it. It suits a [Vermicelli](https://github.com/namig7/vermicelli) that only the local network can reach:

1. You push to `main`, and GitHub Actions runs the tests.
2. Every 5 minutes a timer on your machine looks for a new commit. If its checks passed, it asks Vermicelli for the next version and sends the commit and the notes.
3. It installs that commit, writes `build.json` and restarts Mockaroni.
4. It waits until Vermicelli has seen that version and that commit on `/version`. Otherwise the job fails.

GitHub never connects to your machine, and code from pull requests never runs on it. With a self-hosted runner in a public repository it could.

In Vermicelli, create an application for this repository with its first version, a deployment `http://127.0.0.1:9100` and an increment. Then follow the steps in [`deploy/mockaroni-release.service`](deploy/mockaroni-release.service).

```bash
sudo systemctl start mockaroni-release     # release now, without waiting for the timer
journalctl -u mockaroni-release -n 30      # what it did
```

## License

MIT, see [LICENSE](LICENSE).
