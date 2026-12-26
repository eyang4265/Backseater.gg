# Production VM Setup

This document records the verified production connection and the steps to restore access if the laptop or SSH configuration is replaced.

## Connection overview

Backseater.gg's Discord bot runs on an Oracle Cloud VM. Development and deployment are performed **on the VM**, not from a laptop checkout.

| Item | Verified value |
| --- | --- |
| VM provider | Oracle Cloud |
| SSH alias | `backseater-prod` |
| SSH command | `ssh backseater-prod` |
| Application directory | `/opt/discord-bot` |
| systemd service | `discord-bot.service` |
| Runtime | System Python 3.9.25 at `/usr/bin/python3` |
| Application entry point | `/usr/bin/python3 main.py` |

The actual public IP/DNS name, SSH username, private-key filename, and SSH-key provisioning steps are not recorded in this repository. Do not guess them or commit private keys. They must be recovered from the Oracle Cloud instance details and the authorized operator's existing SSH credentials.

## 1. Requirements on a replacement laptop

Install an SSH client (macOS includes one) and obtain:

- Access to the Oracle Cloud account or the operator who administers the VM.
- The authorized SSH private key for this VM.
- The VM's current public IP address or DNS name.
- The SSH login username configured on the VM.

Keep the private key outside the repository. Restrict its permissions:

```sh
chmod 600 ~/.ssh/<private-key-file>
```

## 2. Restore the SSH alias

Create or update `~/.ssh/config` on the laptop:

```sshconfig
Host backseater-prod
    HostName <VM_PUBLIC_IP_OR_DNS>
    User <VM_SSH_USERNAME>
    IdentityFile ~/.ssh/<PRIVATE_KEY_FILE>
    IdentitiesOnly yes
```

Replace the placeholders with the real values from the Oracle Cloud VM and the authorized key. Do not use the literal placeholders.

Restrict the config file permissions:

```sh
chmod 600 ~/.ssh/config
```

Test the connection:

```sh
ssh backseater-prod
```

The first connection may ask you to verify the VM's SSH host-key fingerprint. Verify that fingerprint through a trusted Oracle Cloud/VM administrator channel before accepting it. Never disable host-key checking to work around a mismatch.

To inspect which settings SSH is applying without connecting:

```sh
ssh -G backseater-prod
```

For connection diagnostics:

```sh
ssh -v backseater-prod
```

If access is denied, confirm the username, public IP/DNS, key path, key permissions, VM firewall/security-list rules, and that the matching public key is authorized for that VM user. Do not copy private keys into the VM or repository.

## 3. Verify the production environment

After connecting:

```sh
cd /opt/discord-bot
pwd
git status --short --branch
/usr/bin/python3 --version
sudo systemctl status discord-bot.service --no-pager
```

Expected application runtime: Python 3.9.25 via `/usr/bin/python3`. Production uses system Python, **not** a project `.venv`.

Check recent service logs:

```sh
sudo journalctl -u discord-bot.service -n 100 --no-pager
```

The bot should log in and show a fresh `Synchronized application commands` message after a successful startup.

## 4. Reinstall dependencies (only if the VM environment needs repair)

From `/opt/discord-bot`, use the system Python 3.9 environment:

```sh
/usr/bin/python3 -m pip install -r requirements.txt
```

The committed `requirements.txt` is the locked production/test dependency set for system Python 3.9. Do not replace it with an unpinned install of `requirements.in` during routine recovery.

## 5. Configuration and persistent data

Runtime secrets and state are deliberately not stored in Git.

- **Keys:** the Discord token and the Riot and TFT API keys are in `/etc/backseater/credentials`, one file each: `discord_token`, `riot_api_key` and `tft_api_key`. Only root can read them. systemd passes them to the bot through `deploy/security.conf`, installed as `/etc/systemd/system/discord-bot.service.d/security.conf`.
- **Other settings:** `json/secrets.json` holds the remaining settings, such as the owner ID, server IDs and announcement channel. `json/secrets.example.json` lists them. On production, leave the three keys out of this file.
- **Runtime data:** `data/` by default; `VIBECODE_DATA_DIR` can override the directory. It holds JSON state (tracked accounts, poller state, recaps) and SQLite databases:
  - `season26matches.sqlite`: saved games for the 2026 season. Each new season gets its own file, such as `season27matches.sqlite`, created automatically.
  - `deliveries.sqlite`: the record of automatic posts.

Do not overwrite existing production keys, settings or data when restoring the laptop connection. Never put tokens, API keys, account databases, or backups in Git.

### Backups

`backseater-backup.timer` runs `scripts/backup.py` every day at 13:30 UTC and keeps the newest seven backups in `/var/lib/backseater-backups`. Each backup is a folder named by its UTC time, containing:

