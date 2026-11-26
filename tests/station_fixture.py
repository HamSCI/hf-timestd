"""A made-up station position for tests: the centre of grid FN31pr.

Tests never carry a real station's precise latitude and longitude.  They use
a grid centre, computed here so no coordinate is typed into a test file.
"""
from hamsci_dsp.geometry import grid_to_latlon

TEST_GRID = "FN31pr"
TEST_LAT, TEST_LON = grid_to_latlon(TEST_GRID)
