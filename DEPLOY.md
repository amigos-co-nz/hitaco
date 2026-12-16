# Deploying HiTaco on an Ubuntu droplet (DigitalOcean)

HiTaco uses Slack Socket Mode, so the server only makes **outbound** connections: no domain, no
certificate, no inbound ports except SSH. A 1 GB / 1 vCPU droplet is plenty.

What you end up with:

| Thing | Where |
|---|---|
| Code and virtualenv | `/opt/hitaco` |
| SQLite database | `/var/lib/hitaco/hitaco.db` |
| Slack tokens | `/etc/hitaco/hitaco.env` (owned by root, mode 600) |
| Service | `hitaco.service` (starts on boot, restarts on crash, runs as the unprivileged `hitaco` user) |

Do the Slack setup from the README first (create the app from `manifest.yaml`, get the `xapp-…` and
`xoxb-…` tokens, create `#tacos` and invite the bot). Commands below run as root (`sudo -i`).

## 1. Create the droplet

Ubuntu 24.04 LTS (its Python 3.12 meets the project's requirement), Basic plan, **1 GB RAM** (512 MB can run the bot, but installing dependencies may run
out of memory; if you pick it, add swap, see below). Add your SSH key.

**Firewall:** create a DigitalOcean Cloud Firewall (Networking → Firewalls) with a single inbound rule,
SSH (TCP 22) from your own IP address, leave outbound open (the bot connects out to Slack over HTTPS), and
apply it to the droplet. Nothing else needs to reach the server.

## 2. Prepare the server

    ssh root@YOUR_DROPLET_IP

    apt update && apt -y upgrade
    apt -y install git curl python3 sqlite3 unattended-upgrades
    timedatectl                          # UTC is fine; HiTaco does its own NZ time maths

If the upgrade installed a new kernel, `reboot` and log back in.

**Swap (recommended on 512 MB, harmless on 1 GB).** Create a swap file and register it in
`/etc/fstab` so it is activated again after every reboot:

    fallocate -l 1G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab

Check it with `swapon --show` (and `free -h`). After the next reboot it should still be listed. Run
the `echo` line only once, or the entry is duplicated; `grep swapfile /etc/fstab` shows what is there.

Ubuntu's apt doesn't package `uv`, so install it with Astral's standalone installer, system-wide
(into `/usr/local/bin`, without editing any shell profile):

    curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
    uv --version

(Prefer to read the script first? `curl -LsSf https://astral.sh/uv/install.sh | less`.) Update `uv`
later with `uv self update`.

## 3. Create the service user and get the code

    useradd --system --no-create-home --home-dir /var/lib/hitaco --shell /usr/sbin/nologin hitaco

Clone the code into `/opt/hitaco`:

    git clone https://github.com/amigos-co-nz/hitaco.git /opt/hitaco

(If the repository is private, give the droplet read access first, e.g. a deploy key.)

Then install the dependencies as the service user, using the system Python from apt (no dev tools needed):

    chown -R hitaco:hitaco /opt/hitaco
    cd /opt/hitaco
    sudo -u hitaco env UV_CACHE_DIR=/opt/hitaco/.uv-cache UV_PYTHON_DOWNLOADS=never \
        uv sync --no-dev --python /usr/bin/python3
    ls .venv/bin/hitaco                                         # must exist

## 4. Add the Slack tokens

    mkdir -p /etc/hitaco
    cp /opt/hitaco/.env.example /etc/hitaco/hitaco.env
    nano /etc/hitaco/hitaco.env          # tokens, plus the production values below
    chown root:root /etc/hitaco/hitaco.env && chmod 600 /etc/hitaco/hitaco.env
    chmod 700 /etc/hitaco

The file is root-only on purpose: systemd (running as root) reads it and hands the variables to the service, so the `hitaco` user never needs to read the file and the tokens can't be read by other accounts on the server. Check with `ls -l /etc/hitaco/hitaco.env` (`-rw-------  root root`).

`.env.example` holds the development values, so in the server's copy set:

    SLACK_BOT_TOKEN=xoxb-…
    SLACK_APP_TOKEN=xapp-…
    HITACO_DB=/var/lib/hitaco/hitaco.db
    HITACO_LOG_LEVEL=INFO
    HITACO_LOG_DIR=/var/log/hitaco

(the database and log folders are created by the service unit; the "PROD:" comments in the file say the same.) No quotes and no spaces around `=`. Without the last two lines the service would run at DEBUG and log under `/var/lib/hitaco/logs`.

