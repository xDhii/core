"""Apple Adaptive Lighting glue between Home Assistant and HAP-python.

The wire protocol, the TLV8 codec, the curve maths and the update loop
live in ``pyhap.adaptive_lighting`` (HAP-python). This module feeds the
library controller the state of the light entity and writes its colours
to the light. Schedules persist inside ``driver.accessory_state``, which
the bridge writes to disk.
"""

from collections.abc import Callable
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Any, override

from pyhap.adaptive_lighting import (
    ADAPTIVE_LIGHTING_CHARS,
    CHAR_ACTIVE_TRANSITION_COUNT,
    CHAR_SUPPORTED_TRANSITION_CONFIGURATION,
    CHAR_TRANSITION_CONTROL,
    STATE_KEY,
    AdaptiveLightingController as _PyhapAdaptiveLightingController,
)

from homeassistant.components.light import LightEntityStateAttribute
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Event, EventStateChangedData, HassJob, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .curve_record import async_get_curve_record

if TYPE_CHECKING:
    from pyhap.adaptive_lighting import ActiveTransition
    from pyhap.service import Service

    from .type_lights import Light

__all__ = [
    "ADAPTIVE_LIGHTING_CHARS",
    "CHAR_ACTIVE_TRANSITION_COUNT",
    "CHAR_SUPPORTED_TRANSITION_CONFIGURATION",
    "CHAR_TRANSITION_CONTROL",
    "STATE_KEY",
    "AdaptiveLightingController",
]

_LOGGER = logging.getLogger(__name__)

# A scene switches a light on or dims it before its colour is reported.
REPORT_WAIT = 2


class _ReportingController(_PyhapAdaptiveLightingController):  # type: ignore[misc]
    """The library controller, telling its owner when a transition ends."""

    def __init__(
        self, *args: Any, on_disable: Callable[[], None], **kwargs: Any
    ) -> None:
        """Create the controller with the callback for a transition that ends."""
        super().__init__(*args, **kwargs)
        self._on_disable = on_disable

    @override
    def disable(self, reason: str) -> None:
        """Drop the transition and let the owner forget what it still holds."""
        was_active = self.transition is not None
        super().disable(reason)
        if was_active:
            self._on_disable()


