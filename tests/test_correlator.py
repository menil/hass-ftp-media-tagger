"""Unit tests for detection state correlator (Recorder + live cache fallback)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State

from custom_components.ftp_media_tagger.const import (
    LIVE_STATE_CACHE_TTL_SECONDS,
    MultiTagMode,
)
from custom_components.ftp_media_tagger.correlator import (
    StateCorrelator,
    _parse_event_firing_timestamp,
    _query_recorder_period_sync,
    sort_and_select_tags,
)
from custom_components.ftp_media_tagger.models import (
    DetectionEntityInfo,
    IntegrationOptions,
)


def test_sort_and_select_tags_and_timestamp_parsing() -> None:
    """Verify canonical priority ordering, custom tag sorting, and mode selection."""
    tags = {"motion", "zebra_custom", "vehicle", "person", "alpha_custom"}
    assert sort_and_select_tags(tags, MultiTagMode.ALL) == (
        "person",
        "vehicle",
        "motion",
        "alpha_custom",
        "zebra_custom",
    )
    assert sort_and_select_tags(tags, MultiTagMode.PRIORITY) == ("person",)
    assert sort_and_select_tags(set(), MultiTagMode.ALL) == ()

    assert _parse_event_firing_timestamp("") is None
    assert _parse_event_firing_timestamp(STATE_UNAVAILABLE) is None
    assert _parse_event_firing_timestamp("not-a-timestamp") is None
    assert _parse_event_firing_timestamp("2026-12-18T20:15:00") == datetime(
        2026, 12, 18, 20, 15, 0, tzinfo=UTC
    )


async def test_live_cache_fallback_binary_and_event_boundaries(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify live EVENT_STATE_CHANGED correlation when recorder is disabled."""
    base_time = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    with freeze_time(base_time) as freezer:
        # Seed an already-ON sensor before correlator starts.
        hass.states.async_set("binary_sensor.cam_person", STATE_ON)
        await hass.async_block_till_done()

        options = IntegrationOptions(
            root_path=tmp_path,
            correlation_window_before=5,
            correlation_window_after=5,
            multi_tag_mode=MultiTagMode.ALL,
        )
        correlator = StateCorrelator(hass, options)
        correlator.async_start()
        correlator.async_start()  # Idempotent second call.

        # Entity removal (new_state=None), unrelated domain, and duplicate ignored.
        hass.states.async_set("binary_sensor.removed", STATE_OFF)
        hass.states.async_remove("binary_sensor.removed")
        hass.states.async_set("sensor.cam_temp", "21.5")
        hass.states.async_set(
            "binary_sensor.cam_person", STATE_ON, {"friendly_name": "Person"}
        )

        # Vehicle turns ON at +2s then OFF at +6s (inside [base - 5s, base + 25s]).
        freezer.move_to(base_time + timedelta(seconds=2))
        hass.states.async_set("binary_sensor.cam_vehicle", STATE_ON)
        await hass.async_block_till_done()

        freezer.move_to(base_time + timedelta(seconds=6))
        hass.states.async_set("binary_sensor.cam_vehicle", STATE_OFF)

        # Event entity fires inside window.
        event_ts = (base_time + timedelta(seconds=3)).isoformat()
        hass.states.async_set("event.cam_doorbell", event_ts)
        # Same event timestamp updated with attribute change is ignored.
        hass.states.async_set("event.cam_doorbell", event_ts, {"event_type": "ring"})
        hass.states.async_set("event.cam_invalid", STATE_UNAVAILABLE)
        hass.states.async_set("binary_sensor.cam_person_dup", STATE_ON)
        await hass.async_block_till_done()

        # Sensor turning ON strictly after query_end (+40s) misses [0s, +20s].
        freezer.move_to(base_time + timedelta(seconds=40))
        hass.states.async_set("binary_sensor.cam_late_pet", STATE_ON)
        await hass.async_block_till_done()

        entities = (
            DetectionEntityInfo("binary_sensor.cam_person", "binary_sensor", "person"),
            DetectionEntityInfo(
                "binary_sensor.cam_person_dup", "binary_sensor", "person"
            ),
            DetectionEntityInfo(
                "binary_sensor.cam_vehicle", "binary_sensor", "vehicle"
            ),
            DetectionEntityInfo("binary_sensor.cam_late_pet", "binary_sensor", "pet"),
            DetectionEntityInfo("event.cam_doorbell", "event", "doorbell"),
            DetectionEntityInfo("event.cam_invalid", "event", "visitor"),
        )

        assert await correlator.async_correlate((), base_time, base_time) == ()

        tags = await correlator.async_correlate(
            entities,
            base_time,
            base_time + timedelta(seconds=20),
        )
        # Deduplicated person + vehicle + doorbell in canonical priority order.
        assert tags == ("person", "vehicle", "doorbell")

        # Query a later window [120s, 130s] where vehicle is OFF and doorbell is old,
        # while person and late_pet remain ON.
        freezer.move_to(base_time + timedelta(seconds=130))
        future_start = base_time + timedelta(seconds=120)
        future_end = future_start + timedelta(seconds=10)
        future_tags = await correlator.async_correlate(
            entities,
            future_start,
            future_end,
        )
        assert future_tags == ("person", "pet")

        correlator.async_stop()
        correlator.async_stop()  # Idempotent second stop.


