"""On-call calendar for the PagerDuty integration."""

import logging
from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.util import dt as dt_util
from .entity import pagerduty_device_info

_LOGGER = logging.getLogger(__name__)


def _format_summary(schedule_name, policy_name, level):
    """Compose a human-readable event summary.

    Includes the escalation policy and level when available so users
    on multiple policies can tell shifts apart in the calendar view.
    """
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


class PagerDutyCalendarData:
    """Class to handle the fetching and processing of PagerDuty events."""

    def __init__(self, coordinator, user_id):
        """Initialize the data object."""
        self.coordinator = coordinator
        self.user_id = user_id
        self.events = []

    async def fetch_all_events(self):
        """Fetch all events from the coordinator data."""
        self.events.clear()

        # Build a lookup from (schedule_id, user_id) to on-call records so
        # we can enrich v2 schedule-derived events with escalation info.
        oncalls_by_schedule: dict[str, list[dict]] = {}
        for on_call in self.coordinator.data.get("on_calls", []):
            schedule = on_call.get("schedule") or {}
            schedule_id = schedule.get("id")
            if not schedule_id:
                continue
            oncalls_by_schedule.setdefault(schedule_id, []).append(on_call)

        new_schedules = self.coordinator.data.get("on_call_schedules", [])
        covered_schedule_ids = {
            schedule["id"] for schedule in new_schedules if schedule.get("id")
        }
        for schedule_details in new_schedules:
            self._process_schedule(schedule_details, oncalls_by_schedule)

        # Fall back to the raw /oncalls entries for schedules whose detail
        # could not be fetched (e.g. shift-based schedules, which the v2
        # Schedules API refuses to serve). Without this, users on such
        # schedules would be reported as not on-call.
        for on_call in self.coordinator.data.get("on_calls", []):
            schedule = on_call.get("schedule") or {}
            schedule_id = schedule.get("id")
            if not schedule_id or schedule_id in covered_schedule_ids:
                continue
            if on_call.get("user", {}).get("id") != self.user_id:
                continue
            self._add_oncall_event(on_call, schedule)
        return self.events

    def _process_schedule(self, schedule_details, oncalls_by_schedule):
        """Process each schedule to extract events."""
        schedule_entries = schedule_details.get("final_schedule", {}).get(
            "rendered_schedule_entries"
        ) or schedule_details.get("schedule_layers", [{}])[0].get(
            "rendered_schedule_entries", []
        )
        schedule_oncalls = oncalls_by_schedule.get(
            schedule_details.get("id"), []
        )
        for entry in schedule_entries:
            if entry.get("user", {}).get("id") == self.user_id:
                self._add_event(entry, schedule_details, schedule_oncalls)

    def _add_event(self, entry, schedule_details, schedule_oncalls):
        """Add an event to the events list."""
        start = self._parse_datetime(entry.get("start"))
        end = self._parse_datetime(entry.get("end"))
        event = self._create_event(
            entry, schedule_details, start, end, schedule_oncalls
        )
        self.events.append(event)

    def _add_oncall_event(self, on_call, schedule):
        """Build an event from a raw /oncalls record.

        Used when the per-schedule detail could not be fetched. The /oncalls
        response is lossier (no future shift layering) but covers the key
        "am I on-call right now?" case.
        """
        start = self._parse_datetime(on_call.get("start"))
        end = self._parse_datetime(on_call.get("end"))
        if start is None or end is None:
            return
        user = on_call.get("user") or {}
        schedule_id = schedule["id"]
        policy = on_call.get("escalation_policy") or {}
        level = on_call.get("escalation_level")
        uid = f"{schedule_id}-oncall-{start.isoformat()}"
        if policy.get("id"):
            uid = f"{uid}-{policy['id']}-{level}"
        self.events.append(
            CalendarEvent(
                summary=_format_summary(
                    schedule.get("summary"), policy.get("summary"), level
                ),
                start=start,
                end=end,
                location=user.get("summary", ""),
                description=_format_description(
                    schedule_id, user.get("summary"), policy, level
                ),
                uid=uid,
            )
        )

    def _create_event(
        self, entry, schedule_details, start, end, schedule_oncalls
    ):
        """Create a new CalendarEvent from a schedule entry."""
        schedule_id = schedule_details["id"]
        unique_id_part = self._get_unique_id_part(entry, schedule_id)
        user_summary = entry["user"]["summary"]
        policy, level = self._match_oncall_metadata(
            schedule_oncalls, start, end
        )
        uid = f"{schedule_id}-{unique_id_part}"
        if policy and policy.get("id"):
            uid = f"{uid}-{policy['id']}-{level}"
        return CalendarEvent(
            summary=_format_summary(
                schedule_details.get("name"),
                policy.get("summary") if policy else None,
                level,
            ),
            start=start,
            end=end,
            location=user_summary,
            description=_format_description(
                schedule_id, user_summary, policy, level
            ),
            uid=uid,
        )

    def _match_oncall_metadata(self, schedule_oncalls, start, end):
        """Find the /oncalls record overlapping this event for the user.

        Returns (policy_dict, level) or ({}, None) if no match.
        """
        if start is None or end is None:
            return {}, None
        for on_call in schedule_oncalls:
            if on_call.get("user", {}).get("id") != self.user_id:
                continue
            oc_start = self._parse_datetime(on_call.get("start"))
            oc_end = self._parse_datetime(on_call.get("end"))
            # /oncalls can return null start/end for always-on; treat as open.
            if oc_start is not None and oc_start >= end:
                continue
            if oc_end is not None and oc_end <= start:
                continue
            return (
                on_call.get("escalation_policy") or {},
                on_call.get("escalation_level"),
            )
        return {}, None

    @staticmethod
    def _get_unique_id_part(entry, schedule_id):
        """Generate a unique part of an ID for each entry."""
        entry_date = PagerDutyCalendarData._parse_datetime(
            entry.get("start")
        ).date()
        return f"{schedule_id}-{entry_date}"

    @staticmethod
    def _parse_datetime(date_str):
        """Parse datetime string to a datetime object."""
        if not date_str:
            return None
        return dt_util.parse_datetime(date_str)