- one `*.sqlite.gz` for each database in `data/`
- `state.tar.gz`, with the other files in `data/`

Check that backups are running:

```sh
systemctl list-timers backseater-backup.timer --no-pager
sudo journalctl -u backseater-backup.service -n 20 --no-pager
ls -l /var/lib/backseater-backups
```

Two limits to know about:

- The backups are on the same VM as the bot. If the VM or its disk is lost, they are lost too, unless you have copied them somewhere else.
- They do not include the keys or `json/secrets.json`. If those are lost, create a new Discord token and new Riot API keys on their developer sites, and fill in the other settings again from the example file.

### Restore the data

These steps follow from what the backup contains; a full restore has not been rehearsed. They keep the current data until you delete it yourself. Run them as the user the bot runs as.

1. Stop the bot, and check that no other copy is running:

   ```sh
   sudo systemctl stop discord-bot.service
   pgrep -af 'python3 main.py'
   ```

2. Choose a backup folder, and move the current data aside:

   ```sh
   cd /opt/discord-bot
   ls /var/lib/backseater-backups
   BACKUP=/var/lib/backseater-backups/<BACKUP_FOLDER>
   mv data "$HOME/data.before-restore-$(date -u +%Y%m%dT%H%M%SZ)"
   mkdir -m 700 data
   ```

3. Unpack the state files and every database:

   ```sh
   umask 077
   tar -xzf "$BACKUP/state.tar.gz" -C data
   for file in "$BACKUP"/*.sqlite.gz; do
     gunzip -c "$file" > "data/$(basename "$file" .gz)"
   done
   ```

4. Backups made before the season files were introduced hold `matches.sqlite.gz` instead of `season26matches.sqlite.gz`. For one of those, rename the unpacked file:

   ```sh
   mv data/matches.sqlite data/season26matches.sqlite
   ```

5. Start the bot and check its logs, as in section 6.

The old data stays in the `data.before-restore-…` folder in your home directory on the VM. Delete it only once you are sure you don't need it.

### Rebuild the services on a new VM

`deploy/` holds `security.conf` and the two backup units. The main `discord-bot.service` unit is not in the repository. It runs `/usr/bin/python3 main.py` in `/opt/discord-bot` as the bot's own user, restarts on failure, and starts at boot.

1. Create the three key files in `/etc/backseater/credentials`, with the folder and files readable only by root.
2. Create `json/secrets.json` from `json/secrets.example.json`, without the three keys.
3. Install `deploy/security.conf` at the path above, and `deploy/backseater-backup.service` and `deploy/backseater-backup.timer` in `/etc/systemd/system/`. The backup unit names the user it runs as; change it if the bot's user is different.
4. Load and enable them:

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable discord-bot.service
   sudo systemctl enable --now backseater-backup.timer
   ```

## 6. Normal development and deployment workflow

All code edits, tests, debugging, commits, and pushes are performed on the VM:

```sh
ssh backseater-prod
cd /opt/discord-bot
```

Before restarting after code or runtime changes, stop the service and every other bot process so that only one bot instance runs:

```sh
sudo systemctl stop discord-bot.service
pgrep -af 'python3 main.py'
```

If any other production bot process is listed, stop it deliberately before starting the service. Then start and verify:

```sh
sudo systemctl start discord-bot.service
sudo systemctl is-active discord-bot.service
sudo journalctl -u discord-bot.service --since '5 minutes ago' --no-pager
```

Confirm the fresh logs show successful Discord login and `Synchronized application commands`. Follow the repository's verification instructions in [AGENTS.md](AGENTS.md#verification).

Push to GitHub **from the Oracle VM only**, and only when explicitly requested. Never sync laptop files onto production. Documentation-only changes do not require a service restart.

## 7. If the connection stops working

1. Check the VM is running in Oracle Cloud and note its current public IP/DNS. The address may have changed if it is not reserved.
2. Confirm the SSH username and that the VM still authorizes the matching public key.
3. Check the laptop's `~/.ssh/config` alias and private-key path/permissions.
4. Check Oracle Cloud network security rules and the VM firewall permit SSH from the current client network.
5. Run `ssh -v backseater-prod` and use the diagnostic output to identify whether the failure is DNS/network, host-key, authentication, or account authorization.
6. Once connected, verify `/opt/discord-bot`, the system Python version, service status, and recent logs before making changes.

## Infrastructure details still to record

The following values are intentionally not guessed. Add them after verifying them in Oracle Cloud and on the VM:

- Oracle Cloud region and instance display name.
- Reserved public IP or DNS name.
- SSH username.
- Authorized key's local filename and fingerprint (never the private key contents).
- VM operating-system release.
- SSH host-key fingerprint and a trusted place to verify it.
- A place outside the VM for copies of the backups, the keys and `json/secrets.json`.
- The full `discord-bot.service` unit.
