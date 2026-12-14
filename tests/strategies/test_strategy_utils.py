"""
Copyright 2018 Grid Singularity
This file is part of Grid Singularity Exchange

This program is free software: you can redistribute it and/or modify it under the terms of the GNU
Affero General Public License as published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without
even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License along with this program.
If not, see <http://www.gnu.org/licenses/>.
"""

from unittest.mock import Mock

from gsy_e.models.strategy import utils


class TestStrategyUtils:
    """Test utility functions for strategy modules."""

    @staticmethod
    def test_compute_altered_energy_positive_return_values():
        """Test compute_altered_energy with positive returned values."""
        random_generator_mock = Mock()
        random_generator_mock.gauss.return_value = 100  # Avoid random behavior
        assert (
            utils.compute_altered_energy(
                -1000, relative_std=10, random_generator=random_generator_mock
            )
            == 0
        )
        # Return 0 when the new energy flips the sign of the original
        assert (
            utils.compute_altered_energy(
                1000, relative_std=10, random_generator=random_generator_mock
            )
            > 0
        )

    @staticmethod
    def test_compute_altered_energy_negative_return_values():
        """Test compute_altered_energy with negative returned values."""
        random_generator_mock = Mock()
        random_generator_mock.gauss.return_value = -100  # Avoid random behavior
        assert (
            utils.compute_altered_energy(
                1000, relative_std=10, random_generator=random_generator_mock
            )
            == 0
        )
        # Return 0 when the new energy flips the sign of the original
        assert (
            utils.compute_altered_energy(
                -1000, relative_std=10, random_generator=random_generator_mock
            )
            < 0
        )
