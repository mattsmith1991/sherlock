<p align="center">
  <br>
  <a href="https://sherlockproject.xyz/" target="_blank"><img src="images/sherlock-logo.png" alt="sherlock"/></a>
  <br>
  <span>Hunt down social media accounts by username across <a href="https://sherlockproject.xyz/sites">400+ social networks</a></span>
  <br>
</p>

<p align="center">
  <a href="https://sherlockproject.xyz/installation">Installation</a>
  &nbsp;&nbsp;&nbsp;•&nbsp;&nbsp;&nbsp;
  <a href="https://sherlockproject.xyz/usage">Usage</a>
  &nbsp;&nbsp;&nbsp;•&nbsp;&nbsp;&nbsp;
  <a href="https://sherlockproject.xyz/contribute">Contributing</a>
</p>

<p align="center">
<img width="70%" height="70%" src="images/demo.png" alt="demo"/>
</p>


## Installation

<div align="center">
  <a href="https://sponsors.sherlockproject.xyz/go/readme-1"><img src="https://sponsors.sherlockproject.xyz/banner/readme-1" width="100%"></a>
</div>

<div align="center">
<a href="https://sponsors.sherlockproject.xyz/go/readme-2"><img src="https://sponsors.sherlockproject.xyz/banner/readme-2" width="49.8%"></a>&#8202;&#8202;<a href="https://sponsors.sherlockproject.xyz/go/readme-3"><img src="https://sponsors.sherlockproject.xyz/banner/readme-3" width="49.8%"></a>
</div>

<br>

