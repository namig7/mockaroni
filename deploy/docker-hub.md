<p align="center"><img src="https://raw.githubusercontent.com/namig7/mockaroni/main/assets/logo.png" width="140" alt="Mockaroni logo"></p>

# Mockaroni

**Fake services you control from a web page.** Open source, MIT license.

Every mock application has fake deployments that answer `/version` and `/health` like a real service. You change the version each one reports, slow it down, break its health check or take it offline, and watch how your monitoring, deploy or release tool reacts.

**[GitHub](https://github.com/namig7/mockaroni)** · [Documentation](https://github.com/namig7/mockaroni#readme) · [Releases](https://github.com/namig7/mockaroni/releases) · [Report an issue](https://github.com/namig7/mockaroni/issues)

<p align="center"><img src="https://raw.githubusercontent.com/namig7/mockaroni/main/docs/control.png" width="880" alt="The Mockaroni control page"></p>

## Start it

```bash
docker run -d --name mockaroni \
  -p 127.0.0.1:9100-9130:9100-9130 \
  -v mockaroni-data:/data \
  namigg/mockaroni
```

Open `http://127.0.0.1:9100`. Six applications are ready, and their deployments answer on port 9101 and up.

> **Test machines only.** The control page has no sign-in. `127.0.0.1:` in the command keeps it on your computer.

## With Docker Compose

```yaml
services:
  mockaroni:
    image: namigg/mockaroni:latest
    restart: unless-stopped
    environment:
      MOCKARONI_PUBLIC_HOST: mockaroni
    ports:
      - "127.0.0.1:9100-9130:9100-9130"
    volumes:
      - mockaroni-data:/data

volumes:
  mockaroni-data:
```

Other containers in the same network reach the deployments as `http://mockaroni:9101` and up.

## Settings

| What | Value |
| --- | --- |
| Port 9100 | The control page and its API |
| Ports 9101 and up | The fake deployments, one port each |
| `/data` | Applications, versions, modes and release hooks |
| `MOCKARONI_PUBLIC_HOST` | The name shown in deployment addresses |

## Modes

`ok`, `slow`, `flaky`, `degraded`, `no-health`, `wrong-commit`, `timeout` and `down`. Set them on the page or from the shell:

```bash
docker exec mockaroni python mockaroni.py set shop-web/prod --mode down
```

## Tags

- `latest`: the newest release
- `1.3`: the newest 1.3.x
- `1.3.0`: exactly this release

Every image is built for `linux/amd64` and `linux/arm64` and runs as an ordinary user.
