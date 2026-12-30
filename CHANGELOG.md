# Changelog

All notable changes to the push site are recorded here. Versions follow
[Semantic Versioning](https://semver.org/); a release is a `vX.Y.Z` tag, and
its notes are copied from the matching section below.

## [Unreleased]

To have the monitor watch Diamond's beam, upgrade this site first, then the monitor, then turn it on there: 2.3.0 and older refuse a status with a fourth beam. Before rolling the site back to one of those, turn it off again. There is no config or database change.

- Diamond Light Source's stored beam, if the monitor watches it, is shown in the Status section, which also says if the monitor has lost that data ("Monitor problems" doesn't cover it). Its notifications are opt-in: each device can choose the "Diamond beam" topic, which appears once the monitor has sent its first one (close and reopen the app to see it).
- The monitor's status may have up to 4 beams, rather than 3, and give each one's `unit`, "µA" or "mA" (µA if left out), which the Status section shows. TS1, TS2 and Muons are shown as before.
- A beam in the monitor's status may have a `mode`, the mode its machine is in (text of up to 16 characters, or null), which the Status section shows. The monitor sends Diamond's, e.g. "User".
- The README gives the upgrade steps as commands to paste, under "Upgrading" rather than in "Releases".
- For development: the fixed topics, with their labels and kinds, are one table in `prefs.py`, and a failed push is handled in one place. The tests of the page's script fail on CI, rather than being skipped, if `node` is missing.
- From the monitor's next release, the daily summary arrives as one notification rather than one per beam. If the monitor watches Diamond, it starts with a colour for each facility, e.g. "🟢 ISIS  ⚪ Diamond", and its colour in the feed goes by ISIS's beams alone. Nothing changes in the site for it.

## [2.3.0] - 2026-12-29

For monitor 2.1.0 and later; the new commands need monitor 2.2.0 or later. No config or database change from 2.2.0: upgrade with the steps in the README's "Releases" section, all of them. From an older version, read the notes of the releases in between first.

- `isis status [--json]` and `isis reconnect` (`deploy/isis`, from a phone) run the beam monitor's `isis-monitor status` and `isis-monitor reconnect` on the server. They need its `isis-monitor` command installed on the server. `isis status` reads best on a phone with monitor 2.3.0, which has a narrow layout.
- To get them, copy the script to the phone again once the server has this release: see step 2 of "From a phone" in the README.

## [2.2.0] - 2026-12-28

For monitor 2.1.0 and later. No config change: upgrade with the steps in the README's "Releases" section, all of them (check out the tag, both `pip install` steps, the `chmod`, `deploy/isis-push`, then restart the site). Then close and reopen the app on each device to see the new settings.

The first time this version opens the database, it adds a table and switches the new "Monitor problems" topic on for every device. 2.1.0 still works on that database, but a device that joins or saves its settings under 2.1.0 after a rollback should check both of the new settings below once you've upgraded again.

- The site sends a notification when the monitor has gone quiet for 5 minutes, or has had no beam data for 5 minutes (a connection that keeps dropping counts), and one when it has been working again for a minute. Every device gets them, in quiet hours too: each can switch off the topic, "Monitor problems", or only "Monitor alerts during quiet hours". The feed keeps them under a "Monitor" tab. See "When the monitor goes quiet" in the README. The whole server going down still goes unreported.
- A phone that was offline gets only the latest notification for each beam, and for the monitor, rather than each one it missed (a Web Push `Topic` header).
- `deploy/isis` runs the admin commands from a phone over SSH (e.g. Termux or iSH), and `isis invite` asks for the label, so an apostrophe needs no quoting. It's optional and changes nothing on the server: see "From a phone" in the README, which also covers a lost phone.
- `/ingest` refuses the topic `Monitor`, which is now the site's own.
- A push to an endpoint whose host name can't be encoded is logged as a failure in one line, without the endpoint, and an endpoint with an empty port is refused.

## [2.1.0] - 2026-12-28

For monitor 2.1.0 and later. No config change, but the install step changes, for this and every later upgrade: check out the tag, run both `pip install` steps in the README's Setup and its `chmod`, install `deploy/isis-push` again as in step 4 (the old one refuses the new commands; if you edited its paths, edit them again), then restart the site.

Needs SQLite 3.35 or later, for joining with an invite and cancelling one: `python3 -c 'import sqlite3; print(sqlite3.sqlite_version)'` shows yours.

