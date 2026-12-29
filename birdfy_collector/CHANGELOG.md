# Changelog

## Unreleased

- The bird icon sits next to the title at the top of every page.
- Fix: when Birdfy refuses a session straight after a login, the collector logs in again at the next hourly collection, and only then every 6 hours. Before, each weekly session expiry meant 6 hours without collections.

## 0.3.0

- The photo page has a Male/Female filter. A species whose sexes are not told apart shows all its visits, marked as such.
- A species page, linked from the top of the photo page: visits, males, females, first and last visit by species, for today, the last 7 days, the last 30 days or all time. A species name opens its photos for that period.
- The page has an icon for browser tabs and phone home screens.

## 0.2.0

- README: only one collector can use an MQTT broker.
- The history sensor has a new attribute, `hours_typical`: visits per day in each hour of the day, averaged over the last 30 whole days.
- The single photo view has a Keep button.
- Fix: when Birdfy refuses a session straight after a login, the collector logs in again every 6 hours until one works. Before, it stayed locked out until a restart.

## 0.1.0

First release.

- Collects every visit and photo from a Birdfy feeder on a schedule, never more often than every 15 minutes.
- A photo page with Keep, species corrections, filters and a battery chart.
- Photos you mark Keep are never deleted. Unmarked photos expire after `keep_unmarked_days`, with a 25% safety stop.
- A nightly snapshot of the database, `birdfy-snapshot.db`.
- Home Assistant over MQTT: sensors, a Keep button, an example dashboard, an example script and a blueprint for "the collector has stopped".
- Optional AI species suggestions, off by default.
- A second example dashboard, for people who use the birdfy_connect integration: the collector's cards appear only when it is installed and online.
- An example script that keeps the visit that dashboard is showing.
- Two optional history charts for people who have apexcharts-card.
- Three installs: Home Assistant App, Docker Compose, and Linux with uv and systemd.
- Commands: `serve`, `collect`, `check-config`, `maintain`, `import`, `ai-test` and `diagnostics`.

**Public contract.** From this release, these are promised not to change without a note here and, where possible, a way to carry on:

- setting names and their environment variable names,
- MQTT topics,
- Home Assistant entity ids,
- the database schema.

Anything else may change in any release.

Tested only on Birdfy product code Q14 in region us-east-1.