## 5. Install and start the service

    cp /opt/hitaco/deploy/hitaco.service /etc/systemd/system/

    systemctl daemon-reload
    systemctl enable --now hitaco.service

Check it:

    systemctl status hitaco              # active (running)
    journalctl -u hitaco -f              # look for "HiTaco is running"; Ctrl-C to stop watching

Then, in Slack, post `<@someone> :taco:` in `#tacos` and open the app's Home tab.

**Run only one copy.** With Socket Mode, Slack splits events between every connected instance, so
don't also run the bot on your laptop with the same tokens while the server is up.

## Day-to-day

| Task | Command |
|---|---|
| Live logs | `journalctl -u hitaco -f` (or `tail -f /var/log/hitaco/hitaco.log`) |
| Follow one interaction | every line has a `[connection/envelope]` session ID: `grep 5f3a9c1d /var/log/hitaco/hitaco.log` |
| Log files | `/var/log/hitaco/hitaco.log`, rotated daily at NZ midnight to `hitaco.log.YYYY-MM-DD`; 30 days kept (`HITACO_LOG_KEEP_DAYS`) |
| Rate limiting | `grep 'rate limited' /var/log/hitaco/hitaco.log*` (logged only when Slack actually limits a call) |
| Errors and warnings only | `journalctl -u hitaco -p warning --since today` |
| One person or redemption | `journalctl -u hitaco --since today \| grep U0123ABC` (or `grep 'Redemption #12'`) |
| More detail (every request, search and screen) | add `HITACO_LOG_LEVEL=DEBUG` to `/etc/hitaco/hitaco.env`, then `systemctl restart hitaco`; remove it again afterwards |
| Restart / stop | `systemctl restart hitaco` / `systemctl stop hitaco` (a clean shutdown: running requests get up to 20 s to finish) |
| Did it start properly? | `journalctl -u hitaco -n 30` should show `Self-check passed: ready` and `HiTaco is running`; warnings and `CRITICAL` lines say what is wrong |
| Slack connection drops | `grep -E 'connection (lost\|restored)\|Catch-up' /var/log/hitaco/hitaco.log*` |

Restarting is safe: on start the bot reads `#tacos` for gifts posted while it was down and records them
(within the normal daily limits).

### Update to a new version

    cd /opt/hitaco
    sudo -u hitaco git pull
    sudo -u hitaco env UV_CACHE_DIR=/opt/hitaco/.uv-cache UV_PYTHON_DOWNLOADS=never \
        uv sync --no-dev --python /usr/bin/python3
    systemctl restart hitaco && journalctl -u hitaco -n 30 --no-pager

If a release changes the unit files, copy them again and run `systemctl daemon-reload`.

### Backups (manual)

Nothing is backed up automatically. The whole state is the one file `/var/lib/hitaco/hitaco.db` (plus
`-wal`/`-shm` files beside it while the bot runs). For a consistent copy while it is running, don't `cp` it;
use SQLite's own backup, then download that:

    sqlite3 /var/lib/hitaco/hitaco.db ".backup '/tmp/hitaco-backup.db'"
    # from your computer:
    scp root@YOUR_DROPLET_IP:/tmp/hitaco-backup.db ./hitaco-$(date +%F).db

Restore:

    systemctl stop hitaco
    cp hitaco-backup.db /var/lib/hitaco/hitaco.db
    rm -f /var/lib/hitaco/hitaco.db-wal /var/lib/hitaco/hitaco.db-shm
    chown hitaco:hitaco /var/lib/hitaco/hitaco.db && chmod 640 /var/lib/hitaco/hitaco.db
    systemctl start hitaco

## Troubleshooting

| Symptom in `journalctl -u hitaco` | Cause |
|---|---|
| `Missing environment variables` | Token names misspelled in `/etc/hitaco/hitaco.env`, or the file is missing or has stray quotes/spaces (it should be `root:root`, mode 600; systemd reads it, not the `hitaco` user) |
| `invalid_auth` / `not_authed` | Wrong or revoked token; the app token must start `xapp-` and the bot token `xoxb-` |
| `missing_scope` | Reinstall the app after changing the manifest, then `systemctl restart hitaco` |
| Gifts ignored, nothing logged | The bot isn't in `#tacos` (`/invite @HiTaco`) or the channel isn't named `tacos` |
| `Start request repeated too quickly` | It crashed 5 times in 5 minutes; fix the cause, then `systemctl reset-failed hitaco && systemctl start hitaco` |
| `unable to open database file` | `/var/lib/hitaco` was created by hand with the wrong owner: `chown -R hitaco:hitaco /var/lib/hitaco` |
