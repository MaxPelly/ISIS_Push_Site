>  **Note:** This branch includes AI-assisted code generation. Treat it with appropriate caution.

# ISIS Push Site

Mobile push notifications for the ISIS Beam Monitor, as a small installable web app (PWA).

The monitor daemon POSTs each notification to this site as HMAC-signed JSON. The site keeps a short feed of them and sends Web Push messages to each device that wants that notification's topic. People join with an invite link, choose topics (TS1, TS2, Muons, Diamond, MCR news, the daily summary, monitor problems, individual instruments) and optional quiet hours, and can read recent notifications in the app. The feed keeps the newest 75 of each kind (beam, MCR news, daily summary, monitor and experiment notifications) for up to 30 days, set by `[STORAGE] feed_items_per_kind` and `feed_max_days`. The monitor also posts its status within a few seconds of any change, which the app's Status section shows (see [The Status section](#the-status-section)). If that stops, or says the monitor has lost its beam data, the site itself sends a notification (see [When the monitor goes quiet](#when-the-monitor-goes-quiet)).

It's a separate project, the monitor's optional companion, installed on its own. It never imports the monitor's code, and the signed JSON payloads (described below) are the only contract between them.

## How it fits together

```
monitor daemon ──signed POST──► /run/isis-push-site/ingest.sock ─┐
                                                                 ├─ push_site (aiohttp + SQLite)
phones ──HTTPS──► Caddy (TLS) ──► 127.0.0.1:8765 ────────────────┘        │
                                                                          └─► Web Push (Apple / Google / Mozilla) ──► phones
```

### Security model

- **Ingest:**
  - `/ingest` and `/ingest/status` are only for the monitor daemon on the same host, and only exist on the site's Unix socket (`[SERVER] ingest_socket`), which only the site's group, `isis-ingest`, can reach. On the public listener they're 404, and the reverse proxy refuses them too.
  - They then need a valid `X-Signature` (HMAC-SHA256 of `<X-Timestamp>.<body>` under the shared secret) and a timestamp within 60 seconds. A repeated notification id is dropped while it's still in the feed.
- **Accounts:**
  - There are none. An admin creates invite links on the server, and redeeming one gives that browser a random device token in a `__Host-` cookie (`Secure`, `HttpOnly`, `SameSite=Strict`). A device that goes unused for a year is signed out.
  - Only SHA-256 hashes of tokens are stored, and devices can be listed and revoked from the command line.
  - The invite token sits in the link's `#fragment`, so it never reaches server or proxy logs.
- **API:**
  - Every change (any `/api/` request but `GET` or `HEAD`) must be JSON with an `Origin` header equal to `public_origin`.
  - Push subscriptions are only accepted for the browsers' push services (FCM, Apple, Mozilla, Windows), with keys that are checked to be valid. This means the site can't be used to send requests to arbitrary servers.
- **Pages:**
  - The pages have a strict Content Security Policy (no inline script or style) and set all text with `textContent`.
  - `nosniff`, `Referrer-Policy: same-origin`, `frame-ancestors 'none'` and a `Permissions-Policy` turning off the camera, microphone and location are set on every response.
- **Server:**
  - The server speaks plain HTTP and must sit behind a reverse proxy that terminates HTTPS: `public_origin` must be `https://`, and the device cookie is `Secure`.
  - It binds to localhost (or to the address a containerised proxy reaches the host on) and runs as its own user, `isis-push`, in a systemd sandbox that can't see `/home` and can only write to its state and runtime directories. Its code and config are root's, so it can't change them.
  - The shared secret is root's (0600) and reaches the site only as a systemd credential. The VAPID key and database are the site's own, owner-only.

## Setup

The site runs as its own user, `isis-push`, so a compromise can't act as the monitor's user. Its code is a root-owned checkout in `/opt/isis-push-site`, its config and the shared secret are in `/etc/isis-push-site`, and its database and VAPID key are in `/var/lib/isis-push-site`, which systemd creates. The monitor reaches it through `/run/isis-push-site/ingest.sock`, as a member of the `isis-ingest` group. The site needs Python 3.12+ with SQLite 3.35+, and a public HTTPS name, e.g. `push.example.org`, pointing at the server. Run these as an account that can use `sudo`.

1. **Install the code** as root, so the site can't change it. `vX.Y.Z` is the newest [release](https://github.com/MaxPelly/ISIS_Push_Site/releases). To try the install without `sudo` first, see the end of this step.
   ```bash
   sudo apt install python3-venv   # on Debian/Ubuntu, if venv isn't available yet
   sudo git clone --branch vX.Y.Z https://github.com/MaxPelly/ISIS_Push_Site /opt/isis-push-site
   sudo python3 -m venv /opt/isis-push-site/.venv
   sudo /opt/isis-push-site/.venv/bin/pip install --require-hashes --only-binary :all: -r /opt/isis-push-site/requirements.txt
   sudo /opt/isis-push-site/.venv/bin/pip install --no-deps --no-build-isolation -e /opt/isis-push-site
   sudo chmod -R o+rX /opt/isis-push-site   # in case your umask reaches sudo: isis-push must read it
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin isis-push
   sudo groupadd --system isis-ingest   # the monitor's unit joins it (SupplementaryGroups=), so no user needs to
   ```
   `pip` runs as root here, so it installs in two steps:
   - The first installs the exact versions in `requirements.txt`. pip refuses any download whose hash isn't listed there, and any source package, whose build would run its code as root. See pip's [Secure installs](https://pip.pypa.io/en/stable/topics/secure-installs/) page, which also covers `--no-deps`.
   - The second adds the site itself and downloads nothing. `--no-build-isolation` makes it build with the setuptools the first step installed, rather than fetching one that isn't checked (in the trial below, run it without that option and with `-v` to see the download). That option is described on the [pip install](https://pip.pypa.io/en/stable/cli/pip_install/) page, not on Secure installs.

   To try both in a throwaway virtual environment, without `sudo`:
   ```bash
   cd "$(mktemp -d)"
   git clone --branch vX.Y.Z https://github.com/MaxPelly/ISIS_Push_Site .
   python3 -m venv .venv
   .venv/bin/pip install --require-hashes --only-binary :all: -r requirements.txt
   .venv/bin/pip install --no-deps --no-build-isolation -e .
   .venv/bin/python -m push_site --version
   ```

2. **Create the shared secret**, root's alone: systemd hands each service its own copy as a credential (`LoadCredential=`). The monitor's unit loads the same file. Surrounding whitespace is ignored.
   ```bash
   sudo install -d -m 755 /etc/isis-push-site
   sudo sh -c 'umask 077; openssl rand -hex 32 > /etc/isis-push-site/ingest.secret'
   ```

3. **Configure the site:** copy the example, then set `public_origin` (e.g. `https://push.example.org`) and `vapid_subject` (a `mailto:` address push services can use to reach you), and the paths below. Leave `ingest_secret_file` unset: the site reads the credential.
   ```bash
   sudo install -m 644 /opt/isis-push-site/push_site.ini.example /etc/isis-push-site/push_site.ini
   sudoedit /etc/isis-push-site/push_site.ini
   ```
   ```ini
   [SERVER]
   ingest_socket = /run/isis-push-site/ingest.sock
   [SECRETS]
   vapid_key_file = /var/lib/isis-push-site/vapid.pem
   [STORAGE]
   db_path = /var/lib/isis-push-site/push_site.db
   ```

4. **Run it:**
   - Install the admin wrapper and the unit, create the state directory (systemd keeps it from then on) and the VAPID key (once: replacing it makes every device subscribe again), and start the site:
     ```bash
     sudo install -m 755 /opt/isis-push-site/deploy/isis-push /usr/local/bin/isis-push
     sudo install -m 644 /opt/isis-push-site/deploy/isis-push-site.service /etc/systemd/system/
     sudo systemctl daemon-reload
     sudo install -d -m 700 -o isis-push -g isis-ingest /var/lib/isis-push-site
     isis-push vapid
     sudo systemctl enable --now isis-push-site
     ```
     Logs are in `journalctl -u isis-push-site`.
   - Set up Caddy with `deploy/Caddyfile`, using your host name. That file assumes Cloudflare's proxy is in front (see below). Without Cloudflare, delete its `tls` line and Caddy gets a certificate itself.
   - Any reverse proxy works if it terminates HTTPS, forwards to `127.0.0.1:8765`, and refuses `/ingest` and `/ingest/*` (which the public listener doesn't have anyway).
   - If Caddy runs in Docker, set `host` to the Docker bridge's gateway address (`docker network inspect bridge`, usually `172.17.0.1`) and proxy to that address and port. Keep port 8765 closed to other hosts in the server's (and any cloud provider's) firewall: the pages and API are plain HTTP there, without the proxy.

5. **Point the monitor at it** (monitor 2.1.0 or later): in its config, set `[PUSH] url = unix:/run/isis-push-site/ingest.sock`, give its unit `LoadCredential=push-secret:/etc/isis-push-site/ingest.secret` and `SupplementaryGroups=isis-ingest` (the monitor's `deploy/isis-beam-monitor.service` has both), then restart it.

### Upgrading

First read the notes of each [release](https://github.com/MaxPelly/ISIS_Push_Site/releases) since yours, as some have extra steps (the server's own `CHANGELOG.md` is still the old one). Run `sudo -v` on its own, so that a password prompt doesn't take the rest of what you paste (sudo(8)):

```bash
sudo -v
```

Then check out the new release, with its tag in place of `vX.Y.Z`, and repeat [Setup](#setup)'s two `pip install` steps (pip's pages are linked there), its `chmod` and the wrapper's install (git-fetch(1), git-checkout(1), chmod(1), install(1)):

```bash
sudo git -C /opt/isis-push-site fetch --tags
sudo git -C /opt/isis-push-site checkout vX.Y.Z
sudo /opt/isis-push-site/.venv/bin/pip install --require-hashes --only-binary :all: -r /opt/isis-push-site/requirements.txt
sudo /opt/isis-push-site/.venv/bin/pip install --no-deps --no-build-isolation -e /opt/isis-push-site
sudo chmod -R o+rX /opt/isis-push-site
sudo install -m 755 /opt/isis-push-site/deploy/isis-push /usr/local/bin/isis-push
/opt/isis-push-site/.venv/bin/pip check
```

Always run both `pip install` steps: the second alone succeeds even if the dependencies are out of date, which `pip check` reports. If you edited the wrapper's paths, edit them again. If all of that worked, restart the site (systemctl(1)). The page footer then shows the new version:

```bash
sudo systemctl restart isis-push-site
```

To roll back, do the same with the previous release's tag, which still works on the newer database. The newer release's notes say if anything needs checking once you upgrade again.

### Behind Cloudflare's proxy

With a proxied (orange-cloud) DNS record in front of Caddy, set `public_origin` to the Cloudflare hostname as usual. Then, in Cloudflare:

- **Certificate:**
  - Set SSL/TLS mode to **Full (strict)**.
  - Create an **Origin Certificate** (SSL/TLS > Origin Server), save it as `/etc/caddy/cf-origin.pem` and `/etc/caddy/cf-origin.key`, and make both readable by the `caddy` user.
  - Caddy's HTTP and TLS-ALPN challenges don't get through the proxy. Alternatively, use Let's Encrypt's DNS challenge (`acme_dns cloudflare`, with a Caddy build that has the Cloudflare DNS module) and drop the `tls` line.
- **For this hostname, turn off anything that rewrites pages:**
  - Rocket Loader
  - Email Obfuscation
  - Web Analytics auto-injection
  - Bot Fight Mode, or any challenge covering `/api/*`

  The first three inject or rewrite scripts, which the site's Content Security Policy blocks. A challenge page breaks the app's API calls.
- **Caching:** don't add "Cache Everything" rules, and set **Caching → Configuration → Browser Cache TTL** to "Respect Existing Headers". Its default rewrites the scripts' and styles' `no-cache` to 4 hours; pages and API responses stay uncached either way. The page asks for its script and styles under a hash of their contents, so a change still reaches phones straight away if the TTL is left as it is.
- **Optional extras:**
  - A rate limiting rule on `/api/*`. An open page reads `/api/status` every 5 seconds (12 a minute), and phones on one network (e.g. a site's Wi-Fi) share an IP, so allow for several: e.g. 50 requests per 10 seconds per IP (the free plan's rules count over 10 seconds).
  - A WAF rule blocking `/ingest` and `/ingest/*`.
  - Allowing ports 80 and 443 on the server only from Cloudflare's IP ranges. Other Cloudflare accounts can still reach the origin through Cloudflare, bypassing your rules; Authenticated Origin Pulls with your own certificate closes that.

Nothing in the site or the monitor needs changing: the monitor posts over the Unix socket, which no request through Cloudflare can reach.

## Inviting people

The admin commands run as `isis-push`, which owns the database. `deploy/isis-push` (installed as `/usr/local/bin/isis-push` in step 4, the path `deploy/isis-push.sudoers` names) runs them from any directory and switches to that user with `sudo`. Edit its `site=`, `config=` and `user=` lines if your layout differs.

Then, as root or any account that can use `sudo`:

```bash
isis-push invite --label "Alex's phone"
# --uses N lets N devices join with one link; --days D sets how long it's valid (default 7)
isis-push invites                # the links that can still be used, each with an id
isis-push cancel 1a2b3c4d        # e.g. one sent to the wrong person
isis-push devices                # with whether each has notifications on, and how many topics
isis-push test 3                 # send device 3 a test notification
isis-push revoke 3               # sign device 3 out
```

- Devices that share a link are numbered in the order they join: `Group A #1`, `Group A #2`.
- `invite --link-only` prints only the link, for a script to pass on.
- `revoke 3 --label "Alex's phone"` revokes device 3 only if that's its label. A new device can be given a revoked one's id, so use it if your list of devices may be out of date.
- `test` ignores the device's topics and quiet hours. It reports whether the push service took the notification, which isn't proof that the device showed it. If the push service says the device's subscription has gone, `test` drops it, and notifications have to be turned on again in the app.
- `journalctl -u isis-push-site` shows each device that joins, and at most once a minute (and when the site stops) how many invites were refused.

To let an account without full `sudo` run these, install `deploy/isis-push.sudoers`. Its comments give the steps. It lets them mint, list and cancel invite links, list, test and revoke devices, and create a VAPID key if there's none, nothing more. Without the wrapper, the same commands are `sudo -u isis-push /opt/isis-push-site/.venv/bin/python -m push_site invite /etc/isis-push-site/push_site.ini ...`, run from `/opt/isis-push-site`. Run like that they refuse to work as root, since the site couldn't write the files they created; the wrapper switches to `isis-push` first, so it works as root.

Send the link it prints. The person receiving it then does one of the following:

- **Android or desktop:** open the link, tap **Join**, then **Turn on notifications**. You can optionally install the app from the browser menu.
- **iPhone or iPad (iOS 16.4+):**
  1. Copy the link.
  2. Open the site in Safari and tap Share, then **Add to Home Screen**.
  3. Open the app from the Home Screen, paste the link, and tap **Join**, then **Turn on notifications**.

  Web Push only works in Home Screen apps on iOS, and the app may not share Safari's cookies, so joining happens inside the app.

### From a phone

`deploy/isis` runs these from a phone that can already `ssh` to the server with a key, such as Android with Termux or iOS with iSH. `isis devices` on the phone is `isis-push devices` on the server, where `sudo` asks for your password as usual. `isis invite` asks for the label, so an apostrophe in it needs no quoting; `isis invite Test phone --uses 2` works too.

Two commands go to the beam monitor instead: `isis status` (or `isis status --json`) prints its status, and `isis reconnect` makes it reconnect to its data feed and read the MCR news again. They are `isis-monitor status` and `isis-monitor reconnect` on the server, so they need monitor 2.2.0 or later, with its `isis-monitor` command installed as its README says. If `isis --help` on your phone doesn't list them, its copy is older: [upgrade](#upgrading) the site to 2.3.0 or later, then copy the script again with step 2's lines.

1. **Name the server** in the phone's `~/.ssh/config` (ssh_config(5)). Use its IP address: Cloudflare's proxy doesn't carry SSH, so a proxied name won't reach it. If your usual `ssh` command has `-p` or `-i`, add a `Port` or `IdentityFile` line.
   ```
   Host isis
       HostName 203.0.113.7
       User your-user-on-the-server
   ```
   Only you may be able to write to that file (`chmod 600 ~/.ssh/config`), or `ssh` refuses it. Test it with `ssh isis true && echo OK`, which should print `OK` without asking for a password. If it asks whether to trust the server's key, compare the fingerprint with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` (ssh-keygen(1)), run on the server from a device that already trusts it.

   Your login shell on the server can be `bash`, `dash`, `zsh` or `fish`, but not `csh`.
2. **Copy the script** from the server's checkout (ssh(1)). In Termux, whose own directory is `$PREFIX`:
   ```bash
   ssh isis cat /opt/isis-push-site/deploy/isis > "$PREFIX/bin/isis.new" && chmod 755 "$PREFIX/bin/isis.new" && mv "$PREFIX/bin/isis.new" "$PREFIX/bin/isis"
   ```
   In iSH:
   ```bash
   ssh isis cat /opt/isis-push-site/deploy/isis > /usr/local/bin/isis.new && chmod 755 /usr/local/bin/isis.new && mv /usr/local/bin/isis.new /usr/local/bin/isis
   ```
   Test it with `isis --help`, which doesn't connect, then `isis devices`. If the first can't run because there's no `/bin/sh`, use `sh "$PREFIX/bin/isis" --help`, or try Termux's `termux-fix-shebang "$PREFIX/bin/isis"` (not checked here) and test it again.

To use another host, set `ISIS_HOST`, e.g. `ISIS_HOST=other isis devices`.

**If you lose the phone,** first decide whether someone could have used it: it could have been unlocked, with an SSH session open or a key that needs no passphrase (or that `ssh-agent` already holds).

- **If so, or if you're unsure,** treat your account on the server as compromised. Someone in it could have set a trap for your `sudo` password, and nothing you can check from inside the account rules that out, so don't type your password there. Do the steps below as root by another way in: the server's console, logged in as root (logging in there as yourself runs the account's own files, so it's no safer), or another administrator's account. If you've used `sudo` in the account since losing the phone, or shortly before in a session still open on it, they may already have the whole server. These steps don't make the account safe again, as something left in it, running or not, could let them back in: don't use it until it's been cleaned or replaced, which goes beyond this README.
- **If not,** do them from another device, in your own account.

`YOU` is your username on the server.

1. **Remove its key.** Open `~YOU/.ssh/authorized_keys` itself, which has one key per line (sshd(8), "AUTHORIZED_KEYS FILE FORMAT"), and delete the phone's line and any you don't recognise. Do the same for `~YOU/.ssh/authorized_keys2` if it exists (sshd_config(5), "AuthorizedKeysFile"). If you're working in your own account, check that you can still log in from a second terminal before you log out.
2. **End open sessions,** which still work without the key. `pgrep -u YOU -af '^sshd'` lists every connection to the account. Yours is the one that names your terminal: `@pts/3` if `tty` (run outside `tmux`) prints `/dev/pts/3`. `kill` the others by their numbers, run `pgrep` again, and `kill -KILL` any that stay. As root by another way in, end them all.
3. **Remove its access to the site.** Run `isis-push invites`, and `isis-push cancel` for any whose link was on the phone or that you don't recognise. Then run `isis-push devices`, and `isis-push revoke` for the phone and any you don't recognise.
4. **Remove its key from any other server** that accepts it.

Give each device its own SSH key, so that removing one doesn't lock out the others, with a comment that names it: `ssh-keygen -t ed25519 -C "my phone"`. Give the key a passphrase when it asks (`ssh-keygen -p` adds one to an existing key; ssh-keygen(1)), and the phone a screen lock: they are what protect the server if the phone is lost.

## Diamond's beam

The monitor can also watch Diamond Light Source's stored beam (its README has the setting). Upgrade this site before turning that on, as 2.3.0 and older refuse a status with a fourth beam, and turn it off before rolling the site back to one of those. Diamond then has its own place in the Status section, in mA, and a line in the daily summary, for everyone who gets that, opted in or not. The summary then starts with a colour for each facility, e.g. "🟢 ISIS  ⚪ Diamond": 🟢 if each of its beams was up at least 90% of the time, ⚪ if not or if there's no data. Its border in the feed goes by ISIS's beams alone.

Its notifications are opt-in: no device gets them until "Diamond beam" is ticked in its topics. The topic appears there once the monitor has sent its first Diamond notification, which it does as soon as it has a reading (reopen the app to see it).

## The Status section

The top of the app shows the monitor's latest status, from `/ingest/status` (below), to signed-in devices only. It's read every 5 seconds while the page is visible, and the monitor sends it within 5 seconds of a change, so it's at most about 10 seconds behind.

- **Beams:** each one's power, current and since when, with its last 24h as a line coloured by power. Diamond's also has the mode its machine is in, e.g. "User".
- **Instruments:** each one's run number and state, title, and counts against its target as a progress bar (`≈` marks a target the monitor estimated).
- **MCR news.**
- **What the monitor can't read**, if it has lost the beam and instrument data, Diamond's beam data or the MCR news. Its status still arrives then, so nothing else would show why there are no notifications.
- **When it was updated**, in the device's time.

Values the monitor couldn't read, e.g. while a PV or an instrument's IOC is down, show as `—`, a gap in the line, an indeterminate progress bar or the run state "unknown". If no status has come for 3 of the monitor's update intervals, the section is greyed out and says "Monitor offline since" the last one's arrival. If the site can't be reached, it's greyed out and says when it was last updated. Until the monitor sends its first status, it says "Nothing from the monitor yet."

## When the monitor goes quiet

The site sends its own notifications, under the topic "Monitor problems", when the monitor can't send any:

- **Monitor offline:** no status has come for 5 minutes, or for 3 of the monitor's update intervals if that's longer. (The Status section says so sooner, after the 3 intervals.)
- **Monitor has no beam data:** its status still comes, but its beam and instrument data has been down for 5 minutes (or the time above, if that's longer). A connection that keeps dropping counts as down until it has held for a minute, and is announced when it's next down.
- **Monitor working again:** one all-clear, once the monitor has been back with its beam data for a minute, its statuses coming without a gap of 3 of its update intervals. If it comes back without, it stays "offline" until the data is back, or until that has been missing for 5 minutes, which is then announced instead. A monitor with no beam data source set, once announced as offline, gets its all-clear after 5 minutes of such statuses.

These are about the ISIS data only. If the monitor loses just Diamond's, the Status section says so, but no notification is sent.

Each is sent once, within about 30 seconds of being due. The site keeps the last one it announced in its database, so restarting it doesn't repeat an alert or lose the all-clear, and it counts the 5 minutes from its own start at the earliest. It says nothing until the monitor has sent its first status.

Devices have the topic on unless they switch it off. These notifications, the all-clear included, are also sent in a device's quiet hours, whatever its "Still send warnings" says, unless "Monitor alerts during quiet hours" is switched off there; then none are sent in quiet hours, nor afterwards.

Nothing here can report the whole server going down, or losing its network: the site goes down with it. Only something outside the server could.

## The ingest payload (version 1)

`POST /ingest` with `Content-Type: application/json`, plus these headers:

- `X-Timestamp`: Unix seconds, as plain digits
- `X-Signature`: hex `HMAC-SHA256(secret, "<X-Timestamp>.<body>")`

The body is UTF-8 JSON, at most 64 KB:

```json
{
  "v": 1,
  "id": "<uuid4: lower-case hex and dashes>",
  "title": "...", "text": "...",
  "severity": "info | good | warning | attention",
  "emoji": "...", "facts": [["key", "value"]],
  "url": "https://... or null", "url_label": "Open",
  "timestamp": "<ISO 8601> or null",
  "topic": "TS1 | TS2 | Muons | Diamond | MCR | Summary | <instrument name>",
  "monitor_version": "1.0.0",
  "urgency": "high | normal"
}
```

Only `v`, `id` and `severity` are required; missing text fields are empty and `facts` an empty list. `topic` is at most 64 characters, and `url` must be `http://` or `https://`. A `topic` of `Monitor` is refused, as only the site sends those. `monitor_version` is up to 32 letters, digits, `.`, `+` and `-`. The site ignores unknown fields, and an `urgency` it doesn't know. A reply of 204 means the notification was accepted, including when its `id` was already seen. Other replies:

- 400: a malformed payload
- 401: a bad or stale signature
- 404: not over the ingest socket (e.g. through the public listener)
- 413: a body over 64 KB
- 503: the database was busy (e.g. with an admin command); retry

A push carries only the id, the severity, the title (the emoji and title, cut to 120 characters) and the text (cut to 300 characters, ending in "…" when cut), which keeps it well under Web Push's 4 KB. The feed shows the whole notification. It's sent with the `urgency` given, or without one as high urgency for warnings, attention, MCR news and a beam coming back on, and normal for the rest. A push service keeps trying an offline device for an hour. A push for TS1, TS2, Muons, Diamond or Monitor also has a `Topic` header ([RFC 8030, section 5.4](https://www.rfc-editor.org/rfc/rfc8030#section-5.4)) naming it, so that a newer one replaces one still waiting and the device gets only the latest of each. So the monitor may use the beams' topics only for messages that give the beam's state. Tapping a push opens the app at that notification's feed entry.

## The status payload (version 1)

`POST /ingest/status`, signed in the same way as `/ingest`, carries the monitor's latest view: beam currents and their last 24h, each instrument's run, the MCR news and the monitor's health. Its layout is documented in `push_site/status.py`, which checks every field and bounds every list and string. The site keeps only the newest one (by `generated_at`; an older or repeated one gets 409, and one more than 60 seconds in the future 400), in memory and in its database (saved at most once a minute, and on shutdown), so a restart can serve it straight away. Signed-in devices read it from `GET /api/status` as `{"status": ..., "received_at", "age", "stale"}`, or `{"status": null}` before the first. `age` is seconds since it arrived, by the site's clock, and `stale` means it's older than 3 of its `interval_s` (90 seconds with the monitor's 30): the monitor is offline.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary :all: -r requirements-dev.txt
.venv/bin/pip install --no-deps --no-build-isolation -e .
.venv/bin/ruff check .
.venv/bin/python -m pytest
```

Tests that need `node`, `fish`, `busybox` or `dash` are skipped where it's missing, but fail on CI.

The dependencies' version ranges are in `pyproject.toml`. `requirements.txt` (what the server installs) and `requirements-dev.txt` (the same, plus the development tools) lock exact versions and hashes, including setuptools, whose range is in `requirements-build.in`: keep that the same as `pyproject.toml`'s `[build-system]`. After changing a range, regenerate both with [uv](https://docs.astral.sh/uv/), in this order:

```bash
uv pip compile --universal --python-version 3.12 --generate-hashes pyproject.toml requirements-build.in -o requirements.txt
uv pip compile --universal --python-version 3.12 --generate-hashes --extra dev -c requirements.txt pyproject.toml requirements-build.in -o requirements-dev.txt
```

This keeps the versions already locked where it can. Add `--upgrade` to both to move to the newest ones.

The code is in `push_site/`:

| File | Contents |
|---|---|
| `config.py` | the INI file |
| `storage.py` | SQLite |
| `app.py` | routes, ingest and the API |
| `prefs.py` | topics and quiet hours |
| `push.py` | VAPID and sending |
| `status.py` | the status payload |
| `watch.py` | noticing that the monitor has gone quiet |
| `__main__.py` | the command line |
| `static/` | the web app |

`tests/monitor_payloads.json` holds what the monitor really sent when the file was last generated, and the tests check the site accepts it. They can't see later changes to the monitor, so when its messages or status change, regenerate it with `tests/make_monitor_payloads.py`.

A change to the database's tables goes at the end of `MIGRATIONS` in `storage.py`, and must leave the previous release working on the new database.

### Trying it in a browser

The site doesn't work over plain `http://`, even on `localhost`. Chromium does keep `Secure` cookies such as the device cookie on `http://localhost`, but the API refuses any change whose `Origin` isn't `public_origin`, which must be `https://`, so joining fails. Run it behind HTTPS even locally, e.g. `caddy reverse-proxy --from localhost:8443 --to 127.0.0.1:8765` (Caddy signs `localhost` with its own local CA) with `public_origin = https://localhost:8443`. Phones won't trust that CA, so test on a phone against a real HTTPS name.

## Releases

Versions follow [Semantic Versioning](https://semver.org/) and are set in `push_site/__init__.py` (`__version__`), which `--version` and, once signed in, the page footer show. To release:

1. Move the `[Unreleased]` entries in `CHANGELOG.md` into a new `## [X.Y.Z] - YYYY-MM-DD` section, and set `__version__` to `X.Y.Z`.
2. Commit, then tag and push: `git tag -a vX.Y.Z -m vX.Y.Z && git push origin main vX.Y.Z`.

The release workflow checks the tag matches `__version__`, runs the linter and the tests, and publishes a GitHub release with that section's notes (a pre-release for tags ending in `aN`, `bN` or `rcN`). Then install the tag on the server: see [Upgrading](#upgrading).
