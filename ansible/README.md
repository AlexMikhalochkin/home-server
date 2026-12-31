# Ansible

Ansible configures the **host machine** (not just the containers), in two steps, so a full
OS reinstall can be turned back into a working server with (after one-time setup) a single
GitHub Actions run.

| Step | Directory | Run from | Purpose |
|------|-----------|----------|---------|
| 1 | [`bootstrap/`](bootstrap/) | Your laptop, on the **same LAN** as the server, password auth | Join Tailscale, install a GitHub Actions SSH key for the admin user |
| 2 | [`github/`](github/) | **GitHub Actions**, over Tailscale, SSH-key auth | Everything else: OS packages, Docker, Samba, the dedicated deploy user, cloning the repos, and starting the stack |

Why two steps: a freshly reinstalled server only has a LAN IP and a password — Tailscale
and GitHub Actions don't exist on it yet. Step 1 is deliberately the smallest possible
bootstrap (join the tailnet, drop off an SSH key) so it can be run once by hand right after
an OS install. Everything else — which is most of the actual configuration, and the part
you'll want to change/rerun often — lives in step 2 and never touches the server from your
laptop again.

## Concepts (quick reference)

- **Inventory** — list of servers (`inventory/hosts.yml`). No IP addresses in git.
- **Playbook** — checklist of tasks (`playbooks/*.yml`).
- **Role** — reusable tasks (`../roles/`).
- **Vault** — encrypted secrets in git (`../vault/secrets.yml` and the Newton-specific
  `../vault/newton-frigate.yml`).

## Roles

