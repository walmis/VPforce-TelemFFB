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

"""Side-by-side comparison of two profiles of one aircraft, read-only."""

import html
import logging
import re
from typing import Optional

from PyQt6 import QtCore, QtGui
from PyQt6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                             QHBoxLayout, QHeaderView, QLabel, QTableWidget, QTableWidgetItem,
                             QVBoxLayout)

import telemffb.globals as G
from telemffb import xmlutils
from telemffb.SettingsManager import SettingsManager
from telemffb.ui.dialogs.ProfileOfferDialog import describe
from telemffb.ui.theme.tokens import ATTENTION_AMBER_DARK, ATTENTION_AMBER_LIGHT, ROW_MATCH_GRAY
from telemffb.utils.device import DEVICE_ROLES, device_display_name

INHERITED_TIP = "Not set in this profile: inherited from the sim, class or built-in settings."

_TAG_RE = re.compile(r"<[^>]+>")


def plain_label(text: str) -> str:
    """A display name without the rich-text markup some of them carry."""
    return " ".join(html.unescape(_TAG_RE.sub("", text)).split())


def format_value(value: Optional[str], datatype: str) -> str:
    """A resolved value as a table cell: '-' where the profile has no such
    setting, Enabled/Disabled for a bool."""
    if value is None:
        return "-"
    if datatype == 'bool':
        return "Enabled" if value.strip().lower() == 'true' else "Disabled"
    return describe(value)


class ProfileCompareDialog(QDialog):
    """Two profiles of one aircraft pattern, setting by setting, for one
    device role.  The profile and device selectors and the differences
    filter re-read the comparison."""

    COL_SETTING, COL_SECTION, COL_A, COL_B = range(4)

    def __init__(self, sim: str, cls: str, pattern: str, profile_a: str, profile_b: str,
                 parent=None):
        super().__init__(parent)
        self._sim, self._cls, self._pattern = sim, cls, pattern
        self.setWindowTitle("Compare Profiles")
        self.setMinimumSize(760, 520)
        layout = QVBoxLayout(self)

        heading = QLabel(f"<b>{pattern}</b> ({SettingsManager.sim_label(sim)})")
        heading.setTextFormat(QtCore.Qt.TextFormat.RichText)
        layout.addWidget(heading)

        profiles = xmlutils.get_available_profiles(sim, cls, pattern)
        for p in (profile_a, profile_b):
            if p not in profiles:
                profiles.append(p)

        controls = QHBoxLayout()
        self.cb_profile_a = self._combo(profiles, profile_a)
        self.cb_profile_b = self._combo(profiles, profile_b)
        self.cb_device = QComboBox()
        for role in DEVICE_ROLES:
            self.cb_device.addItem(device_display_name(role), role)
        device = getattr(G, 'device_type', None)
        self.cb_device.setCurrentIndex(DEVICE_ROLES.index(device) if device in DEVICE_ROLES else 0)
        for text, widget in (("Profile A:", self.cb_profile_a), ("Profile B:", self.cb_profile_b),
                             ("Device:", self.cb_device)):
            controls.addWidget(QLabel(text))
            controls.addWidget(widget)
        controls.addStretch(1)
        self.chk_differences = QCheckBox("Show differences only")
        self.chk_differences.setChecked(True)
        controls.addWidget(self.chk_differences)
        layout.addLayout(controls)

        self.lb_summary = QLabel()
        layout.addWidget(self.lb_summary)

        self.table = QTableWidget(0, 4, self)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        layout.addWidget(self.table, 1)

        legend = QLabel("Italic gray: not set in the profile, inherited from the sim, class or built-in settings.")
        legend.setStyleSheet(f"color: {ROW_MATCH_GRAY};")
        layout.addWidget(legend)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._entries: list[dict] = []
        self.cb_profile_a.currentIndexChanged.connect(self.refresh)
        self.cb_profile_b.currentIndexChanged.connect(self.refresh)
        self.cb_device.currentIndexChanged.connect(self.refresh)
        self.chk_differences.toggled.connect(self.populate)
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        QtCore.QTimer.singleShot(0, self._fit_columns)

    @staticmethod
    def _combo(items, current) -> QComboBox:
        combo = QComboBox()
        combo.addItems(items)
        combo.setCurrentText(current)
        return combo

    def refresh(self):
        """Re-read the comparison for the selected profiles and device."""
        try:
            self._entries = xmlutils.compare_profiles(
                self._sim, self._pattern, self._cls,
                self.cb_profile_a.currentText(), self.cb_profile_b.currentText(),
                self.cb_device.currentData())
        except Exception:
            logging.exception("Profile comparison failed")
            self._entries = []
            self.table.setRowCount(0)
            self.lb_summary.setText("The comparison could not be read. See the log for details.")
            return
        self.populate()

    def populate(self):
        """Fill the table from the last comparison, filtered as selected."""
        differing = sum(1 for e in self._entries if e['differs'])
        if differing:
            self.lb_summary.setText(f"{differing} of {len(self._entries)} settings differ.")
        else:
            self.lb_summary.setText("No settings differ.")

        self.table.setHorizontalHeaderLabels(
            ["Setting", "Section", self.cb_profile_a.currentText(), self.cb_profile_b.currentText()])
        rows = [e for e in self._entries if e['differs'] or not self.chk_differences.isChecked()]
        dark = bool(getattr(G, 'useDarkMode', False))
        amber = QtGui.QColor(ATTENTION_AMBER_DARK if dark else ATTENTION_AMBER_LIGHT)
        gray = QtGui.QColor(ROW_MATCH_GRAY)
        self.table.setRowCount(len(rows))
        for row, e in enumerate(rows):
            name = QTableWidgetItem(plain_label(e['displayname']))
            name.setToolTip(e['name'])
            self.table.setItem(row, self.COL_SETTING, name)
            self.table.setItem(row, self.COL_SECTION, QTableWidgetItem(e['grouping']))
            for col, value, own in ((self.COL_A, e['a'], e['own_a']), (self.COL_B, e['b'], e['own_b'])):
                cell = QTableWidgetItem(format_value(value, e['datatype']))
                if value is not None and not own:
                    font = cell.font()
                    font.setItalic(True)
                    cell.setFont(font)
                    cell.setForeground(gray)
                    cell.setToolTip(f"{value}\n{INHERITED_TIP}")
                elif value:
                    cell.setToolTip(value)
                if e['differs'] and own:
                    cell.setForeground(amber)
                self.table.setItem(row, col, cell)
        self._fit_columns()

    def _fit_columns(self):
        """Size each column to its contents and header text.  The profile A
        column is at most half the table's width; profile B fills the rest."""
        header = self.table.horizontalHeader()
        metrics = header.fontMetrics()
        for col in (self.COL_SETTING, self.COL_SECTION, self.COL_A):
            self.table.resizeColumnToContents(col)
            label = self.table.horizontalHeaderItem(col).text()
            width = max(self.table.columnWidth(col), metrics.horizontalAdvance(label) + 24)
            if col == self.COL_A:
                width = min(width, self.table.viewport().width() // 2)
            self.table.setColumnWidth(col, width)
