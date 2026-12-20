# SiloCache-D

SiloCache-D moves media from Silo’s Continue Watching, Next Up, and watchlist to a fast cache drive. For TV, it can also cache the next configurable number of episodes. When media falls out of the selected lists and its retention period expires, the original PlexCache-D worker handles returning it to the array or handing it back to Unraid Mover.

The dashboard, setup wizard, scheduler, library mappings, cache policies, pins, Recently Added, and maintenance views come from [StudioNirin/PlexCache-D](https://github.com/StudioNirin/PlexCache-D). SiloCache-D replaces the media source with the [Silo v2 API](https://github.com/Silo-Server/silo-server). Local password login is available in **Settings → Security**.

## Start on Unraid

Build from this checkout until a fork image is published.

```sh
docker build -f docker/Dockerfile -t ghcr.io/mathmxp/silocache-d:latest .
docker compose -f docker/docker-compose.yml up -d
```

Open the dashboard on port **5757** and complete setup.

1. In Silo, create a dedicated administrator account API key with access to library roots, the catalog with file paths, profile data, and server-wide playback data. The library-roots request uses Silo’s administrator library listing, which requires an unscoped administrator key with the current API. Enter the key and base server URL in the wizard. `SILO_URL` and `SILO_API_KEY` are optional environment overrides.
2. Select your video libraries. Verify the Silo path, the matching Unraid user-share path, and the cache path on the same share. For example, `/data/TV/` in Silo may map to `/mnt/user/Media/TV/` and `/mnt/cache/Media/TV/`.
3. Enable Continue Watching on each monitored profile. The API key’s primary profile is included by default. Use **Settings → Users** to sync and include other accessible profiles on the same account. PIN-protected profiles are outside this integration.
4. Configure Mover Tuning to honor `unraid_mover_exclusions.txt` in the container’s appdata. Use a **Dry Run** to verify selections and paths before enabling the schedule.

The [Unraid guide](docker/UNRAID_SETUP.md) covers the original cache and array mappings, Mover integration, and maintenance options. The [Unraid container template](templates/silocache-d.xml) is also available for installations using a published image.

## Move and restore behavior

The cache policies, file mover, sidecar handling, path mapping format, and Mover exclusion format are inherited from PlexCache-D. SiloCache-D appends `.silocached` to array backups and preserves the playable filename on cache. SiloCache-D uses its own appdata directory by default. Keep each installation’s state with the media it manages. If switching services, restore the previous installation’s managed files before letting SiloCache-D manage the same library. If upgrading an earlier SiloCache-D beta, restore its tracked `.plexcached` backups before switching to this build.

The worker skips files Silo reports as playing, including paused playback. Enable **Skip Run if Silo Has Active Playback** to pause the whole run. The worker also holds the run when it cannot identify an active video file or when new playback starts during planning. A failed or incomplete Silo read stops the cache cycle. The adapter uses the selected profiles’ visible Continue Watching and Next Up rows, so changes to their Home settings affect selection.

## Run without Docker

Install `requirements.txt` and start the dashboard to set up the paths and cache policy.

```sh
python3 -m pip install -r requirements.txt
python3 silocache.py --web
python3 silocache.py --dry-run
```

The existing `plexcache_settings.json` filename remains supported. Use [the example settings](docs/example_settings.json) for noninteractive configuration. `python3 silocache.py --help` lists the CLI operations.

## Attribution

SiloCache-D is a fork of [PlexCache-D](https://github.com/StudioNirin/PlexCache-D). See [LICENSE.txt](LICENSE.txt) for the upstream copyright and license.
