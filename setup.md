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

- Secrets: `json/secrets.json` (create from `json/secrets.example.json` if a fresh setup genuinely requires it).
- Runtime data: `data/` by default; `VIBECODE_DATA_DIR` can override the directory.
- Runtime state includes tracked accounts, poller state, caches, and SQLite databases.

Do not overwrite existing production secrets or data when restoring the laptop connection. If the VM itself has been rebuilt and these files are missing, recover them from the authorized secure backup/source and restore correct ownership and permissions. Never put tokens, API keys, account databases, or backups in Git.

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
- Backup/restore location and procedure for `json/secrets.json` and `data/`.

