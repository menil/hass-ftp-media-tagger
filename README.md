# FTP Media Tagger (`hass-ftp-media-tagger`)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=menil&repository=hass-ftp-media-tagger&category=integration)

**FTP Media Tagger** is a vendor-agnostic [Home Assistant](https://www.home-assistant.io/) Custom Integration (Home Assistant Marketplace & HACS compatible) that watches a local mounted FTP upload directory where IP cameras write `.mp4` recordings and `.jpg` snapshots, correlates each clip against Home Assistant's smart detection history, tags video filenames in place, and pairs the best thumbnail automatically.

---

## Why FTP Media Tagger?

IP cameras uploading clips and snapshots over FTP lose Home Assistant's smart detection context (`person`, `vehicle`, `pet`, `package`, `doorbell`) and frequently save `.jpg` snapshots with timestamp offsets or naming formats that differ from their `.mp4` recordings.

FTP Media Tagger bridges that gap with zero per-camera boilerplate:

1. **Kernel-level upload completion (`IN_CLOSE_WRITE`)**: Watches a single root upload folder (for example, `/media/cameras`) recursively via `watchdog` (`inotify` `IN_CLOSE_WRITE` on Linux) so files are processed the moment the FTP server finishes writing and closes the file descriptor.
2. **Two-hop auto-discovery**: Resolves each uploaded file's camera prefix or subfolder to a Home Assistant Device via normalized matching against the Device & Entity Registries, then automatically discovers all enabled `binary_sensor` and `event` detection entities on that device.
3. **Vendor-agnostic timestamp parsing**: Recognizes interval filenames (`YYYYMMDDHHMMSS-YYYYMMDDHHMMSS`), separated and compact single-timestamp formats (Reolink, Dahua, Hikvision, Amcrest, Tapo, UniFi), optional per-camera custom regexes, and `mtime` fallback.
4. **Recorder + live cache state correlation**: Queries Home Assistant `recorder` history over `[video_start - pre, video_end + post]` and merges/falls back to a bounded 10-minute `EVENT_STATE_CHANGED` in-memory cache when `recorder` is disabled or has not yet committed sub-second transitions.
5. **Two-tier multi-thumbnail pairing**: Prefers `.jpg` snapshots captured inside `[video_start, video_end]` over those in the outer `±edge_tolerance` margin, selects the **latest** matching snapshot, renames only that winning `.jpg` to `<final_video_stem>.jpg`, and leaves all other `.jpg` files untouched.
6. **Non-destructive in-place atomic renames**: Preserves camera subfolder hierarchies (`YYYY-MM-DD/`), appends collision counters (`_1`, `_2`) across `.mp4`/`.jpg` pairs instead of overwriting, and persists bounded idempotency records in `.storage/ftp_media_tagger`.
7. **Autodetected mounted drives & interactive folder browser**: Discovers Home Assistant `media_dirs`, Network Storage SMB/NFS shares, and local SSD/USB mounts (`/media`, `/mnt`, `/share`) automatically and lets you browse subdirectories step-by-step right in the UI.
8. **Git-native configuration (`ftp_media_tagger.yaml` + `git-ha-ppens`)**: Stores all user configuration in `<config>/ftp_media_tagger.yaml` as the single source of truth (leaving `.storage/core.config_entries` as an empty stub), so Git backup integrations such as [`git-ha-ppens`](https://github.com/manuveli/git-ha-ppens) automatically commit UI changes and live-reload on Git rollbacks without exposing `.storage/`.

---

## Architecture & Data Flow

```mermaid
flowchart TD
    UI["HA UI Config & Options Flow (Mounted-Drive Folder Browser)"] <-->|"reads & writes"| YAML["<config>/ftp_media_tagger.yaml (Tracked by git-ha-ppens)"]
    YAML -->|"watchdog live reload on Git rollback"| Watcher
    Cam["IP Camera (FTP Upload)"] -->|"writes .jpg(s) & .mp4"| SSD["Mounted Local / Network Storage (/media/cameras/...)"]
    SSD -->|"watchdog (inotify IN_CLOSE_WRITE)"| Watcher["MediaWatcher (watcher.py)"]
    Watcher --> Parser["Parser (parser.py): Timestamp / Interval & Prefix"]
    Parser --> Discovery["Discovery (discovery.py): Two-Hop HA Device & Entities"]
    Discovery --> Correlator["Correlator (correlator.py): Recorder History + 10m Live Cache"]
    Discovery --> Pairer["Pairer (pairer.py): Two-Tier Interval Match & 5m Pools"]
    Correlator --> Renamer["Renamer (renamer.py): Atomic os.replace + .storage Store"]
    Pairer --> Renamer
    Renamer --> Output["In-Place Output: stem_tags.mp4 + stem_tags.jpg"]
```

---

## Installation

### Option 1: Home Assistant Marketplace / HACS (Recommended)

#### One-Click My Home Assistant Redirect

Click the badge below to add **FTP Media Tagger** directly (in Home Assistant 2026.11+, `/hacs` redirects natively to **Settings → Marketplace**):

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=menil&repository=hass-ftp-media-tagger&category=integration)

#### Manual Custom Repository Steps

1. Open **Settings → Marketplace** in Home Assistant 2026.11+ (or **HACS** on earlier Home Assistant releases).
2. Click the three-dot menu (`⋮`) in the top-right corner and select **Custom repositories**.
3. Enter `https://github.com/menil/hass-ftp-media-tagger` with category **Integration**, then click **Add**.
4. Find **FTP Media Tagger**, click **Download** / **Install**, and restart Home Assistant.

### Option 2: Manual Installation

1. Copy `custom_components/ftp_media_tagger/` into your Home Assistant `<config>/custom_components/ftp_media_tagger/` directory.
2. Restart Home Assistant.

---

## Configuration

### Initial Setup (Mounted-Drive Browser, Zero Boilerplate)

1. Go to **Settings → Devices & services → Add integration**.
2. Search for **FTP Media Tagger**.
3. Browse your **autodetected mounted media drives** (`hass.config.media_dirs`, Network Storage SMB/NFS shares, and local SSD/USB mounts under `/media`, `/mnt`, and `/share`), drill into subdirectories step-by-step, and select **`✅ Use this directory`** (or choose **`⌨️ Enter a custom directory path manually…`** to type any path).

No manual camera list or entity mapping is required when your camera filenames or subfolders match your Home Assistant Device or `camera.*` entity names (for example, `"Front Door"`, `"FrontDoor"`, and `"front_door"` all normalize to `"frontdoor"`).

### Automatic Git Configuration Sync (`ftp_media_tagger.yaml` & `git-ha-ppens`)

Home Assistant normally stores UI integration settings inside `/config/.storage/core.config_entries`, which Git backup tools like [`git-ha-ppens`](https://github.com/manuveli/git-ha-ppens) exclude from Git to protect OAuth tokens and secrets belonging to other integrations.

Because FTP Media Tagger stores **zero secrets**, it uses **`<config>/ftp_media_tagger.yaml` as its single source of truth**:
- **100% UI-driven, zero redundancy**: Changing any setting in **Settings → Devices & services → FTP Media Tagger → Configure** writes `<config>/ftp_media_tagger.yaml` atomically while keeping `.storage/core.config_entries` as an empty stub (`data: {}`, `options: {}`).
- **Automatic `git-ha-ppens` tracking & live rollback**: `git-ha-ppens` tracks `<config>/ftp_media_tagger.yaml` out of the box. Rolling back `<config>/ftp_media_tagger.yaml` via `git-ha-ppens` (or editing it on disk) automatically reloads FTP Media Tagger live without restarting Home Assistant.
- **One-click restore on a fresh Home Assistant host**: After restoring `/config` from Git onto a new machine, clicking **Add integration → FTP Media Tagger** detects `<config>/ftp_media_tagger.yaml` and adopts your saved `root_path`, windows, and `camera_overrides` in one click.
- **Seamless `v0.1.x` migration**: Existing `v0.1.x` installations automatically migrate their `.storage` settings into `<config>/ftp_media_tagger.yaml` on startup.

### Options Flow Reference

Open **Settings → Devices & services → FTP Media Tagger → Configure** to tune correlation windows, relocate your upload folder, or manage per-camera overrides:

| Option | Default | Description |
| :--- | :--- | :--- |
| `multi_tag_mode` | `all` | `all`: append every matched tag in priority order (`_person_vehicle`). `priority`: append only the highest-priority tag (`_person`). |
| `include_motion_tag` | `false` | Include generic `motion` binary sensors as a tag (excluded by default so smart AI tags stay clean). |
| `correlation_window_before` | `5` | Seconds before `video_start` to check detection entity states. |
| `correlation_window_after` | `5` | Seconds after `video_end` to check detection entity states. |
| `thumbnail_edge_tolerance_seconds` | `5` | Extra outer tolerance (in seconds) outside `[video_start, video_end]` when matching `.jpg` snapshots. |
| `thumbnail_wait_seconds` | `10` | Maximum wait window if an `.mp4` finishes uploading before its `.jpg` snapshot closes. |
| **Change Root Upload Directory** | `false` | Open the interactive mounted-drive & subfolder browser to move `root_path` to a new storage location. |
| **Per-Camera Overrides** | `{}` | Map a non-matching FTP prefix/folder (e.g. `Cam01`) to a specific HA Device (e.g. `Backyard`), ignore a folder, exclude specific entities, or supply a custom timestamp regex (`(?P<start>...)` / `(?P<end>...)`). |

Canonical tag priority order: `person` > `vehicle` > `pet` > `animal` > `package` > `visitor` > `doorbell` > `motion` (followed alphabetically by any custom detection entity tags).

---

## Compatible Lovelace Gallery Cards

Because FTP Media Tagger preserves your directory tree and produces matching `<stem>[_<tags>].mp4` and `<stem>[_<tags>].jpg` pairs in place, output directories work directly with standard Home Assistant media browser cards:

- [`camera-gallery-card`](https://github.com/TheScubaDiver/camera-gallery-card)
- [`advanced-camera-card`](https://github.com/dermotduffy/advanced-camera-card) (formerly `frigate-hass-card`)
- Home Assistant's built-in [Media Source](https://www.home-assistant.io/integrations/media_source/) browser (and legacy [`gallery-card`](https://github.com/TarheelGrad1998/gallery-card), archived)

---

## Edge Cases & Troubleshooting

- **Camera prefix or subfolder does not match any Home Assistant device**: FTP Media Tagger logs a single clear warning naming the unmatched prefix/folder and leaves its files untouched. Open **Configure > Manage per-camera overrides** to map the prefix/folder to its HA Device or mark it ignored.
- **`.mp4` finishes uploading before `.jpg`**: The pipeline waits up to `thumbnail_wait_seconds` for a matching snapshot. If none arrives before the wait expires, the `.mp4` is finalized immediately and retained in a 5-minute unpaired-video pool; if a late `.jpg` arrives within 5 minutes (and `<final_video_stem>.jpg` does not yet exist), the late `.jpg` is paired and renamed without re-processing the video.
- **Recorder disabled or unavailable**: Correlation automatically falls back to the 10-minute `EVENT_STATE_CHANGED` live state cache.
- **Target filename collision**: Appends `_1`, `_2`, ... to **both** the `.mp4` and its paired `.jpg` so stems always match without overwriting existing files.

---

## Development & Release Automation

### Nix Flake, `nix-shell`, & Validation Gate

Development tools and Home Assistant Core dependencies are pinned reproducibly in `flake.nix` and `flake.lock` (with a `flake-compat` `shell.nix` shim so both Flake and classic `nix-shell` workflows use identical derivations).

Activate the developer shell (providing Home Assistant Core, `pytest-homeassistant-custom-component`, `watchdog`, `ruff`, `mypy`, and `just`):

```bash
# Classic nix-shell (via flake-compat)
nix-shell

# Or Nix Flakes
nix develop
```

Run the full formatting, strict type-checking, linting, structural validation, and pytest suite (enforcing `>= 90%` branch coverage):

```bash
nix-shell --run "just validate"
# or: nix develop --command just validate
```

Available `just` recipes:
- `just format`: Format code with `ruff format` and autofix lint rules with `ruff check --fix`.
- `just lint`: Run `ruff format --check`, `ruff check`, and `mypy --strict custom_components tests`.
- `just test`: Run `pytest` with `--cov-branch --cov-fail-under=90`.
- `just validate`: Execute `lint` and `test` (also enforced by `.githooks/pre-commit` and `.github/workflows/validate.yml`).
- `just setup-github`: Idempotent one-time repository admin setup (`scripts/setup-github.sh`) that configures GitHub Actions PR permissions, repository description, issues, and Marketplace/HACS topics required by `hacs/action` and `release-please`.

### Automated Dependency Updates (Dependabot)

GitHub Dependabot (`.github/dependabot.yml`) runs weekly across three ecosystems using Conventional Commit prefixes:
- `nix`: Updates `flake.lock` inputs (`nixpkgs-unstable` and `flake-compat`).
- `pip`: Updates Python dependency bounds in `pyproject.toml`.
- `github-actions`: Groups and updates GitHub Actions workflow versions.

### Automated Releases (`release-please`)

Releases are automated via `.github/workflows/release-please.yml` (`release-please-config.json` and `.release-please-manifest.json`):
1. Merging Conventional Commits (`feat:`, `fix:`, etc.) into `main` automatically opens or updates a Release PR (`chore(release): release X.Y.Z`) that synchronizes the version across `custom_components/ftp_media_tagger/manifest.json`, `pyproject.toml`, `.release-please-manifest.json`, and `CHANGELOG.md`.
2. Merging the Release PR automatically tags `vX.Y.Z` and publishes the GitHub Release consumed by **Home Assistant Marketplace** and **HACS** (bootstrapping the baseline `v0.1.0` tag and release automatically if no `v*` tag exists yet).
