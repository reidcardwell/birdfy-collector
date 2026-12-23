# Birdfy Collector

Saves every visit and photo from a Birdfy feeder to storage you control, and shows them on
a photo page you can open from your phone or computer. It can also report to Home Assistant
over MQTT, and optionally ask an AI service to suggest the species in a photo.

- Collects visits and photos on a schedule and keeps them after Birdfy's cloud forgets them.
- Photos you mark **Keep** are never deleted. Unmarked photos expire after a number of days you choose.
- A photo page with filters, species corrections and a full-size view.
- A species page: visits, males, females, first and last visit by species, over a period you pick.
- Home Assistant sensors, a Keep button, an example dashboard and an alert for "the collector stopped".

## Read this first

- **Unofficial.** This project is not affiliated with Birdfy or Netvue.
- **It uses an undocumented API.** Birdfy can change it at any time and the collector can stop working.
- **Tested on one model and region only:** product code Q14, region us-east-1. If you use anything
  else, please run `birdfy-collector diagnostics` and report what happened in an issue.
- Every login sends that Birdfy account a "New Login" email. The collector saves its session and
  reuses it, so a normal run does not log in. Expect one email at first start, and another when
  the session is lost.

## Which Birdfy account to use

The collector needs a Birdfy account that can see the feeder.

| | A separate account the feeder is shared with | The owner's own account |
|---|---|---|
| Visits and photos | Yes | Yes |
| Battery, charging, Wi-Fi signal and connection | **No.** Birdfy refuses this read for shared accounts, so these sensors show "not available" | Yes |
| If the password leaks | Only a shared view is exposed | Everything on the account is exposed |

The separate account is the safer choice. Use the owner's account only if you want the battery
data. Everything else works either way.

## Install

Pick one. Each ends with photos on the page.

### 1. Home Assistant App

1. In Home Assistant open the app store (Settings, then Apps), choose the menu (⋮), then
   **Repositories**, and add `https://github.com/reidcardwell/birdfy-collector`.
2. Install **Birdfy Collector**.
3. Open its **Configuration** tab. Fill in `birdfy_email` and `birdfy_password`. Leave the rest
   unless you need it. The settings are listed in [`birdfy_collector/DOCS.md`](birdfy_collector/DOCS.md).
4. Start the App. Turn on **Show in sidebar** if it is not already on.
5. Open **Birdfy** in the sidebar. The first collection reads your whole history and can take
   several minutes; photos appear as they arrive.

MQTT is picked up from Home Assistant's own broker when you have the Mosquitto broker App.
The page is shown to administrators only by default.

### 2. Docker Compose

1. Copy [`compose.yaml`](compose.yaml) to an empty folder.
2. In that folder make two files, each holding just the one value, readable by you only:
   `secrets/birdfy_password.txt` and `secrets/page_password.txt` (`chmod 600`).
