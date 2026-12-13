# Birdfy Collector

Saves every visit and photo from a Birdfy feeder to storage you control, and shows them on
a photo page you can open from your phone or computer. It can also report to Home Assistant
over MQTT, and optionally ask an AI service to suggest the species in a photo.

- Collects visits and photos on a schedule and keeps them after Birdfy's cloud forgets them.
- Photos you mark **Keep** are never deleted. Unmarked photos expire after a number of days you choose.
- A photo page with filters, species corrections and a full-size view.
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

1. Install a release: `uv tool install git+https://github.com/reidcardwell/birdfy-collector@v0.1.0`.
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

## Credit

The request signing and event parsing come from
[adkulik/ha-birdfy](https://github.com/adkulik/ha-birdfy) (MIT). Thank you. Licence: MIT, see
[`LICENSE`](LICENSE) and [`THIRD_PARTY.md`](THIRD_PARTY.md).