async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up the calendar entry."""
    coordinator = config_entry.runtime_data
    user_id = coordinator.data.get("user_id", "")
    async_add_entities([PagerDutyCalendar(coordinator, user_id)], True)


class PagerDutyCalendar(CalendarEntity):
    """Representation of a PagerDuty calendar."""

    def __init__(self, coordinator, user_id):
        """Initialize the PagerDuty calendar."""
        self.coordinator = coordinator
        self.user_id = user_id
        self._attr_name = "PagerDuty On-Call Schedule"
        self._attr_unique_id = f"pd_oncall_calendar_{self.user_id}"
        self.calendar_data = PagerDutyCalendarData(
            self.coordinator, self.user_id
        )
        self._events = []
        self._attr_device_info = pagerduty_device_info(coordinator)

    async def async_get_events(self, hass, start_date, end_date):
        """Return events between start_date and end_date."""
        all_events = await self.calendar_data.fetch_all_events()
        return [
            event
            for event in all_events
            if event.start <= end_date and event.end >= start_date
        ]

    async def async_update(self):
        """Fetch new events and update."""
        await self.calendar_data.fetch_all_events()
        self._events = self.calendar_data.events

    @property
    def event(self):
        """Return the current or next upcoming event.

        Prefers a currently active shift so the card and `state` reflect
        on-call *now* rather than the next future one.
        """
        now = dt_util.now()
        active = [e for e in self._events if e.start <= now < e.end]
        if active:
            return sorted(active, key=lambda e: e.start)[0]
        upcoming = [e for e in self._events if e.end > now]
        if upcoming:
            return sorted(upcoming, key=lambda e: e.start)[0]
        return None

    @property
    def extra_state_attributes(self):
        """Expose all currently active on-call events as attributes."""
        now = dt_util.now()
        active = [e for e in self._events if e.start <= now < e.end]
        return {
            "active_shifts": [
                {
                    "summary": e.summary,
                    "location": e.location,
                    "start": e.start.isoformat() if e.start else None,
                    "end": e.end.isoformat() if e.end else None,
                }
                for e in sorted(active, key=lambda e: e.start)
            ],
        }
