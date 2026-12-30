# Technical Specification: FTP Media Tagger (`hass-ftp-media-tagger`)

## 1. Overview

**FTP Media Tagger** is a vendor-agnostic Home Assistant Custom Integration (HACS-compatible) that watches a root media directory on a local mounted SSD where IP cameras upload recordings and snapshots via FTP.

Because camera FTP uploads drop Home Assistant's smart detection context (such as `person`, `vehicle`, or `pet`) and often produce `.jpg` snapshots with timestamp offsets or different naming formats from their `.mp4` clips, this integration bridges the gap automatically:

1. Watches a single configured root upload folder (e.g., `/media/cameras`) for completed FTP uploads via Linux `inotify` (`IN_CLOSE_WRITE`).
2. Auto-discovers each camera's subfolder and maps it to its Home Assistant Device and detection entities via HA's Device & Entity Registries.
3. Auto-detects event timestamps from common camera filename patterns (falling back to file `mtime` / close time).
4. Correlates each video's event interval against Home Assistant's `recorder` history / live state cache for that device's detection entities.
5. Appends matched detection tags to the original video filename in place (leaving unmatched videos untagged).
6. Pairs the **latest** matching `.jpg` thumbnail within the video's event interval (or edge tolerance) and renames it to `<final_video_stem>.jpg`, leaving any other thumbnails intact.

---

## 2. Goals & Non-Goals

### Goals
- **Zero-boilerplate setup:** Configure a single root upload directory; auto-discover cameras, detection entities, and filename timestamp formats.
- **Vendor-agnostic:** Works with any IP camera that uploads `.mp4` / `.jpg` files via FTP and any Home Assistant camera integration exposing `binary_sensor` or `event` entities.
- **Non-destructive directory layout:** Preserves the camera's existing folder hierarchy (e.g., `YYYY-MM-DD/` subfolders) and original video filename stem.
- **In-place renaming:** Produces `<stem>[_<tags>].mp4` and `<stem>[_<tags>].jpg` pairs compatible with existing Lovelace cards (`camera-gallery-card`, `advanced-camera-card`, `gallery-card`).
- **Kernel-level upload completion:** Uses `inotify` `IN_CLOSE_WRITE` so files are processed as soon as the FTP server finishes writing and closes the handle.

### Non-Goals
- Running an NVR, RTSP stream recorder, or local AI inference.
- `ffmpeg` frame extraction / transcoding.
- Deleting or cleaning up orphan `.jpg` files (unpaired thumbnails are always kept intact).
- Remote NAS SMB/NFS support or camera clock-drift compensation.
- Building a custom Lovelace frontend card.

---

## 3. Architecture & Data Flow

```text
  IP Camera (FTP)
        │
        ▼  writes .jpg(s) & .mp4 to /media/cameras/<camera>/...
  Mounted Local SSD
        │
        ▼  watchdog (inotify IN_CLOSE_WRITE)
  [Upload Completion Handler]
        │
        ├──► 1. Resolve camera from filename prefix or folder path -> HA Device & entities (cached)
        ├──► 2. Auto-parse timestamp / interval from filename (fallback: mtime)
        ├──► 3. Query HA Recorder / State Cache in [start - pre, end + post]
        ├──► 4. Pair best .jpg (prefer inside video interval, latest timestamp)
        └──► 5. Atomic rename in place:
                  video -> <original_stem>[_<tag1>[_<tag2>]].mp4
                  best thumb -> <final_video_stem>.jpg
                  (other thumbnails & unmatched files left intact)
```

### Key Components (`custom_components/ftp_media_tagger/`)
1. **`__init__.py` & `config_flow.py`**: Integration setup, UI Config Flow (with one-click YAML adoption, mounted-drive autodetection, and interactive folder browsing), and Options Flow.
2. **`yaml_config.py`**: Atomic reader/writer and live `watchdog` reload monitor for `<config_dir>/ftp_media_tagger.yaml` — the single source of truth for user settings so Git backup tools (such as `git-ha-ppens`) version-control and roll back configuration without touching `.storage/core.config_entries`.
3. **`storage_browser.py`**: Autodetects mounted local/network media drives (`hass.config.media_dirs`, `/proc/mounts`, `os.path.ismount`, `/media`, `/mnt`, `/share`) and enumerates subdirectories off the event loop for the interactive Config/Options Flow folder browser.
4. **`discovery.py`**: Resolves each uploaded file to a Home Assistant Device via normalized name matching against HA's Device Registry (`device_registry`) and Entity Registry (`entity_registry`)—first by extracting the camera name prefix from the filename (e.g., `FrontDoor` in `FrontDoor-2026...` or `FrontDoor_00_2026...`), then falling back to non-date folder segments under `root_path`—and automatically extracts detection `binary_sensor` / `event` entities and their tags.
5. **`watcher.py`**: `watchdog` (`Observer`) listening recursively on `root_path`, reacting to `on_closed` (`IN_CLOSE_WRITE`) events emitted when the FTP server closes a finished upload.
6. **`parser.py`**: Built-in library of common IP camera timestamp patterns (e.g., Reolink `YYYYMMDDHHMMSS-YYYYMMDDHHMMSS` interval, single `YYYYMMDDHHMMSS`, `YYYY-MM-DD_HH-mm-ss`, Dahua/Hikvision/Amcrest formats), with `mtime` fallback.
7. **`correlator.py`**: Queries Home Assistant's `recorder` history (with live `EVENT_STATE_CHANGED` cache fallback) for the camera's auto-discovered entities over `[start - pre, end + post]`.
8. **`pairer.py`**: Matches `.mp4` and `.jpg` files per camera using video interval + edge tolerance, preferring thumbnails inside the video interval and selecting the **latest** matching thumbnail.
9. **`renamer.py`**: Performs atomic in-place renames (`os.replace`) and tracks processed files in HA `.storage` (`Store`) for idempotency.

