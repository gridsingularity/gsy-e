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

from gsy_e.models.area import Area
from gsy_e.models.strategy.load_hours import LoadHoursStrategy
from gsy_e.models.strategy.commercial_producer import CommercialStrategy
from gsy_framework.constants_limits import ConstSettings


def get_setup(config):
    # Two sided market
    ConstSettings.MASettings.MARKET_TYPE = 2

    area = Area(
        "Grid",
        [
            Area(
                "House",
                [
                    Area(
                        "General Load",
                        strategy=LoadHoursStrategy(
                            avg_power_W=200,
                            hrs_of_day=list(range(0, 24)),
                            initial_buying_rate=30,
                            final_buying_rate=35,
                        ),
                    ),
                    Area(
                        "Commercial Energy Producer", strategy=CommercialStrategy(energy_rate=20)
                    ),
                ],
            ),
        ],
        config=config,
    )
    return area
