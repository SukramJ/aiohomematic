# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the detection and removal of missing programs in the hub."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aiohomematic.const import ProgramData
from aiohomematic.model.hub import Hub


def _program(*, pid: str) -> ProgramData:
    """Return program data for the given id."""
    return ProgramData(
        legacy_name=f"Program {pid}",
        pid=pid,
        is_active=True,
        is_internal=False,
        last_execute_time="",
    )


def _create_hub(*, registered: tuple[str, ...], received: tuple[str, ...]) -> tuple[Hub, Mock]:
    """Return a hub with a button and a switch per registered program, and its data point manager."""
    manager = Mock()
    manager.program_data_points = tuple(SimpleNamespace(pid=pid) for _ in ("button", "switch") for pid in registered)
    client = SimpleNamespace(get_all_programs=AsyncMock(return_value=tuple(_program(pid=pid) for pid in received)))
    hub = Hub(
        config_provider=SimpleNamespace(config=SimpleNamespace(program_markers=())),
        central_info=SimpleNamespace(name="test"),
        client_provider=SimpleNamespace(),
        hub_data_point_manager=manager,
        primary_client_provider=SimpleNamespace(primary_client=client),
        event_publisher=Mock(),
        event_bus_provider=Mock(),
        task_scheduler=SimpleNamespace(),
        paramset_description_provider=SimpleNamespace(),
        parameter_visibility_provider=SimpleNamespace(),
        channel_lookup=SimpleNamespace(),
        hub_data_fetcher=SimpleNamespace(),
        metrics_provider=SimpleNamespace(),
        health_tracker=SimpleNamespace(),
    )  # type: ignore[arg-type]
    return hub, manager


class TestMissingPrograms:
    """Tests for programs that the backend no longer reports."""

    @pytest.mark.asyncio
    async def test_empty_response_removes_nothing(self) -> None:
        """Keep all programs if the backend returns none."""
        hub, manager = _create_hub(registered=("A", "B"), received=())

        await hub._update_program_data_points()

        manager.remove_program_button.assert_not_called()

    @pytest.mark.parametrize(
        ("received", "missing"),
        [
            (("B", "B", "C"), {"A"}),
            (("B", "A"), set()),
        ],
        ids=["duplicate_and_new", "reordered"],
    )
    def test_identify_missing_program_ids(self, received: tuple[str, ...], missing: set[str]) -> None:
        """Identify only registered programs that were not received."""
        hub, _ = _create_hub(registered=("A", "B"), received=received)

        assert hub._identify_missing_program_ids(programs=tuple(_program(pid=pid) for pid in received)) == missing
