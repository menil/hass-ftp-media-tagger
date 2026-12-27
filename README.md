# FTP Media Tagger (`hass-ftp-media-tagger`)

**FTP Media Tagger** is a vendor-agnostic [Home Assistant](https://www.home-assistant.io/) Custom Integration (HACS-compatible) that watches a local mounted FTP upload directory where IP cameras write `.mp4` recordings and `.jpg` snapshots, correlates each clip against Home Assistant's smart detection history, tags video filenames in place, and pairs the best thumbnail automatically.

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

---

## Architecture & Data Flow

```mermaid
flowchart TD
    Cam["IP Camera (FTP Upload)"] -->|"writes .jpg(s) & .mp4"| SSD["Mounted Local SSD (/media/cameras/...)"]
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

### Option 1: HACS (Recommended)

1. Open **HACS** in Home Assistant.
2. Click the three-dot menu in the top-right corner and select **Custom repositories**.
3. Add `https://github.com/menil/hass-ftp-media-tagger` with category **Integration**.
4. Install **FTP Media Tagger** and restart Home Assistant.

### Option 2: Manual Installation

1. Copy `custom_components/ftp_media_tagger/` into your Home Assistant `<config>/custom_components/ftp_media_tagger/` directory.
2. Restart Home Assistant.

---

## Configuration

### Initial Setup (Zero Boilerplate)

1. Go to **Settings > Devices & services > Add integration**.
2. Search for **FTP Media Tagger**.
3. Enter your **Root FTP upload directory** (default: `/media/cameras`).

No YAML, camera list, or entity mapping is required when your camera filenames or subfolders match your Home Assistant Device or `camera.*` entity names (for example, `"Front Door"`, `"FrontDoor"`, and `"front_door"` all normalize to `"frontdoor"`).

### Options Flow Reference

Open **Settings > Devices & services > FTP Media Tagger > Configure** to tune correlation windows, tag selection, or per-camera overrides:

| Option | Default | Description |
| :--- | :--- | :--- |
| `multi_tag_mode` | `all` | `all`: append every matched tag in priority order (`_person_vehicle`). `priority`: append only the highest-priority tag (`_person`). |
| `include_motion_tag` | `false` | Include generic `motion` binary sensors as a tag (excluded by default so smart AI tags stay clean). |
| `correlation_window_before` | `5` | Seconds before `video_start` to check detection entity states. |
| `correlation_window_after` | `5` | Seconds after `video_end` to check detection entity states. |
| `thumbnail_edge_tolerance_seconds` | `5` | Extra outer tolerance (in seconds) outside `[video_start, video_end]` when matching `.jpg` snapshots. |
| `thumbnail_wait_seconds` | `10` | Maximum wait window if an `.mp4` finishes uploading before its `.jpg` snapshot closes. |
| **Per-Camera Overrides** | `{}` | Map a non-matching FTP prefix/folder (e.g. `Cam01`) to a specific HA Device (e.g. `Backyard`), ignore a folder, exclude specific entities, or supply a custom timestamp regex (`(?P<start>...)` / `(?P<end>...)`). |

Canonical tag priority order: `person` > `vehicle` > `pet` > `animal` > `package` > `visitor` > `doorbell` > `motion` (followed alphabetically by any custom detection entity tags).

---

## Compatible Lovelace Gallery Cards

Because FTP Media Tagger preserves your directory tree and produces matching `<stem>[_<tags>].mp4` and `<stem>[_<tags>].jpg` pairs in place, output directories work directly with standard Home Assistant media browser cards:

- [`camera-gallery-card`](https://github.com/AlexxIT/WebRTC) / Home Assistant Media Source galleries
- [`advanced-camera-card`](https://github.com/dermotduffy/advanced-camera-card) (formerly `frigate-hass-card`)
- [`gallery-card`](https://github.com/TarheelGrad1998/gallery-card)

---

## Edge Cases & Troubleshooting

- **Camera prefix or subfolder does not match any Home Assistant device**: FTP Media Tagger logs a single clear warning naming the unmatched prefix/folder and leaves its files untouched. Open **Configure > Manage per-camera overrides** to map the prefix/folder to its HA Device or mark it ignored.
- **`.mp4` finishes uploading before `.jpg`**: The pipeline waits up to `thumbnail_wait_seconds` for a matching snapshot. If none arrives before the wait expires, the `.mp4` is finalized immediately and retained in a 5-minute unpaired-video pool; if a late `.jpg` arrives within 5 minutes (and `<final_video_stem>.jpg` does not yet exist), the late `.jpg` is paired and renamed without re-processing the video.
- **Recorder disabled or unavailable**: Correlation automatically falls back to the 10-minute `EVENT_STATE_CHANGED` live state cache.
- **Target filename collision**: Appends `_1`, `_2`, ... to **both** the `.mp4` and its paired `.jpg` so stems always match without overwriting existing files.

---

## Development & Validation

### Nix Shell & Validation Gate

Activate the pinned Nix developer shell (which provides Home Assistant Core, `pytest-homeassistant-custom-component`, `watchdog`, `ruff`, `mypy`, and `just`):

```bash
nix-shell
```

Run the full formatting, strict type-checking, linting, structural validation, and pytest suite (enforcing `>= 90%` branch coverage):

```bash
nix-shell --run "just validate"
```

Available `just` recipes:
- `just format`: Format code with `ruff format` and autofix lint rules with `ruff check --fix`.
- `just lint`: Run `ruff format --check`, `ruff check`, and `mypy --strict custom_components tests`.
- `just test`: Run `pytest` with `--cov-branch --cov-fail-under=90`.
- `just validate`: Execute `lint` and `test` (also enforced by `.githooks/pre-commit` and `.github/workflows/validate.yml`).
