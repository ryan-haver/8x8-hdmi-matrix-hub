# The hub on a plain Linux server

From an empty server to a hub that starts at boot, and how to upgrade it, back it up, restore
it and go back. All settings are explained in [DOCKER.md](../DOCKER.md).

You need a 64-bit Linux server (Intel/AMD or ARM) with
[Docker Engine and its Compose plugin](https://docs.docker.com/engine/install/), and a user who may
use `sudo`. Your matrices must be reachable from the server.

## Install

1. Make the data folder. The hub runs as user 1000 and saves everything there.

   ```bash
   sudo mkdir -p /srv/hdmi-matrix
   sudo chown 1000:1000 /srv/hdmi-matrix
   ```

   Use a local ext4 disk with hard links and reliable file locks. Check with
   `findmnt -T /srv/hdmi-matrix -o FSTYPE`. This recipe enables several matrices.
   Creating the registry requires Linux 5.6 or newer, a container policy that allows
   `openat2` and a C library with `renameat2`. Keep the registry and its containing
   folder owned by the hub user, with no write access for group or others.

2. Make a folder for the settings, `/opt/hdmi-matrix`, with this file `compose.yml` in it. Put in the
   address of your matrix. If you have several, use one of them here and add all of them later on
   the page "All matrices".

   ```yaml
   services:
     hub:
       image: ghcr.io/ryan-haver/8x8-hdmi-matrix-hub:latest
       container_name: hdmi-matrix-hub
       restart: unless-stopped
       ports:
         - "8080:8080"
       volumes:
         - /srv/hdmi-matrix:/data
       environment:
         MATRIX_HOST: "192.0.2.10"
         MULTI_MATRIX_ENABLED: "true"
       logging:
         options:
           max-size: "10m"
           max-file: "3"
   ```

   Leave out `MULTI_MATRIX_ENABLED` if you have only one matrix.

3. Start it, and look whether it answers:

   ```bash
   cd /opt/hdmi-matrix
   sudo docker compose up -d
   curl http://localhost:8080/api/health
   curl http://localhost:8080/api/multi-matrix
   ```

   The first answer has `"status": "healthy"`. The second one has `"enabled": true` and
   `"running": true`. If it answers 404, this image is older than the control of several matrices.

4. Open `http://<address of the server>:8080/ui`. Set an admin PIN before others use the network: without
   one, everybody who reaches the server can change everything. Docker opens port 8080 itself, so a
   `ufw` rule does not close it.

## Start at boot

`restart: unless-stopped` starts the hub again after a crash and at boot, once Docker itself starts at boot:

```bash
sudo systemctl enable --now docker
```

A hub that you stopped yourself stays stopped, also after a boot. Start it with `sudo docker compose up -d`.

When the hub is stopped in the middle of a scene, a command that has begun is finished and the rest is
cancelled. After a power cut or a crash the hub cannot know whether the last command worked. It shows that
step as "unknown", blocks the output and never repeats the command by itself. The command could still
arrive late, and the picture does not show whether it will. Switch that matrix off and on, so that it
cannot arrive any more, and only then release the output.

## Back up

Stop the hub first, so that all files belong together:

```bash
cd /opt/hdmi-matrix
sudo docker compose stop
sudo sh -c 'umask 077; tar -C /srv -czpf /root/hdmi-matrix-$(date +%F-%H%M).tar.gz hdmi-matrix'
sudo docker compose start
```

**The backup has the passwords of your matrices in clear text.** Keep it where only you can read it. Always
save and restore the whole folder, including `multi_matrix/registry`. Follow the
[upgrade and rollback steps](../planning/MULTI_MATRIX_UPGRADE.md) before enabling shared scenes.

## Restore

```bash
cd /opt/hdmi-matrix
sudo docker compose stop
sudo mv /srv/hdmi-matrix /srv/hdmi-matrix.before-restore
sudo tar -C /srv -xzpf /root/hdmi-matrix-2026-12-24-1930.tar.gz
sudo docker compose up -d
```

Use the name of your own backup. Delete `/srv/hdmi-matrix.before-restore` when everything works.

Runs and blocked outputs come back as they were at the time of the backup. If an output was blocked after it,
the hub no longer knows that. Switch the matrices off and on before you run a scene.

## Upgrade

1. Write down what runs now. You need it to go back:

   ```bash
   sudo docker image inspect -f '{{index .RepoDigests 0}}' ghcr.io/ryan-haver/8x8-hdmi-matrix-hub:latest
   ```

2. Make a backup, as above.
3. Get the new version and start it:

   ```bash
   cd /opt/hdmi-matrix
   sudo docker compose pull
   sudo docker compose up -d
   ```

Profiles, scenes and settings are taken over. The hub keeps a copy of every file it converts, with
the ending `.bak`.

## Go back

1. In `compose.yml`, replace the text after `image:` with the line you wrote down before the upgrade. It
   looks like `ghcr.io/ryan-haver/8x8-hdmi-matrix-hub@sha256:...`.
   Do not start anything yet.
2. Restore the backup from before the upgrade, with all its steps. The last one, `docker compose up -d`, starts the
   old version. This is the safe way: the new version never sees the old files. You lose what was changed since.

The published version of October 2026 also starts with the files of the new version. It has your profiles, but
not the scenes made since the upgrade, and it does not know the scenes for several matrices. They stay in the folder.
When you upgrade again, you have what you saved in either version. If you changed the same scene in both, the
new version's stays in use, and the log names the scene and the `.bak` file with the other one.

## When it does not start

```bash
cd /opt/hdmi-matrix
sudo docker compose ps -a
sudo docker compose logs --tail 50
```

| The log or the answer says | What happened | What to do |
| --- | --- | --- |
| `data directory /data is not writable` and `Permission denied` | The folder belongs to another user, for example after a restore | `sudo chown -R 1000:1000 /srv/hdmi-matrix` |
| `data directory /data is not writable` and `Read-only file system` | The disk is mounted read-only, often after a disk error | Check it with `sudo dmesg` and `findmnt -T /srv/hdmi-matrix` |
| `The stored data cannot be used` and the name of a file | That file is damaged, or a newer version wrote it. The hub left it as it was | Do what the line says; `.bak` files beside it are earlier copies |
| `address already in use` or `port is already allocated` | Another program uses port 8080 | Change the first number in `"8080:8080"`, for example to `"8090:8080"` |
| The hub runs, but the matrix is offline | Wrong address, or the server cannot reach it | Check `MATRIX_HOST` and open the matrix's own web page from that network |

When only the control of several matrices does not start, the rest of the hub works. The page "All matrices" says so,
`curl http://localhost:8080/api/multi-matrix` has `"running": false`, and the log has a line
`Multi-matrix control did not start:` with one of these reasons:

| Reason in the log | What happened | What to do |
| --- | --- | --- |
| `cannot verify the import` | The registry could not be created or verified | Check the filesystem and permissions in step 1 and the complete backup. Keep the registry and installation together. |
| `PermissionError` and the name of a file | That file belongs to another user | `sudo chown -R 1000:1000 /srv/hdmi-matrix`, then restart |
| `the scene journal scene_journal.sqlite3 cannot be used` | The folder is on a disk without hard links, such as FAT or exFAT, or the disk is full | Move the folder to a local Linux disk; check the space with `df -h /srv/hdmi-matrix` |
| `scene_journal.sqlite3 is damaged` or `is not a scene journal` | The file is damaged | Restore a backup of the whole folder |
| `the occurrences are not available` | `occurrences.sqlite3` is damaged or cannot be read | Restore a backup of the whole folder |
| `installation.json` or `logins.json` with `is damaged` | That file in `multi_matrix` is damaged | Restore a backup of the whole folder |
| `logins.json: does not belong to this installation.json` | The two files come from different times | Restore a backup of the whole folder, or delete `logins.json` and type the logins again |
| `scene_journal.sqlite3` or `occurrences.sqlite3` with `is missing` | The file is gone, and with it what is blocked and what already ran | Restore a backup of the whole folder. Without one, switch every matrix off and on again and create the empty file `multi_matrix/start_without_records` |

The hub leaves a damaged file as it is. Do not delete a database to get it going: without
the journal, the hub forgets which outputs are blocked.

If saving fails while the hub runs ("The hub could not read or write its records"), the disk is probably full
or has become read-only. Nothing was changed and no scene was started. Make room, and try again; a restart
is not needed.

## Check a version before you use it

`python tools/linux_install_check.py` in a checkout of this repository does all of the above with simulated
matrices: install, stop, kill, back up, restore, upgrade, go back, and a full, read-only or damaged data folder. It
prints one line per check and takes about a minute, plus the time to build and download the images.
