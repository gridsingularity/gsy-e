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
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from gsy_framework.constants_limits import GlobalConfig
from gsy_framework.exceptions import GSyDeviceException, GSyException
from gsy_framework.sim_results.roi.appraisal import calculate_roi
from gsy_framework.sim_results.roi.data_classes import PVRoiParameters, RoiBaseline, RoiInputs
from gsy_framework.sim_results.roi.parameters import DEFAULT_PARAMETER_SET, EU_2026_1
from gsy_framework.sim_results.roi.serialization import serialize_result
from gsy_framework.enums import ConfigurationType, RandomOrder
from pendulum import datetime, duration

import gsy_e.constants
from gsy_e.gsy_e_core.sim_results.endpoint_buffer import SimulationEndpointBuffer
from gsy_e.gsy_e_core.sim_results.roi_results_collector import (
    RoiBaselineError,
    RoiResultsCollector,
    get_simulation_fingerprint,
    is_roi_collected,
    load_baseline,
    load_parameter_set,
)
from gsy_e.models.area import Area
from gsy_e.models.strategy.ev_charger import EVChargerStrategy
from gsy_e.models.strategy.external_strategies.pv import (
    PVExternalStrategy,
    PVForecastExternalStrategy,
    PVPredefinedExternalStrategy,
    PVUserProfileExternalStrategy,
)
from gsy_e.models.strategy.load_hours import LoadHoursStrategy
from gsy_e.models.strategy.predefined_pv import PVPredefinedStrategy, PVUserProfileStrategy
from gsy_e.models.strategy.predefined_wind import WindUserProfileStrategy
from gsy_e.models.strategy.pv import PVStrategy
from gsy_e.models.strategy.storage import StorageStrategy

FIRST_SLOT = datetime(2026, 6, 15, 12)
SECOND_SLOT = datetime(2026, 6, 15, 12, 15)
THIRD_SLOT = datetime(2026, 6, 15, 12, 30)
SUPPLIER_RATE = 30
GENERATION_KWH = 2.0
SLOT_LENGTH = duration(minutes=15)
SLOTS_PER_DAY = 96
OTHER_PARAMETER_SET = replace(EU_2026_1, version_id="XX-2030.1", discount_rate=0.08)


class _AssetWithoutType:
    """A strategy that never defines asset_type, as a heat pump does."""

    @property
    def asset_type(self):
        raise NotImplementedError


def _trade(seller, buyer, energy, price=0, fee=0, buyer_origin=None):
    return SimpleNamespace(
        seller=SimpleNamespace(name=seller, uuid=seller, origin=seller, origin_uuid=seller),
        buyer=SimpleNamespace(
            name=buyer, uuid=buyer, origin=buyer_origin, origin_uuid=buyer_origin
        ),
        traded_energy=energy,
        trade_price=price,
        fee_price=fee,
    )


def _pv(name, **roi_arguments):
    pv = Area(
        name,
        uuid=name,
        strategy=PVStrategy(capacity_kW=5, roi_parameters=PVRoiParameters(**roi_arguments)),
    )
    pv.strategy.state.get_energy_production_forecast_kWh = Mock(return_value=GENERATION_KWH)
    return pv


def _record(collector, root, time_slot, trades_by_area):
    markets = {
        uuid: SimpleNamespace(time_slot=time_slot, trades=trades)
        for uuid, trades in trades_by_area.items()
    }
    markets.setdefault(root.uuid, SimpleNamespace(time_slot=time_slot, trades=[]))
    for area in (root, *root.children):
        if area.children:
            markets.setdefault(area.uuid, SimpleNamespace(time_slot=time_slot, trades=[]))
    with patch.object(Area, "spot_market", property(lambda area: markets.get(area.uuid))):
        collector.update(root)


def _expected_cash_flow(**changes):
    inputs = {
        "capacity_kWp": 5,
        "capital_cost_per_kWp": 1300,
        "ownership_share": 1.0,
        "avoided_purchase": 0.0,
        "sales_revenue": 0.0,
        "window_generation_kWh": GENERATION_KWH,
        "window_days": 1.0,
        **changes,
    }
    result = calculate_roi(RoiInputs(**inputs), DEFAULT_PARAMETER_SET)
    return serialize_result(result)["cash_flow"]


@pytest.fixture(autouse=True)
def flat_supplier_rate(monkeypatch):
    monkeypatch.setattr(GlobalConfig, "market_maker_rate", SUPPLIER_RATE)


@pytest.fixture(name="grid")
def fixture_grid():
    house = Area(
        "House 1",
        uuid="House 1",
        children=[
            Area("H1 Load", uuid="H1 Load", strategy=LoadHoursStrategy(avg_power_W=100)),
            Area("H1 Battery", uuid="H1 Battery", strategy=StorageStrategy()),
            Area("H1 EV", uuid="H1 EV", strategy=EVChargerStrategy()),
            Area("H1 Heat Pump", uuid="H1 Heat Pump", strategy=_AssetWithoutType()),
            _pv("H1 PV", capital_cost_per_kWp=1200),
        ],
        grid_fee_constant=2,
    )
    other_house = Area(
        "House 2",
        uuid="House 2",
        children=[Area("H2 Load", uuid="H2 Load", strategy=LoadHoursStrategy(1))],
    )
    return Area("Grid", uuid="Grid", children=[house, other_house], grid_fee_constant=1)