| Role | Runs in | Purpose |
|------|---------|---------|
| `tailscale` | bootstrap | Install and join Tailscale |
| `ssh_ci_access` | bootstrap | Install the GitHub Actions public key for the admin user (`ansible_user`, e.g. `alex`), so step 2 can take over. No-op until `github_ci_ssh_public_key` is set. |
| `common` | github | `apt update/upgrade`, base packages (incl. `acl`, needed for `become_user` tasks), timezone |
| `deploy_user` | github | Create the dedicated `github` deploy user/group (uid/gid picked by the OS — see note below), install its GitHub Actions authorized key |
| `docker` | github | Docker Engine + Compose plugin, default container log rotation (`daemon.json`), adds the deploy user to the `docker` group |
| `storage` | github | **Opt-in** (`storage_disks`). Mount existing disks by UUID/by-id; optionally combine them with MergerFS without formatting them |
| `samba` | github | Share the configured downloads, TV series, and movies directories (optional) |
| `docker_stack` | github | Select the inventory's Compose files; clone only enabled repositories; render `.env`; install `start.sh`; `docker compose up` |
| `media_access` | inside `docker_stack`, Chris only | Provision the shared media identity, directory-root policy and tracked qBittorrent file ACLs; never migrate existing data |
| `backup` | github, full configure only (`backup_enabled`) | Install restic, `home-server-backup` and nightly/monthly systemd timers that back app state up to S3 — see [Backups](#backups) |

### Why the deploy user's uid/gid aren't hardcoded

`docker-compose.yaml` runs `mosquitto`/`zigbee2mqtt` as `${DEPLOY_UID:-999}:${DEPLOY_GID:-989}`
so their bind-mounted data (owned by the deploy user) is readable inside the container.
Earlier this was hardcoded to `999:989` on both sides — but a fixed system uid/gid can
already be taken by unrelated accounts on a different OS image (observed in practice:
`systemd-journal`/`_chrony` already own those IDs on a fresh Ubuntu 26.04 install), which
would break the whole reinstall-and-rerun story. The `deploy_user` role now lets the OS pick
a free system uid/gid and feeds the *actual* result into `.env` as `DEPLOY_UID`/`DEPLOY_GID`,
so it works regardless of what the base image already allocated.

## One-time setup

### Newton environment

Newton is selected with the `newton` choice in either GitHub Actions workflow.
Unlike Chris, its inventory uses `hosts-newton.yml` and the Docker stack role
uses only `docker-compose.newton.yaml`; the private service overlay and Chris
storage are not cloned, mounted, or started. Frigate exposes its authenticated
UI/API on `8971`, RTSP on `8554`, and WebRTC on `8555` (TCP/UDP), and passes through
`/dev/dri/renderD128` and `/dev/dri/card0`.
The unauthenticated internal HTTP port `5000` is not published.

Create a dedicated GitHub Actions keypair for Newton:

```bash
ssh-keygen -t ed25519 -f gh_actions_newton -N ""
```

Put its public key in both
`bootstrap/inventory/host_vars/newton/main.yml` and
`github/inventory/host_vars/newton/main.yml`, and put the private key in the
`SSH_PRIVATE_KEY` secret in the Newton GitHub environment. The same key is
installed for the bootstrap admin account and the restricted `github` deploy
account. Do not reuse or replace Chris's key unless that is an intentional
operational decision.

Before running **Ansible Configure** for Newton, create the encrypted
`vault/newton-frigate.yml` from `vault/newton-frigate.yml.example` and populate
the four RTSP URLs from the validated live configuration. Camera credentials
must remain inside that encrypted file. The
`FRIGATE_CONFIG_DIRECTORY` and `FRIGATE_STORAGE_DIRECTORY` paths are rendered
into `.env`, and full configure renders
`/opt/github-deploy/newton/frigate/config/config.yaml` from Vault with
restrictive permissions. Ansible creates both directories with mode `0750` without overwriting
existing Frigate state.

Newton retains externally triggered alert recordings for 14 days, including
the configured pre/post-capture windows. Continuous and motion-only retention
are disabled, as are Frigate's motion and object detection. Alert retention uses
`mode: all`: `mode: motion` would discard footage when local motion analysis is
disabled. Recording remains enabled to buffer the camera streams in the
`/tmp/cache` tmpfs; event-only retention does not stop streaming or all decoding.
The Newton-only `camera-events` container receives camera notifications on port
`8345`, then calls Frigate's internal API to create manual alert recordings.
It does not perform image analysis or save camera notification attachments.

Full configure renders a credential-free camera-name/IP map from the Vault RTSP
URLs into `/opt/github-deploy/newton/camera-events/config/cameras.json`. The
deploy-owned `state` sibling directory holds the durable SQLite alarm queue and
cooldowns; both paths are rendered into `.env` as `CAMERA_EVENTS_CONFIG_DIRECTORY`
and `CAMERA_EVENTS_STATE_DIRECTORY`. Fast deploy requires the existing config
but does not read Vault or create directories. The listener runs as
`DEPLOY_UID:DEPLOY_GID` with read-only code/configuration and root filesystem.

Configure each HiWatch/Hikvision camera's **Motion Detection** to enable its grid
(an empty grid detects nothing), preserve the desired sensitivity and target
types, and enable **Notify Surveillance Center** during the desired schedule.
Set **Alarm Server** to Newton's camera-reachable wired address, currently
`192.168.1.9`, HTTP port `8345`, path `/events`, XML notifications without
authentication. Camera settings are device-side and are not changed by Ansible.
The plug-in-dependent browser grid can display misleading defaults: use ISAPI
readback to confirm it. The Alarm Server Test checks connectivity only; walk in
view of each camera to verify an actual multipart `VMD/active` POST and a playable
Frigate alert clip. Only the configured camera source IPs are accepted. This is
a LAN-only, source-IP allowlisted endpoint, not an authenticated Internet service;
do not expose port `8345` through a public proxy or port forward.

Accepted motion is committed to SQLite before HTTP 200. Each camera gets a
60-second `camera_motion` event, including recording; repeated notifications
are coalesced for 45 seconds. Continued alarms after that boundary create
overlapping events, while quiet cameras do not keep recording indefinitely.
A camera that sends only one alarm per motion episode gets only one bounded
event. Frigate outages retry every five seconds, independently per camera, and
pending alarms/cooldowns survive a listener restart. A lost API response can
produce a duplicate bounded event; a delayed notification cannot recover video
already evicted from Frigate's cache. No stop/inactive notification is required.

Check `docker logs --since 5m camera-events` and `GET /health` on port `8345`.
Before device changes, save timestamped copies of the ISAPI motion detection,
HTTP host, VMD linkage, and schedule XML; restore those exact documents to roll
back the cameras. Stop just `camera-events` to disable new triggers without
interrupting Frigate or deleting existing clips. Do not delete its state directory
during a restart or redeploy.

Frigate 0.18 also checks free filesystem space every five minutes and removes
the oldest unprotected recordings when less than approximately one hour of
recording capacity remains. This can shorten the 14-day retention period;
under extreme disk pressure, even recordings marked to keep indefinitely
can be deleted if unprotected recordings do not free enough space.
It is an emergency free-space safeguard, not a configurable GB quota for Frigate.
On a shared OS disk, use a dedicated recording filesystem if a hard storage
boundary is required; do not rely on the safeguard to reserve OS space.

When migrating the validated live prototype to Ansible management, stop and
remove its manually created `frigate` container before the first Compose
deployment. Populate `vault/newton-frigate.yml` from the validated camera URLs
before running full configure. Copy any state or recordings you intend to retain
into the new storage path. The Newton Compose file recreates the container with
the same name and ports.

Newton's GitHub environment needs these values:

| Name | Kind | Purpose |
|------|------|---------|
| `TAILSCALE_TARGET_HOST` | secret | Newton's Tailscale IP (not its LAN address); a secret so it is masked in public run logs |
| `ADMIN_SSH_USER` | var | Sudo-capable bootstrap admin (currently `alex`) |
| `SSH_USER` | var | Restricted deploy user for fast deploys (currently `github`) |
| `TAILSCALE_TAG` | var | Tailscale ACL tag for the runner |
| `SSH_PRIVATE_KEY` | secret | Newton GitHub Actions keypair private half |
| `ANSIBLE_BECOME_PASSWORD` | secret | Admin user's sudo password (Configure only) |
| `ANSIBLE_VAULT_PASSWORD` | secret | `ansible/.vault-pass` (Configure only) |
| `TS_OAUTH_CLIENT_ID` / `TS_AUDIENCE` | secret | Tailscale GitHub Action credentials |

Newton does not need the private-repository deploy-key secrets for the first
version because neither private repository is used.

### 1. Generate the GitHub Actions SSH keypair

One keypair is reused for both steps — to log in as the admin user (`alex`) for the full
`site.yml` configure run, and as the restricted `github` deploy user for the fast redeploy
workflow (`deploy.yaml` / `start.sh`).

```bash
ssh-keygen -t ed25519 -f gh_actions_chris -N ""
```

- Public key → `github_ci_ssh_public_key` in **both**
  `bootstrap/inventory/host_vars/chris/main.yml` and
  `github/inventory/host_vars/chris/main.yml` (not secret, committed).
- Private key → the `SSH_PRIVATE_KEY` secret on the `chris` GitHub environment.

### 2. Generate the two GitHub deploy keys

`home-server-configuration` and `private-home-server` are private repos. Deploy keys are
repo-scoped, so each needs its own keypair, added as a **read-only** deploy key on that repo
(Settings → Deploy keys):

```bash
ssh-keygen -t ed25519 -f deploy_key_home_server_configuration -N ""
ssh-keygen -t ed25519 -f deploy_key_private_home_server -N ""
```

Private key contents go into the vault (below); public keys go on the respective repos.

### 3. Create encrypted secrets

```bash
ansible-vault create ansible/vault/secrets.yml
```

```yaml
tailscale_authkey: "tskey-auth-xxxxxxxx"   # must be reusable/pre-authorized — bootstrap reruns every OS reinstall
samba_password: "your-samba-password"
github_clone_ssh_key_home_server_configuration: |
  -----BEGIN OPENSSH PRIVATE KEY-----
  ...
  -----END OPENSSH PRIVATE KEY-----
github_clone_ssh_key_private_home_server: |
  -----BEGIN OPENSSH PRIVATE KEY-----
  ...
  -----END OPENSSH PRIVATE KEY-----
```

See [`vault/secrets.yml.example`](vault/secrets.yml.example).

### 4. Configure connection (local runs only — CI passes these at runtime)

```bash
cp ansible/bootstrap/inventory/host_vars/chris/local.yml.example \
   ansible/bootstrap/inventory/host_vars/chris/local.yml
# Set ansible_host to the LAN IP

cp ansible/github/inventory/host_vars/chris/local.yml.example \
   ansible/github/inventory/host_vars/chris/local.yml
# Set ansible_host to the Tailscale IP (100.x.x.x)
```

### 5. Optional vault password file

```bash
echo 'your-vault-password' > ansible/.vault-pass
chmod 600 ansible/.vault-pass
```

### 6. Install collections

```bash
ansible-galaxy collection install -r ansible/requirements.yml
```

## Step 1 — Bootstrap (from laptop, on the LAN, right after OS install)

```bash
cd ansible/bootstrap
ansible-playbook playbooks/tailscale.yml --ask-pass --ask-become-pass --vault-password-file ../.vault-pass
```

Joins Tailscale and (once `github_ci_ssh_public_key` is set) installs the GitHub Actions
key for the admin user. If the key isn't set yet, this step still succeeds — it only joins
Tailscale, and you can rerun it later once you've generated the keypair.

## Step 2 — Full configure (GitHub Actions, or manually over Tailscale)

Run the **"Ansible Configure"** workflow (`workflow_dispatch`) from GitHub Actions — this is
the "one button" entry point after a reinstall. It needs, on the `chris` or `newton`
GitHub environment:

| Name | Kind | Value |
|------|------|-------|
| `TAILSCALE_TARGET_HOST` | secret | Tailscale IP of the server; a secret so it is masked in public run logs |
| `ADMIN_SSH_USER` | var | The sudo-capable admin user from step 1 (e.g. `alex`) |
| `TAILSCALE_TAG` | var | Tailscale ACL tag for the GitHub Actions runner |
| `SSH_PRIVATE_KEY` | secret | Private half of the keypair from setup step 1 (shared with `deploy.yaml`) |
| `ANSIBLE_BECOME_PASSWORD` | secret | The admin user's `sudo` password |
| `ANSIBLE_VAULT_PASSWORD` | secret | Contents of `ansible/.vault-pass` |
| `TS_OAUTH_CLIENT_ID` / `TS_AUDIENCE` | secret | Already used by `deploy.yaml` — reused here |

To run it manually instead (from a machine already on the tailnet):

```bash
cd ansible/github
ansible-playbook playbooks/site.yml \
  -e ansible_host=100.x.x.x \
  -e ansible_user=alex \
  --ask-pass --ask-become-pass \
  --vault-password-file ../.vault-pass
```

Run individual parts with tags: `common`, `deploy_user`, `docker`, `storage`, `samba`, `stack`.
For a local Newton run, pass `-i inventory/hosts-newton.yml`; the default inventory remains
the Chris inventory for backwards compatibility.

### What `site.yml` does

1. Updates/upgrades packages, sets the timezone
2. Creates the `github` deploy user (uid/gid picked by the OS) and installs its GitHub
   Actions authorized key
3. Installs Docker Engine + Compose plugin
4. Mounts every disk listed in `storage_disks` (empty by default — see below)
5. Provisions the media identity and maintains directory roots on Chris; populated
   roots with incompatible ownership require separate manual preparation
6. Clones `home-server` (public, HTTPS), plus the enabled private repositories, to
   `/opt/github-deploy/`
7. Renders `/opt/github-deploy/home-server/.env` from inventory vars
8. Installs the inventory-selected `start.sh` (manual break-glass fallback only — see below)
9. Runs the inventory-selected Compose files and profiles (`docker-compose.yaml` plus the
   private overlay for Chris; only `docker-compose.newton.yaml` and `newton` for Newton)
   with `pull` and `up -d --wait --wait-timeout 360`
10. Configures and starts Samba shares, if `samba_enabled: true`

Only enabled repository directories are assigned to the deploy user; on Chris this is
nonrecursive so application-written configuration keeps its ownership and ACLs.
Application data keeps its service-specific ownership, even if a later configuration
task fails.

### Shared media identity on Chris

Chris enables `media_access_enabled`. Full configure provisions one locked, non-login
system account/group, both named `media`. The OS assigns their free numeric UID/GID;
Ansible writes the actual values into `.env` as `MEDIA_UID` and `MEDIA_GID`.
The account has no home directory, sudo, SSH login, Docker group, or Samba password.
Your authenticated Samba login remains `alex`, which is added to the `media` group.
Guest access remains disabled.

Plex and qBittorrent use the media IDs through their LinuxServer `PUID`/`PGID` settings
and `UMASK=0007`. Plex's root initialization additionally needs `DAC_OVERRIDE` to prepare
its private `0700` configuration directory; the application still runs as `media`.
The official Jellyfin image uses an explicit Compose `user`, not
`PUID`/`PGID`. Its GPU supplementary groups come from the actual `/dev/dri/card0` and
`/dev/dri/renderD128` device GIDs. Jellyfin's media mounts become read-write.
Its private config/cache volumes disable image-content copying so first startup
preserves the media ownership prepared by Ansible.
Application deletion settings still apply: enable Plex's media-deletion setting and
grant deletion permissions to the intended Jellyfin users/libraries.

Ansible renders `/opt/github-deploy/media-compose.yaml` and applies it **last**, after
the public and private Compose files. This also overrides qBittorrent's IDs without
editing the private repository. Always retain that file in manual Compose commands;
the generated `start.sh` already uses the same file list. The standalone public
Compose file retains its older defaults/read-only Jellyfin media mounts and is not
the complete provisioned Chris deployment.
The final overlay sets media restart policies to `no` during Compose startup. After
successful startup, Ansible or `start.sh` applies the storage-aware `on-failure`
policy; Docker must not autonomously boot these containers before the storage unit.

The shared-media policy is group `media`, directory mode `2770`, and regular-file mode
`0660`, without changing existing media file owners. Full configure maintains only the
configured directory roots and their default group ACLs; it never walks existing files.
Setgid directories and inherited ACLs preserve group access for newly created content.
Samba forces the shared group and group-writable creation. The physical branches and
pool must be mounted, and configured roots must not have symlinked ancestors.

The three applications intentionally have write/delete access to the shared content.
Deletion depends on access to the containing directory, not on owning the file.
Deleting a file that qBittorrent is still seeding will make that torrent report missing
data; coordinate those deletions in the applications. Files created with an explicitly
restrictive mode or permissions changed manually can still need correction.

Plex state, Jellyfin config/cache, and qBittorrent state remain private application data,
not Samba shares. Tracked qBittorrent config under `home-server-configuration` receives
explicit deploy-user and media-group ACLs so container ownership changes do not prevent
future Git updates.
Only the three known tracked qBittorrent files receive file-level group/deploy ACLs;
the containing directory's default ACLs apply to future Git replacements.

#### Existing data is a separate maintenance operation

Before the first full Configure on an existing server, stop affected writers, back up
private application state and permission metadata, and prepare existing media and
application files for the media identity. This one-time operator work is deliberately
outside normal Ansible deployment and is not automated by this repository.
Ansible rejects obviously unprepared populated roots rather than recursively rewriting
them. That root check is not a full audit of every descendant's permissions.

Clean installs with empty directories need no data conversion. Reused disks, changed
numeric media IDs after an OS reinstall, or newly attached disks with existing data
can require manual preparation again. Never run Configure or Deploy during that work;
there is no migration checkbox, readiness marker or migration-specific startup interlock.

After manual preparation, run full **Ansible Configure**, environment **chris**, once;
ordinary **Deploy** then reuses its `.env` and final override. Chris's generated manual
fallback is `/opt/github-deploy/start.sh`, outside the configuration checkout.
Both deployment paths refuse to discard tracked local changes in
`home-server-configuration`: back up and reconcile application-written settings with
that repository before retrying. They do not automatically commit or upload settings.

Reconnect Samba clients after account/group changes. Verify create/edit/delete using
disposable content through Samba and all three applications, plus writable application
state, GPU transcoding and retained libraries/settings. Do not test deletion on content
that must be retained.

### Full configure vs. fast deploy — same tasks, different tags

There's a single implementation of "bring the stack up": the `docker_stack` role's tasks,
split into two tags.

| Tag | Runs | Used by |
|-----|------|---------|
| `prepare` | Deploy user SSH keys, directories, `.env`, `start.sh` — one-time/rarely-changing environment setup | `site.yml` full run only |
| `deploy` | Clone/pull the 3 repos, `docker compose pull` + `up` | Both the full run **and** the fast `deploy.yaml` workflow |

`deploy.yaml` runs `ansible-playbook site.yml --tags deploy`, connected as the restricted
`github` deploy user — no admin/sudo password or vault password needed, since none of the
`deploy`-tagged tasks touch them (they only read files already installed by a prior
`prepare` pass). This keeps day-to-day redeploys fast and dependency-light while guaranteeing
it's the exact same logic as the full configure, not a second hand-maintained copy.

Both workflows check out the requested deployment branch before loading its playbook
and inventory. Runs for the same environment share a concurrency group, so Configure
and Deploy cannot modify that host simultaneously. A private repository falls back to
`main` only when Git confirms the branch is missing; connection and authentication
errors stop deployment.

Compose waits up to 360 seconds for the selected services to be running, and healthy
where a health check exists. This includes Frigate's built-in API health check and
its five-minute startup grace period.

`start.sh` still exists (for SSHing in directly without CI), but is no longer the primary
path — keep it in mind if you ever change the compose/profile logic, since it duplicates a
small amount of that logic for the manual case.

## Disks and service paths

Disk attachment and service storage are separate settings in the environment file
`github/inventory/host_vars/chris/main.yml`.

With no disks attached, `storage_disks: []` leaves the system disk in use and the stack
still has valid directories under `/opt/github-deploy/storage/`. When a disk is attached,
add it by stable UUID or by-id path:

```yaml
storage_disks:
  - name: media
    source: /dev/disk/by-uuid/<uuid>
    mount_point: /mnt/media
    fstype: ext4
    format: false
```

Then point services at whichever disk should hold their data:

```yaml
service_paths:
  content: /mnt/media/content
  tv_series: /mnt/media/content/tv-series
  movies: /mnt/media/content/movies
  downloads: /mnt/media/downloads
```

Ansible mounts the configured disks, creates all configured service directories, and
renders the corresponding Compose variables into `.env`. qBittorrent uses `downloads`
for completed and incomplete data, while Plex and Jellyfin read the `content`
directory. The three directories are exposed as separate Samba shares. It never
formats an existing filesystem unless `format: true` is explicitly set and the device
has no filesystem.

Chris combines its independently mounted media disks with an optional MergerFS pool.
When moving a disk to a new branch mount point, set `legacy_mount_point` to remove its
old fstab entry without unmounting a live filesystem:

```yaml
storage_disks:
  - name: media
    source: /dev/disk/by-uuid/<uuid>
    mount_point: /mnt/disks/media1
    legacy_mount_point: /mnt/media
    fstype: ext4
    mount_opts: defaults,nofail,x-systemd.device-timeout=10s
    format: false
  - name: media2
    source: /dev/disk/by-uuid/<uuid>
    mount_point: /mnt/media2
    fstype: ext4
    mount_opts: defaults,nofail,x-systemd.device-timeout=10s
    format: false

storage_pool:
  mount_point: /mnt/media
  branches:
    - /mnt/disks/media1
    - /mnt/media2
  mount_opts:
    - allow_other
    - use_ino
    - category.create=mfs
    - nofail
    - x-systemd.requires=mnt-disks-media1.mount
    - x-systemd.requires=mnt-media2.mount
```

Each branch remains a separate filesystem; MergerFS presents their directories under
one path and places new files on the branch with the most free space. Existing files
stay where they are. This is not RAID and provides no redundancy. The systemd
dependencies require all branches to be mounted before the pool starts, preventing
writes into an unmounted branch directory. Chris's disk and pool mounts use `nofail`,
so a missing disk does not hold the machine in emergency mode: normal networking and
SSH can come up, while the pool itself remains unmounted. The media containers
(qBittorrent, Plex, and Jellyfin) are started by a systemd unit that requires the pool;
other Docker services can start normally. Their restart policy is `on-failure`, so
they restart after a non-zero exit but Docker will not auto-start them before the pool
is available. After restoring or reconfiguring storage while the server is running, start
`docker-media-containers.service` once the pool is mounted.

If only one branch is available, the current pool deliberately remains unavailable.
To use the surviving disk, remove the missing disk from `storage_disks`,
`storage_pool.branches`, and the pool's `x-systemd.requires` options, then apply the
storage configuration. To replace a disk, format the new disk as ext4, copy and verify
the old branch data, update the UUID while preserving the branch mount point, then run
the full `site.yml` configuration.

The private `private-home-server` Compose overlay must use the generated
`QBITTORRENT_ROOT_PATH` variable instead of hardcoded `/media/disk/...` paths.
The root is mounted at `/data` so qBittorrent can move completed downloads into
the media library without copying between Docker mounts.

## Backups

App state is backed up nightly with [restic](https://restic.net/) to S3 by the `backup` role
(design: [`docs/superpowers/specs/2026-10-30-app-state-and-backups-design.md`](../docs/superpowers/specs/2026-10-30-app-state-and-backups-design.md)).

- **Backed up:** everything a service writes or its UI can change — Home Assistant,
  Zigbee2MQTT, qBittorrent, Jackett, Plex (database and preferences), Jellyfin (data and
  configuration), Grafana and Music Assistant (including its Spotify and Yandex logins).
  The list is `backup_paths` in
  `inventory/host_vars/chris/main.yml`.
- **Not backed up:** media/downloads, caches, artwork/metadata, logs, Prometheus history and
  Home Assistant's own `backups/` folder (`backup_excludes`). These are replaceable.
- **When:** daily at 04:00 (±10 min). Home Assistant, Zigbee2MQTT, Plex, Jellyfin,
  qBittorrent, Jackett, Grafana and Music Assistant are stopped for the snapshot (about a
  minute) so their databases are consistent, and are always restarted, even if the backup
  fails.
- **Retention:** 7 daily, 4 weekly, 6 monthly snapshots.
- **Verification:** on the 1st of each month, `restic check --read-data-subset=5%` and a
  restore of the canary file from the last *successful* backup's snapshot.
- **Status:** the Grafana **Backups** dashboard (last successful backup age, last backup and
  check exit codes, skipped missing paths) from node-exporter textfile metrics in
  `/var/lib/node-exporter/textfile`.

### One-time S3 setup

1. Create a private bucket `momomo-home-servers-backups` in `eu-central-1` with *Block all public
   access* and default encryption (SSE-S3) enabled.
2. Create an IAM user for backups only, with this policy and an access key:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": "s3:ListBucket",
         "Resource": "arn:aws:s3:::momomo-home-servers-backups"
       },
       {
         "Effect": "Allow",
         "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
         "Resource": "arn:aws:s3:::momomo-home-servers-backups/*"
       }
     ]
   }
   ```
3. Add to `vault/secrets.yml` (`ansible-vault edit vault/secrets.yml`):
   `backup_restic_password` (generate with `openssl rand -hex 32`),
   `backup_aws_access_key_id`, `backup_aws_secret_access_key`.

> **Store `backup_restic_password` in your password manager too — without it the backups
> cannot be read.** The vault copy alone is not enough if you lose the vault password.

The restic repository is initialised automatically by the first backup run.

### Operations (on the server)

```bash
sudo systemctl start home-server-backup          # back up now
sudo systemctl start home-server-backup-check    # verify now
journalctl -u home-server-backup -n 100          # last run's log
systemctl list-timers 'home-server-backup*'      # next scheduled runs
sudo sh -c 'set -a; . /etc/restic/env; restic snapshots'   # list snapshots
```

## Configuration layers

| What | Where | In git? |
|------|--------|---------|
| LAN / Tailscale IP (local runs) | `inventory/host_vars/chris/local.yml` | No |
| GitHub Actions public key, stack paths, profile, timezone, media disk settings | `inventory/host_vars/chris/main.yml` | Yes |
| Tailscale auth key, Samba password, GitHub deploy keys, backup password and S3 keys | `vault/secrets.yml` | Yes (encrypted) |
| Admin SSH private key, become password, vault password | GitHub environment secrets | No |

## Ubuntu sudo note

Recent Ubuntu uses `sudo-rs`, which breaks Ansible `become`. This repo sets
`ansible_become_exe: /usr/bin/sudo.ws` in `inventory/group_vars/all.yml` and `ansible.cfg`.

## Directory layout

```
ansible/
├── bootstrap/          # Step 1: Tailscale + CI SSH key (LAN)
├── github/              # Step 2: full configure (Tailscale / CI)
├── roles/
│   ├── tailscale/
│   ├── ssh_ci_access/
│   ├── common/
│   ├── deploy_user/
│   ├── docker/
│   ├── storage/
│   ├── samba/
│   └── docker_stack/
├── requirements.yml     # community.general, ansible.posix
└── vault/
```
