#
# This file is part of the TelemFFB distribution (https://github.com/walmis/TelemFFB).
# Copyright (c) 2023 Valmantas Palikša.
# Copyright (c) 2023 Micah Frisby
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#

"""The logo for the window's corner: the festive one on December 24 to 26,
the build's own (release, beta or dev) the rest of the year."""
import datetime
from typing import Optional

#: The festive logo, and the image rows the logo itself takes in it: the
#: rest is the hat above it and the lights below (see CornerLogo).
FESTIVE_LOGO = ":/image/TelemFFB_Logo_xmas.png"
FESTIVE_CONTENT_HEIGHT = 422


def is_festive(day: datetime.date) -> bool:
    """Whether ``day`` is December 24, 25 or 26."""
    return day.month == 12 and 24 <= day.day <= 26


def corner_logo(build_logo: str, day: Optional[datetime.date] = None) -> tuple[str, Optional[int]]:
    """The logo to show and its ``content_height`` (None: all of it)."""
    if is_festive(day or datetime.date.today()):
        return FESTIVE_LOGO, FESTIVE_CONTENT_HEIGHT
    return build_logo, None
