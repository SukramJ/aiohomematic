# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""Tests for the detection and removal of missing programs and system variables in the hub."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aiohomematic.const import HubValueType, ProgramData, SystemVariableData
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


class TestMissingSystemVariables:
    """Tests for system variables that the backend no longer reports."""

    @pytest.mark.parametrize("data_type", list(HubValueType))
    @pytest.mark.parametrize(
        ("received", "missing"),
        [
            ({"A": False}, {"B"}),
            ({"A": False, "B": False}, set()),
            ({"A": False, "B": True}, {"B"}),
        ],
        ids=["deleted", "unchanged", "marked_as_extended"],
    )
    def test_identify_missing_variable_ids(
        self, data_type: HubValueType, received: dict[str, bool], missing: set[str]
    ) -> None:
        """Identify the same way for every type what is gone, or needs another data point."""
        hub, manager = _create_hub(registered=(), received=())
        manager.sysvar_data_points = tuple(
            SimpleNamespace(vid=vid, data_type=data_type, is_extended=False) for vid in ("A", "B")
        )
        variables = tuple(
            SystemVariableData(vid=vid, legacy_name=vid, value=None, data_type=data_type, extended_sysvar=extended)
            for vid, extended in received.items()
        )

        assert hub._identify_missing_variable_ids(variables=variables) == missing
