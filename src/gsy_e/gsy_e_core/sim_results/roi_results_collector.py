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

import hashlib
import json
import logging
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum
from math import isclose
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Iterable, Iterator, List, Optional, Set, Union

from gsy_framework.constants_limits import ConstSettings, GlobalConfig
from gsy_framework.enums import RandomOrder
from gsy_framework.exceptions import GSyException
from gsy_framework.sim_results.roi.appraisal import calculate_roi
from gsy_framework.sim_results.roi.data_classes import (
    AllocationBasis,
    AreaFingerprint,
    BaselineMethod,
    PriceBasis,
    RoiBaseline,
    RoiFlag,
    RoiInputs,
    RoiParameterSet,
    SimulationFingerprint,
)
from gsy_framework.sim_results.roi.parameters import (
    ASSUMED_INPUTS,
    DEFAULT_CAPITAL_COST_PER_KWP,
    DEFAULT_PARAMETER_SET,
    DEFAULT_RANGE_LEVERS,
    OBSERVED_INPUTS,
)
from gsy_framework.sim_results.roi.range import calculate_range
from gsy_framework.sim_results.roi.report import FailedPVRoiReport, PVRoiReport, RoiBasis
import pendulum
from pendulum import DateTime, Duration

import gsy_e.constants
from gsy_e.gsy_e_core.util import get_market_maker_rate_from_time_slot
from gsy_e.models.strategy.commercial_producer import CommercialStrategy
from gsy_e.models.strategy.electrolyzer import ElectrolyzerStrategy
from gsy_e.models.strategy.ev_charger import EVChargerStrategy
from gsy_e.models.strategy.predefined_pv import PVUserProfileStrategy
from gsy_e.models.strategy.predefined_wind import WindUserProfileStrategy
from gsy_e.models.strategy.pv import PVStrategy
from gsy_e.models.strategy.storage import StorageStrategy

if TYPE_CHECKING:
    from gsy_e.models.area import Area

log = logging.getLogger(__name__)

BASELINE_FILE_NAME = "roi_baseline.json"


class RoiBaselineError(GSyException):
    """Raised when the baseline run cannot be compared with this run, listing every reason."""

    def __init__(self, problems: List[str]):
        self.problems = problems
        super().__init__("Invalid RoI baseline run: " + "; ".join(problems))


def name_path(area: "Area") -> str:
    """Return the names from the root to the area, which stay the same across two runs."""
    names = []
    while area is not None:
        names.append(area.name)
        area = area.parent
    return "/".join(reversed(names))


def all_areas(area: "Area") -> Iterator["Area"]:
    """Yield the area and every area below it."""
    yield area
    for child in area.children:
        yield from all_areas(child)