@pytest.fixture(name="community")
def fixture_community():
    return Area(
        "Community",
        uuid="Community",
        children=[
            Area(
                "House 1",
                uuid="House 1",
                children=[Area("H1 Load", uuid="H1 Load", strategy=LoadHoursStrategy(1))],
            ),
            Area(
                "House 2",
                uuid="House 2",
                children=[Area("H2 Load", uuid="H2 Load", strategy=LoadHoursStrategy(1))],
            ),
            _pv("Community PV", ownership_shares={"House 1": 0.6, "House 2": 0.4}),
        ],
    )


def _community_trades():
    return {
        "Community": [
            _trade("Community PV", "House 1", 1.0, price=20, buyer_origin="H1 Load"),
            _trade("Community PV", "House 2", 0.5, price=10, buyer_origin="H2 Load"),
        ]
    }


def _baseline(community, **changes):
    fingerprint = get_simulation_fingerprint(community, 7)
    areas = {path: area for path, area in fingerprint.areas.items() if "PV" not in path}
    baseline = RoiBaseline(
        fingerprint=replace(fingerprint, areas=areas),
        area_bills={"Community/House 1": 0.5, "Community/House 2": 0.3},
        supplier_rates={},
    )
    return replace(baseline, **changes)


def _only_result(collector):
    return next(iter(collector.results(duration(days=1)).values()))


def _record_slots(collector, root, first, count, trades_by_area):
    for index in range(first, first + count):
        _record(collector, root, FIRST_SLOT + index * SLOT_LENGTH, trades_by_area)


def _running_result(collector):
    return next(iter(collector.results(SLOT_LENGTH, run_is_complete=False).values()))


def _daily_baseline(community):
    return _baseline(
        community,
        area_bills={"Community/House 1": 50.0, "Community/House 2": 30.0},
        daily_area_bills={
            "Community/House 1": [0.5 * SLOTS_PER_DAY],
            "Community/House 2": [0.3 * SLOTS_PER_DAY],
        },
    )


def _old_state(collector):
    state = json.loads(json.dumps(collector.get_state()))
    for key in ("daily_bills", "daily_bills_are_whole", "completed_days", "day_slots"):
        del state[key]
    for pv_stats in state["records"].values():
        del pv_stats["day"]
    return state


