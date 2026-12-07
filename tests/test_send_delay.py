"""The send delay: a burst of changes goes out as one IR frame."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_climate_eco import HVACMode, climate

BASE_FRAME = "52aec31ae5f609f807ff004db25aa5ff007f80"


class _Timers:
    """Stands in for async_call_later: timers fire only when told to."""

    def __init__(self) -> None:
        self.pending: list[list] = []

    def call_later(self, _hass, delay, action):
        timer = [delay, action, False]
        self.pending.append(timer)

        def cancel() -> None:
            timer[2] = True

        return cancel

    def live(self) -> list[list]:
        return [t for t in self.pending if not t[2]]

    async def fire(self) -> None:
        for timer in self.live():
            timer[2] = True
            timer[1](None)
        # Let the task the callback created run to completion.
        for _ in range(5):
            await asyncio.sleep(0)


class SendDelayTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.timers = _Timers()
        self.send = AsyncMock()
        self._patches = [
            patch.object(climate, "async_call_later", self.timers.call_later),
            patch.object(climate.infrared, "async_send_command", self.send),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()

    def entity(self, delay, **runtime):
        hass = SimpleNamespace(
            async_create_task=lambda coro, _name=None: asyncio.ensure_future(coro),
            states=SimpleNamespace(get=lambda _entity_id: None),
        )
        entity = climate.MHIIRClimateEntity(
            hass,
            SimpleNamespace(unique_id="delay", entry_id="delay"),
            {
                "config": {
                    climate.CONF_EMITTER_ENTITY_ID: "infrared.test",
                    climate.CONF_BASE_FRAME_HEX: BASE_FRAME,
                    "name": "Delay AC",
                    climate.CONF_SEND_DELAY: delay,
                },
                **runtime,
            },
        )
        entity._attr_hvac_mode = HVACMode.OFF
        entity._last_on_hvac_mode = HVACMode.HEAT
        entity._attr_target_temperature = 18
        entity._attr_fan_mode = "Auto"
        return entity

    def frame(self, call):
        """The timings of the command one send_command call carried."""

        return call.args[2].get_raw_timings()

    async def test_without_a_delay_every_change_is_sent_at_once(self) -> None:
        entity = self.entity(0)
        await entity.async_set_hvac_mode(HVACMode.HEAT)
        await entity.async_set_temperature(temperature=20)
        await entity.async_set_fan_mode("High")
        self.assertEqual(self.send.await_count, 3)
        self.assertEqual(self.timers.pending, [])

    async def test_a_burst_goes_out_as_one_frame_with_the_final_state(self) -> None:
        # What Versatile Thermostat and an automation did on every start:
        # mode, then temperature, then fan, each its own call.
        entity = self.entity(1.5)
        await entity.async_set_hvac_mode(HVACMode.HEAT)
        await entity.async_set_temperature(temperature=20)
        await entity.async_set_fan_mode("High")
        self.send.assert_not_awaited()
        self.assertEqual(len(self.timers.live()), 1)  # one window, not three
        self.assertEqual(self.timers.live()[0][0], 1.5)

        await self.timers.fire()
        self.assertEqual(self.send.await_count, 1)

        # The frame is the one an immediate send of that state would have been.
        reference = self.entity(0)
        reference._attr_hvac_mode = HVACMode.HEAT
        reference._attr_target_temperature = 20
        reference._attr_fan_mode = "High"
        await reference.async_force_send_current_state()
        self.assertEqual(self.frame(self.send.await_args_list[0]),
                         self.frame(self.send.await_args_list[1]))

    async def test_the_window_runs_from_the_first_change(self) -> None:
        entity = self.entity(1)
        await entity.async_set_hvac_mode(HVACMode.HEAT)
        await self.timers.fire()
        await entity.async_set_temperature(temperature=21)
        self.assertEqual(self.send.await_count, 1)
        self.assertEqual(len(self.timers.live()), 1)  # a new window for a new burst
        await self.timers.fire()
        self.assertEqual(self.send.await_count, 2)

    async def test_switching_off_in_a_burst_keeps_auto_clean(self) -> None:
        entity = self.entity(1, auto_clean=True)
        entity._attr_hvac_mode = HVACMode.COOL
        entity._last_on_hvac_mode = HVACMode.COOL
        entity._async_send_ir_frame = AsyncMock()
        await entity.async_set_temperature(temperature=24)
        await entity.async_set_hvac_mode(HVACMode.OFF)
        await self.timers.fire()
        entity._async_send_ir_frame.assert_awaited_once_with(
            off_hvac_mode=HVACMode.COOL, start_auto_clean=True, install_position=None)

    async def test_back_on_within_the_window_drops_auto_clean(self) -> None:
        entity = self.entity(1, auto_clean=True)
        entity._attr_hvac_mode = HVACMode.COOL
        entity._async_send_ir_frame = AsyncMock()
        await entity.async_set_hvac_mode(HVACMode.OFF)
        await entity.async_set_hvac_mode(HVACMode.COOL)
        await self.timers.fire()
        entity._async_send_ir_frame.assert_awaited_once_with(
            off_hvac_mode=HVACMode.COOL, start_auto_clean=False, install_position=None)

    async def test_force_send_does_not_wait_and_ends_the_window(self) -> None:
        entity = self.entity(2)
        await entity.async_set_hvac_mode(HVACMode.HEAT)
        await entity.async_force_send_current_state()
        self.assertEqual(self.send.await_count, 1)
        self.assertEqual(self.timers.live(), [])
        await self.timers.fire()
        self.assertEqual(self.send.await_count, 1)

    async def test_an_installation_position_is_never_deferred(self) -> None:
        entity = self.entity(2)
        await entity.async_send_install_position("Left")
        self.assertEqual(self.send.await_count, 1)
        self.assertEqual(self.timers.live(), [])

    async def test_a_failed_deferred_send_is_logged_not_raised(self) -> None:
        entity = self.entity(1)
        self.send.side_effect = climate.HomeAssistantError("emitter gone")
        await entity.async_set_hvac_mode(HVACMode.HEAT)
        with self.assertLogs(climate._LOGGER, "ERROR") as logs:
            await self.timers.fire()
        self.assertIn("emitter gone", logs.output[0])

    def test_the_option_is_clamped_and_tolerates_junk(self) -> None:
        self.assertEqual(climate._send_delay(None), 0.0)
        self.assertEqual(climate._send_delay("abc"), 0.0)
        self.assertEqual(climate._send_delay(-1), 0.0)
        self.assertEqual(climate._send_delay(1.5), 1.5)
        self.assertEqual(climate._send_delay(60), climate.MAX_SEND_DELAY)
        self.assertEqual(climate._send_delay(float("nan")), 0.0)


if __name__ == "__main__":
    unittest.main()
