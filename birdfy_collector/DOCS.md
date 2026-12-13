# Birdfy Collector

Saves every visit and photo from a Birdfy feeder to storage you control. This page lists the App's settings. For backups, access modes and everything else, see the [README](https://github.com/reidcardwell/birdfy-collector#readme).

Unofficial. Not affiliated with Birdfy or Netvue. A separate Birdfy account the feeder is shared with is safer, but it cannot read battery data; the owner's account can. Every login sends that account an email. The saved session is reused, so this is rare.

Unmarked photos are not in Home Assistant backups. Mark a photo **Keep** to protect it.

## Settings

Set these on the App's **Configuration** tab.

### `birdfy_email`

Email of the Birdfy account the collector signs in with. Required.

### `birdfy_password`

Password of that account. Required. Secret.

### `collection_interval`

Minutes between collections. At least 15.

### `keep_unmarked_days`

Days an unmarked photo is kept after its visit. `0` keeps them forever.

### `min_free_gb`

Photos stop being saved when free disk space falls below this many GB. `0` turns the check off.

### `time_zone`

IANA time zone name, such as `Europe/London`, used to group visits by day and hour. When unset: `TZ`, then the system zone, then UTC.

### `mqtt_host`

MQTT broker host. Empty turns MQTT off. In the App, the broker Home Assistant offers is used when this is empty.

### `mqtt_port`

MQTT broker port.

### `mqtt_username`

MQTT user name, if the broker needs one.

### `mqtt_password`

MQTT password, if the broker needs one. Secret.

### `mqtt_tls`

Use TLS for the MQTT connection.

### `ai_provider`

`none`, `openai-compatible`, `anthropic` or `claude-cli`. `claude-cli` is not offered on the App form.

### `ai_url`

Address of an OpenAI-compatible service. Used by `openai-compatible` only.

### `ai_model`

Model name. Required for `openai-compatible`; `claude-opus-5-5` when unset for `anthropic` and `claude-cli`.

### `ai_key`

API key for the AI service. Secret.

### `ai_daily_limit`

Most automatic AI calls per day. `0` stops them.

### `log_level`

`debug`, `info`, `warning` or `error`.
