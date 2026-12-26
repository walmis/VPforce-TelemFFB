"""The corner shows the festive logo on December 24 to 26 only."""
import datetime

import pytest

from telemffb.ui.widgets.seasonal_logo import FESTIVE_LOGO, corner_logo

pytestmark = pytest.mark.unit

BUILD_LOGO = ":/image/TelemFFB_Logo.png"


@pytest.mark.parametrize('day', [datetime.date(2026, 12, 24), datetime.date(2026, 12, 25),
                                 datetime.date(2026, 12, 26)])
def test_festive_on_the_holidays(day):
    path, content_height = corner_logo(BUILD_LOGO, day)
    assert path == FESTIVE_LOGO
    assert content_height


@pytest.mark.parametrize('day', [datetime.date(2026, 12, 23), datetime.date(2026, 12, 27),
                                 datetime.date(2026, 11, 25), datetime.date(2027, 1, 24)])
def test_the_builds_own_logo_the_rest_of_the_year(day):
    assert corner_logo(BUILD_LOGO, day) == (BUILD_LOGO, None)