3. In `compose.yaml` replace `you@example.com` with the Birdfy account email.
4. Run `docker compose up -d`.
5. Open `http://127.0.0.1:8099` and sign in with the page password. To reach it from other
   devices, put your own HTTPS reverse proxy in front (see [Access modes](#access-modes)).

The data lives in the `birdfy-data` volume. Check the settings any time with
`docker compose exec birdfy-collector birdfy-collector check-config`.

### 3. Linux with uv and systemd

You need [uv](https://docs.astral.sh/uv/) and a Linux machine with systemd.

1. Install a release: `uv tool install git+https://github.com/reidcardwell/birdfy-collector@v0.2.0`.
   The program is then `~/.local/bin/birdfy-collector`.
2. Make a folder, for example `~/birdfy/`, and a file `~/birdfy/birdfy-collector.env` (`chmod 600`):

   ```
   BIRDFY_COLLECTOR_BIRDFY_EMAIL=you@example.com
   BIRDFY_COLLECTOR_BIRDFY_PASSWORD=your-birdfy-password
   BIRDFY_COLLECTOR_PAGE_ACCESS=password
   BIRDFY_COLLECTOR_PAGE_PASSWORD=choose-a-long-password
   BIRDFY_COLLECTOR_DATA_DIR=/home/you/birdfy/data
   ```

   Any secret can be given as a file instead: use `BIRDFY_COLLECTOR_BIRDFY_PASSWORD_FILE=/path`.
3. Check it: `set -a; . ~/birdfy/birdfy-collector.env; set +a; birdfy-collector check-config`.
4. Copy [`examples/birdfy-collector.service`](examples/birdfy-collector.service) to
   `~/.config/systemd/user/`, set `ExecStart` to the full path of the program followed by `serve`,
   then run:

   ```
   systemctl --user daemon-reload
   systemctl --user enable --now birdfy-collector
   loginctl enable-linger "$USER"
   ```
5. Open `http://127.0.0.1:8099` and sign in.

To upgrade a Linux install, run `uv tool install --force git+https://github.com/reidcardwell/birdfy-collector@<new tag>`
and restart the service.

## Access modes

`page_access` is required to run the page; the program refuses to start without it.

| Mode | For | How it checks |
|---|---|---|
| `ingress` | The Home Assistant App (set for you) | Accepts only Home Assistant's own proxy address. Home Assistant has already checked the login. |
| `password` | Docker and Linux | One password, a session cookie, and a limit of 10 wrong tries per 15 minutes. |
| `proxy-header` | Tailscale Serve, Authelia and similar | A header you name must carry the value you set. The program listens on `127.0.0.1` unless you say otherwise. |

**`proxy-header` is only as safe as your proxy.** The proxy must remove that header from every
incoming request and set it only after it has checked who is asking. If it passes through a
header sent by a visitor, anyone can walk in. Also, the program must not be reachable except
through the proxy. Worked examples: [Tailscale Serve](examples/proxy-tailscale-serve.md) and
[Caddy with Authelia](examples/proxy-caddy-authelia.md).

Any write (Keep, a correction, a switch) also has to come from the page's own address, set by
`page_origin`, or from the page's token in `ingress` mode.

## Backup and restore

What is in the data folder, and what a backup contains:

| Path | Contents | In backups |
|---|---|---|
| `birdfy.db` | Live database | Yes, but it may be caught mid-write |
| `birdfy-snapshot.db` | A consistent copy, written every night | Yes. **Restore from this one.** |
| `photos/kept/` | Photos you marked Keep | Yes |
| `photos/unkept/` | Every other photo | **No** |
| `thumbs/` | Thumbnails, rebuilt as needed | **No** |
| `session.json` | The saved Birdfy session | Yes |

**Unmarked photos are not in backups.** The App excludes them from Home Assistant backups, and in
Docker and Linux installs a `CACHEDIR.TAG` file asks backup tools that honour it to skip them.
Mark a photo **Keep** if you want it to survive a restore.

To restore:

1. Stop the collector.
2. Put your backed-up data folder in place.
3. Delete `birdfy.db`, `birdfy.db-wal` and `birdfy.db-shm` if present.
4. Copy `birdfy-snapshot.db` to `birdfy.db`.
5. Start the collector.

## Upgrades

The database carries a version number. After an upgrade the collector takes a snapshot, then
changes the database in place. If that fails, the old database stays in use and the error is
shown. Upgrade the App from Home Assistant, Docker with `docker compose pull && docker compose up -d`,
and Linux as shown above. Read [`CHANGELOG.md`](CHANGELOG.md) first.

## Commands

Run any of these as `birdfy-collector <command>` (in Docker: `docker compose exec birdfy-collector birdfy-collector <command>`).

| Command | What it does |
|---|---|
| `serve` | Runs the collector, the page and MQTT until stopped. This is the normal command. |
| `collect` | Collects new visits and photos once. |
| `check-config` | Checks the settings and says how to fix each problem. |
| `maintain [--force]` | Finishes interrupted moves, deletes expired photos and writes the snapshot. `--force` applies [the safety stop](#the-safety-stop). |
| `import <folder> [--feeder NAME]` | Loads a saved copy of events and photos (see below). |
| `ai-test` | Sends a bundled sample drawing to the AI provider and checks the answer. |
| `diagnostics` | Prints a redacted report for bug reports. |

### `import`

`import <folder>` reads a folder holding `events.jsonl` (raw Birdfy events, one per line) and
`photos/<alarm id>/<file name>`. It stores them through the same code as a normal collection,
so a visit that has since left Birdfy's cloud is still kept. Importing the same folder twice
changes nothing. If you have more than one feeder, name the one the events belong to with
`--feeder` (its name or public id).

### `diagnostics`

`birdfy-collector diagnostics` prints a report meant to be pasted into a public issue. It holds
versions, the install type, your settings (private ones, such as the email, addresses and
header names, appear only as `set` or `not set`), the database state, counts of visits and
photos by state, and the result of the recent runs. Error texts have names, paths and links
removed. It holds no photos, species, visit times, serial numbers or secrets. Read it before
you post it anyway.

## Settings

Every setting can be given as an environment variable. Secrets can also be given as a path to a file by adding `_FILE` to the name, for example `BIRDFY_COLLECTOR_BIRDFY_PASSWORD_FILE`. An optional TOML file named by `BIRDFY_COLLECTOR_CONFIG_FILE` can hold the same settings by key. The environment wins over the file. `check-config` names the setting at fault for each mistake. The App takes only the settings marked yes under "On the App form"; the rest are set for you.

| Setting | Environment variable | Default | On the App form | Meaning |
|---|---|---|---|---|
| `birdfy_email` | `BIRDFY_COLLECTOR_BIRDFY_EMAIL` | — | yes | Email of the Birdfy account the collector signs in with. Required. |
| `birdfy_password` | `BIRDFY_COLLECTOR_BIRDFY_PASSWORD` | — | yes | Password of that account. Required. Secret. |
| `collection_interval` | `BIRDFY_COLLECTOR_COLLECTION_INTERVAL` | `60` | yes | Minutes between collections. At least 15. |
| `keep_unmarked_days` | `BIRDFY_COLLECTOR_KEEP_UNMARKED_DAYS` | `90` | yes | Days an unmarked photo is kept after its visit. `0` keeps them forever. |
| `min_free_gb` | `BIRDFY_COLLECTOR_MIN_FREE_GB` | `5` | yes | Photos stop being saved when free disk space falls below this many GB. `0` turns the check off. |
| `time_zone` | `BIRDFY_COLLECTOR_TIME_ZONE` | — | yes | IANA time zone name, such as `Europe/London`, used to group visits by day and hour. When unset: `TZ`, then the system zone, then UTC. |
| `mqtt_host` | `BIRDFY_COLLECTOR_MQTT_HOST` | — | yes | MQTT broker host. Empty turns MQTT off. In the App, the broker Home Assistant offers is used when this is empty. |
| `mqtt_port` | `BIRDFY_COLLECTOR_MQTT_PORT` | `1883` | yes | MQTT broker port. |
| `mqtt_username` | `BIRDFY_COLLECTOR_MQTT_USERNAME` | — | yes | MQTT user name, if the broker needs one. |
| `mqtt_password` | `BIRDFY_COLLECTOR_MQTT_PASSWORD` | — | yes | MQTT password, if the broker needs one. Secret. |
| `mqtt_tls` | `BIRDFY_COLLECTOR_MQTT_TLS` | `false` | yes | Use TLS for the MQTT connection. |
| `page_access` | `BIRDFY_COLLECTOR_PAGE_ACCESS` | — | no | How the photo page checks who is asking: `ingress`, `password` or `proxy-header`. Required to run `serve`; the App always uses `ingress`. |
| `page_password` | `BIRDFY_COLLECTOR_PAGE_PASSWORD` | — | no | The page password. Required when `page_access` is `password`. Secret. |
| `proxy_header_name` | `BIRDFY_COLLECTOR_PROXY_HEADER_NAME` | — | no | Name of the header your proxy sets. Required for `proxy-header`. |
| `proxy_header_value` | `BIRDFY_COLLECTOR_PROXY_HEADER_VALUE` | — | no | The value that header must carry. Required for `proxy-header`. Secret. |
| `page_origin` | `BIRDFY_COLLECTOR_PAGE_ORIGIN` | — | no | Public address of the page, such as `https://birdfy.example.com`. Required for `proxy-header`; writes are accepted only from this origin. |
| `listen_address` | `BIRDFY_COLLECTOR_LISTEN_ADDRESS` | — | no | Address the page listens on. When unset: `127.0.0.1` for `proxy-header`, otherwise `0.0.0.0`. |
| `listen_port` | `BIRDFY_COLLECTOR_LISTEN_PORT` | `8099` | no | Port the page listens on. |
| `data_dir` | `BIRDFY_COLLECTOR_DATA_DIR` | `/data` | no | Folder for the database and photos. The App and the container use `/data`. |
| `ai_provider` | `BIRDFY_COLLECTOR_AI_PROVIDER` | `none` | yes | `none`, `openai-compatible`, `anthropic` or `claude-cli`. `claude-cli` is not offered on the App form. |
| `ai_url` | `BIRDFY_COLLECTOR_AI_URL` | — | yes | Address of an OpenAI-compatible service. Used by `openai-compatible` only. |
| `ai_model` | `BIRDFY_COLLECTOR_AI_MODEL` | — | yes | Model name. Required for `openai-compatible`; `claude-opus-5-5` when unset for `anthropic` and `claude-cli`. |
| `ai_key` | `BIRDFY_COLLECTOR_AI_KEY` | — | yes | API key for the AI service. Secret. |
| `ai_daily_limit` | `BIRDFY_COLLECTOR_AI_DAILY_LIMIT` | `25` | yes | Most automatic AI calls per day. `0` stops them. |
| `log_level` | `BIRDFY_COLLECTOR_LOG_LEVEL` | `info` | yes | `debug`, `info`, `warning` or `error`. |

## Home Assistant examples

The collector is optional to a Birdfy dashboard. Each example lists its own settings at the top.

| File | For |
|---|---|
| [`examples/dashboard.yaml`](examples/dashboard.yaml) | A view built on the collector alone. |
| [`examples/dashboard-with-birdfy-connect.yaml`](examples/dashboard-with-birdfy-connect.yaml) | A view built on the [birdfy_connect](https://github.com/adkulik/ha-birdfy) integration. The collector's cards appear only when it is installed and online. |
| [`examples/keep-visit-script.yaml`](examples/keep-visit-script.yaml) | Keep one visit by its id. |
| [`examples/keep-shown-visit-script.yaml`](examples/keep-shown-visit-script.yaml) | Keep the visit the second dashboard is showing. |
| [`examples/history-charts-apexcharts.yaml`](examples/history-charts-apexcharts.yaml) | Two optional history charts. Needs the custom card [apexcharts-card](https://github.com/RomRider/apexcharts-card). |
| [`blueprints/.../collector_stopped.yaml`](blueprints/automation/birdfy_collector/collector_stopped.yaml) | Notify when the collector has stopped. |

## What is sent where

| To | What it receives | When |
|---|---|---|
| **Birdfy's cloud** | Your account email and password (the password in the form Birdfy's API expects, an MD5 hash), then the saved session. Requests for events, photo links, photos and the feeder's status. | Always. This is the point of the program. |
| **Your MQTT broker** | Visit totals and species counts, the last collection time, the last error text (with serial numbers and links removed), the result of the last Keep, and battery, charging, signal and connection when the account can read them. Topics use a short public id, never the feeder's serial. | Only when `mqtt_host` is set, or the App finds Home Assistant's broker. |
| **The AI provider you chose** | Up to 4 photos of one visit, scaled to 1600 px, and a fixed prompt asking for species, sex and confidence. | Only when `ai_provider` is set **and** you turn on *AI help* or *Automatic checks* on the page. |

**AI is off by default.** With no provider, or with the page switches off, there is no AI button,
no check runs and no photo leaves your machine. The two switches start off and take effect at
once. They are not exposed to Home Assistant or MQTT, so nobody else can turn on a paid service.

Providers: `openai-compatible` (OpenAI, OpenRouter, Ollama, LM Studio and the like; set
`ai_url` and `ai_model`), `anthropic` (your API key) and `claude-cli` (a Claude Code login on
the same machine; not available in the App or the container). Run `birdfy-collector ai-test`
to check the connection and the answer format. It does not measure accuracy. **Small local
models may do poorly** at telling similar species apart; read each suggestion before you
accept it. Only through `claude-cli` has the AI been tried on real visits; the other providers
are untested.

## Limits and safety

- **15-minute limit.** The collector reads from Birdfy and never collects within 15 minutes of
  the last collection, so `collection_interval` cannot go below 15. A Keep press inside that
  window is stored, answered at once, and applied by the next collection.
- **Retries.** A photo that fails to download is tried again up to 10 times, spread over about
  3 days. After that it is marked unavailable. A run counts as successful only if every needed
  page was read and no photo has been failing for more than 24 hours. A single event
  that cannot be read does not count as a failure: it is saved as received, and the page
  shows a warning. If several of the newest events cannot be read, that is a failure, because
  Birdfy has probably changed its format.
- <a id="the-safety-stop"></a>**The 25% safety stop.** If more than 25% of your unmarked photos
  would expire in one run, nothing is deleted and an error is shown. That catches a wrong clock
  or a mistyped `keep_unmarked_days`. First check the clock, the time zone and that setting. If
  the expiry is real, clear the stop: on the page, open the settings panel and press
  **Delete expired photos now** (it asks you to confirm), or run
  `birdfy-collector maintain --force`. Both delete only expired, unmarked photos.
- **Free space.** When free disk space falls below `min_free_gb`, photos stop being saved and
  an error is shown. Visits are still recorded. Free some space or lower `keep_unmarked_days`
  to let expiry do it. Set `min_free_gb` to `0` to turn the check off.
- **One collector per MQTT broker.** Every collector signs in to the broker under the same
  client name and publishes to the same topics. Two on one broker keep disconnecting each
  other, and the Home Assistant sensors flip between them. If you try a second install next
  to a working one, point its `mqtt_host` somewhere else or stop the first.

## Credit

The request signing and event parsing come from
[adkulik/ha-birdfy](https://github.com/adkulik/ha-birdfy) (MIT). Thank you. Licence: MIT, see
[`LICENSE`](LICENSE) and [`THIRD_PARTY.md`](THIRD_PARTY.md).
