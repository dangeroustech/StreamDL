# Install StreamDL v4 on TrueNAS

Use [Install via YAML](https://apps.truenas.com/managing-apps/installing-custom-apps/#installing-via-yaml) on TrueNAS SCALE 24.10 or later with Docker-based Apps. Open **Apps** and [choose a pool](https://apps.truenas.com/getting-started/initial-setup/) if prompted. StreamDL runs in one container with an internal health check on `http://localhost:8080/health`. It publishes no ports and has no web UI.

## Prepare storage and channels

Under **Datasets**, create a dedicated dataset such as `tank/streamdl`. Create these four child datasets or directories, replacing `tank` with your pool name.

| Host path                       | Container path | Contents                               | Access     |
| ------------------------------- | -------------- | -------------------------------------- | ---------- |
| `/mnt/tank/streamdl/config`     | `/app/config`  | Channel list in `config.yml`           | Read only  |
| `/mnt/tank/streamdl/data`       | `/app/data`    | `streamdl.db` once VOD tracking starts | Read/write |
| `/mnt/tank/streamdl/incomplete` | `/app/dl`      | Recordings in progress                 | Read/write |
| `/mnt/tank/streamdl/complete`   | `/app/out`     | Finished recordings                    | Read/write |

Use the TrueNAS `apps` account (check `id apps` in the TrueNAS shell for UID and GID 568) or your own service account. Set [dataset permissions](https://www.truenas.com/docs/scale/datasets/permissions/configuringacls/) to allow that account to traverse parent directories, read the config file and modify the other three directories and their contents.

Leave Compose `user` unset. The image starts as root, tries to change ownership of the three writable directories, then runs StreamDL as `PUID` and `PGID`.

In the TrueNAS shell or through a file share, save the YAML below as `/mnt/tank/streamdl/config/config.yml`. Replace `day9tv` with your Twitch channel. StreamDL rereads the file each cycle. See the [full configuration example](../config/config.yml.example) for additional channels and VOD downloads.

```yaml
- site: twitch.tv
  channels:
    - name: day9tv
      quality: best
```

## Install and verify

1. In [compose.yaml](compose.yaml), change all four `source` paths to your absolute host paths. Set `PUID` and `PGID` to the numeric user and group IDs. Adjust `TZ` if needed. Settings go under `environment` without a separate `.env` file.
2. Open **Apps → Discover Apps → ⋮ → Install via YAML**. Name the app `streamdl`, paste the edited Compose YAML into **Custom Config** and click **Save**.
3. Under **Apps → Installed**, select **streamdl**. Check for **Running**, then open **Workloads → Logs → Connect**. With the example settings, look for `Running StreamDL at` and `Waiting 60s until next check...`. Check for channel warnings below the wait message.
4. When your channel goes live, check `incomplete` for a recording. After the stream ends and the reconnect window closes, look for the file in `complete`.

## Upgrade

If you're on v3, follow the [single-container migration](../README.md#upgrading-from-v3). For v4, wait for recordings to finish and back up `config` and `data`.

- **Stable releases.** When TrueNAS detects a new `client_stable` image, select **streamdl** and [**Application Info → ⋮ → Update**](https://apps.truenas.com/managing-apps/managing-installed-apps/#updating-apps).
- **Pinned releases.** Use **Edit** to set a published image tag such as `client_v4.0.3` and save the YAML.

Keep the same mounts and recheck the logs after deployment.

## Troubleshooting

- **Deployment fails or the app keeps restarting.** Check that all four source directories exist. For `Config Error`, check the filename, read permissions and YAML indentation. The file must contain a list of sites.
- **`useradd` warns that UID 568 is below `UID_MIN`.** This warning is harmless if StreamDL starts and can access the datasets.
- **Permission denied or VOD database errors.** Compare the IDs in the YAML with the dataset ACLs and existing file ownership, including `streamdl.db`. Startup does not change ownership recursively.
- **Running but no recordings.** Check the channel name, live status and outbound network access. A healthy container only confirms that the HTTP endpoint responds.

## TrueNAS catalogue

This Custom App could also be packaged for the [TrueNAS Community catalogue](https://github.com/truenas/apps/blob/master/CONTRIBUTIONS.md). A separate submission under `ix-dev/community/streamdl` would need metadata, setup questions, a Compose template and deployment tests. The package would need to supply or locate `config.yml` at first launch and handle `client_v*` tags with a custom Renovate rule.