- The site installs from a lock file, `requirements.txt`, with exact versions and hashes (setuptools included), so pip, which runs as root, refuses a package that isn't the one that was tested. `requirements-dev.txt` adds the development tools, and `pyproject.toml` still sets the version ranges.
- The database gains a column the first time this version opens it. 2.0.2 still works on it, so rolling back needs nothing special.
- New admin commands: `invites` lists the links that can still be used, `cancel` cancels one (devices that already joined with it stay signed in), and `test` sends a device a test notification.
- `devices` shows whether each device has notifications on and how many topics. Devices that share an invite are numbered ("Group A #2"). A link partly used before the upgrade counts from the upgrade on: the next device to join is #1, or has no number if it takes the last use.
- `revoke` prints the device's label, and with `--label` refuses if that isn't the one given, since a new device can be given a revoked one's id.
- `invite --link-only` prints only the link. An invite's label must now be one line of at most 100 characters, without bidirectional control characters (which can disguise it), and loses any surrounding spaces.
- An admin command that finds the database locked, or is given an impossible device id, says so without a traceback.
- The log shows each device that joins, with its id and label, and how many invites were refused, at most once a minute and when the site stops.
- The Status section says when the monitor has lost its beam and instrument data or can't read the MCR news.
- The page footer shows the versions only once signed in, and takes the monitor's from its status rather than its newest notification.
- `/ingest` takes an optional `urgency`, `high` or `normal`, for the push. Without it, the site works it out as before.
- For development: CI also tests the locked versions, the release workflow installs them and runs the linter before the tests, Dependabot proposes updates to the Python packages and GitHub Actions weekly (one pull request each), and the tests pass when run as root.

## [2.0.2] - 2026-10-16

For monitor 2.1.0 and later. No config change: install the tag and restart the site.

- A status the database can't save (e.g. while it's locked) is still taken: it's warned of once, kept in memory and saved a minute later, rather than retried on every status. A busy database blocked the site for a second each time and got a 503, any other error a 500. If it's still unsaved at shutdown, that's warned of.
- The Status section only rebuilds the rows that changed at each refresh, so a text selection elsewhere survives it, and screen readers don't re-announce it.
- The README says to set Cloudflare's Browser Cache TTL to "Respect Existing Headers", that the Status page is up to about 10s behind, and suggests a rate limit of 50 requests per 10 seconds per IP.

## [2.0.1] - 2026-10-16

For monitor 2.1.0. No config change: install the tag and restart the site.

- Tapping a notification opens the site in a new page when the browser won't bring an open one to the front, rather than showing nothing. On Firefox for Android a tap still only opens Firefox when Firefox wasn't already running, which is a Firefox bug ([1762032](https://bugzilla.mozilla.org/show_bug.cgi?id=1762032)).
- The page asks for its script and styles under a hash of their contents (`app.js?v=<hash>`) rather than the release number, so phones get any change to them straight away, including one deployed between releases.
- On the Status page, tap a run title that's cut short to show it in full, and tap it again to shorten it. It stays open as the status refreshes.

## [2.0.0] - 2026-10-16

For monitor 2.1.0, which must be deployed with it: the site moves out of the monitor's checkout to its own install (see the README's Setup). The database and VAPID key carry over, so phones stay subscribed.

- The Status section is read every 5 seconds instead of 30, for the monitor's status within 5 seconds of any change (monitor 2.1.0). The site keeps the latest status in memory and saves it to the database at most once a minute (and on shutdown) rather than on every one. Raise any Cloudflare rate limit on `/api/*` to allow for it (see the README).
- **Breaking (deployment):** the site is installed on its own, not as the monitor's submodule: code in a root-owned `/opt/isis-push-site`, config and secret in `/etc/isis-push-site`, database and VAPID key in `/var/lib/isis-push-site` (`StateDirectory=`), the ingest socket in `/run/isis-push-site` for the `isis-ingest` group, and the secret as a systemd credential, so no ACLs. `deploy/isis-push-site.service`, `deploy/isis-push` (which now also runs `vapid`) and the README's setup follow this layout; `deploy/Caddyfile` proxies to the Docker bridge's gateway when Caddy runs in a container.
- **Breaking:** the monitor posts to `/ingest` and `/ingest/status` over a Unix socket, `[SERVER] ingest_socket` (default `ingest.sock` beside the config), which the site makes read-writable by its group. On the public listener they no longer exist (404), so the loopback-peer and proxy-header checks are gone, and the public listener can bind wherever the reverse proxy needs, e.g. a Docker bridge address. Needs monitor 2.1.0 or later (`[PUSH] url = unix:<socket>`).
- `[SECRETS] ingest_secret_file` is optional: unset, the site reads systemd's `ingest-secret` credential (`LoadCredential=`). Only `serve` reads the secret, so the admin commands no longer need access to it.

## [1.2.0] - 2026-10-15

For monitor 2.0.0. No config change, and nothing to do on the host: the site still runs as `python -m push_site serve` from its directory.

- The dependencies are only in `pyproject.toml`: install with `pip install -e .` (`pip install -e '.[dev]'` for the tests); `requirements.txt` and `requirements-dev.txt` are gone.
- A request that finds the database locked for longer than its 1s busy timeout (e.g. by an `isis-push` admin command) gets HTTP 503 with `Retry-After: 2`, rather than a 500 with a traceback, and the site logs one warning line. Any other database error is still a 500.

## [1.1.4] - 2026-10-15

For monitor 1.3.0rc3. No config change.

- MCR news, and a beam coming back on after being off, are pushed with high urgency as well as warnings and a beam going off, so a phone that's been idle (e.g. in Android's Doze) shows them straight away rather than at its next wake-up.