class AdaptiveLightingController:
    """Drive one Lightbulb service from the schedule the Home app sends.

    Thin wrapper over
    :class:`pyhap.adaptive_lighting.AdaptiveLightingController`: the
    library owns the protocol and the curve evaluation, this class owns
    the Home Assistant side — the light-state guard on applies and the
    reaction to entity state changes.
    """

    def __init__(self, accessory: Light, service: Service, entity_id: str) -> None:
        """Wire the transition characteristics of a configured Lightbulb service."""
        self.accessory = accessory
        self.hass = accessory.hass
        self.entity_id = entity_id
        self._lib = _ReportingController(
            service,
            loop=accessory.driver.loop,
            on_apply_temperature=self._apply_temperature,
            on_disable=self._handle_disable,
        )
        # Whether the next point is the first of a schedule a person switched on.
        self._newly_armed = True
        self._cancel_state: Callable[[], None] | None = None
        self._cancel_report_wait: Callable[[], None] | None = None

    @property
    def transition(self) -> ActiveTransition | None:
        """The schedule currently driving the light, if any."""
        return self._lib.transition

    @property
    def applying(self) -> bool:
        """Whether the controller is writing colour right now."""
        return bool(self._lib.applying)

    @callback
    def start(self) -> None:
        """Subscribe to the light's state changes.

        Called from ``Accessory.run`` after the accessory's own state
        listener is in place, so a brightness change reaches the
        characteristics before the curve is re-evaluated against them.
        Registering here also means an accessory that never runs never
        leaks the subscription.
        """
        if self._cancel_state is None:
            self._cancel_state = async_track_state_change_event(
                self.hass, [self.entity_id], self._handle_state_change
            )

    def schedule_restore(self) -> None:
        """Resume the schedule persisted in the accessory's driver state."""
        self._newly_armed = False
        self._lib.restore()
        self._newly_armed = self.transition is None

    @callback
    def _handle_disable(self) -> None:
        """Drop what the schedule still holds once it ends."""
        self._stop_waiting()
        self._newly_armed = True
        self.accessory.async_forget_curve()

    @callback
    def _apply_temperature(self, mireds: int) -> None:
        """Write the curve's colour temperature to the light, if it can take it.

        The library records the point as applied before calling this, so a
        dropped one has to be discarded or it would never be sent again.
        """
        state = self.hass.states.get(self.entity_id)
        if self._newly_armed:
            # A renewed schedule is not one, it leaves a changed light alone.
            self._newly_armed = False
            self.accessory.async_take_over_curve()
        if (
            state is None
            or state.state != STATE_ON
            or self.accessory.turn_off_pending
            or self.accessory.outdated
            or self._cancel_report_wait
        ):
            self._lib.discard_applied()
            return
        self.accessory.async_set_adaptive_color_temperature(mireds)

    @callback
    def _handle_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Re-evaluate the curve when the light state changes.

        Apple shifts the colour with the brightness level, so switching
        the light on and changing its brightness both land on a new point
        of the curve. Waiting for the next interval leaves the light on
        the old colour for as long as that interval. A change made outside
        HomeKit gets a moment to report its colour first.
        """
        new_state = event.data["new_state"]
        if new_state is not None and new_state.state == STATE_UNAVAILABLE:
            async_get_curve_record(self.hass, self.entity_id).reset(take_over=False)
        if new_state is None or new_state.state != STATE_ON:
            # A bulb keeps its own colour while it is off, so the curve has
            # to be written again on the way back even if the point has not
            # moved. A point not sent yet must not reach it either.
            self._stop_waiting()
            self.accessory.async_forget_curve()
            self._lib.discard_applied()
            return
        old_state = event.data["old_state"]
        if (
            old_state is not None
            and old_state.state == STATE_ON
            and old_state.attributes.get(LightEntityStateAttribute.BRIGHTNESS)
            == new_state.attributes.get(LightEntityStateAttribute.BRIGHTNESS)
        ):
            return
        self._stop_waiting()
        if self.accessory.curve_taking_over:
            self._lib.update_now()
            return
        self._cancel_report_wait = async_call_later(
            self.hass,
            REPORT_WAIT,
            HassJob(self._handle_report_complete, cancel_on_shutdown=True),
        )

    @callback
    def _handle_report_complete(self, _now: datetime) -> None:
        """Re-evaluate the curve against everything the light reported."""
        self._cancel_report_wait = None
        self._lib.update_now()

    @callback
    def _stop_waiting(self) -> None:
        """Stop waiting for the rest of a report."""
        if self._cancel_report_wait:
            self._cancel_report_wait()
            self._cancel_report_wait = None

    @callback
    def stop(self) -> None:
        """Cancel the timers and the state tracking on accessory teardown.

        The schedule stays stored, and :meth:`schedule_restore` resumes it
        after a bridge reload.
        """
        self._lib.stop()
        self._stop_waiting()
        if self._cancel_state is not None:
            self._cancel_state()
            self._cancel_state = None

    @callback
    def notify_manual_change(self) -> None:
        """Called when something other than us writes colour or brightness."""
        if not self.applying:
            self._lib.disable("manual colour change")

    @callback
    def discard_applied(self) -> None:
        """Forget the last colour sent, so the next cycle writes it again."""
        self._lib.discard_applied()

    @callback
    def update_now(self) -> None:
        """Re-evaluate the curve and apply the current point immediately."""
        self._lib.update_now()

    @callback
    def disable(self, reason: str) -> None:
        """Stop adaptive lighting, as Apple expects on any manual colour change."""
        self._lib.disable(reason)