class TestOneRunMethod:

    def test_pv_energy_bought_by_any_asset_in_its_area_is_own_use(self, grid):
        # Given
        collector = RoiResultsCollector()
        trades = [
            _trade("H1 PV", "H1 Load", 1.0, price=20),
            _trade("H1 PV", "H1 Battery", 0.4, price=8),
            _trade("H1 PV", "H1 EV", 0.6, price=12),
            _trade("H1 PV", "H1 Heat Pump", 0.5, price=10),
            _trade("H1 PV", "House 1", 0.5, price=10, fee=1, buyer_origin="H2 Load"),
            _trade("Other PV", "H1 Load", 3.0, price=90),
        ]

        # When
        _record(collector, grid, FIRST_SLOT, {"House 1": trades})

        # Then
        result = _only_result(collector)
        assert result["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                capital_cost_per_kWp=1200,
                avoided_purchase=2.5 * (SUPPLIER_RATE + 3) / 100,
                sales_revenue=(10 - 1) / 100,
            )
        )
        assert result["self_consumption_ratio"] == pytest.approx(2.5 / GENERATION_KWH)
        assert result["basis"]["flags"] == ["storage_capex_excluded"]
        assert result["basis"]["baseline_method"] == "analytical"

    def test_a_repeated_slot_is_replaced_and_slots_add_up(self, grid):
        # Given
        collector = RoiResultsCollector()
        trades = {"House 1": [_trade("H1 PV", "H1 Load", 1.0)]}

        # When
        _record(collector, grid, FIRST_SLOT, trades)
        _record(collector, grid, FIRST_SLOT, trades)
        _record(collector, grid, SECOND_SLOT, trades)

        # Then
        result = _only_result(collector)
        assert result["basis"]["window_days"] == pytest.approx(2.0)
        assert result["self_consumption_ratio"] == pytest.approx(2.0 / (2 * GENERATION_KWH))

    def test_totals_carry_on_through_a_saved_and_restored_state(self, grid):
        # Given
        trades = {"House 1": [_trade("H1 PV", "H1 Load", 1.0, price=20)]}
        straight = RoiResultsCollector()
        for time_slot in (FIRST_SLOT, SECOND_SLOT, THIRD_SLOT):
            _record(straight, grid, time_slot, trades)
        saved = RoiResultsCollector()
        _record(saved, grid, FIRST_SLOT, trades)
        _record(saved, grid, SECOND_SLOT, trades)
        resumed = RoiResultsCollector()

        # When
        resumed.restore_state(json.loads(json.dumps(saved.get_state())))
        _record(resumed, grid, THIRD_SLOT, trades)

        # Then
        assert resumed.completed_slots == straight.completed_slots == 2
        assert _only_result(resumed) == _only_result(straight)

    def test_a_save_after_a_restore_and_before_an_update_keeps_the_totals(self, grid):
        # Given
        trades = {"House 1": [_trade("H1 PV", "H1 Load", 1.0, price=20)]}
        saved = RoiResultsCollector()
        _record(saved, grid, FIRST_SLOT, trades)
        _record(saved, grid, SECOND_SLOT, trades)
        state = json.loads(json.dumps(saved.get_state()))
        resumed = RoiResultsCollector()
        resumed.restore_state(state)

        # When
        saved_again = json.loads(json.dumps(resumed.get_state()))

        # Then
        assert saved_again["records"] == state["records"]

    def test_a_failure_carries_on_through_a_saved_and_restored_state(self, grid):
        # Given
        trades = {"House 1": [_trade("H1 PV", "H1 Load", 1.0, price=20)]}
        saved = RoiResultsCollector()
        _record(saved, grid, FIRST_SLOT, trades)
        with patch.object(RoiResultsCollector, "_slot_stats", side_effect=KeyError("boom")):
            _record(saved, grid, SECOND_SLOT, trades)
        resumed = RoiResultsCollector()

        # When
        resumed.restore_state(json.loads(json.dumps(saved.get_state())))
        _record(resumed, grid, THIRD_SLOT, trades)

        # Then
        assert _only_result(resumed)["unavailable"] == "calculation_failed"

    @pytest.mark.parametrize("run_in_realtime, expected_slots", [(True, 2), (False, 3)])
    def test_a_realtime_canary_network_run_keeps_one_slot_per_supplier_rate(
        self, grid, monkeypatch, run_in_realtime, expected_slots
    ):
        # Given
        monkeypatch.setattr(GlobalConfig, "CONFIG_TYPE", ConfigurationType.CANARY_NETWORK.value)
        monkeypatch.setattr(gsy_e.constants, "RUN_IN_REALTIME", run_in_realtime)
        monkeypatch.setattr(
            GlobalConfig, "market_maker_rate", {FIRST_SLOT: 20, SECOND_SLOT: 20, THIRD_SLOT: 40}
        )
        collector = RoiResultsCollector()

        # When
        for time_slot in (FIRST_SLOT, SECOND_SLOT, THIRD_SLOT):
            _record(collector, grid, time_slot, {})

        # Then
        assert len(collector.get_state()["supplier_rates"]) == expected_slots
        assert _only_result(collector)["basis"]["window_start"] == str(FIRST_SLOT)
        assert _only_result(collector)["basis"]["price_basis"] == "profile"

    def test_a_realtime_canary_network_run_keeps_one_restored_slot_per_supplier_rate(
        self, grid, monkeypatch
    ):
        # Given
        monkeypatch.setattr(
            GlobalConfig, "market_maker_rate", {FIRST_SLOT: 20, SECOND_SLOT: 20, THIRD_SLOT: 40}
        )
        past_slots = RoiResultsCollector()
        for time_slot in (FIRST_SLOT, SECOND_SLOT, THIRD_SLOT):
            _record(past_slots, grid, time_slot, {})
        monkeypatch.setattr(GlobalConfig, "CONFIG_TYPE", ConfigurationType.CANARY_NETWORK.value)
        monkeypatch.setattr(gsy_e.constants, "RUN_IN_REALTIME", True)
        resumed = RoiResultsCollector()

        # When
        resumed.restore_state(json.loads(json.dumps(past_slots.get_state())))

        # Then
        assert resumed.get_state()["supplier_rates"] == {
            str(FIRST_SLOT): 20,
            str(THIRD_SLOT): 40,
        }

    def test_a_failure_gives_an_unavailable_result_instead_of_failing_the_run(self, grid):
        # Given
        collector = RoiResultsCollector()
        _record(collector, grid, FIRST_SLOT, {})

        # When
        with patch.object(RoiResultsCollector, "_slot_stats", side_effect=KeyError("boom")):
            _record(collector, grid, SECOND_SLOT, {})

        # Then
        result = _only_result(collector)
        assert result["unavailable"] == "calculation_failed"
        assert result["window_days"] == pytest.approx(2.0)

    def test_a_failed_result_covers_the_same_window_as_a_good_one(self, grid):
        # Given
        collector = RoiResultsCollector()
        _record(collector, grid, FIRST_SLOT, {})
        _record(collector, grid, SECOND_SLOT, {})
        good = _only_result(collector)

        # When
        with patch.object(RoiResultsCollector, "_pv_report", side_effect=KeyError("boom")):
            failed = _only_result(collector)

        # Then
        assert failed["unavailable"] == "calculation_failed"
        assert failed["window_days"] == good["basis"]["window_days"]
        assert failed["window_days"] == pytest.approx(2.0)

    def test_price_basis_follows_whether_the_supplier_rate_varies(self, grid, monkeypatch):
        # Given
        constant = RoiResultsCollector()
        varying = RoiResultsCollector()

        # When
        _record(constant, grid, FIRST_SLOT, {})
        _record(constant, grid, SECOND_SLOT, {})
        monkeypatch.setattr(GlobalConfig, "market_maker_rate", {FIRST_SLOT: 20, SECOND_SLOT: 40})
        _record(varying, grid, FIRST_SLOT, {})
        _record(varying, grid, SECOND_SLOT, {})

        # Then
        assert _only_result(constant)["basis"]["price_basis"] == "scalar"
        assert _only_result(varying)["basis"]["price_basis"] == "profile"

    def test_shared_pv_without_a_baseline_gets_one_flagged_result(self, community):
        # Given
        collector = RoiResultsCollector()

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        result = _only_result(collector)
        assert "members" not in result
        assert "shared_asset_estimate" in result["basis"]["flags"]
        assert result["basis"]["baseline_method"] == "analytical"

    def test_wind_turbines_get_no_pv_result(self):
        # Given
        wind = Area("Wind", uuid="Wind", strategy=WindUserProfileStrategy(power_profile={0: 0}))
        grid = Area("Grid", uuid="Grid", children=[Area("Farm", uuid="Farm", children=[wind])])
        collector = RoiResultsCollector()

        # When
        _record(collector, grid, FIRST_SLOT, {})

        # Then
        assert collector.results(duration(days=1)) == {}

    def test_capacity_counts_every_panel(self, grid):
        # Given
        pv = grid.children[0].children[4]
        pv.strategy._energy_params.panel_count = 4  # pylint: disable=protected-access
        collector = RoiResultsCollector()

        # When
        _record(collector, grid, FIRST_SLOT, {})

        # Then
        assert _only_result(collector)["basis"]["capacity_kWp"] == 20


