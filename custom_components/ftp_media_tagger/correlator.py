"""Detection state correlator using Home Assistant Recorder and live cache."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.util import dt as dt_util

from .const import (
    CANONICAL_TAG_PRIORITY,
    DETECTION_ENTITY_DOMAINS,
    LIVE_STATE_CACHE_TTL_SECONDS,
    MultiTagMode,
)
from .models import DetectionEntityInfo, IntegrationOptions

_LOGGER = logging.getLogger(__name__)

_CANONICAL_INDEX: dict[str, int] = {
    tag: idx for idx, tag in enumerate(CANONICAL_TAG_PRIORITY)
}


def sort_and_select_tags(
    matched_tags: set[str],
    mode: MultiTagMode,
) -> tuple[str, ...]:
    """Order matched tags by canonical priority (then alphabetical) and apply mode."""
    if not matched_tags:
        return ()

    ordered = sorted(
        matched_tags,
        key=lambda tag: (
            0 if tag in _CANONICAL_INDEX else 1,
            _CANONICAL_INDEX.get(tag, 0),
            tag,
        ),
    )
    if mode is MultiTagMode.PRIORITY:
        return (ordered[0],)
    return tuple(ordered)


def _parse_event_firing_timestamp(raw_state: str) -> datetime | None:
    """Parse an HA event entity's ISO-8601 state value into a UTC datetime."""
    if not raw_state or raw_state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    parsed = dt_util.parse_datetime(raw_state)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(slots=True)
class _BinaryEntityCache:
    """Cohesive per-entity buffer combining last pre-cutoff state and live deque."""

    prior: tuple[datetime, str] | None = None
    transitions: deque[tuple[datetime, str]] = field(default_factory=deque)

    def prune(self, cutoff: datetime) -> bool:
        """Advance prior up to cutoff; return True while entry remains relevant."""
        while self.transitions and self.transitions[0][0] < cutoff:
            self.prior = self.transitions.popleft()
        if self.transitions:
            return True
        if self.prior is None:
            return False
        prior_ts, prior_state = self.prior
        return prior_ts >= cutoff or prior_state == STATE_ON


def _build_binary_timeline(
    raw_points: Iterable[tuple[datetime, str]],
) -> list[tuple[datetime, str]]:
    """Sort and deduplicate merged recorder, prior, and live state points."""
    deduped: list[tuple[datetime, str]] = []
    for ts, state_val in sorted(raw_points, key=lambda item: item[0]):
        if deduped and deduped[-1] == (ts, state_val):
            continue
        deduped.append((ts, state_val))
    return deduped


def _binary_timeline_matches_window(
    timeline: Sequence[tuple[datetime, str]],
    query_start: datetime,
    query_end: datetime,
) -> bool:
    """Return True if STATE_ON overlaps [query_start, query_end] at any point."""
    for index, (point_time, state_val) in enumerate(timeline):
        if state_val != STATE_ON:
            continue
        if point_time > query_end:
            continue
        next_time = timeline[index + 1][0] if index + 1 < len(timeline) else None
        if next_time is None or next_time >= query_start:
            return True
    return False


def _query_recorder_period_sync(
    hass: HomeAssistant,
    query_start: datetime,
    query_end: datetime,
    entity_ids: Sequence[str],
) -> dict[str, list[State]]:
    """Run synchronous recorder history queries inside the recorder executor."""
    from homeassistant.components.recorder import history

    combined: dict[str, list[State]] = {}
    for entity_id in entity_ids:
        rows = history.state_changes_during_period(
            hass,
            query_start,
            query_end,
            entity_id=entity_id,
            no_attributes=True,
            include_start_time_state=True,
        )
        if entity_id in rows:
            combined[entity_id] = rows[entity_id]
    return combined


