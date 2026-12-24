import uuid
from dataclasses import asdict, fields
from unittest.mock import Mock, MagicMock, patch

import pytest
from gsy_framework.constants_limits import ConstSettings, GlobalConfig
from gsy_framework.enums import SpotMarketTypeEnum
from pendulum import datetime, duration, today
from pony.orm import Database

import gsy_e.constants
import gsy_e.gsy_e_core.user_profile_handler
from gsy_e.gsy_e_core.user_profile_handler import (ProfilesHandler, ProfileDBConnectionHandler,
                                                   ProfileDBConnectionException,
                                                   SCMFeesRatesProfileDatapoint)
from gsy_e.models.area import Area
from gsy_e.models.strategy.predefined_load import DefinedLoadStrategy
from gsy_e.models.strategy.predefined_pv import PVUserProfileStrategy

CUSTOM_DATETIME = today()
PV_UUID = uuid.uuid4()
LOAD_UUID = uuid.uuid4()


@pytest.fixture(name="area_tree")
def area_tree_fixture():
    """Fixture for a simple area tree setup."""
    gsy_e.constants.CONFIGURATION_ID = str(uuid.uuid4())
    area = Area("root", children=[
        Area("Community", children=[
            Area("Load", strategy=DefinedLoadStrategy(
                daily_load_profile_uuid=str(LOAD_UUID))),
            Area("PV", strategy=PVUserProfileStrategy(
                power_profile_uuid=str(PV_UUID)))
        ])
    ])
    yield area
    gsy_e.constants.CONFIGURATION_ID = ""


class TestProfileDBConnectionHandler:
    # pylint: disable=protected-access, attribute-defined-outside-init

    def setup_method(self):
        self.profiles_handler = ProfilesHandler()
        profile_db = ProfileDBConnectionHandler()
        profile_db._db = MagicMock(autospec=Database)
        self.profiles_handler.db = profile_db

    def test_update_time_and_buffer_profiles_returns_error_for_missing_profiles(
            self, area_tree):
        self.profiles_handler._should_buffer_profiles = Mock(return_value=True)
        # only the load profile is saved in the DB
        self.profiles_handler.db._get_profile_uuids_from_db = Mock(
            return_value=[LOAD_UUID])
        self.profiles_handler.db.buffer_profile_types = Mock(return_value=None)
        with pytest.raises(ProfileDBConnectionException):
            self.profiles_handler.update_time_and_buffer_profiles(
                CUSTOM_DATETIME, area_tree)

    def test_update_time_and_buffer_profiles_only_buffers_used_profiles(
            self, area_tree):
        self.profiles_handler._should_buffer_profiles = Mock(return_value=True)
        # return one more profile uuid from the DB
        self.profiles_handler.db._get_profile_uuids_from_db = Mock(
            return_value=[LOAD_UUID, PV_UUID, uuid.uuid4()])
        self.profiles_handler.db.buffer_profile_types = Mock(return_value=None)
        self.profiles_handler.db._buffer_all_profiles = Mock(return_value=None)
        self.profiles_handler.db._buffer_time_slots = Mock(return_value=None)
        self.profiles_handler.update_time_and_buffer_profiles(
            CUSTOM_DATETIME, area_tree)
        assert set(self.profiles_handler.db._profile_uuids) == {LOAD_UUID, PV_UUID}


class TestScmDataProfiles:
    """Test how the SCM tariff and fee profiles are read by the ProfilesHandler."""

    START = datetime(2026, 1, 1)

    def setup_method(self):
        # pylint: disable=attribute-defined-outside-init
        self._market_type = ConstSettings.MASettings.MARKET_TYPE
        ConstSettings.MASettings.MARKET_TYPE = SpotMarketTypeEnum.COEFFICIENTS.value
        gsy_e.constants.CONFIGURATION_ID = str(uuid.uuid4())
        self.handler = ProfilesHandler()
        self.handler.db = MagicMock(spec=ProfileDBConnectionHandler)
        self.area = MagicMock(strategy=None, children=[])

    def teardown_method(self):
        ConstSettings.MASettings.MARKET_TYPE = self._market_type
        gsy_e.constants.CONFIGURATION_ID = ""

    def _update(self, timestamp, is_canary_network=False):
        with patch.object(GlobalConfig, "is_canary_network", return_value=is_canary_network):
            self.handler.update_time_and_buffer_profiles(timestamp, self.area)

    def test_simulation_returns_the_profiles_of_the_current_slot(self):
        next_slot = self.START + duration(hours=1)
        self.handler.db.get_scm_data_profiles_for_period.return_value = {
            self.START: {"home": "first"},
            next_slot: {"home": "second"},
        }

        self._update(self.START)
        assert self.handler.current_scm_profiles == {"home": "first"}
        self._update(next_slot)
        assert self.handler.current_scm_profiles == {"home": "second"}
        self._update(next_slot + duration(hours=1))
        assert self.handler.current_scm_profiles == {}

    def test_simulation_reads_the_db_once_per_buffer_duration(self):
        self.handler.db.get_scm_data_profiles_for_period.return_value = {}
        period = self.handler.SCM_PROFILES_BUFFER_DURATION

        for hour in range(int(period.total_hours()) + 1):
            self._update(self.START + duration(hours=hour))

        calls = self.handler.db.get_scm_data_profiles_for_period.call_args_list
        assert [call.args[:2] for call in calls] == [
            (self.START, self.START + period),
            (self.START + period, self.START + period + period),
        ]

    def test_canary_network_reads_the_db_on_every_slot(self):
        self.handler.db.get_scm_data_profiles.return_value = {"home": "live"}

        self._update(self.START, is_canary_network=True)
        self._update(self.START, is_canary_network=True)

        assert self.handler.current_scm_profiles == {"home": "live"}
        assert self.handler.db.get_scm_data_profiles.call_count == 2
        self.handler.db.get_scm_data_profiles_for_period.assert_not_called()

    def test_profiles_are_not_read_for_non_scm_simulations(self):
        ConstSettings.MASettings.MARKET_TYPE = SpotMarketTypeEnum.ONE_SIDED.value

        self._update(self.START)

        assert self.handler.current_scm_profiles == {}
        self.handler.db.get_scm_data_profiles_for_period.assert_not_called()

    def test_activate_clears_the_buffer_of_the_previous_simulation(self):
        self.handler.db.get_scm_data_profiles_for_period.return_value = {
            self.START: {"home": "old"}
        }
        self._update(self.START)

        self.handler.activate()
        assert self.handler.current_scm_profiles == {}
        self.handler.db.get_scm_data_profiles_for_period.return_value = {
            self.START: {"home": "new"}
        }
        self._update(self.START)

        assert self.handler.current_scm_profiles == {"home": "new"}

    def test_all_values_of_the_datapoint_are_read(self):
        # pylint: disable=protected-access
        names = [field.name for field in fields(SCMFeesRatesProfileDatapoint)]
        values = {name: index for index, name in enumerate(names)}

        datapoint = ProfileDBConnectionHandler._create_scm_datapoint(Mock(**values))

        assert asdict(datapoint) == values
