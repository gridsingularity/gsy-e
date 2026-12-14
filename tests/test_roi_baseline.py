"""
Copyright 2018 Grid Singularity
This file is part of Grid Singularity Exchange.

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

import json
from dataclasses import replace

import pytest
from gsy_framework.constants_limits import ConstSettings, GlobalConfig
from gsy_framework.enums import ConfigurationType, RandomOrder
from gsy_framework.exceptions import GSyException
from gsy_framework.sim_results.roi.data_classes import (
    AreaFingerprint,
    PVRoiParameters,
    RoiBaseline,
)

import gsy_e.constants
from gsy_e.gsy_e_core.sim_results.endpoint_buffer import SimulationEndpointBuffer
from gsy_e.gsy_e_core.sim_results.roi_results_collector import (
    BASELINE_FILE_NAME,
    RoiBaselineError,
    RoiResultsCollector,
    load_baseline,
    get_simulation_fingerprint,
    validate_fingerprint,
)
from gsy_e.models.area import Area
from gsy_e.models.strategy.load_hours import LoadHoursStrategy
from gsy_e.models.strategy.pv import PVStrategy

SHARED_PV = "Community/Community PV"


@pytest.fixture(name="community")
def fixture_community(monkeypatch):
    monkeypatch.setattr(gsy_e.constants, "RANDOM_ORDER", RandomOrder.HASH)
    return Area(
        "Community",
        children=[
            Area("House 1", children=[Area("H1 Load", strategy=LoadHoursStrategy(1))]),
            Area(
                "Community PV",
                strategy=PVStrategy(
                    capacity_kW=5,
                    roi_parameters=PVRoiParameters(ownership_shares={"House 1": 1.0}),
                ),
            ),
        ],
    )


def _baseline_of(community, **fingerprint_changes):
    fingerprint = get_simulation_fingerprint(community, 7)
    areas = {path: area for path, area in fingerprint.areas.items() if path != SHARED_PV}
    return RoiBaseline(replace(fingerprint, areas=areas, **fingerprint_changes), {}, {})


class TestValidateFingerprint:

    def test_the_same_run_without_the_shared_pv_is_valid(self, community):
        # When
        problems = validate_fingerprint(
            _baseline_of(community), get_simulation_fingerprint(community, 7), {SHARED_PV}
        )

        # Then
        assert problems == []

    def test_every_mismatch_is_listed(self, community):
        # Given
        baseline = _baseline_of(community, random_order=RandomOrder.SHARED)
        baseline.fingerprint.areas["Community/House 2"] = AreaFingerprint("Area", 0, 0, None)

        # When
        problems = validate_fingerprint(
            baseline, get_simulation_fingerprint(community, 8), {SHARED_PV}
        )

        # Then
        assert any(problem.startswith("seed") for problem in problems)
        assert any("--random-order hash" in problem for problem in problems)
        assert any("House 2 is in the baseline" in problem for problem in problems)

    def test_a_removed_area_must_be_a_shared_pv(self, community):
        # Given
        baseline = _baseline_of(community)
        del baseline.fingerprint.areas["Community/House 1/H1 Load"]

        # When
        problems = validate_fingerprint(
            baseline, get_simulation_fingerprint(community, 7), {SHARED_PV}
        )

        # Then
        assert problems == [
            "Community/House 1/H1 Load is missing from the baseline but is not a shared PV"
        ]

    def test_a_changed_asset_setting_is_listed(self, community):
        # Given
        baseline = _baseline_of(community)
        community.children[0].children[0].strategy = LoadHoursStrategy(2)

        # When
        problems = validate_fingerprint(
            baseline, get_simulation_fingerprint(community, 7), {SHARED_PV}
        )

        # Then
        assert problems == ["Community/House 1/H1 Load differs between the two runs in settings"]

    def test_a_baseline_with_every_area_removes_no_shared_pv(self, community):
        # Given
        fingerprint = get_simulation_fingerprint(community, 7)
        baseline = RoiBaseline(fingerprint, {}, {})

        # When
        problems = validate_fingerprint(baseline, fingerprint, {SHARED_PV})

        # Then
        assert problems == ["the baseline has every area of this run, so no shared PV was removed"]


class TestLoadBaseline:

    def test_loads_from_an_export_folder(self, community, tmp_path):
        # Given
        baseline = _baseline_of(community)
        nested = tmp_path / "2026-10-19T10:00:00" / "aggregated_results"
        nested.mkdir(parents=True)
        (nested / BASELINE_FILE_NAME).write_text(json.dumps(baseline.serializable_dict()))

        # When
        loaded = load_baseline(str(tmp_path))

        # Then
        assert loaded == baseline

    def test_a_malformed_baseline_names_the_key(self, community):
        # Given
        baseline = _baseline_of(community).serializable_dict()
        del baseline["area_bills"]

        # When
        with pytest.raises(RoiBaselineError) as error:
            load_baseline(baseline)

        # Then
        assert "area_bills is missing" in str(error.value)

    def test_a_missing_baseline_stops_the_run(self, tmp_path):
        # When
        with pytest.raises(RoiBaselineError) as error:
            load_baseline(str(tmp_path / "missing.json"))

        # Then
        assert "does not exist" in str(error.value)

    def test_a_corrupt_baseline_file_stops_the_run(self, tmp_path):
        # Given
        (tmp_path / BASELINE_FILE_NAME).write_text("not json")

        # When
        with pytest.raises(RoiBaselineError) as error:
            load_baseline(str(tmp_path / BASELINE_FILE_NAME))

        # Then
        assert "not valid JSON" in str(error.value)

    def test_a_baseline_file_that_is_not_utf8_stops_the_run(self, tmp_path):
        # Given
        (tmp_path / BASELINE_FILE_NAME).write_bytes(b"\xff\xfe")

        # When
        with pytest.raises(RoiBaselineError) as error:
            load_baseline(str(tmp_path / BASELINE_FILE_NAME))

        # Then
        assert "not valid JSON" in str(error.value)


def test_an_invalid_baseline_stops_the_run_before_its_first_slot(community):
    # Given
    baseline = _baseline_of(community, seed=1)

    # When
    with pytest.raises(RoiBaselineError) as error:
        SimulationEndpointBuffer(
            "job",
            7,
            community,
            False,
            roi_baseline=baseline.serializable_dict(),
            roi_fingerprint=get_simulation_fingerprint(community, 7),
        )

    # Then
    assert "seed" in str(error.value)


def test_a_canary_network_run_refuses_a_baseline(community, monkeypatch):
    # Given
    baseline = _baseline_of(community)
    monkeypatch.setattr(GlobalConfig, "CONFIG_TYPE", ConfigurationType.CANARY_NETWORK.value)

    # When
    with pytest.raises(RoiBaselineError) as error:
        SimulationEndpointBuffer(
            "job",
            7,
            community,
            False,
            roi_baseline=baseline.serializable_dict(),
            roi_fingerprint=get_simulation_fingerprint(community, 7),
        )

    # Then
    assert "Canary Network" in str(error.value)


def test_redis_event_dispatching_refuses_hash_order(community, monkeypatch):
    # Given
    monkeypatch.setattr(ConstSettings.GeneralSettings, "EVENT_DISPATCHING_VIA_REDIS", True)

    # When
    with pytest.raises(GSyException) as error:
        SimulationEndpointBuffer(
            "job",
            7,
            community,
            False,
            roi_fingerprint=get_simulation_fingerprint(community, 7),
        )

    # Then
    assert str(error.value) == (
        "RoI collection with --random-order hash needs in-process event dispatching"
    )


def test_redis_event_dispatching_with_the_shared_order_still_collects(community, monkeypatch):
    # Given
    monkeypatch.setattr(ConstSettings.GeneralSettings, "EVENT_DISPATCHING_VIA_REDIS", True)
    monkeypatch.setattr(gsy_e.constants, "RANDOM_ORDER", RandomOrder.SHARED)

    # When
    endpoint_buffer = SimulationEndpointBuffer(
        "job",
        7,
        community,
        False,
        roi_fingerprint=get_simulation_fingerprint(community, 7),
    )

    # Then
    assert isinstance(endpoint_buffer.roi_results_collector, RoiResultsCollector)