def _with_text_keys(value):
    if isinstance(value, dict):
        return {str(key): _with_text_keys(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_with_text_keys(item) for item in value]
    return value


def settings_digest(area: "Area") -> Optional[str]:
    """Return a hash of the asset settings, which stays short however long its profiles are."""
    if area.strategy is None:
        return None
    settings = json.dumps(_with_text_keys(area.strategy.serialize()), sort_keys=True, default=str)
    return hashlib.sha256(settings.encode()).hexdigest()


def get_simulation_fingerprint(root_area: "Area", seed: int) -> SimulationFingerprint:
    """Return the properties that two runs must share for their bills to be comparable."""
    config = root_area.config
    return SimulationFingerprint(
        seed=None if seed in (None, "") else int(seed),
        start_date=str(config.start_date),
        sim_duration_seconds=config.sim_duration.total_seconds(),
        slot_length_seconds=config.slot_length.total_seconds(),
        tick_length_seconds=config.tick_length.total_seconds(),
        market_type=ConstSettings.MASettings.MARKET_TYPE,
        bid_offer_match_type=ConstSettings.MASettings.BID_OFFER_MATCH_TYPE,
        grid_fee_type=config.grid_fee_type,
        random_order=gsy_e.constants.RANDOM_ORDER,
        areas={
            name_path(area): AreaFingerprint(
                type=type(area.strategy).__name__ if area.strategy else "Area",
                grid_fee_constant=area.grid_fee_constant,
                grid_fee_percentage=area.grid_fee_percentage,
                settings=settings_digest(area),
            )
            for area in all_areas(root_area)
        },
    )


def load_baseline(source: Union[str, Path, Dict]) -> RoiBaseline:
    """Return the baseline from a dict, a roi_baseline.json file or an export folder."""
    if not isinstance(source, dict):
        source = _read_baseline_file(Path(source))
    try:
        baseline = RoiBaseline.from_dict(source)
    except ValueError as ex:
        raise RoiBaselineError([str(ex)]) from ex
    if baseline.daily_area_bills is None:
        log.warning(
            "The RoI baseline holds no daily bills, so a shared PV gets estimated results "
            "until the run finishes."
        )
    return baseline


def load_parameter_set(source: Optional[Dict]) -> RoiParameterSet:
    """Return the parameter set of the run, or the built-in one when the run names none."""
    if source is None:
        return DEFAULT_PARAMETER_SET
    try:
        return RoiParameterSet.from_dict(source)
    except ValueError as ex:
        raise GSyException(str(ex)) from ex


def _read_baseline_file(path: Path) -> Dict:
    if path.is_dir():
        matches = sorted(path.rglob(BASELINE_FILE_NAME))
        if len(matches) != 1:
            raise RoiBaselineError(
                [f"expected one {BASELINE_FILE_NAME} under {path}, found {len(matches)}"]
            )
        path = matches[0]
    if not path.is_file():
        raise RoiBaselineError([f"{path} does not exist"])
    with open(path, encoding="utf-8") as baseline_file:
        try:
            return json.load(baseline_file)
        except (json.JSONDecodeError, UnicodeDecodeError) as ex:
            raise RoiBaselineError([f"{path} is not valid JSON: {ex}"]) from ex


def _shown(value) -> str:
    return repr(value.value if isinstance(value, Enum) else value)


def validate_fingerprint(
    baseline: RoiBaseline, fingerprint: SimulationFingerprint, shared_pv_paths: Iterable[str]
) -> List[str]:
    """Return every reason why the baseline run is not this run without its shared PVs."""
    baseline_fingerprint = baseline.fingerprint
    problems = [
        f"{item.name} is {_shown(getattr(baseline_fingerprint, item.name))} in the baseline "
        f"and {_shown(getattr(fingerprint, item.name))} in this run"
        for item in fields(SimulationFingerprint)
        if item.name != "areas"
        and getattr(baseline_fingerprint, item.name) != getattr(fingerprint, item.name)
    ]
    if baseline_fingerprint.random_order is not RandomOrder.HASH:
        problems.append("the baseline was not run with --random-order hash")

    baseline_areas = baseline_fingerprint.areas
    areas = fingerprint.areas
    removed = set(areas) - set(baseline_areas)
    problems.extend(
        f"{path} is in the baseline but not in this run"
        for path in sorted(set(baseline_areas) - set(areas))
    )
    problems.extend(
        f"{path} is missing from the baseline but is not a shared PV"
        for path in sorted(removed - set(shared_pv_paths))
    )
    if not removed:
        problems.append("the baseline has every area of this run, so no shared PV was removed")
    for path in sorted(set(areas) & set(baseline_areas)):
        differing = [
            item.name
            for item in fields(AreaFingerprint)
            if getattr(areas[path], item.name) != getattr(baseline_areas[path], item.name)
        ]
        if differing:
            problems.append(f"{path} differs between the two runs in {', '.join(differing)}")
    return problems


def validate_supplier_rate(baseline: RoiBaseline, time_slot: str, rate: float) -> None:
    """Raise when the supplier rate of a slot differs from the baseline run."""
    baseline_rate = baseline.supplier_rates.get(time_slot)
    if baseline_rate is not None and not isclose(baseline_rate, rate):
        raise RoiBaselineError(
            [
                f"the supplier rate at {time_slot} is {baseline_rate} in the baseline "
                f"and {rate} in this run"
            ]
        )


@dataclass
class _PVStats:
    own_use_kWh: float = 0.0
    avoided_purchase: float = 0.0
    sold_kWh: float = 0.0
    sales_revenue: float = 0.0
    generation_kWh: float = 0.0

    def __add__(self, other: "_PVStats") -> "_PVStats":
        return _PVStats(
            **{
                item.name: getattr(self, item.name) + getattr(other, item.name)
                for item in fields(self)
            }
        )


@dataclass
class _PVRecord:
    name: str
    path: str
    owner_name: str
    capacity_kWp: Optional[float]
    capacity_assumed: bool
    strategy: PVStrategy
    member_paths: Dict[str, str]
    community_paths: Set[str]
    flags: Set[RoiFlag] = field(default_factory=set)
    done: _PVStats = field(default_factory=_PVStats)
    slot: _PVStats = field(default_factory=_PVStats)
    day: _PVStats = field(default_factory=_PVStats)

    @property
    def total(self) -> _PVStats:
        return self.done + self.slot


@dataclass(frozen=True)
class _Comparison:
    """Bills of the baseline run and of this run by name path over the same period."""

    baseline_bills: Dict[str, float]
    bills: Dict[str, float]
    window_days: float
    covers_whole_run: bool


def _is_realtime_canary_run() -> bool:
    return GlobalConfig.is_canary_network() and gsy_e.constants.RUN_IN_REALTIME


def _leaves(area: "Area") -> Iterator["Area"]:
    for child in area.children:
        if child.children:
            yield from _leaves(child)
        elif child.strategy is not None:
            yield child


def _is_pv(area: "Area") -> bool:
    return isinstance(area.strategy, PVStrategy) and not isinstance(
        area.strategy, WindUserProfileStrategy
    )


def _has_roi_parameters(area: "Area") -> bool:
    return _is_pv(area) and area.strategy.roi_parameters is not None


def is_roi_collected(root_area: "Area", roi_baseline) -> bool:
    """Return whether the run reports RoI results or bills that a later run can compare with.

    A baseline run has no PV that asks for RoI, so --random-order hash is what marks it.
    """
    return (
        roi_baseline is not None
        or gsy_e.constants.RANDOM_ORDER is RandomOrder.HASH
        or any(_has_roi_parameters(leaf) for leaf in _leaves(root_area))
    )


def _is_battery(area: "Area") -> bool:
    return isinstance(area.strategy, StorageStrategy) and not isinstance(
        area.strategy, (EVChargerStrategy, ElectrolyzerStrategy)
    )


def _trader_uuid(trader) -> str:
    return trader.origin_uuid or trader.uuid


def _capacity_kWp(strategy: PVStrategy) -> Optional[float]:
    """Return the installed capacity of all panels together.

    The energy parameters hold it per panel, while a profile PV holds the total.
    """
    if isinstance(strategy, PVUserProfileStrategy) and strategy.capacity_kW is not None:
        return strategy.capacity_kW
    energy_params = strategy._energy_params  # pylint: disable=protected-access
    if getattr(energy_params, "capacity_kW", None) is None:
        return None
    return energy_params.capacity_kW * energy_params.panel_count


class RoiResultsCollector:
    """Collect the RoI inputs of every PV during a run and appraise them when it finishes.

    The owner of a PV is the area that contains it. A PV trade whose buyer is any asset inside
    that area, a battery included, is own use valued at the supplier rate plus the grid fees the
    buyer would otherwise have paid. Any other PV trade is revenue. The net bill of each area in
    its parent market is kept too, so that a shared PV can be appraised against a baseline run
    without it.

    Totals are kept for completed slots plus the slot in progress, which a repeated publish of
    the same slot replaces, so they do not grow with the length of the run. The supplier rates
    do, by one entry per slot, see `_record_supplier_rate`. So does the bill of each area at the
    end of each completed day, which a run with a baseline compares a shared PV with.
    """

    def __init__(
        self,
        baseline: Optional[RoiBaseline] = None,
        parameter_set: Optional[RoiParameterSet] = None,
    ):
        self._baseline = baseline
        self._parameter_set = parameter_set or DEFAULT_PARAMETER_SET
        self._records: Dict[str, _PVRecord] = {}
        self._paths: Dict[str, str] = {}
        self._current_slot: Optional[DateTime] = None
        self._completed_slots = 0
        self._done_bills: Dict[str, float] = {}
        self._slot_bills: Dict[str, float] = {}
        self._supplier_rates: Dict[str, float] = {}
        self._failure: Optional[str] = None
        self._restored_stats: Dict[str, Dict[str, _PVStats]] = {}
        self._daily_bills: Dict[str, List[float]] = {}
        self._completed_days = 0
        self._day_slots = 0
        self._series_is_whole = True

    @property
    def completed_slots(self) -> int:
        """Return how many slots the totals cover, not counting the slot in progress."""
        return self._completed_slots

    def get_state(self) -> Dict:
        """Return the totals, so that a resumed run can carry them on."""
        stats = {
            uuid: {"done": record.done, "slot": record.slot, "day": record.day}
            for uuid, record in self._records.items()
        }
        stats.update(self._restored_stats)
        return {
            "completed_slots": self._completed_slots,
            "current_slot": str(self._current_slot) if self._current_slot is not None else None,
            "done_bills": dict(self._done_bills),
            "slot_bills": dict(self._slot_bills),
            "supplier_rates": dict(self._supplier_rates),
            "paths": dict(self._paths),
            "failure": self._failure,
            "daily_bills": {path: list(days) for path, days in self._daily_bills.items()},
            "daily_bills_are_whole": self._series_is_whole,
            "completed_days": self._completed_days,
            "day_slots": self._day_slots,
            "records": {
                uuid: {name: asdict(value) for name, value in pv_stats.items()}
                for uuid, pv_stats in stats.items()
            },
        }

    def restore_state(self, state: Dict) -> None:
        """Set back the totals of get_state.

        A PV record needs its area, so its totals wait until the next update meets that PV.

        A state without the daily bills restores with none, so the comparison of a shared PV
        starts at the next day boundary and the run exports no daily bills.
        """
        self._completed_slots = state["completed_slots"]
        self._current_slot = (
            pendulum.parse(state["current_slot"]) if state["current_slot"] is not None else None
        )
        self._done_bills = dict(state["done_bills"])
        self._slot_bills = dict(state["slot_bills"])
        self._supplier_rates = {}
        for time_slot, rate in state["supplier_rates"].items():
            self._record_supplier_rate(time_slot, rate)
        self._paths = dict(state["paths"])
        self._failure = state.get("failure")
        self._records = {}
        self._restored_stats = {
            uuid: {"day": _PVStats()}
            | {name: _PVStats(**value) for name, value in pv_stats.items()}
            for uuid, pv_stats in state["records"].items()
        }
        self._daily_bills = {
            path: list(days) for path, days in state.get("daily_bills", {}).items()
        }
        self._series_is_whole = state.get("daily_bills_are_whole", False)
        self._completed_days = state.get("completed_days", 0)
        self._day_slots = state.get("day_slots", 0)

    def update(self, root_area: "Area") -> None:
        """Record the current spot market slot, replacing an earlier record of the same slot."""
        try:
            self._update(root_area)
        except RoiBaselineError:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            if self._failure is None:
                log.exception("RoI collection failed, so its results will be unavailable.")
            self._failure = f"collection_failed: {ex}"

    def _update(self, root_area: "Area") -> None:
        if root_area.spot_market is None:
            return
        time_slot = root_area.spot_market.time_slot
        if time_slot != self._current_slot:
            if self._current_slot is not None:
                self._complete_slot(root_area.config.slot_length)
            self._current_slot = time_slot

        supplier_rate = get_market_maker_rate_from_time_slot(time_slot) or 0.0
        if self._baseline is not None:
            validate_supplier_rate(self._baseline, str(time_slot), supplier_rate)
        self._record_supplier_rate(str(time_slot), supplier_rate)

        areas = list(all_areas(root_area))
        self._paths.update({area.uuid: name_path(area) for area in areas})
        self._slot_bills = self._area_bills(areas)
        for leaf in _leaves(root_area):
            if _has_roi_parameters(leaf) and leaf.parent.spot_market is not None:
                record = self._record(leaf)
                record.slot = self._slot_stats(leaf, record, supplier_rate)

    def _record_supplier_rate(self, time_slot: str, rate: float) -> None:
        """Keep the supplier rate of a slot, or each rate only once in a realtime Canary run.

        Such a run never ends, so its state would otherwise grow without end. See `_basis` for
        what the rates feed.
        """
        if _is_realtime_canary_run() and rate in self._supplier_rates.values():
            return
        self._supplier_rates[time_slot] = rate

    def _complete_slot(self, slot_length: Duration) -> None:
        self._completed_slots += 1
        for record in self._records.values():
            record.done = record.total
            record.slot = _PVStats()
        for pv_stats in self._restored_stats.values():
            pv_stats["done"] = pv_stats["done"] + pv_stats["slot"]
            pv_stats["slot"] = _PVStats()
        for uuid, bill in self._slot_bills.items():
            self._done_bills[uuid] = self._done_bills.get(uuid, 0.0) + bill
        self._slot_bills = {}
        days = int((self._completed_slots * slot_length).total_days())
        if days > int(((self._completed_slots - 1) * slot_length).total_days()):
            self._close_day(days)

    def _close_day(self, days: int) -> None:
        """Keep the totals and the bills of every area as they stand at the end of the day.

        A realtime Canary Network run never ends and takes no baseline, so it keeps no bills.
        """
        for record in self._records.values():
            record.day = record.done
        for pv_stats in self._restored_stats.values():
            pv_stats["day"] = pv_stats["done"]
        self._completed_days = days
        self._day_slots = self._completed_slots
        if _is_realtime_canary_run():
            return
        for path, bill in self._by_path(self._done_bills).items():
            daily_bills = self._daily_bills.setdefault(path, [])
            daily_bills.extend([0.0] * (days - 1 - len(daily_bills)))
            daily_bills.append(bill)

    @staticmethod
    def _area_bills(areas: List["Area"]) -> Dict[str, float]:
        """Return what each area paid net in its parent market.

        A market agent trades under its area uuid both in the parent market and in the market of
        the area itself, so only trades of the children of the market count, or the two would
        cancel.
        """
        bills: Dict[str, float] = {}
        for area in areas:
            if not area.children or area.spot_market is None:
                continue
            children = {child.uuid for child in area.children}
            for trade in area.spot_market.trades:
                if trade.buyer.uuid in children:
                    paid = trade.trade_price / 100.0
                    bills[trade.buyer.uuid] = bills.get(trade.buyer.uuid, 0.0) + paid
                if trade.seller.uuid in children:
                    earned = (trade.trade_price - trade.fee_price) / 100.0
                    bills[trade.seller.uuid] = bills.get(trade.seller.uuid, 0.0) - earned
        return bills

    def _record(self, pv: "Area") -> _PVRecord:
        if pv.uuid not in self._records:
            owner = pv.parent
            shares = pv.strategy.roi_parameters.ownership_shares
            candidates = [
                area
                for area in all_areas(owner)
                if area is not owner and area.children and area.name in shares
            ]
            names = [area.name for area in candidates]
            member_paths = {
                area.name: name_path(area) for area in candidates if names.count(area.name) == 1
            }
            capacity = _capacity_kWp(pv.strategy)
            record = _PVRecord(
                name=pv.name,
                path=name_path(pv),
                owner_name=owner.name,
                capacity_kWp=capacity,
                capacity_assumed=capacity is None
                or (
                    isinstance(pv.strategy, PVUserProfileStrategy)
                    and pv.strategy.capacity_kW is None
                ),
                strategy=pv.strategy,
                member_paths=member_paths,
                community_paths={
                    name_path(child)
                    for child in owner.children
                    if not isinstance(child.strategy, CommercialStrategy)
                },
            )
            if set(member_paths) != set(shares):
                record.flags.add(RoiFlag.MEMBER_RESULTS_WITHHELD)
            restored = self._restored_stats.pop(pv.uuid, None)
            if restored is not None:
                record.done = restored["done"]
                record.day = restored["day"]
            self._records[pv.uuid] = record
        return self._records[pv.uuid]

    @staticmethod
    def _slot_stats(pv: "Area", record: _PVRecord, supplier_rate: float) -> _PVStats:
        owner = pv.parent
        own_leaves = {leaf.uuid: leaf for leaf in _leaves(owner) if leaf.uuid != pv.uuid}
        if any(_is_battery(leaf) for leaf in own_leaves.values()):
            record.flags.add(RoiFlag.STORAGE_CAPEX_EXCLUDED)
        if any(_is_pv(leaf) for leaf in own_leaves.values()):
            record.flags.add(RoiFlag.NOT_SEPARABLE)
        if owner.config.grid_fee_type != 1:
            record.flags.add(RoiFlag.PERCENTAGE_GRID_FEES_EXCLUDED)

        stats = _PVStats(
            generation_kWh=pv.strategy.state.get_energy_production_forecast_kWh(
                owner.spot_market.time_slot, 0.0
            )
        )
        for trade in owner.spot_market.trades:
            if trade.seller.uuid != pv.uuid:
                continue
            buyer = own_leaves.get(_trader_uuid(trade.buyer))
            if buyer is not None:
                path_fee = buyer.parent.get_path_to_root_fees()
                stats.own_use_kWh += trade.traded_energy
                stats.avoided_purchase += trade.traded_energy * (supplier_rate + path_fee) / 100.0
            else:
                stats.sold_kWh += trade.traded_energy
                stats.sales_revenue += (trade.trade_price - trade.fee_price) / 100.0
        return stats

    def _bills_by_path(self) -> Dict[str, float]:
        totals = dict(self._done_bills)
        for uuid, bill in self._slot_bills.items():
            totals[uuid] = totals.get(uuid, 0.0) + bill
        return self._by_path(totals)

    def _by_path(self, totals: Dict[str, float]) -> Dict[str, float]:
        by_path: Dict[str, float] = {}
        for uuid, bill in totals.items():
            if uuid in self._paths:
                path = self._paths[uuid]
                by_path[path] = by_path.get(path, 0.0) + bill
        return by_path

    def shared_pv_paths(self, root_area: "Area") -> Set[str]:
        """Return the name paths of every PV that has co-owners."""
        return {
            name_path(leaf)
            for leaf in _leaves(root_area)
            if _has_roi_parameters(leaf) and leaf.strategy.roi_parameters.ownership_shares
        }

    def baseline_export(self, fingerprint: SimulationFingerprint) -> Dict:
        """Return what a later run needs to use this run as its RoI baseline.

        A run whose collection failed returns nothing, so no later run compares with bills that
        miss a slot. A run resumed from a state without its daily bills exports none.
        """
        if self._failure is not None:
            return {}
        return RoiBaseline(
            fingerprint=fingerprint,
            area_bills=self._bills_by_path(),
            supplier_rates=dict(self._supplier_rates),
            daily_area_bills=(
                {path: list(days) for path, days in self._daily_bills.items()}
                if self._series_is_whole
                else None
            ),
        ).serializable_dict()

    def results(self, slot_length: Duration, run_is_complete: bool = True) -> Dict:
        """Return the serialised RoI result of every PV, keyed by its uuid.

        See `_comparison` for the period a shared PV is compared over.
        """
        window_days = ((self._completed_slots + 1) * slot_length).total_days()
        baseline_paths = (
            set(self._baseline.fingerprint.areas) if self._baseline is not None else None
        )
        comparison = self._comparison(slot_length, window_days, run_is_complete)
        results = {}
        for uuid, record in self._records.items():
            try:
                if self._failure is not None:
                    raise RuntimeError(self._failure)
                is_compared = (
                    comparison is not None
                    and bool(record.strategy.roi_parameters.ownership_shares)
                    and record.path not in baseline_paths
                )
                report = (
                    self._pv_report(record, comparison.window_days, comparison)
                    if is_compared
                    else self._pv_report(record, window_days, None)
                )
                results[uuid] = report.serializable_dict()
            except Exception as ex:  # pylint: disable=broad-except
                log.exception("RoI appraisal of %s failed.", record.name)
                results[uuid] = FailedPVRoiReport(
                    str(ex), window_days=window_days
                ).serializable_dict()
        return results

    def _comparison(
        self, slot_length: Duration, window_days: float, run_is_complete: bool
    ) -> Optional[_Comparison]:
        """Return the bills of both runs over the longest period that the baseline covers.

        The baseline holds no bill for part of a day, so a run that stops in the middle of a day
        is compared up to the end of its last completed day.
        """
        if self._baseline is None:
            return None
        if run_is_complete:
            return _Comparison(
                baseline_bills=self._baseline.area_bills,
                bills=self._bills_by_path(),
                window_days=window_days,
                covers_whole_run=True,
            )
        baseline_daily_bills = self._baseline.daily_area_bills
        if (
            baseline_daily_bills is None
            or self._day_slots == 0
            or any(len(days) < self._completed_days for days in baseline_daily_bills.values())
        ):
            return None
        day = self._completed_days - 1
        return _Comparison(
            baseline_bills={path: days[day] for path, days in baseline_daily_bills.items()},
            bills={path: days[day] for path, days in self._daily_bills.items()},
            window_days=(self._day_slots * slot_length).total_days(),
            covers_whole_run=False,
        )

    def _pv_report(
        self, record: _PVRecord, window_days: float, comparison: Optional[_Comparison]
    ) -> PVRoiReport:
        strategy = record.strategy
        stats = record.day if comparison and not comparison.covers_whole_run else record.total
        inputs = RoiInputs(
            capacity_kWp=record.capacity_kWp or 0.0,
            capital_cost_per_kWp=strategy.roi_parameters.capital_cost_per_kWp
            or DEFAULT_CAPITAL_COST_PER_KWP,
            ownership_share=1.0,
            avoided_purchase=stats.avoided_purchase,
            sales_revenue=stats.sales_revenue,
            window_generation_kWh=stats.generation_kWh,
            window_days=window_days,
            annual_generation_kWh=strategy.roi_parameters.annual_generation_kWh,
        )
        flags = set(record.flags)
        if comparison is not None:
            community_benefit = sum(
                comparison.baseline_bills.get(path, 0.0) - comparison.bills.get(path, 0.0)
                for path in record.community_paths
            )
            inputs = replace(inputs, avoided_purchase=community_benefit - stats.sales_revenue)
        elif strategy.roi_parameters.ownership_shares:
            flags.add(RoiFlag.SHARED_ASSET_ESTIMATE)

        basis = self._basis(record, inputs, flags, comparison is not None)
        report = self._appraise(inputs, basis, stats.own_use_kWh, stats.sold_kWh)
        if comparison is not None and RoiFlag.MEMBER_RESULTS_WITHHELD not in flags:
            report = replace(
                report,
                members={
                    name: self._member_report(
                        record,
                        inputs,
                        stats,
                        basis,
                        comparison.bills,
                        name,
                        share,
                        comparison.baseline_bills,
                    )
                    for name, share in strategy.roi_parameters.ownership_shares.items()
                },
            )
        return report

    def _member_report(
        self,
        record: _PVRecord,
        inputs: RoiInputs,
        stats: _PVStats,
        basis: RoiBasis,
        bills: Dict[str, float],
        name: str,
        share: float,
        baseline_bills: Dict[str, float],
    ) -> PVRoiReport:
        """Return the result of one co-owner.

        It holds the bill difference of the co-owner plus its share of what the PV earned, both
        inside and outside the community. When every area of the community is a co-owner, the
        co-owners add up to the community result.
        """
        path = record.member_paths[name]
        internal_earnings = -bills.get(record.path, 0.0) - stats.sales_revenue
        bill_difference = baseline_bills.get(path, 0.0) - bills.get(path, 0.0)
        member_inputs = replace(
            inputs,
            ownership_share=share,
            benefit_is_apportioned=True,
            avoided_purchase=bill_difference + share * internal_earnings,
            sales_revenue=share * stats.sales_revenue,
        )
        member_basis = replace(basis, ownership_share=share, member_name=name, member_path=path)
        return self._appraise(
            member_inputs, member_basis, share * stats.own_use_kWh, share * stats.sold_kWh
        )

    def _appraise(
        self, inputs: RoiInputs, basis: RoiBasis, own_use_kWh: float, sold_kWh: float
    ) -> PVRoiReport:
        result = calculate_roi(inputs, self._parameter_set)
        return PVRoiReport(
            result=result,
            basis=basis,
            self_consumption_ratio=(
                own_use_kWh / inputs.window_generation_kWh
                if inputs.window_generation_kWh > 0
                else None
            ),
            range=(
                calculate_range(
                    inputs, self._parameter_set, DEFAULT_RANGE_LEVERS, own_use_kWh, sold_kWh
                )
                if result.unavailable is None
                else None
            ),
        )

    def _basis(
        self, record: _PVRecord, inputs: RoiInputs, flags: Set[RoiFlag], uses_baseline: bool
    ) -> RoiBasis:
        assumed: List[str] = list(ASSUMED_INPUTS)
        observed: List[str] = list(OBSERVED_INPUTS)
        if record.strategy.roi_parameters.capital_cost_per_kWp is None:
            assumed.append("capital_cost")
        (assumed if record.capacity_assumed else observed).append("capacity")
        window_start = min(self._supplier_rates) if self._supplier_rates else None
        rates = self._supplier_rates_until(window_start, inputs.window_days)
        return RoiBasis(
            baseline_method=(
                BaselineMethod.SIMULATION if uses_baseline else BaselineMethod.ANALYTICAL
            ),
            allocation_basis=AllocationBasis.MARKET_CLEARING,
            price_basis=PriceBasis.PROFILE if len(rates) > 1 else PriceBasis.SCALAR,
            window_start=window_start,
            window_days=inputs.window_days,
            window_is_metered=False,
            ownership_share=inputs.ownership_share,
            capacity_kWp=inputs.capacity_kWp,
            capital_cost_per_kWp=inputs.capital_cost_per_kWp,
            annual_generation_kWh=inputs.annual_generation_kWh,
            asset_name=record.name,
            owner_name=record.owner_name,
            last_realised_year=None,
            inputs_observed=observed,
            inputs_assumed=assumed,
            flags=list(flags),
        )

    def _supplier_rates_until(self, window_start: Optional[str], window_days: float) -> Set[float]:
        if window_start is None:
            return set()
        window_end = str(pendulum.parse(window_start) + pendulum.duration(days=window_days))
        return {rate for time_slot, rate in self._supplier_rates.items() if time_slot < window_end}
