"""On-call calendars for the PagerDuty integration.

One calendar entity is created per on-call rotation the user participates in,
where a rotation is identified by the tuple (schedule_id, policy_id, level).
Overlapping rotations therefore show up as independent entities with their
own on/off state, so automations can react to, say, "I just became on-call
for Production P0 L2" without string-matching attributes.
"""

import logging
from dataclasses import dataclass

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .entity import pagerduty_device_info

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rotation:
    """Identifies one on-call rotation for a user."""

    schedule_id: str
    policy_id: str
    level: int

    @property
    def unique_id_suffix(self) -> str:
        return f"{self.schedule_id}_{self.policy_id}_l{self.level}"


def _format_summary(schedule_name, policy_name, level):
    """Compose a human-readable event summary."""
    parts = [schedule_name or "On-call"]
    if policy_name:
        label = policy_name
        if level is not None:
            label = f"{label} L{level}"
        parts.append(label)
    elif level is not None:
        parts.append(f"L{level}")
    return " · ".join(parts)


def _format_description(schedule_id, user_summary, policy, level):
    """Compose the event description with structured on-call context."""
    lines = []
    if user_summary:
        lines.append(f"On-call: {user_summary}")
    if policy:
        lines.append(
            f"Escalation policy: {policy.get('summary', '?')} ({policy.get('id', '?')})"
        )
    if level is not None:
        lines.append(f"Escalation level: {level}")
    if schedule_id:
        lines.append(f"Schedule ID: {schedule_id}")
    return "\n".join(lines)


def _parse_datetime(date_str):
    if not date_str:
        return None
    return dt_util.parse_datetime(date_str)


def _rotations_from_data(data, user_id):
    """Yield (Rotation, policy_dict, schedule_dict) tuples the user is in."""
    for on_call in data.get("on_calls", []):
        if on_call.get("user", {}).get("id") != user_id:
            continue
        schedule = on_call.get("schedule") or {}
        policy = on_call.get("escalation_policy") or {}
        level = on_call.get("escalation_level")
        if not schedule.get("id") or not policy.get("id") or level is None:
            # Without a stable identity the rotation can't own an entity.
            continue
        yield (
            Rotation(schedule["id"], policy["id"], int(level)),
            policy,
            schedule,
        )


def _build_events_for_rotation(data, user_id, rotation):
    """Produce CalendarEvents belonging to a single rotation."""
    schedule = None
    policy = None
    for r, p, s in _rotations_from_data(data, user_id):
        if r == rotation:
            schedule = s
            policy = p
            break
    if schedule is None:
        return []

    schedule_id = rotation.schedule_id
    level = rotation.level
    schedule_name = schedule.get("summary")
    policy_name = policy.get("summary") if policy else None

    events: list[CalendarEvent] = []

    # Matching /oncalls records (one per rotation per occurrence).
    oncall_records = [
        oc
        for oc in data.get("on_calls", [])
        if oc.get("user", {}).get("id") == user_id
        and (oc.get("schedule") or {}).get("id") == schedule_id
        and (oc.get("escalation_policy") or {}).get("id") == rotation.policy_id
        and oc.get("escalation_level") == level
    ]
    for oc in oncall_records:
        start = _parse_datetime(oc.get("start"))
        end = _parse_datetime(oc.get("end"))
        if start is None or end is None:
            continue
        uid = f"{rotation.unique_id_suffix}-oncall-{start.isoformat()}"
        events.append(
            CalendarEvent(
                summary=_format_summary(schedule_name, policy_name, level),
                start=start,
                end=end,
                location=(oc.get("user") or {}).get("summary", ""),
                description=_format_description(
                    schedule_id,
                    (oc.get("user") or {}).get("summary"),
                    policy,
                    level,
                ),
                uid=uid,
            )
        )

    # Enrich with the richer v2 schedule-detail path when available: those
    # rendered entries span further into the future than /oncalls does.
    for schedule_details in data.get("on_call_schedules", []):
        if schedule_details.get("id") != schedule_id:
            continue
        rendered = schedule_details.get("final_schedule", {}).get(
            "rendered_schedule_entries"
        ) or schedule_details.get("schedule_layers", [{}])[0].get(
            "rendered_schedule_entries", []
        )
        for entry in rendered:
            if entry.get("user", {}).get("id") != user_id:
                continue
            start = _parse_datetime(entry.get("start"))
            end = _parse_datetime(entry.get("end"))
            if start is None or end is None:
                continue
            # Skip if an /oncalls-derived event already covers this window:
            # the two paths will produce near-duplicate events for the
            # 14-day overlap window.
            if any(
                existing.start == start and existing.end == end
                for existing in events
            ):
                continue
            uid = (
                f"{rotation.unique_id_suffix}-{start.date().isoformat()}"
            )
            events.append(
                CalendarEvent(
                    summary=_format_summary(
                        schedule_name, policy_name, level
                    ),
                    start=start,
                    end=end,
                    location=entry["user"].get("summary", ""),
                    description=_format_description(
                        schedule_id,
                        entry["user"].get("summary"),
                        policy,
                        level,
                    ),
                    uid=uid,
                )
            )
    return events


class PagerDutyRotationCalendar(CoordinatorEntity, CalendarEntity):
    """One calendar entity for a single on-call rotation."""

    def __init__(self, coordinator, user_id, rotation, schedule_name, policy_name):
        super().__init__(coordinator)
        self.user_id = user_id
        self.rotation = rotation
        name_parts = [schedule_name or rotation.schedule_id]
        if policy_name:
            name_parts.append(policy_name)
        name_parts.append(f"L{rotation.level}")
        self._attr_name = f"PagerDuty {' '.join(name_parts)}"
        self._attr_unique_id = (
            f"pd_oncall_{user_id}_{rotation.unique_id_suffix}"
        )
        self._attr_device_info = pagerduty_device_info(coordinator)

    def _events(self):
        return _build_events_for_rotation(
            self.coordinator.data, self.user_id, self.rotation
        )

    async def async_get_events(self, hass, start_date, end_date):
        return [
            e
            for e in self._events()
            if e.start <= end_date and e.end >= start_date
        ]

    @property
    def event(self):
        now = dt_util.now()
        events = self._events()
        active = [e for e in events if e.start <= now < e.end]
        if active:
            return sorted(active, key=lambda e: e.start)[0]
        upcoming = [e for e in events if e.end > now]
        if upcoming:
            return sorted(upcoming, key=lambda e: e.start)[0]
        return None

    @property
    def extra_state_attributes(self):
        return {
            "schedule_id": self.rotation.schedule_id,
            "escalation_policy_id": self.rotation.policy_id,
            "escalation_level": self.rotation.level,
        }


async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up PagerDuty on-call rotation calendars."""
    coordinator = config_entry.runtime_data
    user_id = coordinator.data.get("user_id", "")
    known: set[Rotation] = set()

    def _discover_and_add():
        new_entities = []
        seen: dict[Rotation, tuple[dict, dict]] = {}
        for rotation, policy, schedule in _rotations_from_data(
            coordinator.data, user_id
        ):
            if rotation in seen:
                continue
            seen[rotation] = (policy, schedule)
        for rotation, (policy, schedule) in seen.items():
            if rotation in known:
                continue
            known.add(rotation)
            new_entities.append(
                PagerDutyRotationCalendar(
                    coordinator,
                    user_id,
                    rotation,
                    schedule.get("summary"),
                    policy.get("summary"),
                )
            )
        if new_entities:
            async_add_entities(new_entities)

    _discover_and_add()
    config_entry.async_on_unload(
        coordinator.async_add_listener(_discover_and_add)
    )