---

## 4. Auto-Discovery & Minimal Configuration

### 4.1 Auto-Discovery from `root_path`
1. **Filename Prefix & Folder -> HA Devices (Two-Hop Registry Lookup):**
   - **Step 1 — Resolve Camera Name to HA Device:**
     - Extract the leading camera name before the channel/timestamp delimiter (e.g., `Front Door` from `Front Door_00_20261218201420.jpg` or `FrontDoor-20261218201500-...`).
     - Normalize both the extracted name and HA Device names (`name_by_user` / `name` in `device_registry`, plus associated `camera.*` entity IDs) by lowercasing and stripping spaces, underscores, hyphens, and punctuation (so `"Front Door"`, `"FrontDoor"`, and `"front_door"` all normalize to `"frontdoor"`).
     - **Fallback:** If the filename has no recognizable camera prefix or doesn't match a device, apply the same normalized matching to non-date folder segments under `root_path` (skipping `YYYY-MM-DD`).
     - Users can optionally override or ignore a camera/folder in the UI Options Flow (e.g., if FTP uses `Cam01` while HA calls it `Backyard`).
   - **Step 2 — Resolve HA Device to Detection Entities:**
     - Once the `device_id` is matched, query `entity_registry` (`async_entries_for_device`) for all enabled `binary_sensor` and `event` entities on that Device—e.g., `binary_sensor.front_door_person`, `binary_sensor.front_door_vehicle`—rather than guessing entity IDs by string manipulation.
2. **HA Entities -> Detection Tags:**
   - For each matched HA Device, the integration inspects all enabled `binary_sensor` and `event` entities:
     - Uses the entity's `translation_key` (e.g., `person`, `vehicle`, `pet`, `animal`, `package`, `visitor`, `doorbell`) or `entity_id` suffix to derive the tag automatically—no per-vendor map needed.
     - Generic `motion` / `connectivity` / `problem` sensors are excluded by default so AI detection tags stay clean (configurable in Options).
3. **Filename Timestamps:**
   - `parser.py` tests built-in timestamp regexes in specificity order:
     1. Interval pattern: two timestamps (e.g., `(?P<start>\d{14})-(?P<end>\d{14})`) -> yields both `video_start` and `video_end`.
     2. Single timestamp: `(?P<start>\d{14})` or `YYYY-MM-DD_HH-mm-ss` -> yields `video_start` (and `video_end = video_start` unless updated).
     3. Fallback: file `mtime`.

### 4.2 Configuration Schema

#### Required
| Field | Type | Description |
| :--- | :--- | :--- |
| `root_path` | `string` | Root directory where cameras upload via FTP (e.g., `/media/cameras`). |

#### Optional (with sensible defaults)
| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `multi_tag_mode` | `enum(all, priority)` | `all` | `all`: append all matched tags (`_person_vehicle`). `priority`: append only the highest-priority tag. |
| `include_motion_tag` | `bool` | `false` | Whether to include generic `motion` binary sensors as a tag. |
| `correlation_window_before` | `int` | `5` | Seconds before `video_start` to check HA entity states. |
| `correlation_window_after` | `int` | `5` | Seconds after `video_end` to check HA entity states. |
| `thumbnail_edge_tolerance_seconds` | `int` | `5` | Extra tolerance outside `[video_start, video_end]` when matching `.jpg`s. |
| `thumbnail_wait_seconds` | `int` | `10` | Wait window if `.mp4` closes before its `.jpg` finishes uploading. |
| `camera_overrides` | `dict` | `{}` | Optional per-folder overrides (device mapping, excluded entities, custom regex). |

### 4.3 Mounted Media Drive Autodetection & Interactive Folder Browser