async def test_recorder_query_merging_and_error_fallback(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify recorder history querying, merging with live cache, and error fallback."""
    t0 = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    with freeze_time(t0) as freezer:
        hass.config.components.add("recorder")

        options = IntegrationOptions(
            root_path=tmp_path,
            multi_tag_mode=MultiTagMode.PRIORITY,
        )
        correlator = StateCorrelator(hass, options)
        correlator.async_start()

        entities = (
            DetectionEntityInfo("binary_sensor.cam_pet", "binary_sensor", "pet"),
            DetectionEntityInfo("binary_sensor.cam_person", "binary_sensor", "person"),
            DetectionEntityInfo("event.cam_package", "event", "package"),
        )

        rec_pet_on = State(
            "binary_sensor.cam_pet",
            STATE_ON,
            last_changed=t0 - timedelta(seconds=20),
        )
        rec_pet_off = State(
            "binary_sensor.cam_pet",
            STATE_OFF,
            last_changed=t0 + timedelta(seconds=2),
        )
        rec_pkg = State(
            "event.cam_package",
            (t0 + timedelta(seconds=1)).isoformat(),
            last_changed=t0 + timedelta(seconds=1),
        )

        fake_instance = MagicMock()

        async def fake_executor_job(func: object, *args: object) -> object:
            return func(*args)  # type: ignore[operator]

        fake_instance.async_add_executor_job.side_effect = fake_executor_job

        def fake_state_changes(
            _hass: HomeAssistant,
            _start: datetime,
            _end: datetime,
            entity_id: str | None = None,
            **_kwargs: object,
        ) -> dict[str, list[State]]:
            mapping = {
                "binary_sensor.cam_pet": [rec_pet_on, rec_pet_off],
                "event.cam_package": [rec_pkg],
            }
            if entity_id and entity_id in mapping:
                return {entity_id: mapping[entity_id]}
            return {}

        with (
            patch(
                "homeassistant.helpers.recorder.get_instance",
                return_value=fake_instance,
            ),
            patch(
                "homeassistant.components.recorder.history.state_changes_during_period",
                side_effect=fake_state_changes,
            ),
        ):
            raw = _query_recorder_period_sync(
                hass,
                t0 - timedelta(seconds=5),
                t0 + timedelta(seconds=25),
                [e.entity_id for e in entities],
            )
            assert set(raw.keys()) == {
                "binary_sensor.cam_pet",
                "event.cam_package",
            }

            matched = await correlator.async_correlate(
                entities, t0, t0 + timedelta(seconds=10)
            )
            assert matched == ("pet",)

        # 2. Live cache transition (person=ON uncommitted) + recorder error fallback.
        freezer.move_to(t0 + timedelta(seconds=5))
        hass.states.async_set("binary_sensor.cam_person", STATE_ON)
        await hass.async_block_till_done()

        with patch(
            "homeassistant.helpers.recorder.get_instance",
            side_effect=RuntimeError("sqlite database is locked"),
        ):
            caplog.clear()
            fallback_matched = await correlator.async_correlate(
                entities, t0, t0 + timedelta(seconds=10)
            )
            assert fallback_matched == ("person",)
            assert "falling back to live state cache" in caplog.text

        correlator.async_stop()


async def test_ttl_pruning_and_current_state_fallback(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify 10-minute TTL eviction preserves long-lived ON and drops stale OFF."""
    t0 = datetime(2026, 12, 18, 20, 0, 0, tzinfo=UTC)
    with freeze_time(t0) as freezer:
        correlator = StateCorrelator(
            hass,
            IntegrationOptions(root_path=tmp_path),
        )
        correlator.async_start()

        # Record a short ON->OFF sensor, an event, and a long-lived ON sensor.
        hass.states.async_set("binary_sensor.short_lived", STATE_ON)
        hass.states.async_set("binary_sensor.long_lived", STATE_ON)
        hass.states.async_set("event.old_ring", t0.isoformat())
        await hass.async_block_till_done()

        freezer.move_to(t0 + timedelta(seconds=5))
        hass.states.async_set("binary_sensor.short_lived", STATE_OFF)
        await hass.async_block_till_done()

        # Advance past LIVE_STATE_CACHE_TTL_SECONDS (600s -> 700s).
        t_later = t0 + timedelta(seconds=LIVE_STATE_CACHE_TTL_SECONDS + 100)
        freezer.move_to(t_later)

        # Entity never seen by listener but present in hass.states still evaluates.
        untracked_correlator = StateCorrelator(
            hass,
            IntegrationOptions(root_path=tmp_path),
        )
        hass.states.async_set("binary_sensor.untracked_on", STATE_ON)

        entities = (
            DetectionEntityInfo(
                "binary_sensor.short_lived", "binary_sensor", "vehicle"
            ),
            DetectionEntityInfo("binary_sensor.long_lived", "binary_sensor", "person"),
            DetectionEntityInfo("event.old_ring", "event", "doorbell"),
        )
        tags = await correlator.async_correlate(
            entities, t_later - timedelta(seconds=10), t_later
        )
        assert tags == ("person",)

        untracked_tags = await untracked_correlator.async_correlate(
            (
                DetectionEntityInfo(
                    "binary_sensor.untracked_on", "binary_sensor", "animal"
                ),
                DetectionEntityInfo(
                    "binary_sensor.nonexistent", "binary_sensor", "pet"
                ),
            ),
            t_later - timedelta(seconds=5),
            t_later + timedelta(seconds=10),
        )
        assert untracked_tags == ("animal",)

        correlator.async_stop()