class TestTwoRunMethod:

    def test_shared_pv_is_appraised_against_the_baseline_bills(self, community):
        # Given
        collector = RoiResultsCollector(_baseline(community))

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        result = _only_result(collector)
        community_benefit = (0.5 - 0.2) + (0.3 - 0.1) + (0 + 0.3)
        assert result["basis"]["baseline_method"] == "simulation"
        assert result["cash_flow"] == pytest.approx(
            _expected_cash_flow(avoided_purchase=community_benefit)
        )
        assert result["members"]["House 1"]["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                avoided_purchase=(0.5 - 0.2) + 0.6 * 0.3,
                ownership_share=0.6,
                benefit_is_apportioned=True,
            )
        )
        assert result["members"]["House 2"]["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                avoided_purchase=(0.3 - 0.1) + 0.4 * 0.3,
                ownership_share=0.4,
                benefit_is_apportioned=True,
            )
        )
        assert result["members"]["House 2"]["basis"]["ownership_share"] == 0.4

    def test_members_share_the_outside_sales_of_a_shared_pv(self, community):
        # Given
        collector = RoiResultsCollector(_baseline(community))
        trades = _community_trades()
        trades["Community"].append(
            _trade("Community PV", "Community", 0.5, price=10, fee=1, buyer_origin="Outside")
        )

        # When
        _record(collector, community, FIRST_SLOT, trades)

        # Then
        result = _only_result(collector)
        assert result["members"]["House 1"]["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                avoided_purchase=(0.5 - 0.2) + 0.6 * 0.3,
                sales_revenue=0.6 * 0.09,
                ownership_share=0.6,
                benefit_is_apportioned=True,
            )
        )

    def test_shared_pv_keeps_the_flagged_estimate_until_the_run_finishes(self, community):
        # Given
        collector = RoiResultsCollector(_baseline(community))

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        running = next(iter(collector.results(duration(days=1), run_is_complete=False).values()))
        assert running["basis"]["baseline_method"] == "analytical"
        assert "shared_asset_estimate" in running["basis"]["flags"]
        assert "members" not in running
        assert _only_result(collector)["basis"]["baseline_method"] == "simulation"

    def test_bills_carry_on_through_a_saved_and_restored_state(self, community):
        # Given
        fingerprint = get_simulation_fingerprint(community, 7)
        straight = RoiResultsCollector()
        for time_slot in (FIRST_SLOT, SECOND_SLOT, THIRD_SLOT):
            _record(straight, community, time_slot, _community_trades())
        saved = RoiResultsCollector()
        _record(saved, community, FIRST_SLOT, _community_trades())
        _record(saved, community, SECOND_SLOT, _community_trades())
        resumed = RoiResultsCollector()

        # When
        resumed.restore_state(json.loads(json.dumps(saved.get_state())))
        _record(resumed, community, THIRD_SLOT, _community_trades())

        # Then
        assert resumed.baseline_export(fingerprint)["area_bills"] == pytest.approx(
            straight.baseline_export(fingerprint)["area_bills"]
        )

    def test_bills_of_two_areas_with_one_name_path_add_up(self, community):
        # Given
        collector = RoiResultsCollector()
        _record(collector, community, FIRST_SLOT, _community_trades())
        state = collector.get_state()
        state["done_bills"]["Old House 1"] = 0.1
        state["paths"]["Old House 1"] = "Community/House 1"

        # When
        collector.restore_state(state)

        # Then
        export = collector.baseline_export(get_simulation_fingerprint(community, 7))
        assert export["area_bills"]["Community/House 1"] == pytest.approx(0.2 + 0.1)

    def test_a_member_missing_from_the_area_withholds_member_results(self, community):
        # Given
        community.children[2].strategy.roi_parameters = PVRoiParameters(
            ownership_shares={"House 1": 0.6, "House 9": 0.4}
        )
        collector = RoiResultsCollector(_baseline(community))

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        result = _only_result(collector)
        assert "members" not in result
        assert "member_results_withheld" in result["basis"]["flags"]

    def test_a_member_name_used_twice_withholds_member_results(self, community):
        # Given
        community.children[1].children.append(Area("House 1", children=[Area("Inner Load")]))
        collector = RoiResultsCollector(_baseline(community))

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        result = _only_result(collector)
        assert "members" not in result
        assert "member_results_withheld" in result["basis"]["flags"]

    def test_a_different_supplier_rate_stops_the_run(self, community):
        # Given
        baseline = _baseline(community, supplier_rates={str(FIRST_SLOT): SUPPLIER_RATE + 1})
        collector = RoiResultsCollector(baseline)

        # When
        with pytest.raises(RoiBaselineError) as error:
            _record(collector, community, FIRST_SLOT, {})

        # Then
        assert "supplier rate" in str(error.value)

    def test_baseline_export_holds_bills_by_name_path(self, community):
        # Given
        collector = RoiResultsCollector()

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        export = collector.baseline_export(get_simulation_fingerprint(community, 7))
        assert export["area_bills"]["Community/House 1"] == pytest.approx(0.2)
        assert export["area_bills"]["Community/Community PV"] == pytest.approx(-0.3)
        assert export["supplier_rates"] == {str(FIRST_SLOT): SUPPLIER_RATE}

    def test_a_failed_collection_exports_no_baseline(self, community):
        # Given
        collector = RoiResultsCollector()
        _record(collector, community, FIRST_SLOT, _community_trades())

        # When
        with patch.object(RoiResultsCollector, "_area_bills", side_effect=KeyError("boom")):
            _record(collector, community, SECOND_SLOT, _community_trades())

        # Then
        assert collector.baseline_export(get_simulation_fingerprint(community, 7)) == {}