> [!WARNING]  
> Packages for ParrotOS and Ubuntu 24.04, maintained by a third party, appear to be __broken__.  
> Users of these systems should defer to [`uv`](https://docs.astral.sh/uv/)/`pipx`/`pip` or Docker.

| Method | Notes |
| - | - |
| `pipx install sherlock-project` | `pip` or [`uv`](https://docs.astral.sh/uv/) may be used in place of `pipx` |
| `docker run -it --rm sherlock/sherlock` | |
| `dnf install sherlock-project` | |

Community-maintained packages are available for Debian (>= 13), Ubuntu (>= 22.10), Homebrew, Kali, and BlackArch. These packages are not directly supported or maintained by the Sherlock Project.

See all alternative installation methods [here](https://sherlockproject.xyz/installation).

## General usage

To search for only one user:
```bash
sherlock user123
```

To search for more than one user:
```bash
sherlock user1 user2 user3
```

Accounts found will be stored in an individual text file with the corresponding username (e.g ```user123.txt```).

```console
$ sherlock --help
usage: sherlock [-h] [--version] [--verbose] [--folderoutput FOLDEROUTPUT] [--output OUTPUT] [--csv] [--xlsx] [--site SITE_NAME] [--proxy PROXY_URL] [--dump-response]
                [--json JSON_FILE] [--timeout TIMEOUT] [--print-all] [--print-found] [--no-color] [--browse] [--local] [--nsfw] [--txt] [--ignore-exclusions]
                USERNAMES [USERNAMES ...]

Sherlock: Find Usernames Across Social Networks (Version 0.16.0)

positional arguments:
  USERNAMES             One or more usernames to check with social networks. Check similar usernames using {?} (replace to '_', '-', '.').

options:
  -h, --help            show this help message and exit
  --version             Display version information and dependencies.
  --verbose, -v, -d, --debug
                        Display extra debugging information and metrics.
  --folderoutput FOLDEROUTPUT, -fo FOLDEROUTPUT
                        If using multiple usernames, the output of the results will be saved to this folder.
  --output OUTPUT, -o OUTPUT
                        If using single username, the output of the result will be saved to this file.
  --csv                 Create Comma-Separated Values (CSV) File.
  --xlsx                Create the standard file for the modern Microsoft Excel spreadsheet (xlsx).
  --site SITE_NAME      Limit analysis to just the listed sites. Add multiple options to specify more than one site.
  --proxy PROXY_URL, -p PROXY_URL
                        Make requests over a proxy. e.g. socks5://127.0.0.1:1080
  --dump-response       Dump the HTTP response to stdout for targeted debugging.
  --json JSON_FILE, -j JSON_FILE
                        Load data from a JSON file or an online, valid, JSON file. Upstream PR numbers also accepted.
  --timeout TIMEOUT     Time (in seconds) to wait for response to requests (Default: 60)
  --print-all           Output sites where the username was not found.
  --print-found         Output sites where the username was found (also if exported as file).
  --no-color            Don't color terminal output
  --browse, -b          Browse to all results on default browser.
  --local, -l           Force the use of the local data.json file.
  --nsfw                Include checking of NSFW sites from default list.
  --txt                 Enable creation of a txt file
  --ignore-exclusions   Ignore upstream exclusions (may return more false positives)
```

## Web interface

The repository includes a browser interface built on the same detection engine.
It streams results as they arrive and adds a site picker, NSFW control, timeout
option, and JSON, CSV, XLSX and TXT exports. An optional lookup shows public
email addresses from GitHub and GitLab profiles and public GitHub commits.
Results and exports show whether each address came from a profile or public
commits, with a link to that profile or commit. The page groups unique public
emails for each username. For public commits, each source shows how many
commits back the address, a link to the newest commit, and the repository. For
profiles, it shows the update date when the service reports it. JSON adds
`emailSummary`, CSV appends an email summary section, and XLSX adds an `emails`
sheet. Private
and no-reply addresses stay hidden.

### Run locally

```bash
# With Poetry
poetry install --extras web
poetry run python -m web.app

# Or with pip
pip install -e ".[web]"
python -m web.app
```

Open `http://localhost:3000`. The app uses the bundled site list by default.

### Run with Docker

```bash
docker compose up --build
```

Or without Compose:

```bash
docker build -f Dockerfile.web -t sherlock-web .
docker run --rm -p 3000:3000 sherlock-web
```

### Settings

All settings are optional environment variables.

| Variable | Default | Purpose |
| - | - | - |
| `HOST` | `0.0.0.0` | Address the server listens on. |
| `PORT` | `3000` | Port the server listens on. |
| `SHERLOCK_WEB_ALLOW_PROXY` | `false` | Let clients send searches through their own proxy. Keep this off on a public server. |
| `SHERLOCK_WEB_ALLOW_LIVE` | `true` | Allow the live site list from data.sherlockproject.xyz. |
| `SHERLOCK_WEB_ALLOW_EMAIL_LOOKUP` | `true` | Allow the opt-in public email lookup for GitHub and GitLab. |
| `SHERLOCK_WEB_MAX_JOBS` | `2` | Searches that run at the same time. |
| `SHERLOCK_WEB_MAX_PENDING` | `8` | Queued plus running jobs before new searches get a 429 response. |
| `SHERLOCK_WEB_JOBS_PER_IP` | `3` | Active jobs for one client address. |
| `SHERLOCK_WEB_RATE_LIMIT` | `20` | New searches for one address in each window. |
| `SHERLOCK_WEB_RATE_WINDOW` | `600` | Rate limit window in seconds. |
| `SHERLOCK_WEB_JOB_TTL` | `3600` | Seconds before a finished job is dropped. |
| `SHERLOCK_WEB_MAX_TIMEOUT` | `300` | Largest timeout a client can set for one site. |
| `SHERLOCK_WEB_MAX_USERNAMES` | `10` | Usernames in one search, after `{?}` expansion. |

The public email lookup works without a token. It caches each username and
site for five minutes. Set `GITHUB_TOKEN` in the server environment to avoid
GitHub's low limit on anonymous commit searches. When a search uses a proxy,
the server does not send `GITHUB_TOKEN`, and it does not cache that lookup.

### Publish notes

- Run one process only. Jobs live in memory for one hour by default, so more
  than one worker or container makes polls hit the wrong process. Restarting
  clears jobs.
- Put the app behind HTTPS. Uvicorn trusts `X-Forwarded-For` only from
  `127.0.0.1` and `::1` by default. If your proxy runs on another address,
  set uvicorn's `FORWARDED_ALLOW_IPS` environment variable to that address.
  Do not set it to `*` when clients can reach the app directly.
- Keep `SHERLOCK_WEB_ALLOW_PROXY` off unless you need it. It lets clients choose
  where the server sends traffic.
- With Docker Compose, put settings in a `.env` file next to
  `docker-compose.yml`, for example `SHERLOCK_WEB_RATE_LIMIT=30`. Set
  `SHERLOCK_WEB_PORT` to change the published port; the container always
  listens on 3000.
- Tune the rate limit and job caps in the table for your traffic. API responses
  are not cached, and usernames are not written to disk.
- `/api/health` returns `{"status": "ok", "version": "..."}` for health checks.

## Credits

Thank you to everyone who has contributed to Sherlock! ❤️

<a href="https://github.com/sherlock-project/sherlock/graphs/contributors">
  <img src="https://contrib.rocks/image?&columns=25&max=10000&&repo=sherlock-project/sherlock" alt="contributors"/>
</a>

## Star History

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=sherlock-project/sherlock&type=Date&theme=dark" />
  <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=sherlock-project/sherlock&type=Date" />
  <img alt="Sherlock Project Star History Chart" src="https://api.star-history.com/svg?repos=sherlock-project/sherlock&type=Date" />
</picture>

## License

MIT © Sherlock Project<br/>
Creator - [Siddharth Dushantha](https://github.com/sdushantha)

<!-- Reference Links -->

[ext_pypi]: https://pypi.org/project/sherlock-project/
[ext_brew]: https://formulae.brew.sh/formula/sherlock