class StateCorrelator:
    """Correlates video intervals against Recorder history and live state cache."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: IntegrationOptions,
        *,
        clock: Callable[[], datetime] = dt_util.utcnow,
    ) -> None:
        """Initialize bounded 10-minute live caches for binary_sensor and event."""
        self._hass = hass
        self._options = options
        self._clock = clock
        self._binary_cache: dict[str, _BinaryEntityCache] = {}
        self._event_firings: dict[str, deque[datetime]] = {}
        self._unsub_state_changed: CALLBACK_TYPE | None = None

    @callback
    def clear_live_cache(self) -> None:
        """Clear all in-memory live state buffers."""
        self._binary_cache.clear()
        self._event_firings.clear()

    @callback
    def async_start(self) -> None:
        """Seed initial active states and subscribe to EVENT_STATE_CHANGED."""
        if self._unsub_state_changed is not None:
            return

        for state in self._hass.states.async_all(DETECTION_ENTITY_DOMAINS):
            self._record_state_snapshot(None, state)

        self._unsub_state_changed = self._hass.bus.async_listen(
            EVENT_STATE_CHANGED,
            self._handle_state_changed,
        )

    @callback
    def async_stop(self) -> None:
        """Unsubscribe from EVENT_STATE_CHANGED and clear live state buffers."""
        if self._unsub_state_changed is not None:
            self._unsub_state_changed()
            self._unsub_state_changed = None
        self.clear_live_cache()

    @callback
    def _handle_state_changed(
        self,
        event: Event[EventStateChangedData],
    ) -> None:
        """Record live binary_sensor and event transitions into the 10m cache."""
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        old_state = event.data.get("old_state")
        self._record_state_snapshot(old_state, new_state)

    @callback
    def _record_state_snapshot(
        self,
        old_state: State | None,
        new_state: State,
    ) -> None:
        """Insert a state transition into the bounded per-entity deque."""
        domain = new_state.domain
        if domain not in DETECTION_ENTITY_DOMAINS:
            return

        now = self._clock()
        self._prune_stale(now)

        entity_id = new_state.entity_id
        changed_at = new_state.last_changed.astimezone(UTC)

        if domain == "binary_sensor":
            if old_state is not None and old_state.state == new_state.state:
                return
            entry_cache = self._binary_cache.setdefault(entity_id, _BinaryEntityCache())
            entry_cache.transitions.append((changed_at, new_state.state))
            return

        # Domain == "event": state value is an ISO-8601 firing timestamp.
        if old_state is not None and old_state.state == new_state.state:
            return
        fired_at = _parse_event_firing_timestamp(new_state.state)
        if fired_at is None:
            return
        cutoff = now - timedelta(seconds=LIVE_STATE_CACHE_TTL_SECONDS)
        if fired_at >= cutoff:
            event_deque = self._event_firings.setdefault(entity_id, deque())
            event_deque.append(fired_at)

    @callback
    def _prune_stale(self, now: datetime) -> None:
        """Evict live cache entries older than LIVE_STATE_CACHE_TTL_SECONDS."""
        cutoff = now - timedelta(seconds=LIVE_STATE_CACHE_TTL_SECONDS)

        stale_binary = [
            entity_id
            for entity_id, entry_cache in self._binary_cache.items()
            if not entry_cache.prune(cutoff)
        ]
        for entity_id in stale_binary:
            del self._binary_cache[entity_id]

        empty_events: list[str] = []
        for entity_id, firings in self._event_firings.items():
            while firings and firings[0] < cutoff:
                firings.popleft()
            if not firings:
                empty_events.append(entity_id)
        for entity_id in empty_events:
            del self._event_firings[entity_id]

    async def _async_fetch_recorder_states(
        self,
        query_start: datetime,
        query_end: datetime,
        entity_ids: Sequence[str],
    ) -> dict[str, list[State]]:
        """Query HA Recorder history when recorder is loaded, falling back on error."""
        if "recorder" not in self._hass.config.components:
            return {}

        try:
            from homeassistant.helpers.recorder import get_instance

            recorder_instance = get_instance(self._hass)
            return await recorder_instance.async_add_executor_job(
                _query_recorder_period_sync,
                self._hass,
                query_start,
                query_end,
                list(entity_ids),
            )
        except Exception as err:
            _LOGGER.warning(
                "Recorder query failed (%s); falling back to live state cache",
                err,
            )
            return {}

    def _evaluate_binary_sensor(
        self,
        entity_id: str,
        recorder_states: Sequence[State],
        query_start: datetime,
        query_end: datetime,
    ) -> bool:
        """Return True if binary_sensor was STATE_ON inside [query_start, query_end]."""
        points: list[tuple[datetime, str]] = [
            (state.last_changed.astimezone(UTC), state.state)
            for state in recorder_states
        ]

        entry_cache = self._binary_cache.get(entity_id)
        if entry_cache is not None:
            if entry_cache.prior is not None:
                points.append(entry_cache.prior)
            points.extend(entry_cache.transitions)

        if not points:
            current = self._hass.states.get(entity_id)
            if current is not None:
                points.append((current.last_changed.astimezone(UTC), current.state))

        if not points:
            return False

        timeline = _build_binary_timeline(points)
        return _binary_timeline_matches_window(timeline, query_start, query_end)

    def _evaluate_event_entity(
        self,
        entity_id: str,
        recorder_states: Sequence[State],
        query_start: datetime,
        query_end: datetime,
    ) -> bool:
        """Check whether event entity fired within [query_start, query_end]."""
        for state in recorder_states:
            fired_at = _parse_event_firing_timestamp(state.state)
            if fired_at is not None and query_start <= fired_at <= query_end:
                return True

        live_firings = self._event_firings.get(entity_id)
        if live_firings:
            for fired_at in live_firings:
                if query_start <= fired_at <= query_end:
                    return True

        return False

    async def async_correlate(
        self,
        entities: Sequence[DetectionEntityInfo],
        video_start: datetime,
        video_end: datetime,
    ) -> tuple[str, ...]:
        """Return ordered matched tags for [video_start - pre, video_end + post]."""
        if not entities:
            return ()

        now = self._clock()
        self._prune_stale(now)

        query_start = video_start - timedelta(
            seconds=self._options.correlation_window_before
        )
        query_end = video_end + timedelta(
            seconds=self._options.correlation_window_after
        )

        entity_ids = [entity.entity_id for entity in entities]
        recorder_map = await self._async_fetch_recorder_states(
            query_start,
            query_end,
            entity_ids,
        )

        matched_tags: set[str] = set()
        for entity in entities:
            rec_states = recorder_map.get(entity.entity_id, ())
            if entity.domain == "binary_sensor":
                if self._evaluate_binary_sensor(
                    entity.entity_id,
                    rec_states,
                    query_start,
                    query_end,
                ):
                    matched_tags.add(entity.tag)
            elif entity.domain == "event" and self._evaluate_event_entity(
                entity.entity_id,
                rec_states,
                query_start,
                query_end,
            ):
                matched_tags.add(entity.tag)

        return sort_and_select_tags(
            matched_tags,
            self._options.multi_tag_mode,
        )