class TestDailyComparison:

    def test_a_closed_day_keeps_the_bills_of_its_own_slots(self, community):
        # Given
        collector = RoiResultsCollector()
        _record_slots(collector, community, 0, SLOTS_PER_DAY, _community_trades())

        # When
        _record_slots(collector, community, SLOTS_PER_DAY, 1, _community_trades())

        # Then
        export = collector.baseline_export(get_simulation_fingerprint(community, 7))
        assert export["daily_area_bills"]["Community/House 1"] == pytest.approx(
            [0.2 * SLOTS_PER_DAY]
        )
        assert export["area_bills"]["Community/House 1"] == pytest.approx(
            0.2 * (SLOTS_PER_DAY + 1)
        )

    def test_an_area_that_first_trades_on_day_two_has_no_bill_on_day_one(self, community):
        # Given
        collector = RoiResultsCollector()
        _record_slots(collector, community, 0, SLOTS_PER_DAY, {})

        # When
        _record_slots(collector, community, SLOTS_PER_DAY, SLOTS_PER_DAY + 1, _community_trades())

        # Then
        export = collector.baseline_export(get_simulation_fingerprint(community, 7))
        assert export["daily_area_bills"]["Community/House 1"] == pytest.approx(
            [0.0, 0.2 * SLOTS_PER_DAY]
        )

    def test_a_realtime_canary_network_run_keeps_no_daily_bills(self, community, monkeypatch):
        # Given
        monkeypatch.setattr(GlobalConfig, "CONFIG_TYPE", ConfigurationType.CANARY_NETWORK.value)
        monkeypatch.setattr(gsy_e.constants, "RUN_IN_REALTIME", True)
        collector = RoiResultsCollector()

        # When
        _record_slots(collector, community, 0, SLOTS_PER_DAY + 1, _community_trades())

        # Then
        assert collector.get_state()["daily_bills"] == {}

    def test_a_shared_pv_is_compared_with_the_baseline_over_the_completed_days(self, community):
        # Given
        collector = RoiResultsCollector(_daily_baseline(community))

        # When
        _record_slots(collector, community, 0, SLOTS_PER_DAY + 1, _community_trades())

        # Then
        result = _running_result(collector)
        day = {"window_generation_kWh": SLOTS_PER_DAY * GENERATION_KWH, "window_days": 1.0}
        assert result["basis"]["baseline_method"] == "simulation"
        assert result["basis"]["window_days"] == pytest.approx(1.0)
        assert "shared_asset_estimate" not in result["basis"]["flags"]
        assert result["cash_flow"] == pytest.approx(
            _expected_cash_flow(avoided_purchase=SLOTS_PER_DAY * 0.8, **day)
        )
        assert result["members"]["House 1"]["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                avoided_purchase=SLOTS_PER_DAY * ((0.5 - 0.2) + 0.6 * 0.3),
                ownership_share=0.6,
                benefit_is_apportioned=True,
                **day,
            )
        )
        assert result["members"]["House 2"]["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                avoided_purchase=SLOTS_PER_DAY * ((0.3 - 0.1) + 0.4 * 0.3),
                ownership_share=0.4,
                benefit_is_apportioned=True,
                **day,
            )
        )

    def test_a_run_that_stops_in_the_middle_of_a_day_is_compared_up_to_its_last_day(
        self, community
    ):
        # Given
        at_day_end = RoiResultsCollector(_daily_baseline(community))
        _record_slots(at_day_end, community, 0, SLOTS_PER_DAY + 1, _community_trades())
        stopped = RoiResultsCollector(_daily_baseline(community))
        _record_slots(stopped, community, 0, SLOTS_PER_DAY, _community_trades())

        # When
        more_trades = _community_trades()
        more_trades["Community"] *= 2
        _record_slots(stopped, community, SLOTS_PER_DAY, SLOTS_PER_DAY // 2, more_trades)

        # Then
        assert _running_result(stopped) == _running_result(at_day_end)
        assert _running_result(stopped)["basis"]["window_days"] == pytest.approx(1.0)

    def test_a_shared_pv_keeps_the_flagged_estimate_before_the_first_day_closes(self, community):
        # Given
        collector = RoiResultsCollector(_daily_baseline(community))

        # When
        _record_slots(collector, community, 0, SLOTS_PER_DAY, _community_trades())

        # Then
        result = _running_result(collector)
        assert result["basis"]["baseline_method"] == "analytical"
        assert "shared_asset_estimate" in result["basis"]["flags"]
        assert "members" not in result

    def test_a_baseline_without_daily_bills_is_compared_only_when_the_run_finishes(
        self, community
    ):
        # Given
        collector = RoiResultsCollector(_baseline(community))

        # When
        _record_slots(collector, community, 0, SLOTS_PER_DAY + 1, _community_trades())

        # Then
        assert "shared_asset_estimate" in _running_result(collector)["basis"]["flags"]
        finished = next(iter(collector.results(SLOT_LENGTH).values()))
        assert finished["basis"]["baseline_method"] == "simulation"

    def test_the_comparison_carries_on_through_a_saved_and_restored_state(self, community):
        # Given
        straight = RoiResultsCollector(_daily_baseline(community))
        _record_slots(straight, community, 0, SLOTS_PER_DAY + 2, _community_trades())
        saved = RoiResultsCollector(_daily_baseline(community))
        _record_slots(saved, community, 0, SLOTS_PER_DAY + 1, _community_trades())
        resumed = RoiResultsCollector(_daily_baseline(community))
        fingerprint = get_simulation_fingerprint(community, 7)

        # When
        resumed.restore_state(json.loads(json.dumps(saved.get_state())))
        _record_slots(resumed, community, SLOTS_PER_DAY + 1, 1, _community_trades())

        # Then
        assert _running_result(resumed) == _running_result(straight)
        assert _running_result(resumed)["basis"]["baseline_method"] == "simulation"
        assert resumed.baseline_export(fingerprint) == straight.baseline_export(fingerprint)

    def test_a_state_saved_before_the_daily_bills_gives_the_estimate_and_no_series(
        self, community
    ):
        # Given
        saved = RoiResultsCollector(_daily_baseline(community))
        _record_slots(saved, community, 0, SLOTS_PER_DAY + 1, _community_trades())
        resumed = RoiResultsCollector(_daily_baseline(community))

        # When
        resumed.restore_state(_old_state(saved))
        _record_slots(resumed, community, SLOTS_PER_DAY + 1, 1, _community_trades())

        # Then
        assert "shared_asset_estimate" in _running_result(resumed)["basis"]["flags"]
        export = resumed.baseline_export(get_simulation_fingerprint(community, 7))
        assert "daily_area_bills" not in export

    def test_a_state_without_daily_bills_closes_the_day_that_its_next_slot_ends(self, community):
        # Given
        saved = RoiResultsCollector(_daily_baseline(community))
        _record_slots(saved, community, 0, SLOTS_PER_DAY, _community_trades())
        resumed = RoiResultsCollector(_daily_baseline(community))

        # When
        resumed.restore_state(_old_state(saved))
        _record_slots(resumed, community, SLOTS_PER_DAY, 1, _community_trades())

        # Then
        result = _running_result(resumed)
        assert result["basis"]["baseline_method"] == "simulation"
        assert result["basis"]["window_days"] == pytest.approx(1.0)
        assert "shared_asset_estimate" not in result["basis"]["flags"]

    def test_a_state_restored_without_daily_bills_and_saved_again_exports_none(self, community):
        # Given
        saved = RoiResultsCollector(_daily_baseline(community))
        _record_slots(saved, community, 0, SLOTS_PER_DAY + 1, _community_trades())
        first = RoiResultsCollector(_daily_baseline(community))
        first.restore_state(_old_state(saved))
        _record_slots(first, community, SLOTS_PER_DAY + 1, SLOTS_PER_DAY, _community_trades())
        second = RoiResultsCollector(_daily_baseline(community))

        # When
        second.restore_state(json.loads(json.dumps(first.get_state())))
        _record_slots(second, community, 2 * SLOTS_PER_DAY + 1, 1, _community_trades())

        # Then
        export = second.baseline_export(get_simulation_fingerprint(community, 7))
        assert "daily_area_bills" not in export

    def test_a_baseline_with_fewer_days_than_the_run_gives_the_estimate(self, community):
        # Given
        collector = RoiResultsCollector(_daily_baseline(community))

        # When
        _record_slots(collector, community, 0, 2 * SLOTS_PER_DAY + 1, _community_trades())

        # Then
        result = _running_result(collector)
        assert result["basis"]["baseline_method"] == "analytical"
        assert "shared_asset_estimate" in result["basis"]["flags"]

    def test_a_resume_at_the_last_slot_of_a_day_keeps_the_day_of_the_pv(self, community):
        # Given
        straight = RoiResultsCollector(_daily_baseline(community))
        _record_slots(straight, community, 0, SLOTS_PER_DAY + 2, _community_trades())
        saved = RoiResultsCollector(_daily_baseline(community))
        _record_slots(saved, community, 0, SLOTS_PER_DAY, _community_trades())
        resumed = RoiResultsCollector(_daily_baseline(community))

        # When
        resumed.restore_state(json.loads(json.dumps(saved.get_state())))
        _record_slots(resumed, community, SLOTS_PER_DAY, 2, _community_trades())

        # Then
        assert _running_result(resumed) == _running_result(straight)
        assert _running_result(resumed)["basis"]["baseline_method"] == "simulation"

    def test_the_second_day_is_compared_with_the_second_day_of_the_baseline(self, community):
        # Given
        baseline = _baseline(
            community,
            daily_area_bills={
                "Community/House 1": [0.5 * SLOTS_PER_DAY, 1.0 * SLOTS_PER_DAY],
                "Community/House 2": [0.3 * SLOTS_PER_DAY, 0.6 * SLOTS_PER_DAY],
            },
        )
        collector = RoiResultsCollector(baseline)

        # When
        _record_slots(collector, community, 0, 2 * SLOTS_PER_DAY + 1, _community_trades())

        # Then
        result = _running_result(collector)
        assert result["basis"]["window_days"] == pytest.approx(2.0)
        assert result["cash_flow"] == pytest.approx(
            _expected_cash_flow(
                avoided_purchase=2 * SLOTS_PER_DAY * 0.8,
                window_generation_kWh=2 * SLOTS_PER_DAY * GENERATION_KWH,
                window_days=2.0,
            )
        )

    def test_the_price_basis_of_a_day_looks_only_at_the_rates_of_that_day(
        self, community, monkeypatch
    ):
        # Given
        rates = {FIRST_SLOT + index * SLOT_LENGTH: SUPPLIER_RATE for index in range(SLOTS_PER_DAY)}
        rates[FIRST_SLOT + SLOTS_PER_DAY * SLOT_LENGTH] = SUPPLIER_RATE + 10
        monkeypatch.setattr(GlobalConfig, "market_maker_rate", rates)
        collector = RoiResultsCollector(_daily_baseline(community))

        # When
        _record_slots(collector, community, 0, SLOTS_PER_DAY + 1, _community_trades())

        # Then
        assert _running_result(collector)["basis"]["price_basis"] == "scalar"
        finished = next(iter(collector.results(SLOT_LENGTH).values()))
        assert finished["basis"]["price_basis"] == "profile"

    def test_a_baseline_without_daily_bills_logs_a_warning(self, community, caplog):
        # Given
        old = _baseline(community).serializable_dict()
        new = _daily_baseline(community).serializable_dict()

        # When
        with caplog.at_level("WARNING"):
            load_baseline(new)
            after_new = caplog.text
            load_baseline(old)

        # Then
        assert "no daily bills" not in after_new
        assert "no daily bills" in caplog.text


class TestRunParameterSet:

    def test_a_run_given_a_set_appraises_its_pv_with_that_set(self, grid):
        # Given
        default_collector = RoiResultsCollector()
        collector = RoiResultsCollector(parameter_set=OTHER_PARAMETER_SET)
        trades = {"House 1": [_trade("H1 PV", "H1 Load", 1.0, price=20)]}

        # When
        _record(default_collector, grid, FIRST_SLOT, trades)
        _record(collector, grid, FIRST_SLOT, trades)

        # Then
        result = _only_result(collector)
        assert result["basis"]["parameter_set_version"] == "XX-2030.1"
        assert result["range"]["low"]["basis"]["parameter_set_version"] == "XX-2030.1/low"
        assert result["range"]["high"]["basis"]["parameter_set_version"] == "XX-2030.1/high"
        assert result["npv"] != pytest.approx(_only_result(default_collector)["npv"])

    def test_a_run_given_a_set_appraises_each_member_with_that_set(self, community):
        # Given
        collector = RoiResultsCollector(_baseline(community), OTHER_PARAMETER_SET)

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        members = _only_result(collector)["members"]
        for member in ("House 1", "House 2"):
            assert members[member]["basis"]["parameter_set_version"] == "XX-2030.1"
            assert (
                members[member]["range"]["high"]["basis"]["parameter_set_version"]
                == "XX-2030.1/high"
            )

    def test_a_run_given_no_set_keeps_the_built_in_one(self, grid):
        # Given
        collector = RoiResultsCollector()

        # When
        _record(collector, grid, FIRST_SLOT, {"House 1": [_trade("H1 PV", "H1 Load", 1.0)]})

        # Then
        assert _only_result(collector)["basis"]["parameter_set_version"] == "EU-2026.1"

    def test_no_set_loads_the_built_in_one(self):
        assert load_parameter_set(None) is DEFAULT_PARAMETER_SET

    def test_a_set_loads_from_its_dict(self):
        assert load_parameter_set(OTHER_PARAMETER_SET.serializable_dict()) == OTHER_PARAMETER_SET

    def test_a_set_missing_a_key_stops_the_run(self):
        # Given
        parameter_set = OTHER_PARAMETER_SET.serializable_dict()
        del parameter_set["discount_rate"]

        # When
        with pytest.raises(GSyException) as error:
            load_parameter_set(parameter_set)

        # Then
        assert "discount_rate" in str(error.value)

    def test_an_endpoint_buffer_builds_its_collector_with_the_set_of_the_run(self, community):
        # Given
        endpoint_buffer = SimulationEndpointBuffer(
            "job",
            7,
            community,
            False,
            roi_fingerprint=get_simulation_fingerprint(community, 7),
            roi_parameter_set=OTHER_PARAMETER_SET.serializable_dict(),
        )

        # When
        _record(endpoint_buffer.roi_results_collector, community, FIRST_SLOT, _community_trades())

        # Then
        result = _only_result(endpoint_buffer.roi_results_collector)
        assert result["basis"]["parameter_set_version"] == "XX-2030.1"

    def test_an_endpoint_buffer_with_a_baseline_builds_its_collector_with_the_set_of_the_run(
        self, community, monkeypatch
    ):
        # Given
        monkeypatch.setattr(gsy_e.constants, "RANDOM_ORDER", RandomOrder.HASH)
        endpoint_buffer = SimulationEndpointBuffer(
            "job",
            7,
            community,
            False,
            roi_baseline=_baseline(community).serializable_dict(),
            roi_fingerprint=get_simulation_fingerprint(community, 7),
            roi_parameter_set=OTHER_PARAMETER_SET.serializable_dict(),
        )

        # When
        _record(endpoint_buffer.roi_results_collector, community, FIRST_SLOT, _community_trades())

        # Then
        members = _only_result(endpoint_buffer.roi_results_collector)["members"]
        assert {member["basis"]["parameter_set_version"] for member in members.values()} == {
            "XX-2030.1"
        }
        assert set(members) == {"House 1", "House 2"}

    def test_an_invalid_set_stops_the_run_before_its_first_slot(self, community):
        # Given
        parameter_set = OTHER_PARAMETER_SET.serializable_dict()
        del parameter_set["discount_rate"]

        # When
        with pytest.raises(GSyException) as error:
            SimulationEndpointBuffer(
                "job",
                7,
                community,
                False,
                roi_fingerprint=get_simulation_fingerprint(community, 7),
                roi_parameter_set=parameter_set,
            )

        # Then
        assert "discount_rate" in str(error.value)

    def test_a_run_that_collects_no_roi_ignores_its_set(self, community):
        # When
        endpoint_buffer = SimulationEndpointBuffer(
            "job", 7, community, False, roi_parameter_set={"version_id": 1}
        )

        # Then
        assert endpoint_buffer.roi_results_collector is None


class TestRoiOptIn:

    def test_a_pv_without_roi_parameters_gets_no_result(self, community):
        # Given
        community.children[2].strategy.roi_parameters = None
        collector = RoiResultsCollector()

        # When
        _record(collector, community, FIRST_SLOT, _community_trades())

        # Then
        assert collector.results(duration(days=1)) == {}

    @pytest.mark.parametrize(
        "has_roi_parameters, roi_baseline, random_order, expected",
        [
            (True, None, RandomOrder.SHARED, True),
            (False, None, RandomOrder.SHARED, False),
            (False, {}, RandomOrder.SHARED, True),
            (False, None, RandomOrder.HASH, True),
        ],
    )
    def test_a_run_collects_only_when_a_pv_or_a_baseline_asks(
        self, community, monkeypatch, has_roi_parameters, roi_baseline, random_order, expected
    ):
        # Given
        monkeypatch.setattr(gsy_e.constants, "RANDOM_ORDER", random_order)
        if not has_roi_parameters:
            community.children[2].strategy.roi_parameters = None

        # When
        collected = is_roi_collected(community, roi_baseline)

        # Then
        assert collected is expected


class TestPVRoiArguments:

    @pytest.mark.parametrize(
        "arguments",
        [
            {"capital_cost_per_kWp": 0},
            {"capital_cost_per_kWp": -100},
            {"annual_generation_kWh": -1},
            {"ownership_shares": {"House 1": 0.6, "House 2": 0.3}},
            {"ownership_shares": {"House 1": 1.5}},
        ],
    )
    def test_invalid_inputs_stop_the_pv_from_being_built(self, arguments):
        # When
        with pytest.raises(GSyDeviceException) as error:
            PVStrategy(roi_parameters=PVRoiParameters(**arguments))

        # Then
        assert "misconfiguration" in str(error.value)

    def test_a_serialized_pv_keeps_its_roi_parameters(self):
        # Given
        parameters = PVRoiParameters(1200, 5000, {"House 1": 1.0})
        serialized = PVStrategy(roi_parameters=parameters).serialize()

        # When
        restored = PVStrategy(**PVStrategy.deserialize_args(serialized))

        # Then
        assert restored.roi_parameters == parameters

    def test_a_dict_of_roi_parameters_is_stored_as_the_dataclass(self):
        # When
        strategy = PVStrategy(roi_parameters={"capital_cost_per_kWp": 1300})

        # Then
        assert strategy.roi_parameters == PVRoiParameters(1300)
        assert strategy.serialize()["roi_parameters"] == PVRoiParameters(1300).serializable_dict()

    def test_profile_pv_keeps_its_capacity_through_serialisation(self):
        # Given
        strategy = PVUserProfileStrategy(power_profile={8: 100}, capacity_kW=3.5)

        # When
        restored = PVUserProfileStrategy(
            power_profile={8: 100}, capacity_kW=strategy.serialize()["capacity_kW"]
        )

        # Then
        assert restored.capacity_kW == 3.5


@pytest.mark.parametrize(
    "strategy_class",
    [
        PVStrategy,
        PVPredefinedStrategy,
        PVUserProfileStrategy,
        PVExternalStrategy,
        PVPredefinedExternalStrategy,
        PVUserProfileExternalStrategy,
        PVForecastExternalStrategy,
    ],
)
def test_every_pv_strategy_accepts_the_roi_inputs(strategy_class):
    # Given
    profile = {"power_profile": {0: 0}} if "UserProfile" in strategy_class.__name__ else {}
    parameters = PVRoiParameters(1200, 5000, {"House 1": 1.0})

    # When
    strategy = strategy_class(roi_parameters=parameters, **profile)

    # Then
    assert strategy.roi_parameters == parameters