## [1.1.3] - 2026-10-14

For monitor 1.3.0rc3. No config change.

- Tags ending in `aN`, `bN` or `rcN` are published as GitHub pre-releases, so they don't become "Latest".
- Status: while an instrument's IOC is down, its progress bar is indeterminate rather than empty and its run state reads "unknown"; while the monitor is offline (or the status can't be read), the beams, instruments and news are greyed out, not just the footer.
- Ingest accepts and ignores `flavour`, which the monitor no longer sends, rather than keeping it.
- A status rejected again for the same reason is logged at debug after the first warning.
- Correction to 1.1.0's notes: the monitor's status publisher shipped in monitor 1.3.0rc2, not 1.4.0.

## [1.1.2] - 2026-10-13

- The page asks for its script and styles under a new URL each release (`app.js?v=1.1.2`), so a phone gets them straight away even where a cache in front of the site, such as Cloudflare's Browser Cache TTL, overrides their `no-cache` and keeps the last release's for hours.

## [1.1.1] - 2026-10-13

- The Status section says when the status was last updated ("Updated at 14:32:05", in the device's time) instead of how many seconds ago, which said little between the monitor's once-a-minute updates.

## [1.1.0] - 2026-10-13

Adds a Status page, fed by monitor 1.4.0 or later (an older monitor sends no status, and the page says so). Upgrading: if your reverse proxy refuses `/ingest` by exact path, make it refuse `/ingest/*` too (the example Caddyfile already does).

- The monitor can post its status (beams with their last 24h, each instrument's run, MCR news, health) to `/ingest/status`, signed like notifications; the site keeps the newest and serves it to signed-in devices at `/api/status`, marked stale if the monitor stops sending. A reverse proxy should refuse `/ingest/*` as well as `/ingest`.
- A Status section at the top of the page shows the monitor's latest status: each beam's current, power and last 24h, each instrument's run with its progress to its target (≈ for an auto target), the MCR news, and when it was updated, or that the monitor is offline. It's read every 30 seconds while the page is open.
- The feed's tabs are built from the topics the site knows (`/api/topics` now gives each topic's `id`, `label` and whether it's an instrument's, including any this device chose that aren't offered any more), instead of being written out in the page and its CSS. Feed items no longer show a flavour line, which the monitor stopped sending.

## [1.0.3] - 2026-10-13

Upgrading: in `push_site.ini`, replace any `[STORAGE] feed_max_items` with `feed_items_per_kind`, and remove `feed_max_days = 7` if it's set, so the new 30-day default applies.

- The feed keeps the newest `feed_items_per_kind` (default 75) notifications of each kind (beam, MCR news, daily summary and experiment) instead of the newest 200 overall, so a burst of beam cards no longer pushes the rest out. This replaces `[STORAGE] feed_max_items`, which is now ignored, and `feed_max_days` defaults to 30 instead of 7. The page shows everything kept, so the 1.0.2 entry's "whole stored feed" is now true. The existing feed is pruned to the new rule on the first notification after upgrading.
- Turning notifications on fetches the site's push key first if the page couldn't load it earlier, instead of subscribing without one.
- When the browser replaces a push subscription, the service worker registers the browser's new one rather than making another, and fails visibly if the site refuses it.
- An empty feed says so once.
- `deploy/isis-push` wraps the admin commands (`isis-push invite|devices|revoke`) so they run as the site's user from any directory, and `deploy/isis-push.sudoers` optionally lets a group run them without full `sudo`.
- When every device's push is refused with the same HTTP 400, 401 or 403 (or 80% of them, from 5 devices), the site logs one error pointing at its VAPID key or clock and doesn't count it against the devices, so a site fault no longer removes every subscription. Until a push succeeds again, that refusal isn't counted against any device, even in a push that went to only one. A site with one device can't tell the two apart and still drops it after 20 refusals in a row. HTTP 413 is never counted against a device.
- A device's refused push only removes that device's subscription, not one another device has since claimed with the same endpoint.

## [1.0.2] - 2026-10-10

- The recent-notifications feed has tabs (All, TS1, TS2, Muons, MCR, Summary and Experiments) to read the history of one kind of notification, and shows the whole stored feed rather than the newest 50.

## [1.0.1] - 2026-10-09

- The page footer also shows the monitor's version, from the newest notification's optional `monitor_version` field.

## [1.0.0] - 2026-10-09

First versioned release.

- Signed `/ingest` endpoint (payload version 1) for the monitor's `[PUSH]` webhook.
- Invite-only devices, per-device topics and quiet hours, and a recent-notifications feed.
- Web Push delivery through the browsers' push services, with a VAPID key created on first install.
- The site's version is shown in the page footer and by `python -m push_site --version`.