Because Home Assistant's UI selector system does not expose a native server-side directory dialog, `storage_browser.py` and `config_flow.py` provide an interactive server-side folder browser:

1. **Autodetected Media Roots (`discover_media_roots`):**
   - Aggregates accessible directories from `hass.config.media_dirs` (including `/media` and Home Assistant OS / Supervised Network Storage shares), active non-virtual mounts in `/proc/mounts` under `/media`, `/mnt`, `/share`, and `/run/media`, and `os.path.ismount` checks on `/media/*`, `/mnt/*`, and `/share/*`.
   - Annotates mounted filesystems (for example, `ext4`, `xfs`, `btrfs`, `vfat`, `exfat`, `ntfs`, `cifs`, `nfs`, `nfs4`) with explicit mounted-drive labels in the UI.
2. **Step-by-Step Folder Drill-Down (`browse_folder` & `manual_path`):**
   - At each directory level, presents a single-select action list off the event loop:
     - **Select current directory** (`root_path = current_dir`, validating read/write/execute access).
     - **Drill into child subdirectory** (non-hidden subdirectories sorted alphabetically, skipping filesystem housekeeping directories such as `lost+found`, `@eaDir`, and `#recycle`, and badging mounted subdirectories).
     - **Navigate up (`..`)** to the parent directory or back to the detected media roots list.
     - **Enter custom path manually** (`TextSelector` escape hatch for arbitrary paths outside detected media roots, guarded by protected-directory validation).
   - **Path Safety & Boundary Validation:**
     - Browser `open:` and `select:` actions verify that the resolved target directory remains within the autodetected media roots (or the entry's active root hierarchy) as defense-in-depth alongside selector schema validation.
     - Both browser selection and manual path entry reject protected OS system directories (`/`, `/bin`, `/boot`, `/dev`, `/etc`, `/lib`, `/lib64`, `/proc`, `/root`, `/sbin`, `/sys`, `/usr`) and Home Assistant's `<config_dir>` root / internal system folders (`.storage`, `custom_components`, `.git`, `deps`, `blueprints`, `tts`), while permitting dedicated media subdirectories such as `<config_dir>/media` or `<config_dir>/www`.
   - Available during initial setup (`ConfigFlow`) and from `OptionsFlow` ("Change root upload directory") so users can relocate storage drives without deleting and recreating the integration.

### 4.4 Single-Source-of-Truth YAML Persistence (`ftp_media_tagger.yaml`) & Git Sync

Home Assistant stores standard `ConfigEntry` payloads in `.storage/core.config_entries`, which Git configuration backup integrations (such as `git-ha-ppens`) exclude by default to avoid committing OAuth tokens and secrets from other integrations. Because FTP Media Tagger stores zero secrets:

1. **Single Source of Truth (`<config_dir>/ftp_media_tagger.yaml`):**
   - All user configuration (`root_path`, tag mode, correlation windows, thumbnail tolerances, and `camera_overrides`) is persisted atomically (`tmp` + `os.replace`) in `<config_dir>/ftp_media_tagger.yaml`.
   - Single-instance setups write a clean, flat top-level YAML mapping; multi-instance setups automatically store an `entries:` list keyed by `entry_id` / `root_path`.
   - The Home Assistant `ConfigEntry` in `.storage/core.config_entries` remains a minimal stub (`data={}`, `options={}`, `unique_id=<resolved_root_path>`), eliminating dual-source redundancy while keeping 100% UI configurability under **Settings → Devices & services**.
2. **Automatic `v0.1.x` Migration & Fresh Git-Restore Adoption:**
   - **Upgrade migration:** On `async_setup_entry`, if a legacy `v0.1.x` `ConfigEntry` carries settings in `entry.data` or `entry.options`, they are migrated atomically into `ftp_media_tagger.yaml` and cleared from `entry.data` / `entry.options`. If a preexisting `ftp_media_tagger.yaml` already exists on disk during migration, inline `entry.data` / `entry.options` fields take precedence over conflicting keys, and any corrupt/unparseable preexisting YAML is logged as a warning and overwritten cleanly with the validated configuration.
   - **Fresh Git restore:** When opening **Add Integration → FTP Media Tagger** on a freshly restored Home Assistant host where an unclaimed `ftp_media_tagger.yaml` already exists in `<config_dir>`, Config Flow offers one-click adoption of all saved settings and `camera_overrides`.
3. **Live Reload on External Git Rollbacks (`git-ha-ppens`):**
   - A lightweight non-recursive `watchdog` watcher monitors `<config_dir>` for changes (`on_closed`, `on_modified`, `on_moved`) targeting `ftp_media_tagger.yaml`.
   - UI saves record the written SHA-256 content digest so self-writes do not trigger duplicate reloads; external modifications (such as `git-ha-ppens` rollbacks or `git pull`) whose digest differs and whose YAML validates cleanly trigger `hass.config_entries.async_reload(entry.entry_id)` automatically. Invalid manual YAML edits log an actionable error while keeping the running media watcher active.

---

## 5. Detailed Processing Rules

### 5.1 Filename & Tagging Rules
- **Original stem preserved:** Given `FrontDoor-20261218201500-20261218201520.mp4`:
  - Matched `person` and `vehicle` (`multi_tag_mode: all`):
    -> `FrontDoor-20261218201500-20261218201520_person_vehicle.mp4`
  - **No entity matched:**
    -> Remains `FrontDoor-20261218201500-20261218201520.mp4` (untagged).
- **Thumbnail renaming:**
  - Only the **single selected best `.jpg`** is renamed to `<final_video_stem>.jpg` in the same directory as the `.mp4`.
  - Any other `.jpg` files from the same event (or unpaired orphan `.jpg`s) are **left intact**.

### 5.2 Interval-Based Thumbnail Matching (Multiple Thumbnails)
Because a camera may upload multiple `.jpg` snapshots during a single video's recording window:
1. Candidate `.jpg`s for a video are those whose timestamp falls within `[video_start - thumbnail_edge_tolerance_seconds, video_end + thumbnail_edge_tolerance_seconds]`.
2. **Selection priority:**
   1. **Inside or at the edge of `[video_start, video_end]`** is preferred over candidates only in the outer `±thumbnail_edge_tolerance_seconds` margin.
   2. Among candidates in the preferred tier, pick the **latest timestamp** (`max(jpg_ts)`).
3. **Upload ordering:**
   - Settled `.jpg`s stay in the per-camera in-memory pending pool for a bounded 5-minute TTL until matched to an `.mp4`.
   - When an `.mp4` closes (`IN_CLOSE_WRITE`), it checks the pending pool immediately; if no `.jpg` is present yet, it waits up to `thumbnail_wait_seconds` before finalizing without a thumbnail.
   - Finalized `.mp4`s that completed without a thumbnail are retained as match targets in an in-memory unpaired-video pool for the same 5-minute TTL (storing their parsed interval and `<final_video_stem>`). If a late `.jpg` arrives within that TTL and matches the video's interval/edge window—and `<final_video_stem>.jpg` does not already exist on disk—the `.mp4` itself is not re-processed, while the late `.jpg` is renamed to `<final_video_stem>.jpg`, recorded in `.storage/ftp_media_tagger`, and the video is removed from the unpaired pool.

### 5.3 Idempotency
- Processed relative file paths (final `.mp4`s and paired `<final_video_stem>.jpg`s) are persisted via Home Assistant's `helpers.storage.Store` (`.storage/ftp_media_tagger`) with processing timestamps, bounded by TTL/max-entry pruning so the store cannot grow unbounded.
- Before processing any `IN_CLOSE_WRITE` event, check `.storage/ftp_media_tagger` and whether the filename stem already ends with a known tag suffix; already-processed `.mp4`s and already-paired `.jpg`s are skipped.
- Skipping a processed `.mp4` prevents re-tagging or renaming the video itself, while still allowing a newly arrived (unprocessed) late `.jpg` to match an unpaired video entry in the 5-minute in-memory pool (§5.2).

---

## 6. Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
| :--- | :--- |
| **Camera name/folder doesn't match HA device** | Log a clear warning and allow manual device mapping in the integration's Options Flow. |
| **Filename collision on rename** | If `<target>.mp4` already exists, append a short counter (`_1`, `_2`) to both `.mp4` and its paired `.jpg` rather than overwriting. |
| **Recorder disabled or slow** | Fall back to in-memory recent state cache (last 10 minutes) maintained via `EVENT_STATE_CHANGED`. |
| **Subfolders created by camera (`YYYY-MM-DD/`)** | `watchdog` watches recursively; camera identity is resolved from the filename prefix or non-date folder segments under `root_path`, and renames stay in the file's existing subfolder. |

---

## 7. Testing & Verification Plan

1. **Unit Tests (`pytest` + `pytest-homeassistant-custom-component`):**
   - Auto-discovery of camera filename prefixes & subfolders -> HA Device Registry -> entity tag extraction.
   - Auto-parsing of Reolink interval filenames, single-timestamp filenames, and `mtime` fallback.
   - Multi-thumbnail selection: preferring thumbnails inside `[video_start, video_end]` over outer edge tolerance, and choosing the **latest** thumbnail while leaving others intact.
   - Tagging (`all`, `priority`, untagged) and idempotency.
2. **Integration Tests:**
   - Simulated `IN_CLOSE_WRITE` events for `.jpg` before `.mp4` and `.mp4` before `.jpg`.
   - Mocked HA recorder history + `EVENT_STATE_CHANGED` cache fallback.
3. **Validation:**
   - `hassfest`, `hacs` validation, `ruff`, `mypy`, and `pytest`.
