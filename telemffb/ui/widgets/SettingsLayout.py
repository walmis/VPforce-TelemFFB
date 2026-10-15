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


import html
import inspect
import json
import logging
import os
import re

from PyQt6 import QtWidgets, QtCore
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction, QCursor, QIcon, QFont, QColor, QPixmap
from PyQt6.QtWidgets import (QGridLayout, QLabel, QPushButton, QStyle, QMessageBox,
                             QToolButton, QCheckBox, QComboBox, QLineEdit, QFileDialog, QSpinBox, QHBoxLayout,
                             QMenu)

from telemffb.ButtonPressThread import ButtonPressThread
from telemffb.ui.theme.tokens import ACTIVE_GREEN
from telemffb.ui.widgets.custom_widgets import (InfoLabel, NoWheelSlider, NoWheelNumberSlider, vpf_purple, Toggle, EraseButton, NoWheelComboBox)
from telemffb.ui.dialogs.ConfiguratorDialog import ConfiguratorDialog
from telemffb.ui.dialogs.AdvancedSpringDialog import AdvancedSpringDialog
from telemffb.ui.dialogs.AdvancedGDialog import AdvancedGDialog
from telemffb.hw.button_refs import button_binding_label, parse_button_ref
from telemffb.hw.ffb_rhino import HapticEffect
from telemffb.hw.moza_base_mode import force_sensing_hidden_settings
from telemffb.state.app_state import AppState
from telemffb.telem import TelemManager
from telemffb.utils import validate_vpconf_profile, device_pid_key, dbprint, HiDpiPixmap
import telemffb.utils as utils
import styles
from telemffb import globals as G
from telemffb import xmlutils
from telemffb.xml.merge import gate_failures, gate_references

PREVIEW_BUTTON_SIZE = 20          # matches the -/+ step buttons
LIVE_TEXT_HANDLE_WIDTH = 40       # fits a live readout such as "12.3%" on the handle
PREVIEW_ACTIVE_HANDLE = ACTIVE_GREEN  # the green the live loop paints active effects


def preview_tooltip_html(paragraphs):
    """A tooltip that wraps: Qt only word-wraps RICH text tooltips, so the
    paragraphs go out as HTML.  Callers escape their own dynamic text;
    the template keeps a small gap between paragraphs."""
    return "".join(f"<p style='margin:0 0 4px 0'>{p}</p>" for p in paragraphs)


PREVIEW_GLYPHS = {'pv': "▶", 'pvall': "▶▶"}   # the play buttons, by slot
PREVIEW_STOP_GLYPH = "■"
_PREVIEW_HELD = 'previewHeld'      # dynamic property: this widget was disabled by the lock


def lock_preview_rows(root, spec, locked, slot=None):
    """A playing preview's rows are hands-off until it ends.

    The preview reads its settings once, when it starts; an edit mid-run
    would not be heard, and the form rebuild an erase triggers leaves the
    row in a state the run knows nothing about.  So while it plays: the
    slider handle(s) go the live-effect green (the cue the telemetry loop
    gives an active effect), the slider, its -/+ steppers, value entry,
    unit box and erase button are disabled, and the button that started
    it (``slot``: 'pv' play, 'pvall' play-all) reads as a stop.  Unlocking
    re-enables only what the lock disabled - a row disabled for its own
    reasons stays so - and puts every play glyph back.

    Everything is found by object name under ``root`` (any widget above
    the settings form), so this is also what a rebuild mid-run replays on
    the fresh widgets: no reference to a widget survives a rebuild.
    """
    for row in spec.rows:
        for prefix in ('sld_', 'dsld_', 'dfsld_'):
            for slider in root.findChildren(NoWheelSlider, f"{prefix}{row}"):
                slider.setActive(locked)
                _hold(slider, locked)
        for cls, prefix in ((QPushButton, 'sldm_'), (QPushButton, 'sldp_'), (QPushButton, 'eb_'),
                            (QLineEdit, 'vle_'), (NoWheelComboBox, 'ud_')):
            for widget in root.findChildren(cls, f"{prefix}{row}"):
                _hold(widget, locked)
        for kind, glyph in PREVIEW_GLYPHS.items():
            for button in root.findChildren(QPushButton, f"{kind}_{row}"):
                button.setText(PREVIEW_STOP_GLYPH if locked and kind == slot else glyph)


def _hold(widget, locked):
    if locked:
        if widget.isEnabled():
            widget.setProperty(_PREVIEW_HELD, True)
            widget.setEnabled(False)
    elif widget.property(_PREVIEW_HELD):
        widget.setProperty(_PREVIEW_HELD, False)
        widget.setEnabled(True)


class SettingsLayout(QGridLayout):
    expanded_items = []
    prereq_list = []
    ##########
    # debug settings
    show_col_debug = False      # shows column, span, indent in label tooltip
    show_slider_debug = False   # set to true for slider values shown
    show_order_debug = False    # set to true for order numbers shown
    show_replaced = False
    show_settings_names = False # show setting internal name instead of displayname
    bump_up = True              # set to false for no row bumping up

    all_sliders = []
    incrvalue = 1

    # Grid column of the value/entry widgets (sliders, dropdowns, buttons).
    # Each indent level consumes one grid column to its left (expander,
    # checkbox, label), so this value also sets how deep the row layout can
    # nest: a label needs ENTRY_COL - 3 >= indent to keep a non-zero span.
    # ENTRY_COL = 6 supports up to indent 3 (e.g. Axis Control > Trim Following
    # > AP Following > child); generate_settings_row clamps anything deeper so
    # labels never collapse to zero width. The value/erase/stretch columns are
    # all derived from this, so it is the single knob for the entry position.
    ENTRY_COL = 6

    def __init__(self, parent=None, mainwindow=None):
        super(SettingsLayout, self).__init__(parent)
        self.exclusive_list = []
        self.parent_expander_dict = {}
        self.revert_targets = {}  # per-setting: value the setting resolves to without the user override
        self.unit_previous_values = {}  # Track previous unit for conversion; build_rows below reads it
        # Slider caches _rebuild_slider_caches() (re)populates on every layout
        # rebuild - on_update_telemetry's recolor pass reads these instead of
        # walking findChildren() every ~50ms. See bind()/repaint_active_settings().
        self._active_setting_sliders = []          # NoWheelSlider, excluding live-key number sliders
        self.live_key_sliders = []                 # [(NoWheelNumberSlider, live_telemetry_key), ...]
        self.live_text_sliders = []                # [(NoWheelNumberSlider, live_telemetry_key), ...]
        self._gate_refs = set()                    # settings named by a render/enable gate
        result = None
        if G.settings_mgr.current_sim != 'nothing':
            a, b, result = xmlutils.read_single_model(G.settings_mgr.current_sim, G.settings_mgr.current_aircraft_name)

        self.mainwindow = mainwindow
        if result:
            self.build_rows(result)
        else:
            self._build_empty_notice()
        self.device = HapticEffect()
        self.setColumnMinimumWidth(self.ENTRY_COL + 2, 20)  # value column
        self.trigger_form_reload = True
        self.advanced_spring_settings = None
        self.adv_spr_dialog = None
        self.advanced_g_settings = None
        self.adv_g_dialog = None

    def handleScrollKeyPressEvent(self, event):
        # Forward key events to each slider in the layout
        for i in range(self.count()):
            item = self.itemAt(i)
            if isinstance(item.widget(), NoWheelSlider()):
                item.widget().handleKeyPressEvent(event)

    def append_prereq_count(self, datalist):
        for item in datalist:
            item['prereq_count'] = ''
            item['has_expander'] = ''
            for pr in self.prereq_list:
                if item['name'] == pr['prereq']:
                    item['prereq_count'] = pr['count']
            p_count = 0
            if item['prereq_count'] != '':
                p_count = int(item['prereq_count'])

            if p_count > 1 or (p_count == 1 and item['hasbump'] != 'true'):
                item['has_expander'] = 'true'
            if '.0' in item['order']:
                item['has_expander'] = 'false'

    def has_bump(self, datalist):
        for item in datalist:
            item['hasbump'] = ''
            bumped_up = item['order'][-1:] == '1' and '.' in item['order']
            if bumped_up:
                for b in datalist:
                    if item['prereq'] == b['name']:
                        b['hasbump'] = 'true'

    def get_parent_indent(self, datalist):
        name_map = {item['name']: item for item in datalist}

        for item in datalist:
            indent = 0
            parent_name = item.get('prereq')

            # Check if order meets the ".endswith('1')" and contains '.' condition
            order = item.get('order', '')
            skip_increment = (
                    isinstance(order, str) and
                    '.' in order and
                    order.strip().endswith('1')
            )

            while parent_name in name_map:
                parent = name_map[parent_name]

                # A top-level group is a flush-left section header, so its
                # children start at indent 0. A nested group (one carrying a
                # prereq of its own) renders as an ordinary indented row, so
                # keep counting and climb through it like any other parent.
                if parent.get('datatype') == 'group' and not parent.get('prereq'):
                    break

                if not skip_increment:
                    indent += 1
                skip_increment = False  # Only skip increment for the first level

                parent_name = parent.get('prereq')

            item['indent'] = indent

    def add_expanded(self, datalist):
        for item in datalist:
            item['parent_expanded'] = ''
            for exp in self.expanded_items:
                if item['prereq'] == exp:
                    item['parent_expanded'] = 'true'
                else:
                    item['parent_expanded'] = 'false'

    def is_top_level_expanded(self, item, datalist, _visited=None):
        """
        Recursively check if the top-level parent of `item` is in self.expanded_items.

        `_visited` guards against cyclic / self-referential prereq chains. One can
        arise when a mid-chain parent is dropped during the settings merge: were
        `enable_custom_x_axis` removed, eliminate_no_prereq would leave its child
        `custom_x_axis` orphaned. The substring parent lookup below
        then matches the orphan's prereq (`enable_custom_x_axis`) against the only
        surviving name that is a substring of it -- `custom_x_axis` itself -- so the row
        becomes its own parent. Without this guard that recurses until Python's limit and
        takes the whole settings form down with a RecursionError (wiping every setting).
        """
        if _visited is None:
            _visited = set()
        if item['name'] in _visited:
            # Cycle / dangling self-reference: treat as not expanded so the orphaned
            # row is simply hidden rather than crashing the form.
            return False
        _visited.add(item['name'])

        prereq = item.get('prereq', '')
        if not prereq:
            # Reached the top-level item
            if '.0' in item['order']:
                return True
            else:
                return item['name'] in self.expanded_items

        # Find the parent item by its name
        parent_item = next((x for x in datalist if x['name'] in prereq), None)

        if parent_item is None:
            # Broken link; treat as not expanded
            return False

        # Recurse upward
        return self.is_top_level_expanded(parent_item, datalist, _visited)

    def is_visible(self, datalist):
        for item in datalist:
            bumped_up = item['order'][-1:] == '1' and '.' in item['order']
            iv = 'false'
            cond = ''

            if item['prereq'] == '':
                iv = 'true'
                cond = 'no prereq needed'
                pcount = 0
                if item['datatype'] == 'group':
                    for prereqs in datalist:
                        if item['name'] in prereqs['prereq']:
                            pcount += 1
                    if pcount == 0:
                        iv = 'false'
            else:
                if not self.is_top_level_expanded(item, datalist):
                    iv = 'false'
                else:
                    for p in datalist:
                        if p['name'] in item['prereq']:
                            #  check if the parent's value is part of the prereq string
                            if p['value'] in item['prereq'] or p['value'].lower() == 'true':
                                if p.get('has_expander', 'false').lower() == 'true':
                                    if p['name'] in self.expanded_items and p.get('is_visible', 'false') == 'true':
                                        iv = 'true'
                                        cond = 'item parent expanded'
                                    elif (p.get('hasbump', 'false').lower() == 'true' and bumped_up
                                          and p.get('is_visible', 'false').lower() == 'true'):
                                        iv = 'true'
                                        cond = 'parent hasbump & bumped'
                                elif p.get('is_visible', 'false').lower() == 'true':
                                    if p.get('hasbump', 'false').lower() == 'true' and bumped_up:
                                        iv = 'true'
                                        cond = 'parent hasbump & bumped no expander par vis'
                                    if '.0' in p['order']:
                                        iv = 'true'
                            break
            if item['datatype'] == 'convert':
                iv = 'false'
            item['is_visible'] = iv

            # for things not showing debugging:
            # if iv.lower() == 'true':
            #     print (f"{item['displayname']} visible because {cond}")

    def apply_conditional_gates(self, datalist):
        """Apply the cross-tree `render_prereq` / `enable_prereq` gates.

        Unlike `prereq` (which is both tree parentage and visibility), these
        gate a setting on the current value of *other* bool or button
        settings anywhere in the tree:

          - `render_prereq` failing -> hide the row (is_visible = 'false').
          - `enable_prereq` failing -> keep it visible but disabled, with an
            explanatory tooltip stored on the item.

        Grammar (both fields): comma-separated tokens; `name` requires that
        setting be set (a true bool, a bound button), `!name` requires it
        unset; ALL tokens must pass.  A referenced setting absent from the
        resolved set is treated as unset.
        Runs after is_visible() so it can override visibility, and before
        eliminate_invisible() so hidden rows are dropped.
        """
        values = {it['name']: (it.get('value') or '') for it in datalist}
        displaynames = {it['name']: (it.get('displayname') or it['name']).strip() for it in datalist}
        datatypes = {it['name']: it.get('datatype') for it in datalist}
        self._gate_refs = {ref for it in datalist for field in ('render_prereq', 'enable_prereq')
                           for ref in gate_references(it.get(field))}

        def state(ref, is_set):
            if datatypes.get(ref) == 'button':
                return 'bound' if is_set else 'not bound'
            return 'enabled' if is_set else 'disabled'

        def reason(failing):
            parts = [f"{displaynames.get(ref, ref)} is {state(ref, is_set)}" for ref, is_set in failing]
            return "Disabled because " + " and ".join(parts)

        for item in datalist:
            item['force_disabled'] = False
            item['disabled_reason'] = ''

            render_expr = (item.get('render_prereq') or '').strip()
            if render_expr and gate_failures(render_expr, values):
                item['is_visible'] = 'false'

            enable_expr = (item.get('enable_prereq') or '').strip()
            if enable_expr and item.get('is_visible', 'false').lower() == 'true':
                failing = gate_failures(enable_expr, values)
                if failing:
                    item['force_disabled'] = True
                    item['disabled_reason'] = reason(failing)
        return datalist

    @staticmethod
    def hide_for_force_sensing(datalist):
        """Hide what a MOZA base in Force Sensing does not play, when the
        spring mode is MOZA Force Sensing (see force_sensing_hidden_settings)."""
        hidden = force_sensing_hidden_settings(datalist)
        for item in datalist:
            if item['name'] in hidden:
                item['is_visible'] = 'false'

    @staticmethod
    def follow_editor_base_mode():
        """Offline, a MOZA base with Force Sensing takes the mode of the
        aircraft the form shows (see TelemManager.follow_editor_base_mode).
        Every edit rebuilds the form, so this also covers a value that
        equals the inherited one and is erased or never written."""
        sm = G.settings_mgr
        if not sm.offline_mode or not sm.offline_scope:
            return
        if G.current_device_config_scope not in (None, G.device_type):
            # the form shows another instance's device
            return
        TelemManager.follow_editor_base_mode(sm.current_sim, sm.current_aircraft_name,
                                             sm.current_class, active_profile=sm.active_profile or None)

    def eliminate_invisible(self, datalist):
        newlist = []
        for item in datalist:
            if item['is_visible'] == 'true':
                newlist.append(item)

        for item in newlist:
            item['prereq_count'] = '0'
            pcount = 0
            for row in newlist:
                if row['prereq'] == item['name']:
                    pcount += 1
                    if row['has_expander'].lower() == 'true':
                        pcount -= 1
            item['prereq_count'] = str(pcount)

        return newlist

    def read_active_prereqs(self, datalist):
        p_list = []
        for item in datalist:
            found = False
            count = 0
            itemname = item.get('name','')
            for p in datalist:
                prereq = p.get('prereq', '')
                if itemname in prereq:
                    if ('.' in prereq or itemname == prereq):
                        count += 1
                        found = True
                # If 'prereq' is not in the list, add a new entry
            if found:
                p_list.append({'prereq': item['name'], 'value': item['value'], 'count': count})
        return p_list

    def set_mode(self, mode, setting, datalist):
        #save the new mode to file
        for item in datalist:
            if item['name'] == setting:
                item['value'] = mode
                G.settings_mgr.write_to_xml(G.settings_mgr.current_sim,
                              G.settings_mgr.current_class,
                              G.settings_mgr.current_pattern,
                              item['value'],
                              item['name'])

    def convert_to_springmode(self, datalist):
        # read old value from xml, remap & erase old setting
        # List of (name, new_mode)
        mode_map = {
            "adv_spr_override_enabled": "ADVANCED",
            "aircraft_is_spring_centered": "CENTER",
            "aircraft_is_fbw": "FBW",
            "override_spring_enabled": "CUSTOM"
        }
        for item in datalist:
            for name, mode in mode_map.items():
                if item['name'] == name and item['value'] == 'true':
                    G.settings_mgr.erase_from_xml(
                        G.settings_mgr.current_sim,
                        G.settings_mgr.current_class,
                        G.settings_mgr.current_pattern,
                        name
                    )
                    self.set_mode(mode, "spring_mode", datalist)

    def convert_msfs_forcetrim_to_springmode(self, datalist):
        mode_map = {
            "force_trim_enabled": "FORCETRIM",
        }
        for item in datalist:
            for name, mode in mode_map.items():
                if item['name'] == name and item['value'] == 'true':
                    G.settings_mgr.erase_from_xml(
                        G.settings_mgr.current_sim,
                        G.settings_mgr.current_class,
                        G.settings_mgr.current_pattern,
                        name
                    )
                    self.set_mode(mode, "spring_mode", datalist)

    def convert_collective_to_springmode(self, datalist):
        mode_map = {
            "collective_ft_ovd_enabled": "FORCETRIM",
        }

        for item in datalist:
            for name, mode in mode_map.items():
                if item['name'] == name and item['value'] == 'true':
                    G.settings_mgr.erase_from_xml(
                        G.settings_mgr.current_sim,
                        G.settings_mgr.current_class,
                        G.settings_mgr.current_pattern,
                        name
                    )
                    self.set_mode(mode, "spring_mode", datalist)

    def convert_dcs_il2_pedal_to_springmode(self, datalist):
        mode_map = {
            "Dynamic Spring": "DYNAMIC",
            "Static Spring": "STATIC",
            "No Spring": "NOSPRING",
            "Sim Default": "NONE",
        }

        for item in datalist:
            if item['name'] == 'pedal_spring_mode':
                spring_mode = mode_map.get(item['value'])
                if spring_mode:
                    G.settings_mgr.erase_from_xml(
                        G.settings_mgr.current_sim,
                        G.settings_mgr.current_class,
                        G.settings_mgr.current_pattern,
                        item['name']
                    )
                    self.set_mode(spring_mode, 'spring_mode', datalist)

    def set_gforce_effect(self, mode, datalist):
        for item in datalist:
            if item['name'] == 'gforce_effect':
                item['value'] = mode
        G.settings_mgr.write_to_xml(G.settings_mgr.current_sim,
                              G.settings_mgr.current_class,
                              G.settings_mgr.current_pattern,
                              item['name'],
                              item['value'])

    def convert_to_gforcemode(self, datalist):
        mode_map = {
            'gforce_effect_enable': 'LEGACY',
            'new_gforce_effect_enable': 'NEW',
        }

        for item in datalist:
            for name, mode in mode_map.items():
                if item['name'] == name and item['value'] == 'true':
                    G.settings_mgr.erase_from_xml(
                        G.settings_mgr.current_sim,
                        G.settings_mgr.current_class,
                        G.settings_mgr.current_pattern,
                        name
                    )
                    self.set_mode(mode, "gforce_effect_mode", datalist)


    def build_rows(self, datalist):
        self._preview_rows_by_device = None      # recomputed per rebuild (see _preview_devices_for)
        sorted_data = sorted(datalist, key=lambda x: float(x['order']))
        # self.prereq_list = xmlutils.read_prereqs()
        self.convert_to_springmode(sorted_data)
        self.convert_dcs_il2_pedal_to_springmode(sorted_data)
        self.convert_msfs_forcetrim_to_springmode(sorted_data)
        self.convert_collective_to_springmode(sorted_data)
        self.convert_to_gforcemode(sorted_data)
        self.prereq_list = self.read_active_prereqs(sorted_data)
        self.has_bump(sorted_data)
        self.append_prereq_count(sorted_data)
        self.add_expanded(sorted_data)
        self.is_visible(sorted_data)
        self.apply_conditional_gates(sorted_data)
        self.hide_for_force_sensing(sorted_data)
        self.follow_editor_base_mode()
        self.get_parent_indent(sorted_data)
        newlist = self.eliminate_invisible(sorted_data)

        # With no profile to hold a change, every row is built disabled and
        # says so in its tooltip; row 0 explains once and offers the wizard.
        # Trim calibration is hidden in this state for the same reason.
        missing = self._profile_missing()
        if missing:
            for item in newlist:
                item['force_disabled'] = True
                item['disabled_reason'] = ("This aircraft has no profile, so this setting cannot "
                                           "be changed. Create a new profile or clone one.")

        def is_expanded(item):
            if item['name'] in self.expanded_items:
                return True
            for row in sorted_data:
                if row['name'] == item['prereq'] and is_expanded(row):
                    return True
            return False

        i = 1 if missing else 0         # leave row 0 to the notice
        for item in newlist:
            bumped_up = item['order'][-1:] == '1' and '.' in item['order']
            rowdisabled = bool(item.get('force_disabled', False))
            addrow = False
            is_expnd = is_expanded(item)
            # print(f"{item['order']} - {item['value']} - b {bumped_up} - hb {item['hasbump']} - ex {is_expnd} - hs {item['has_expander']} - pex {item['parent_expanded']} - iv {item['is_visible']} - pcount {item['prereq_count']} - {item['displayname']} - pr {item['prereq']}")
            if item['is_visible'].lower() == 'true':
                i += 1
                if bumped_up:
                    if self.bump_up:  # debug
                        i -= 1   # bump .1 setting onto the enable row
                self.generate_settings_row(item, i, rowdisabled)

        spacerItem = QtWidgets.QSpacerItem(20, 40, QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Expanding)
        self.addItem(spacerItem, i+1, 1, 1, 1)

        if missing:
            # The per-row flag greys the value widgets and sets the tooltip;
            # this catches everything else on the form - erase buttons, enum
            # dropdowns, whatever a later row type adds - so nothing on it can
            # write.  The notice goes in afterward, so its button stays live.
            self._disable_every_widget(self)
            self._build_no_profile_notice()

        # a rebuild mid-preview (an erase, an expander, a checkbox elsewhere)
        # makes fresh rows: the playing spec's come back held, its button a stop
        preview = getattr(self.mainwindow, 'preview', None)
        spec, slot = preview.running_spec() if preview is not None else (None, None)
        if spec is not None and self.parentWidget() is not None:
            lock_preview_rows(self.parentWidget(), spec, True, slot=slot)

        # set expander column minimum size so it does not shrink and shift layout when no expanders are visible
        self.setColumnMinimumWidth(0, 30)

        # Give entry column a high stretch factor, all others remain default 0.
        # When window is resized, the entry column will grow to take up all the new space
        self.setColumnStretch(self.ENTRY_COL, 10)

        # print (f"{i} rows with {self.count()} widgets")

        self._rebuild_slider_caches()

    def reload_caller(self, reveal_top=False):
        # caller_frame = inspect.currentframe().f_back
        # caller_name = caller_frame.f_code.co_name
        # dbprint("blue", f"RELOAD_CALLER was called by {caller_name}")
        if G.master_instance and G.device_type != G.current_device_config_scope and G.settings_mgr.timed_out:
            G.ipc_instance.send_broadcast_message(f'RELOAD CALLER:{G.current_device_config_scope}')
        if not self.trigger_form_reload:
            self.trigger_form_reload = True  # reset back to true for next iteration
        else:
            self.reload_layout(None, reveal_top=reveal_top)

    def reload_layout(self, result=None, reveal_top=False):
        # stack = inspect.stack()
        # for frame_info in stack:
        #     dbprint("green", f"Function {frame_info.function} in {frame_info.filename} at line {frame_info.lineno}")
        # Remember where the user was looking so the rebuilt form lands back at the
        # same row, instead of drifting by the pixel height of whatever changed above.
        # ``reveal_top`` is for a rebuild that ADDS a section at the top of
        # the form (the Device section appearing when a second joystick
        # device is configured): holding the reading position - right for
        # every ordinary edit - would leave the new section silently
        # off-screen above.
        if G.settings_mgr.offline_mode and not G.settings_mgr.offline_scope:
            # Offline with nothing selected yet.  The state variables still describe
            # the live aircraft, and a row has no scope to be written against, so
            # there is nothing valid to build.  A child instance sits here between
            # going offline and being told what the master selected, and a config
            # change can ask for a rebuild in that gap.
            self.clear_layout()
            return
        scroll_anchor = None if reveal_top else self._capture_scroll_anchor()
        self.clear_layout(show_empty_notice=False)
        # Clear unit tracking when reloading layout
        self.unit_previous_values = {}
        self.revert_targets = {}
        if result is None:
            # Offline, the form shows the profile picked in the offline editor - the
            # one edits are written to - not the aircraft's mapped active profile
            # (otherwise an edit lands in one profile while the form keeps showing
            # another, and the dropdown appears stuck)
            profile = G.settings_mgr.active_profile if G.settings_mgr.offline_mode else None
            cls, pat, result = xmlutils.read_single_model(G.settings_mgr.current_sim, G.settings_mgr.current_aircraft_name,
                                                          G.settings_mgr.current_class, active_profile=profile or None)
            G.settings_mgr.current_pattern = pat
        if result:
            self.build_rows(result)
            # Restore once the event loop has applied the freshly built geometry.
            if reveal_top:
                QtCore.QTimer.singleShot(0, self._scroll_to_top)
            else:
                QtCore.QTimer.singleShot(0, lambda: self._restore_scroll_anchor(scroll_anchor))
        else:
            self._build_empty_notice()

    def _scroll_to_top(self):
        """Put the form back at the top, so a section that just appeared
        there is the first thing in view."""
        try:
            area = self._settings_scroll_area()
            if area is not None:
                area.verticalScrollBar().setValue(0)
        except Exception:
            logging.exception("scroll-to-top failed")

    def _settings_scroll_area(self):
        """The QScrollArea hosting this settings layout, or None when it is not
        reachable (headless child instance, teardown, detached-tab edge cases)."""
        mw = getattr(self, 'mainwindow', None)
        if mw is None:
            return None
        return getattr(mw, 'settings_area', None)

    def _capture_scroll_anchor(self):
        """Before a rebuild, pick a setting row to keep visually pinned and record
        where it currently sits in the viewport.

        Hybrid choice of anchor:
          1. the row under the mouse cursor -- the one being edited, i.e. "keep it
             where my mouse is";
          2. failing that (cursor not over the form), the top-most row visible in
             the viewport.

        Returns (setting_name, viewport_y) or None if there is nothing to anchor to.
        The raw scrollbar value is deliberately NOT used: it is a pixel offset, so
        any change in the height of content above the viewport shifts every row.
        """
        try:
            area = self._settings_scroll_area()
            if area is None:
                return None
            viewport = area.viewport()
            rows = []
            for i in range(self.count()):
                w = self.itemAt(i).widget()
                if w is None or not w.isVisible():
                    continue
                obj = w.objectName()
                if not obj.startswith('namelabel_'):
                    continue
                y = w.mapTo(viewport, QtCore.QPoint(0, 0)).y()
                rows.append((obj[len('namelabel_'):], y))
            if not rows:
                return None
            vp_h = viewport.height()
            cur = viewport.mapFromGlobal(QCursor.pos())
            if 0 <= cur.x() <= viewport.width() and 0 <= cur.y() <= vp_h:
                # The row the cursor is in = greatest label-top not below the cursor.
                at_or_above = [r for r in rows if r[1] <= cur.y()]
                if at_or_above:
                    return max(at_or_above, key=lambda r: r[1])
            # Fallback: the row closest to the top edge of the viewport.
            in_view = [r for r in rows if 0 <= r[1] <= vp_h]
            return min(in_view or rows, key=lambda r: abs(r[1]))
        except Exception:
            logging.exception("scroll-anchor capture failed")
            return None

    def _restore_scroll_anchor(self, anchor, _prev_y=None, _tries=0):
        """After the rebuild, scroll so the anchored setting is back at the same
        viewport offset it had before. No-op if the setting is gone (e.g. it was
        hidden by the very change that triggered the reload).

        Freshly built rows are not positioned synchronously: Qt performs the grid
        layout on a later event-loop pass, and until it does a new row's
        mapTo(content) reports y=0 (activate()/adjustSize() do NOT force it). If we
        committed the scroll then, the target would clamp to the wrong row -- the
        "jumps a row" bug, which only surfaced once the form was tall enough that
        the correct offset was non-zero. So re-post via singleShot until the
        measured position is stable across two passes, then set the scrollbar
        exactly once: correct, and without a visible flicker to a wrong spot.
        """
        if not anchor:
            return
        try:
            name, target_y = anchor
            area = self._settings_scroll_area()
            if area is None:
                return
            content = area.widget()
            if content is None:
                return
            target = None
            for i in range(self.count()):
                w = self.itemAt(i).widget()
                if w is not None and w.objectName() == f'namelabel_{name}':
                    target = w
                    break
            if target is None or not target.isVisible():
                return
            new_y = target.mapTo(content, QtCore.QPoint(0, 0)).y()
            if new_y != _prev_y and _tries < 8:
                # Layout not settled yet -- wait one more pass before committing.
                QtCore.QTimer.singleShot(
                    0, lambda: self._restore_scroll_anchor(anchor, new_y, _tries + 1))
                return
            area.verticalScrollBar().setValue(new_y - target_y)
        except Exception:
            logging.exception("scroll-anchor restore failed")

    def _profile_missing(self) -> bool:
        """An aircraft is loaded and nothing names it.  The form can show
        the defaults it flies with, but a change would have no profile to
        land in.  Offline editing picks its own scope and is never in this
        state; with no aircraft loaded there is nothing to show at all."""
        sm = G.settings_mgr
        return (not getattr(sm, 'offline_mode', False)
                and bool(getattr(sm, 'current_aircraft_name', ''))
                and not getattr(sm, 'current_pattern', ''))

    @classmethod
    def _disable_every_widget(cls, layout):
        """Disable every widget in a layout, descending into sub-layouts:
        sliders and their buttons sit in nested rows of their own."""
        for n in range(layout.count()):
            item = layout.itemAt(n)
            widget, sub = item.widget(), item.layout()
            if widget is not None:
                widget.setDisabled(True)
            elif sub is not None:
                cls._disable_every_widget(sub)

    def _build_no_profile_notice(self):
        """Row 0, above the disabled settings: why they cannot be changed.
        The way to change that is the prompt the main window already shows
        above the tabs, so it is not repeated here."""
        name = html.escape(str(G.settings_mgr.current_aircraft_name))
        notice = QLabel(
            f"<b>{name}</b> does not have a profile and is using the default settings, "
            f"which cannot be modified. Create a new profile or clone from an existing one "
            f"to adjust settings.")
        notice.setTextFormat(Qt.TextFormat.RichText)
        notice.setWordWrap(True)
        self.addWidget(notice, 0, 1, 1, 6)

    def _build_empty_notice(self):
        """Populate the (empty) layout with guidance instead of leaving the
        Settings tab an unexplained blank when there is nothing to edit."""
        notice = QLabel()
        notice.setTextFormat(Qt.TextFormat.RichText)
        notice.setWordWrap(True)
        if G.settings_mgr.offline_mode:
            notice.setText(
                "<h3>Offline editing mode</h3>"
                "<p>Use the <i>Offline Editor Setup</i> panel above to choose what to edit — "
                "the settings will appear here. The scope you select determines how widely "
                "your changes apply:</p>"
                "<ul>"
                "<li><b>Sim only</b> — changes apply to every class and aircraft within that "
                "sim, unless overridden at a lower level.</li>"
                "<li><b>Sim and class</b> — changes apply to every aircraft of that class "
                "within the sim, unless overridden for a specific aircraft.</li>"
                "<li><b>Specific aircraft</b> — also select the profile you wish to edit; "
                "changes apply to that aircraft/profile only.</li>"
                "</ul>")
        else:
            text = (
                "<h3>No aircraft loaded</h3>"
                "<p>Settings are per-aircraft: start one of your enabled sims and load an "
                "aircraft, and its settings will appear here automatically.</p>")
            if G.master_instance:
                text += (
                    "<p>To view or edit profiles without running a sim, open the offline editor "
                    "(<i>Profiles &rarr; Offline Profile\\Sim Default\\Class Default Mode</i>).</p>")
            notice.setText(text)
        self.addWidget(notice, 0, 1, 1, 6)
        if not G.settings_mgr.offline_mode and G.master_instance and self.mainwindow is not None:
            btn = QPushButton(r'Offline Editor/Effect Preview')
            btn.clicked.connect(lambda checked=False: self.mainwindow.toggle_offline_mode(True))
            self.addWidget(btn, 1, 1, alignment=Qt.AlignmentFlag.AlignLeft)
        spacer = QtWidgets.QSpacerItem(20, 40, QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Expanding)
        self.addItem(spacer, 2, 1)
        self.setColumnStretch(self.ENTRY_COL, 10)

    def clear_layout(self, show_empty_notice=True):
        # The sliders these cache are about to be deleteLater()'d - drop the
        # references now rather than risk a later repaint touching a
        # dangling widget. build_rows() (if it runs next) repopulates them.
        self._active_setting_sliders = []
        self.live_key_sliders = []
        self.live_text_sliders = []
        layout = self.layout()
        if layout is not None:
            while layout.count():
                item = layout.takeAt(0)
                widget = item.widget()
                if widget:
                    widget.deleteLater()
                else:
                    sub_layout = item.layout()
                    if sub_layout:
                        self._clear_sub_layout(sub_layout)
                        sub_layout.deleteLater()
        # Direct clears (sim exit, offline transitions) leave the tab empty;
        # show the guidance notice rather than a blank page. reload_layout
        # passes False because it decides rows-vs-notice itself.
        if show_empty_notice:
            self._build_empty_notice()

    def _rebuild_slider_caches(self):
        """(Re)populate the two caches on_update_telemetry's recolor pass
        reads, replacing the findChildren(NoWheelSlider)/findChildren(
        NoWheelNumberSlider) walk that used to run every ~50ms telemetry
        tick. Called once per layout rebuild instead, right after the rows
        exist - a single findChildren() pass here is cheap; the same pass
        every frame was not.

        NoWheelNumberSlider is itself a NoWheelSlider, so a live-key number
        slider goes only into ``live_key_sliders`` - the old code painted
        those from both loops, the second (live-telemetry) one always
        winning, so folding them into one bucket each reproduces the same
        final paint without doing it twice.

        ``N_SLIDER_LIVE_TEXT_KEYS`` sliders go in both ``live_text_sliders`` and
        ``_active_setting_sliders``: only their text is live.
        """
        live_keys = getattr(self.mainwindow, 'N_SLIDER_LIVE_KEYS', {})
        live_text_keys = getattr(self.mainwindow, 'N_SLIDER_LIVE_TEXT_KEYS', {})
        active_setting_sliders = []
        live_key_sliders = []
        live_text_sliders = []
        # Walk the layout tree, not findChildren(): clear_layout() only
        # deleteLater()s the old rows, so until the event loop runs they are
        # still children of the parent widget and would be cached alongside
        # the fresh ones - then touched after deletion. takeAt() has already
        # removed them from the layout, so the tree holds only live widgets.
        for slider in self._iter_layout_widgets(self):
            if not isinstance(slider, NoWheelSlider):
                continue
            name = slider.objectName().replace('sld_', '')
            if isinstance(slider, NoWheelNumberSlider):
                live_key = live_keys.get(name)
                if live_key is not None:
                    live_key_sliders.append((slider, live_key))
                    continue
                # the setting name follows sld_, or dfsld_ for pct_float
                text_key = live_text_keys.get(slider.objectName().split('sld_', 1)[-1])
                if text_key is not None:
                    live_text_sliders.append((slider, text_key))
            active_setting_sliders.append(slider)
        self._active_setting_sliders = active_setting_sliders
        self.live_key_sliders = live_key_sliders
        self.live_text_sliders = live_text_sliders
        # Fresh widgets default to the idle color; paint them from whatever
        # AppState currently holds instead of waiting for it to next change.
        self.repaint_active_settings()

    @staticmethod
    def _iter_layout_widgets(layout):
        for idx in range(layout.count()):
            item = layout.itemAt(idx)
            widget = item.widget()
            if widget is not None:
                yield widget
            elif item.layout() is not None:
                yield from SettingsLayout._iter_layout_widgets(item.layout())

    # ---- active-settings slider highlighting (AppState-driven) -----------

    def bind(self, state: AppState) -> None:
        """Subscribe to AppState's active-settings-changed signal and apply
        its current value immediately - mirrors PromptStack.bind()/
        HeaderPanel.bind()."""
        state.active_settings_changed.connect(self._on_active_settings_changed)
        self._rebuild_slider_caches()  # also repaints

    def _on_active_settings_changed(self, active_settings):
        # Painting while the Settings tab isn't showing is wasted work; the
        # tab-switch handler calls repaint_active_settings() to catch up
        # whatever changed while it was hidden.
        if self.mainwindow is None or self.mainwindow.tab_widget.currentIndex() != 1:
            return
        self._paint_active_settings(active_settings)

    def repaint_active_settings(self):
        """Repaint the setting sliders from AppState's current value. Called
        after a layout rebuild replaces the slider widgets, and when the
        Settings tab becomes visible again (see _on_active_settings_changed).

        Tolerates a not-yet-set G.app_state (e.g. a test building a form in
        isolation) the same way TelemManager.gain_overrides_active does.
        """
        app_state = getattr(G, 'app_state', None)
        if app_state is None:
            return
        self._paint_active_settings(app_state.current_active_settings())

    def _paint_active_settings(self, active_settings):
        """Green if any active setting name is a substring of the slider's
        stripped object name, else purple - including when nothing is
        active, so highlighting clears once effects stop. Rows a playing
        preview holds (lock_preview_rows) keep the preview's green.
        """
        for slider in self._active_setting_sliders:
            if slider.property(_PREVIEW_HELD):
                continue
            name = slider.objectName().replace('sld_', '')
            matched = any(a_s in name for a_s in active_settings)
            slider.setActive(matched)

    def _clear_sub_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()
            else:
                sub_layout = item.layout()
                if sub_layout:
                    self._clear_sub_layout(sub_layout)
                    sub_layout.deleteLater()

    def _arm_override_removal(self, label, setting, scope):
        """Right-click the class/sim override icon to remove that override.

        The counterpart to the erase button's "move setting to ..." menu:
        without it, a setting promoted to the class or the sim can only be
        taken back in the offline editor at that scope.
        """
        label.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        label.customContextMenuRequested.connect(
            lambda pos, lbl=label, name=setting, sc=scope: self._show_override_removal_menu(lbl, pos, name, sc))

    def _show_override_removal_menu(self, label, pos, setting, scope):
        csim = G.settings_mgr.current_sim
        cclass = G.settings_mgr.current_class
        menu = QMenu(label)
        text = (f"Remove setting from the {csim} {cclass} class" if scope == 'CLASS'
                else f"Remove setting from the {csim} sim level")
        action = QAction(text, label)
        action.triggered.connect(lambda: self.do_remove_override(csim, cclass, setting, scope))
        menu.addAction(action)
        menu.exec(label.mapToGlobal(pos))

    def do_remove_override(self, csim, cclass, setting, scope):
        where = (f"the {csim} {cclass} class" if scope == 'CLASS'
                 else f"the {csim} sim level")
        reply = QMessageBox.question(
            None,
            "Confirmation",
            f"Are you sure you want to remove the {setting} setting from {where}?\n\n"
            "Aircraft that take their value from it fall back to the value beneath it.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No  # Default button
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.trigger_form_reload = True
        logging.info(f"Removing {setting} setting from {where}")
        if scope == 'CLASS':
            xmlutils.erase_class_from_xml(csim, cclass, setting)
        else:
            xmlutils.erase_sim_from_xml(csim, setting)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def do_move_to_class(self, csim, cclass, value, setting, model, unit):

        reply = QMessageBox.question(
            None,
            "Confirmation",
            f"Are you sure you want to move {setting} ({value}) from {model} to all {csim} {cclass} class aircraft?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No  # Default button
        )

        if reply == QMessageBox.StandardButton.Yes:
            logging.info(f"Moving {setting} setting ({value}) from {model} to all {csim} {cclass} class aircraft")
            xmlutils.write_class_to_xml(csim, cclass, value, setting, unit)
            xmlutils.erase_models_from_xml(csim, model, setting)

    def do_move_to_sim(self, csim, value, setting, model, unit):

        reply = QMessageBox.question(
            None,
            "Confirmation",
            f"Are you sure you want to move {setting} ({value}) from {model} to ALL {csim} aircraft?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No  # Default button
        )
        if reply == QMessageBox.StandardButton.Yes:
            logging.info(f"Moving {setting} setting ({value}) from {model} to {csim} Sim for all aircraft")
            xmlutils.write_sim_to_xml(csim,value,setting, unit)
            xmlutils.erase_models_from_xml(csim,model,setting)

    def _preview_devices_for(self, setting_name):
        """The running devices whose settings offer ``setting_name`` for the
        current sim / class / model - this instance's own device first.

        defaults.xml flags every setting per device and the resolver takes
        a device, so "which devices does this effect play on" is looked up,
        never guessed: the play-all button is offered only where two or
        more of these are running, and its tooltip names them, so a device
        that stays silent is never mistaken for a broken one.  Resolved
        once per rebuild for all three devices, then cached.
        """
        preview = getattr(self.mainwindow, 'preview', None)
        running = list(preview.running_devices()) if preview is not None else [G.device_type]
        if len(running) < 2:
            return running[:1] if setting_name else []
        if getattr(self, '_preview_rows_by_device', None) is None:
            sm = G.settings_mgr
            by_device = {}
            for dev in ('joystick', 'pedals', 'collective'):
                try:
                    _, _, rows = xmlutils.read_single_model(
                        sm.current_sim, sm.current_aircraft_name, sm.current_class, dev)
                    by_device[dev] = {r['name'] for r in rows}
                except Exception:
                    logging.exception(f"preview: could not resolve {dev} settings")
                    by_device[dev] = set()
            self._preview_rows_by_device = by_device
        return [d for d in running if setting_name in self._preview_rows_by_device.get(d, ())]

    def _add_preview_button(self, sl_layout, item):
        """Append the preview controls to a slider row's -/+ pair.

        Offline editing only: that is where the user tunes without a sim
        streaming, and the preview runs on the device alongside whatever
        a paused session left there (it has its own effect table).  Two
        slots, always filled so every slider in the form is the same
        length: ``\u25b6`` plays on the device the form is scoped to, and
        ``\u25b6\u25b6`` plays on every running device that offers the
        effect, when that is more than one.  Rows without a preview get same-size pads.
        A blocked preview (device gone, telemetry streaming) shows its
        button disabled with the reason as its tooltip.  The playing
        state (stop glyph, held row) is not drawn here: build_rows
        replays it over the finished form, so a rebuild mid-run and a
        fresh start look the same.
        """
        if not G.settings_mgr.offline_mode:
            return
        from telemffb.preview.engine import preview_for_row
        # the two preview slots sit tight together, apart from the row's
        # own -/slider/+ spacing
        slots = QHBoxLayout()
        slots.setSpacing(2)
        slots.setContentsMargins(0, 0, 0, 0)
        sl_layout.addLayout(slots)
        spec = preview_for_row(item['name'])
        preview = getattr(self.mainwindow, 'preview', None)   # the window's EffectPreviewController
        if spec is None or preview is None or not spec.supports(G.settings_mgr.current_sim):
            for tag in ('pvpad', 'pvpadall'):
                self._add_preview_pad(slots, tag, item['name'])
            return
        blockers = list(preview.blockers())

        def make(text, object_prefix, tip, on_click, small=False):
            button = QPushButton(text)
            button.setProperty('buttonType', 'p_m_button')
            button.setFixedSize(PREVIEW_BUTTON_SIZE, PREVIEW_BUTTON_SIZE)
            button.setObjectName(f"{object_prefix}_{item['name']}")
            button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
            if small:
                # two play glyphs side by side need a smaller face to fit
                # the 20 px button; they center the way the single one does
                f = button.font()
                f.setPointSizeF(max(6.0, f.pointSizeF() * 0.7))
                button.setFont(f)
            if blockers:
                button.setDisabled(True)
                button.setToolTip("Preview unavailable: " + "; ".join(blockers))
            else:
                button.setToolTip(tip)
                button.clicked.connect(on_click)
            slots.addWidget(button)
            return button

        # Rich text: Qt word-wraps a rich-text tooltip to a sensible width,
        # a plain one only breaks where told to and a reference line runs
        # the width of the screen.  One short paragraph per idea.
        paragraphs = [
            f"<b>Preview:</b> {html.escape(spec.reference, quote=False)} ({spec.duration:g} s).",
        ]
        if spec.constant_force:
            paragraphs.append("<b>Constant force:</b> keep a firm hold on the controls.")
        if spec.note:
            paragraphs.append(f"<b>Note:</b> {html.escape(spec.note, quote=False)}")
        paragraphs.append("Click again to stop.")
        tip = preview_tooltip_html(paragraphs)
        make(PREVIEW_GLYPHS['pv'], 'pv', tip,
             lambda checked=False, s=spec: preview.toggle(s))

        devices = self._preview_devices_for(item['name'])
        if len(devices) >= 2:
            names = ", ".join(devices[:-1]) + " and " + devices[-1]
            all_tip = preview_tooltip_html([f"<b>Play on {names} together.</b>"] + paragraphs)
            make(PREVIEW_GLYPHS['pvall'], 'pvall', all_tip,
                 lambda checked=False, s=spec, d=tuple(devices):
                 preview.toggle(s, devices=d),
                 small=True)
        else:
            self._add_preview_pad(slots, 'pvpadall', item['name'])

    def _add_preview_pad(self, sl_layout, tag, name):
        """Same footprint as a preview button, so rows line up."""
        pad = QtWidgets.QWidget()
        pad.setFixedSize(PREVIEW_BUTTON_SIZE, PREVIEW_BUTTON_SIZE)
        pad.setObjectName(f"{tag}_{name}")
        sl_layout.addWidget(pad)

    def generate_settings_row(self, item, i,  rowdisabled=False ):
        self.setRowMinimumHeight(i, 25)
        entry_colspan = 2
        lbl_colspan = 3

        exp_col = 0
        chk_col = 1
        lbl_col = 2
        entry_col = self.ENTRY_COL
        unit_col = entry_col + 1
        val_col = unit_col + 1
        erase_col = val_col + 1
        fct_col = 10
        ord_col = 11

        validvalues = item['validvalues'].split(',')

        if self.show_order_debug:
            order_lbl = QLabel()
            order_lbl.setText(item['order'])
            order_lbl.setMaximumWidth(45)
            self.addWidget(order_lbl, i, ord_col)

        if self.show_replaced:
            order_lbl = QLabel()
            order_lbl.setText(item['replaced'])
            order_lbl.setMaximumWidth(70)
            self.addWidget(order_lbl, i, ord_col)

        # right click erase button to move the setting up in hierarchy
        show_move_menu = True if item['replaced'] == 'Model (user)' else False
        erase_button = EraseButton(csim=G.settings_mgr.current_sim,
                                   cclass=G.settings_mgr.current_class,
                                   cmodel=G.settings_mgr.current_pattern,
                                   csetting=item['name'],
                                   cvalue=item['value'],
                                   cunit=item['unit'],
                                   enable_context_menu=show_move_menu) # Create erase button at beginning so behavior can be modified per widget type if necessary
        if show_move_menu:
            erase_button.move_to_class_signal.connect(self.do_move_to_class)
            erase_button.move_to_sim_signal.connect(self.do_move_to_sim)

        # everything has a name, except for things that have a checkbox *and* slider
        # some labels show Move right click menu

        label = InfoLabel(text=f"{item['name']}") if self.show_settings_names else (
            InfoLabel(text=f"{item['displayname']}"))

        label.setObjectName(f'namelabel_{item["name"]}')
        label.setToolTip(item['info'])
        # never below the text's own height: once the form overflows its scroll
        # area every row sits at its minimum, which clipped two-line names
        label.setMinimumHeight(max(20, label.minimumSizeHint().height()))
        label.setMinimumWidth(20)

        #determine indentation

        # Top-level groups are section headers pinned to column 0; a nested
        # group is a collapsible sub-header that sits at its own indent
        # level like any other row (its label lands where a sibling
        # setting's label would, with children one level further right).
        if item['datatype'] == 'group' and not item['prereq']:
            lbl_col = 0
            item['indent'] = -1
        else:
            # Each indent level shifts expander/checkbox/label one grid column
            # right. Clamp so the label column can never reach entry_col (which
            # would leave the label a zero-width, mis-rendered cell). Nesting
            # deeper than the grid can show still reads via the leading-space
            # indentation baked into the displayname.
            eff_indent = min(item['indent'], entry_col - 3)
            exp_col = eff_indent
            chk_col = exp_col + 1
            lbl_col = chk_col + 1
        lbl_colspan = max(1, entry_col - lbl_col)


        # booleans get a checkbox
        if item['datatype'] == 'bool':
            # print(f"Exclusive: >{item['exclusive_with']}<")
            if item['exclusive_with'] != '':
                pair = [item['name'],item['exclusive_with']]
                if not pair in self.exclusive_list:
                    self.exclusive_list.append(pair)
            # print(item)
            # the off-track colour now comes from the palette, so the
            # switch follows the light/dark theme
            checkbox = Toggle(checked_color=vpf_purple)

            checkbox.setObjectName(f"cb_{item['name']}")
            # checkbox.blockSignals(True)
            if item['value'].lower() == 'false':
                checkbox.setChecked(0)
                rowdisabled = True
            else:
                checkbox.setChecked(2)
            checkbox.blockSignals(False)

            if self.show_col_debug:
                checkbox.setToolTip(f"{chk_col}")
            self.addWidget(checkbox, i, chk_col)
            checkbox.stateChanged.connect(lambda state, name=item['name']: self.checkbox_changed(name, state))
            if item.get('force_disabled'):
                # enable_prereq: the toggle is inert (another setting overrides
                # it), so disable it too — rowdisabled only greys value widgets.
                checkbox.setDisabled(True)

        if item['unit'] is not None and item['unit'] != '':
            entry_colspan = 1
            unit_dropbox = NoWheelComboBox()
            unit_dropbox.blockSignals(True)
            if item['unit'] == 'hz':
                unit_dropbox.addItem('hz')
                unit_dropbox.setCurrentText('hz')
            elif item['unit'] == 'deg':
                unit_dropbox.addItem('deg')
                unit_dropbox.setCurrentText('deg')
            else:
                unit_dropbox.addItems(validvalues)
                unit_dropbox.setCurrentText(item['unit'])
            unit_dropbox.setObjectName(f"ud_{item['name']}")
            unit_dropbox.currentIndexChanged.connect(self.unit_dropbox_changed)
            self.addWidget(unit_dropbox, i, unit_col)
            unit_dropbox.blockSignals(False)
            unit_dropbox.setDisabled(rowdisabled)
            
            # Store the initial unit value for conversion tracking
            self.unit_previous_values[item['name']] = item['unit']


        if item['order'][-1:] == '1' and '.' in item['order']:
            olditem = self.itemAtPosition(i, lbl_col)
            if olditem is not None:
                self.remove_widget(olditem)

        cdb = f"{lbl_col} {lbl_colspan} ind:{item['indent']} " if self.show_col_debug else ''
        tip = item['info']
        if item.get('force_disabled') and item.get('disabled_reason'):
            # While disabled, show ONLY the reason: the config info is moot when
            # the setting is inert, and appending it (plain text) alongside the
            # info's HTML <br> tags breaks Qt's tooltip rich-text detection so
            # the <br>s render literally.
            tip = item['disabled_reason']
        label.setToolTip(f"{cdb}{tip}")
        self.addWidget(label, i, lbl_col, 1, lbl_colspan)

        slider = NoWheelSlider()
        slider.setOrientation(QtCore.Qt.Orientation.Horizontal)
        slider.setObjectName(f"sld_{item['name']}")

        n_slider = NoWheelNumberSlider()
        n_slider.setOrientation(QtCore.Qt.Orientation.Horizontal)
        n_slider.setObjectName(f"sld_{item['name']}")

        d_slider = NoWheelSlider()
        d_slider.setOrientation(QtCore.Qt.Orientation.Horizontal)
        d_slider.setObjectName(f"dsld_{item['name']}")

        # a live value needs the number slider's wider handle
        if item['name'] in getattr(self.mainwindow, 'N_SLIDER_LIVE_TEXT_KEYS', {}):
            df_slider = NoWheelNumberSlider()
            df_slider.setHandleWidth(LIVE_TEXT_HANDLE_WIDTH)
        else:
            df_slider = NoWheelSlider()
        df_slider.setOrientation(QtCore.Qt.Orientation.Horizontal)
        df_slider.setObjectName(f"dfsld_{item['name']}")

        m_butt = QPushButton("-")
        m_butt.setProperty('buttonType', 'p_m_button')
        m_butt.setFixedSize(20, 20)
        m_butt.setObjectName(f"sldm_{item['name']}")

        # Create the "+" button
        p_butt = QPushButton("+")
        p_butt.setProperty('buttonType', 'p_m_button')
        p_butt.setFixedSize(20, 20)
        p_butt.setObjectName(f"sldp_{item['name']}")

        line_edit = QLineEdit()
        line_edit.blockSignals(True)
        # unit?
        line_edit.setText(item['value'])
        line_edit.blockSignals(False)
        line_edit.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        line_edit.setObjectName(f"vle_{item['name']}")
        line_edit.setMinimumWidth(150)
        line_edit.editingFinished.connect(self.line_edit_changed)

        expand_button = QToolButton()
        expand_button.setProperty('buttonType', 'expand_button')
        if item['name'] in self.expanded_items:
            expand_button.setArrowType(Qt.ArrowType.DownArrow)
        else:
            expand_button.setArrowType(Qt.ArrowType.RightArrow)
        expand_button.setMaximumWidth(24)
        expand_button.setMinimumWidth(24)
        expand_button.setObjectName(f"ex_{item['name']}")
        expand_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
        expand_button.clicked.connect(self.expander_clicked)

        self.usbdevice_button = QPushButton()
        self._show_binding(self.usbdevice_button, item['value'])
        self.usbdevice_button.setMinimumWidth(150)
        self.usbdevice_button.setObjectName(f"pb_{item['name']}")
        self.usbdevice_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
        self.usbdevice_button.clicked.connect(self.usb_button_clicked)

        value_label = QLabel()
        value_label.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        value_label.setMaximumWidth(50)
        value_label.setObjectName(f"vl_{item['name']}")
        sliderfactor = QLabel(f"{item['sliderfactor']}")
        if self.show_slider_debug:
            sliderfactor.setMaximumWidth(20)
        else:
            sliderfactor.setMaximumWidth(0)
        sliderfactor.setObjectName(f"sf_{item['name']}")

        if item['datatype'] == 'float' or item['datatype'] == 'negfloat':

            # print(f"label {value_label.objectName()} for slider {slider.objectName()}")
            factor = float(item['sliderfactor'])
            if '%' in item['value']:
                floatval = float(item['value'].replace('%', ''))
                val = floatval / 100
            else:
                val = float(item['value'])

            pctval = int((val / factor) * 100)
            if self.show_slider_debug:
                logging.debug(f"read value: {item['value']}  factor: {item['sliderfactor']} slider: {pctval}")
            slider.blockSignals(True)
            if validvalues is None or validvalues == '':
                pass
            else:
                slider.setRange(int(validvalues[0]), int(validvalues[1]))
            slider.setValue(pctval)
            value_label.setText(str(pctval) + '%')

            slider.valueChanged.connect(lambda value: self.slider_changed(write=False))  # update label on every change
            slider.delayedValueChanged.connect(lambda value: self.slider_changed(write=True))  # only write config when delay timer triggers
            sl_layout = QHBoxLayout()
            m_butt.clicked.connect(slider.decrease_single_step)
            p_butt.clicked.connect(slider.increase_single_step)
            sl_layout.addWidget(m_butt)
            sl_layout.addWidget(slider)
            sl_layout.addWidget(p_butt)
            self._add_preview_button(sl_layout, item)
            self.addLayout(sl_layout, i, entry_col, 1, entry_colspan)
            self.addWidget(value_label, i, val_col, alignment=Qt.AlignmentFlag.AlignVCenter)
            self.addWidget(sliderfactor, i, fct_col)

            slider.blockSignals(False)
        if item['datatype'] == 'pct_float':
            # stored value is decimal fraction (e.g., 0.043)
            d_val = float(item['value'])
            factor = float(item['sliderfactor'])  # e.g., 0.1  (so 1 step = 0.1%)
            # slider position is the percent value divided by factor
            # (0.043 * 100) / 0.1 = 43.0 → shows 43.0% on the slider
            val = float(round((d_val * 100.0) / factor))

            dfs = df_slider  # reuse your existing "direct float" slider instance for this row
            dfs.blockSignals(True)
            if validvalues and validvalues != '':
                dfs.setRange(int(validvalues[0]), int(validvalues[1]))  # e.g., 0..15  (percent domain)
            dfs.setValue(round(val))

            # label shows percent with 3 decimals
            value_label.setText(f"{d_val * 100.0:.2f}%")

            dfs.valueChanged.connect(lambda _v: self.pct_df_slider_changed(write=False))
            dfs.delayedValueChanged.connect(lambda _v: self.pct_df_slider_changed(write=True))

            sl_layout = QHBoxLayout()
            m_butt.clicked.connect(dfs.decrease_single_step)
            p_butt.clicked.connect(dfs.increase_single_step)
            sl_layout.addWidget(m_butt);
            sl_layout.addWidget(dfs);
            sl_layout.addWidget(p_butt)
            self._add_preview_button(sl_layout, item)
            self.addLayout(sl_layout, i, entry_col, 1, entry_colspan)
            self.addWidget(value_label, i, val_col)
            self.addWidget(sliderfactor, i, fct_col)
            dfs.blockSignals(False)

        if item['datatype'] == 'n_float' :

            # print(f"label {value_label.objectName()} for slider {slider.objectName()}")
            factor = float(item['sliderfactor'])
            if '%' in item['value']:
                floatval = float(item['value'].replace('%', ''))
                val = floatval / 100
            else:
                val = float(item['value'])

            pctval = int((val / factor) * 100)
            if self.show_slider_debug:
                logging.debug(f"read value: {item['value']}  factor: {item['sliderfactor']} slider: {pctval}")
            n_slider.blockSignals(True)
            if validvalues is None or validvalues == '':
                pass
            else:
                n_slider.setRange(int(validvalues[0]), int(validvalues[1]))
            n_slider.setValue(pctval)
            value_label.setText(str(pctval) + '%')
            # value_label.setToolTip(f"Actual Value: %{int(val * 100)}")
            n_slider.valueChanged.connect(lambda value: self.slider_changed(write=False))  # update label on every change
            n_slider.delayedValueChanged.connect(lambda value: self.slider_changed(write=True)) # only write config when delay timer triggers
            # n_slider.sliderPressed.connect(self.sldDisconnect)
            # n_slider.sliderReleased.connect(self.sldReconnect)
            sl_layout = QHBoxLayout()
            m_butt.clicked.connect(n_slider.decrease_single_step)
            p_butt.clicked.connect(n_slider.increase_single_step)
            sl_layout.addWidget(m_butt)
            sl_layout.addWidget(n_slider)
            sl_layout.addWidget(p_butt)
            self._add_preview_button(sl_layout, item)
            self.addLayout(sl_layout, i, entry_col, 1, entry_colspan)
            self.addWidget(value_label, i, val_col, alignment=Qt.AlignmentFlag.AlignVCenter)
            self.addWidget(sliderfactor, i, fct_col)

            n_slider.blockSignals(False)

        if item['datatype'] == 'd_float':

            d_val = float(item['value'])
            factor = float(item['sliderfactor'])
            val = float(round(d_val / factor))
            if self.show_slider_debug:
                print(f"read value: {item['value']}   df_slider: {val}")
            df_slider.blockSignals(True)
            if validvalues is None or validvalues == '':
                pass
            else:
                df_slider.setRange(int(validvalues[0]), int(validvalues[1]))
            df_slider.setValue(round(val))
            value_label.setText(str(d_val))
            df_slider.valueChanged.connect(lambda value: self.df_slider_changed(write=False))  # update label on every change
            df_slider.delayedValueChanged.connect(lambda value: self.df_slider_changed(write=True)) # only write config when delay timer triggers
            sl_layout = QHBoxLayout()
            m_butt.clicked.connect(df_slider.decrease_single_step)
            p_butt.clicked.connect(df_slider.increase_single_step)
            sl_layout.addWidget(m_butt)
            sl_layout.addWidget(df_slider)
            sl_layout.addWidget(p_butt)
            self._add_preview_button(sl_layout, item)
            self.addLayout(sl_layout, i, entry_col, 1, entry_colspan)
            self.addWidget(value_label, i, val_col)
            self.addWidget(sliderfactor, i, fct_col)
            df_slider.blockSignals(False)

        if item['datatype'] == 'cfgfloat':

            # print(f"label {value_label.objectName()} for slider {slider.objectName()}")

            if '%' in item['value']:
                pctval = int(item['value'].replace('%', ''))
            else:
                pctval = int(float(item['value']) * 100)
            pctval = int(round(pctval))
            # print (f"configurator value: {item['value']}   slider: {pctval}")
            slider.blockSignals(True)
            if validvalues is None or validvalues == '':
                pass
            else:
                slider.setRange(int(validvalues[0]), int(validvalues[1]))
            slider.setValue(pctval)
            value_label.setText(str(pctval) + '%')
            slider.valueChanged.connect(lambda value: self.cfg_slider_changed(write=False))  # update label on every change
            slider.delayedValueChanged.connect(lambda value: self.cfg_slider_changed(write=True)) # only write config when delay timer triggers
            sl_layout = QHBoxLayout()
            m_butt.clicked.connect(slider.decrease_single_step)
            p_butt.clicked.connect(slider.increase_single_step)
            sl_layout.addWidget(m_butt)
            sl_layout.addWidget(slider)
            sl_layout.addWidget(p_butt)
            self._add_preview_button(sl_layout, item)
            self.addLayout(sl_layout, i, entry_col, 1, entry_colspan)
            self.addWidget(value_label, i, val_col)
            self.addWidget(sliderfactor, i, fct_col)

            slider.blockSignals(False)

        if item['datatype'] == 'd_int':

            d_val = float(item['value'])
            factor = float(item['sliderfactor'])
            val = int(round(d_val / factor))
            if self.show_slider_debug:
                print(f"read value: {item['value']}   d_slider: {val}")
            d_slider.blockSignals(True)
            if validvalues is None or validvalues == '':
                pass
            else:
                d_slider.setRange(int(validvalues[0]), int(validvalues[1]))
            d_slider.setValue(val)
            value_label.setText(str(int(d_val)) if d_val.is_integer() else str(d_val))
            d_slider.valueChanged.connect(lambda value: self.d_slider_changed(write=False))  # update label on every change
            d_slider.delayedValueChanged.connect(lambda value: self.d_slider_changed(write=True)) # only write config when delay timer triggers
            sl_layout = QHBoxLayout()
            m_butt.clicked.connect(d_slider.decrease_single_step)
            p_butt.clicked.connect(d_slider.increase_single_step)
            sl_layout.addWidget(m_butt)
            sl_layout.addWidget(d_slider)
            sl_layout.addWidget(p_butt)
            self._add_preview_button(sl_layout, item)
            self.addLayout(sl_layout, i, entry_col, 1, entry_colspan)
            self.addWidget(value_label, i, val_col)
            self.addWidget(sliderfactor, i, fct_col)

            d_slider.blockSignals(False)

        if item['datatype'] == 'text':
            textbox = QLineEdit()
            textbox.setObjectName(f"le_{item['name']}")
            textbox.setText(item['value'])
            textbox.editingFinished.connect(self.textbox_changed)
            self.addWidget(textbox, i, entry_col, 1, entry_colspan)

        if item['datatype'] == 'spin_int':
            spin_box = QSpinBox()
            spin_box.blockSignals(True)
            spin_box.setValue(int(round(float(item['value']))))
            spin_box.blockSignals(False)
            spin_box.setMinimumWidth(80)
            spin_box.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            spin_box.setObjectName(f"sb_{item['name']}")
            if validvalues is None or validvalues == '':
                pass
            else:
                spin_box.setMinimum(int(validvalues[0]))
                spin_box.setMaximum(int(validvalues[1]))
            spin_box.valueChanged.connect(self.spin_box_changed)
            self.addWidget(spin_box, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)

        if item['datatype'] in ('list', 'anylist', 'enumlist'):
            dropbox = NoWheelComboBox()

            if item['datatype'] == 'anylist':
                dropbox.setEditable(True)
                dropbox.lineEdit().setAlignment(QtCore.Qt.AlignmentFlag.AlignHCenter)
            # else:
            #     dropbox = CenteredClickableComboBox()
            dropbox.setMinimumWidth(150)
            dropbox.blockSignals(True)

            if item['datatype'] == 'enumlist':
                dropbox.setObjectName(f"edb_{item['name']}")

                label_dict_name = item['validvalues']
                label_dict = G.settings_mgr.resolve_enum_list(
                    label_dict_name, item['value'])

                if not isinstance(label_dict, dict):
                    dropbox.addItem(f"Label dict '{label_dict_name}' not found or invalid")
                else:
                    try:
                        enum_class = type(next(iter(label_dict)))
                    except StopIteration:
                        dropbox.addItem("Label dictionary is empty")
                        enum_class = None

                    for enum_member, the_label in label_dict.items():
                        dropbox.addItem(the_label, enum_member)

                    if enum_class and item['value']:
                        try:
                            enum_member = enum_class[item['value']]
                            for index in range(dropbox.count()):
                                if dropbox.itemData(index) == enum_member:
                                    dropbox.setCurrentIndex(index)
                                    break
                        except (KeyError, ValueError):
                            for index in range(dropbox.count()):
                                if dropbox.itemText(index) == item['value']:
                                    dropbox.setCurrentIndex(index)
                                    enum_member = dropbox.itemData(index)
                                    if enum_member:
                                        item['value'] = enum_member.name
                                    break
                            else:
                                dropbox.addItem(f"Invalid enum value: {item['value']}")


            else:
                dropbox.setObjectName(f"db_{item['name']}")
                dropbox.addItems(validvalues)
                dropbox.setCurrentText(item['value'])

            if item['name'] == 'type' and 'Default' in item['replaced']:
                # block editing of type for default craft
                # dropbox.lineEdit().removeEventFilter(dropbox) # Disable expand of items when clicking on lineEdit area (req'd for custom widget type)
                dropbox.setDisabled(True)
            else:
                if item['datatype'] == 'anylist':
                    # dropbox.lineEdit().setReadOnly(True)
                    dropbox.lineEdit().setObjectName(f"db_{item['name']}")
                    dropbox.lineEdit().editingFinished.connect(self.dropbox_changed)
                else:
                    dropbox.currentTextChanged.connect(self.dropbox_changed)
                dropbox.blockSignals(False)
            self.addWidget(dropbox, i, entry_col, 1, entry_colspan)
            # dropbox.currentTextChanged.connect(self.dropbox_changed)

        if item['datatype'] == 'devicelist':
            # the joystick role's configured devices, by devpath - the
            # per-aircraft device selection ('primary' = whatever is
            # marked active in System Settings)
            dropbox = NoWheelComboBox()
            dropbox.setMinimumWidth(150)
            dropbox.setObjectName(f"ddb_{item['name']}")
            dropbox.blockSignals(True)
            dropbox.addItem('Primary (default)', 'primary')
            for dev_path, dev_label in utils.joystick_device_choices(
                    G.system_settings):
                dropbox.addItem(dev_label, dev_path)
                if dev_label.endswith(' *'):
                    dropbox.setItemData(
                        dropbox.count() - 1,
                        'Currently the primary device (System Settings)',
                        QtCore.Qt.ItemDataRole.ToolTipRole)
            current = str(item['value'] or 'primary')
            index = dropbox.findData(current)
            if index < 0:
                # a stored reference to a device no longer configured:
                # display the truth, keep the value deselectable
                dropbox.addItem('(no longer configured)', current)
                index = dropbox.count() - 1
            dropbox.setCurrentIndex(index)
            dropbox.currentIndexChanged.connect(self.dropbox_changed)
            dropbox.blockSignals(False)
            self.addWidget(dropbox, i, entry_col, 1, entry_colspan)

        if item['datatype'] == 'path':
            self.vpconf_browse_button = QPushButton()
            self.vpconf_browse_button.blockSignals(True)
            self.vpconf_browse_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
            self.vpconf_browse_button.setMinimumWidth(150)
            self.vpconf_browse_button.setObjectName('path_vpconf')
            if item['value'] == '-':
                self.vpconf_browse_button.setText('Browse...')
            else:
                fname = os.path.basename(item['value'])
                button_text = fname
                self.vpconf_browse_button.setToolTip(item['value'])
                # p_length = len(item['value'])
                # if p_length > 45:
                #     button_text = f"{button_text[:40]}...{button_text[-25:]}"
                self.vpconf_browse_button.setText(button_text)
            self.vpconf_browse_button.blockSignals(False)
            self.vpconf_browse_button.setMaximumHeight(25)
            self.vpconf_browse_button.clicked.connect(self.browse_for_config)
            self.addWidget(self.vpconf_browse_button, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)

        if item['datatype'] == 'int' or item['datatype'] == 'anyfloat':
            self.addWidget(line_edit, i, entry_col, 1, entry_colspan)

        if item['datatype'] == 'button':
            self.addWidget(self.usbdevice_button, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)

        if item['datatype'] == 'advgs':
            self.advanced_g_settings = item['value']
            b_txt = 'Configure Settings' if item['value'] == "none" else "Edit Settings"
            # print(f"ADVANCED SPRING {self.advanced_spring_settings}")
            self.adv_g_button = QPushButton(b_txt)
            self.adv_g_button.setMinimumWidth(150)
            self.adv_g_button.setMinimumHeight(25)
            self.adv_g_button.setObjectName(f"advspr_{item['name']}")
            self.adv_g_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
            self.adv_g_button.clicked.connect(lambda: self.advanced_g_button_clicked(self.advanced_g_settings))
            self.addWidget(self.adv_g_button, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)

        if item['datatype'] == 'advspr':
            self.advanced_spring_settings = item['value']
            b_txt = 'Configure Settings' if item['value'] == "none" else "Edit Settings"
            # print(f"ADVANCED SPRING {self.advanced_spring_settings}")
            self.adv_spr_button = QPushButton(b_txt)
            self.adv_spr_button.setMinimumWidth(150)
            self.adv_spr_button.setMinimumHeight(25)
            self.adv_spr_button.setObjectName(f"advspr_{item['name']}")
            self.adv_spr_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
            self.adv_spr_button.clicked.connect(lambda: self.advanced_spring_button_clicked(self.advanced_spring_settings))
            self.addWidget(self.adv_spr_button, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)

        if item['datatype'] == 'trimcal':
            b_txt = 'Calibrate...' if item['value'] == "none" else "View / Recalibrate..."
            self.trim_cal_button = QPushButton(b_txt)
            self.trim_cal_button.setMinimumWidth(150)
            self.trim_cal_button.setMinimumHeight(25)
            self.trim_cal_button.setObjectName(f"trimcal_{item['name']}")
            self.trim_cal_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
            self.trim_cal_button.clicked.connect(self.trim_cal_button_clicked)
            self.addWidget(self.trim_cal_button, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)

        if item['datatype'] == 'configurator':
            self.configurator_button = QPushButton("Configure Gain Overrides")

            try:
                gaindict = json.loads(item['value'])
                self.configurator_button = QPushButton("Edit Gain Overrides")
            except:
                pass

            self.configurator_button.setMinimumWidth(150)
            self.configurator_button.setMaximumHeight(25)
            self.configurator_button.setObjectName(f"config_{item['name']}")
            self.configurator_button.setCursor(QCursor(QtCore.Qt.CursorShape.PointingHandCursor))
            cfg_value = item['value']

            try:
                self.configurator_button.clicked.disconnect()
            except (TypeError, RuntimeError):
                pass

            self.configurator_button.clicked.connect(self.configurator_button_clicked)
            erase_button.clicked.connect(self.erase_configurator_overrides)
            self.addWidget(self.configurator_button, i, entry_col, 1, entry_colspan, alignment=Qt.AlignmentFlag.AlignLeft)



        if item['has_expander'].lower() == 'true':
            self.addWidget(expand_button, i, exp_col)
            expand_button.setHidden(rowdisabled)

        if not rowdisabled:
            # for p_item in self.prereq_list:
            #     if p_item['prereq'] == item['name'] : # and p_item['count'] > 1:
            p_count = 0
            if item['prereq_count'] != '':
                p_count = int(item['prereq_count'])
            if self.show_col_debug:
                expand_button.setToolTip(f"{exp_col}")
            if item['has_expander'].lower() == 'true':
                if item['name'] in self.expanded_items:
                    row_count = p_count
                    if item['hasbump'].lower() != 'true':
                        row_count += 1
                    expand_button.setMaximumHeight(200)
        # Top-level section headers carry their arrow as a ►/▼ glyph in the
        # label text, so the button itself stays hidden (it remains the
        # click target). A nested group is styled like an ordinary
        # expandable row and uses the real arrow button.
        if item['datatype'] == 'group' and not item['prereq']:
            expand_button.setVisible(False)


        # Keep the InfoLabel enabled when force-disabled by enable_prereq so its
        # info-icon tooltip still shows the reason on hover (disabled widgets
        # swallow tooltip events); grey its text via stylesheet instead so it
        # still reads as disabled. Normal (bool-off) rows disable it outright.
        if item.get('force_disabled'):
            label.setTextStyleSheet("color: #808080;")
        else:
            label.setDisabled(rowdisabled)
        slider.setDisabled(rowdisabled)
        d_slider.setDisabled(rowdisabled)
        df_slider.setDisabled(rowdisabled)
        line_edit.setDisabled(rowdisabled)
        expand_button.setDisabled(rowdisabled)
        # The +/- step buttons and value readout weren't disabled, so a
        # "disabled" slider was still nudge-able and the value looked live.
        m_butt.setDisabled(rowdisabled)
        p_butt.setDisabled(rowdisabled)
        value_label.setDisabled(rowdisabled)
        # (the disabled look of the borderless -/+ and erase glyphs is the
        # app stylesheet's, so a row held by a preview reads the same way)

        self.parent().parent().parent().addSlider(slider)
        self.parent().parent().parent().addSlider(d_slider)
        self.parent().parent().parent().addSlider(df_slider)

        # erase_button = QToolButton()
        icon = QIcon()
        pixmap = HiDpiPixmap(":/image/delete_button.png")
        #pixmap = pixmap.scaled(15, 15, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        icon.addPixmap(pixmap)

        # Create the erase button

        erase_button.setObjectName(f"eb_{item['name']}")
        erase_button.setIcon(icon)
        erase_button.setToolTip("")
        erase_button.clicked.connect(lambda _, name=item['name']: self.erase_setting(name))
        sp_retain = erase_button.sizePolicy()
        sp_retain.setRetainSizeWhenHidden(True)
        erase_button.setSizePolicy(sp_retain)
        erase_button.setVisible(False)
        #
        # create info icon for later use
        info_icon = QIcon()
        info_pixmap = HiDpiPixmap(":/image/info_icon.png")
        info_pixmap = info_pixmap.scaled(16, 16, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        info_icon.addPixmap(info_pixmap)
        info_label = QLabel()
        # The greyed pixmap rather than a disabled widget: a disabled label
        # receives no mouse events, so it could neither show its tooltip nor
        # offer the right-click menu that removes the override.
        info_label.setPixmap(info_icon.pixmap(info_pixmap.size(), QIcon.Mode.Disabled))
        info_label.setVisible(False)
        # info_label.setMaximumSize(25, 25)
        # info_label.setMinimumSize(25, 25)

        replace_scope = "model" + " (user)" if not G.settings_mgr.offline_mode else G.settings_mgr.offline_scope.lower() + ' (user)'
        action_item = erase_button
        include_action = False
        if item['replaced'].lower() == replace_scope.lower():
            if item['name'] != 'type':  # dont erase type on mainwindow settings
                logging.debug(f"show erase {G.settings_mgr.offline_scope}")
                erase_button.setToolTip("Reset to Default, Right-Click for more options")
                action_item = erase_button
                include_action = True

        if item['replaced'].lower() == "class (user)" and (not G.settings_mgr.offline_mode or G.settings_mgr.offline_scope.lower() != "class"):
            if item['name'] != 'type':
                action_item = info_label
                info_label.setToolTip("Class level user override is in use, Right-Click to remove it")
                self._arm_override_removal(info_label, item['name'], 'CLASS')
                include_action = True

        elif item['replaced'].lower() == "sim (user)"  and (not G.settings_mgr.offline_mode or G.settings_mgr.offline_scope.lower() != "sim"):
            if item['name'] != 'type':
                action_item = info_label
                info_label.setToolTip("Sim level user override is in use, Right-Click to remove it")
                self._arm_override_removal(info_label, item['name'], 'SIM')
                include_action = True

        self.addWidget(action_item, i, erase_col, alignment=Qt.AlignmentFlag.AlignCenter)

        if include_action:
            action_item.setVisible(True)

        # Remember what this setting would revert to if the user-scope override
        # were erased, so write_or_revert() can auto-erase the override when the
        # user dials the value back to it. Overridden rows revert to the value
        # the merge stashed beneath the override; clean rows "revert" to their
        # current value (writing that back would just create a redundant override).
        # Only the action_item widget is in the layout, so when the row shows the
        # sim/class override info icon instead of the erase button, toggling the
        # icon requires a form rebuild - record which one this row got.
        eb_in_layout = action_item is erase_button
        if item['replaced'].lower() == replace_scope.lower():
            self.revert_targets[item['name']] = (item.get('prior_value'), item.get('prior_unit', ''), True, eb_in_layout)
        else:
            self.revert_targets[item['name']] = (item['value'], item['unit'], False, eb_in_layout)

        self.setRowStretch(i, 0)


        if item['has_expander'].lower() == 'true' or item['datatype'] == 'group':

            labeltext = item["name"] if self.show_settings_names else item["displayname"]
            if '.0' not in item['order']:
                # label.text_label.setText(f'<a href="#" style="color: {color};">{labeltext}</a>')
                can_expand = item['name'] not in self.expanded_items
                clickaction = "Expand" if can_expand else "Collapse"
                label.text_label.setToolTip(f'Click to {clickaction}')
                label.setClickable(True)
                label.clicked.connect(expand_button.click)
                if item['datatype'] == 'group' and not item['prereq']:
                    label.text_label.setStyleSheet(styles.GROUP_LABEL_STYLESHEET)
                    symbol = "►" if can_expand else "▼"
                    label.text_label.setText(f"{symbol} {labeltext}")

                else:
                    # nested groups included: they read as an expandable
                    # setting row, not a section header
                    label.text_label.setStyleSheet(styles.EXPAND_LABEL_STYLESHEET)

            else:
                label.text_label.setStyleSheet(styles.LOCKED_GROUP_LABEL_STYLESHEET)

        if item['order'][-1:] == '1' and '.' in item['order']:
            # For ".1" config objects, they take the place of the parent setting in the row when enabled so #we
            # need to find the expander button from the prerequisite object
            parent = item['prereq']
            parent_expand_button = self.mainwindow.findChild(QToolButton, f"ex_{parent}")
            if parent_expand_button is not None:
                # label.text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
                # label.text_label.setOpenExternalLinks(False)
                labeltext = item["name"] if self.show_settings_names else item["displayname"]
                color = "#cc7ee0" if G.useDarkMode else "#ab37c8"
                # label.text_label.setText(f'<a href="#" style="color: {color};">{labeltext}</a>')
                label.text_label.setStyleSheet(styles.EXPAND_LABEL_STYLESHEET)
                label.setClickable(True)
                label.clicked.connect(lambda parent_name=parent: self.expander_hyperlink_clicked(parent_name))

    def expander_hyperlink_clicked(self, parent):
        # dbprint("red", f"EXPANDER: {parent}")
        parent_expand_button = self.mainwindow.findChild(QToolButton, f"ex_{parent}")
        if parent_expand_button is not None:
            parent_expand_button.click()

    # expander.click()
    def show_erase_button(self, setting_name=None):
        if setting_name is None:
            setting_name = self.sender().objectName()

        # This regex pattern matches any prefix followed by an underscore and captures the rest as the settingname
        pattern = r'^[^_]+_(.+)$'
        setting = re.match(pattern, setting_name).group(1)
        # dbprint("red", f"SETTING: {setting}")
        eb = self.mainwindow.findChild(QPushButton, f"eb_{setting}")
        if eb is not None:
            eb.setVisible(True)
            eb.setToolTip("Reset to Default")
        else:
            logging.info(f"Can't find erase button for '{setting}'.  Probably child device being configured via master")

    def hide_erase_button(self, setting_name):
        eb = self.mainwindow.findChild(QPushButton, f"eb_{setting_name}")
        if eb is not None:
            eb.setVisible(False)
            eb.setToolTip("")
        else:
            logging.info(f"Can't find erase button for '{setting_name}'.  Probably child device being configured via master")

    @staticmethod
    def setting_values_equal(new_value, target_value):
        if target_value is None:
            return False
        a = str(new_value).strip()
        b = str(target_value).strip()
        if a.lower() == b.lower():
            return True
        # settings are stored as strings; equal numbers can be formatted
        # differently (e.g. '0.5' from a spinbox vs '0.50' in defaults)
        try:
            return float(a) == float(b)
        except ValueError:
            return False

    def write_or_revert(self, setting_name, value, unit=''):
        """Write the setting to the user config, unless the new value matches what
        the setting would resolve to without the user-scope override - in that case
        erase the override (or skip the redundant write) so the setting reverts to
        its inherited/default value and the erase button disappears.
        Returns True when the change was handled by erasing/skipping."""
        target = self.revert_targets.get(setting_name)
        if target is not None and setting_name != 'type':
            t_value, t_unit, has_override, eb_in_layout = target
            if (unit or '') == (t_unit or '') and self.setting_values_equal(value, t_value):
                if has_override:
                    logging.debug(f"Setting '{setting_name}' changed back to its inherited value '{t_value}' - erasing the override")
                    G.settings_mgr.erase_from_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, setting_name)
                    self.revert_targets[setting_name] = (t_value, t_unit, False, eb_in_layout)
                    if eb_in_layout:
                        self.hide_erase_button(setting_name)
                    # rebuild the form (same as a manual erase click) so the
                    # action icon reflects the layer now in effect, e.g. a
                    # sim/class override icon hiding under the erased override
                    self.trigger_form_reload = True
                return True
        G.settings_mgr.write_to_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, value, setting_name, unit)
        if target is not None:
            t_value, t_unit, _, eb_in_layout = target
            self.revert_targets[setting_name] = (t_value, t_unit, True, eb_in_layout)
            if not eb_in_layout:
                # the row shows the sim/class override info icon instead of the
                # erase button; only a form rebuild can swap in the erase button
                self.trigger_form_reload = True
                return False
        self.show_erase_button(f'eb_{setting_name}')
        return False

    def remove_widget(self, olditem):
        widget = olditem.widget()
        if widget is not None:
            widget.deleteLater()
            self.removeWidget(widget)

    def enforce_exclusives(self, name, state, exclusive_list):
        """Used to force disable bool settings that are mutually exclusive with others"""
        if state != 2:
            # we are only interested in bool settings that have been enabled (state = 2)
            return None
        for pair in exclusive_list:  # Iterate through prebuilt exclusivity list to find one matching this call
            a = pair[0]  # This is the enforcing setting
            b = pair[1]  # This is the setting(s) which need to be disabled if 'a' is enabled (comma separated)
            if a == name:  # Find if there is pair that matches this function call
                disable_list = b.split(',')
                return disable_list
        return None


    def checkbox_changed(self, name, state):
        self.trigger_form_reload = True
        logging.debug(f"Checkbox {name} changed. New state: {state}")
        value = 'false' if state == 0 else 'true'
        enforce_list = self.enforce_exclusives(name, state, self.exclusive_list)  # Check for and enforce exclusive settings
        if value == 'true' and enforce_list is not None:
            for exclusive in enforce_list:
                #enforce_list is a list of settings that must not be true if 'value' is true (per exclusive attribute in defauls.xml)
                self.write_or_revert(exclusive, "false")

        self.write_or_revert(name, value)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def erase_setting(self, name):
        self.trigger_form_reload = True
        logging.debug(G.settings_mgr.offline_scope)
        logging.debug(f"Erase {name} clicked")
        G.settings_mgr.erase_from_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, name, )
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def browse_for_config(self):
        self.trigger_form_reload = False
        options = QFileDialog.Option(0)
        # options |= QFileDialog.Option.DontUseNativeDialog
        calling_button = self.sender()
        starting_dir = os.getcwd()
        if calling_button:
            tooltip_text = calling_button.toolTip()
            # print(f"Tooltip text of the calling button: {tooltip_text}")
            if os.path.isfile(tooltip_text):
                # Use the existing file path as the starting point
                starting_dir = os.path.dirname(tooltip_text)

        # Open the file browser dialog
        file_path, _ = QFileDialog.getOpenFileName(self.mainwindow, "Choose File", starting_dir, "vpconf Files (*.vpconf)", options=options)

        if file_path:
            cfg_scope = xmlutils.device
            usbpid = str(G.system_settings.get(device_pid_key(cfg_scope), '2055'))

            if validate_vpconf_profile(file_path, pid=usbpid, dev_type=cfg_scope):
                #lprint(f"Selected File: {file_path}")
                self.write_or_revert('vpconf', file_path)
                self.vpconf_browse_button.setText(os.path.basename(file_path))
                if G.settings_mgr.timed_out:
                    self.reload_caller()

    def spin_box_changed(self):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('sb_', '')
        value = str(self.sender().value())
        logging.debug(f"Spin Box {setting_name} changed. New value: {value}")
        self.write_or_revert(setting_name, value)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def textbox_changed(self):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('le_', '')
        value = self.sender().text()
        logging.debug(f"Textbox {setting_name} changed. New value: {value}")
        self.write_or_revert(setting_name, value)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def dropbox_changed(self):
        self.trigger_form_reload = True
        sender = self.sender()

        if isinstance(sender, QtWidgets.QLineEdit):
            combo = sender.parent()  # QComboBox parent of QLineEdit

            # If the popup is open, this "editingFinished" is just focus moving
            # into the dropdown list — don't treat it as a commit.
            if combo.view() is not None and combo.view().isVisible():
                return
        else:
            combo = sender

        object_name = combo.objectName()
        if object_name.startswith("ddb_"):
            # device dropbox: the stored value is the itemData devpath
            # ('primary' for the default entry), never the display label
            setting_name = object_name[len("ddb_"):]
            value = str(combo.itemData(combo.currentIndex()) or 'primary')
        elif object_name.startswith("edb_"):
            setting_name = object_name[len("edb_"):]
            # an enum dropbox stores the enum member name
            enum_member = combo.itemData(combo.currentIndex())
            value = enum_member.name if enum_member else combo.currentText()
        else:
            setting_name = object_name.replace('db_', '')
            value = combo.currentText()

        logging.debug(f"Dropbox {setting_name} changed. New value: {value}")
        self.write_or_revert(setting_name, value)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    @staticmethod
    def convert_unit_value(value_str, from_unit, to_unit):
        """
        Convert a value from one unit to another using the canonical
        utils._UNIT_CONVERSIONS factors (the same table the load-time value
        parser uses).
        Returns the converted value as a string, or the original if the
        conversion is not supported.
        """
        try:
            value = float(value_str)
        except (ValueError, TypeError):
            return value_str

        converted_value = utils.convert_between_units(value, from_unit, to_unit)
        if converted_value is None:
            return value_str

        # Tenths are plenty: the telemetry these values compare against isn't
        # meaningful below that, and one decimal keeps conversion round trips
        # stable (7 m/s -> 13.6 kt -> 7 m/s).
        formatted = f"{converted_value:.1f}"
        # trim trailing zeros so "14.0" writes as "14"
        return formatted.rstrip('0').rstrip('.') or '0'

    def unit_dropbox_changed(self):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('ud_', '')
        line_edit_name = 'vle_' + self.sender().objectName().replace('ud_', '')
        line_edit = self.mainwindow.findChild(QLineEdit, line_edit_name)
        new_unit = self.sender().currentText()

        # Get the previous unit for this setting
        old_unit = self.unit_previous_values.get(setting_name, new_unit)

        if line_edit is None:
            # No text-entry widget for this row (no such rows exist today):
            # record the unit but never write an empty value over the setting.
            self.unit_previous_values[setting_name] = new_unit
            logging.warning(f"Unit change on {setting_name} has no value widget; not writing")
            return

        old_value = line_edit.text()

        # Convert value if units changed
        if old_unit != new_unit:
            value = self.convert_unit_value(old_value, old_unit, new_unit)
            # Update the line edit with converted value
            line_edit.blockSignals(True)
            line_edit.setText(value)
            line_edit.blockSignals(False)
            logging.debug(f"Unit conversion: {old_value}{old_unit} -> {value}{new_unit}")
        else:
            value = old_value

        # Store the current unit for next time
        self.unit_previous_values[setting_name] = new_unit

        logging.debug(f"Unit {self.sender().objectName()} changed. New value: {value}{new_unit}")
        self.write_or_revert(setting_name, value, new_unit)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def line_edit_changed(self):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('vle_', '')
        unit_dropbox_name = 'ud_' + self.sender().objectName().replace('vle_', '')
        unit_dropbox = self.mainwindow.findChild(NoWheelComboBox, unit_dropbox_name)
        unit = ''
        if unit_dropbox is not None:
            unit = unit_dropbox.currentText()
        value = self.sender().text()
        logging.debug(f"Text box {self.sender().objectName()} changed. New value: {value}{unit}")
        self.write_or_revert(setting_name, value, unit)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def expander_clicked(self):
        self.trigger_form_reload = True
        logging.debug(f"expander {self.sender().objectName()} clicked.  value: {self.sender().text()}")
        settingname = self.sender().objectName().replace('ex_', '')
        if self.sender().arrowType() == Qt.ArrowType.RightArrow:
            # print ('expanded')

            self.expanded_items.append(settingname)
            self.sender().setArrowType(Qt.ArrowType.DownArrow)

            self.reload_caller()
        else:
            # print ('collapsed')
            new_exp_items = []
            for ex in self.expanded_items:
                if ex != settingname:
                    new_exp_items.append(ex)
            self.expanded_items = new_exp_items
            self.sender().setArrowType(Qt.ArrowType.DownArrow)

            self.reload_caller()

    def usb_button_clicked(self):
        if G.master_instance and G.device_type != G.current_device_config_scope:
            # button is being bound for non master device
            target_device = G.current_device_config_scope
        else:
            target_device = None

        button_name = self.sender().objectName().replace('pb_', '')
        the_button = self.mainwindow.findChild(QPushButton, f'pb_{button_name}')
        the_button.setText("Push a button! ")
        # listen for button loop
        # Start a thread to fetch button press with a timeout
        self.thread = ButtonPressThread(self.sender(), target_device)
        self.thread.button_pressed.connect(self.update_button)
        self.thread.start()

    @staticmethod
    def _show_binding(button, value):
        """Label a bind button with its binding; a qualified id's exact
        value goes in the tooltip."""
        button.setText(button_binding_label(value) or 'Click to Configure')
        key, _ = parse_button_ref(value)
        button.setToolTip(str(value) if key else '')

    def update_button(self, button_name, value):
        # rebuild only when a binding shows or hides other rows
        self.trigger_form_reload = button_name in self._gate_refs
        the_button = self.mainwindow.findChild(QPushButton, f'pb_{button_name}')
        self._show_binding(the_button, value)
        if str(value) != '0':
            self.write_or_revert(button_name, str(value))
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def advanced_g_button_clicked(self, value=None):
        if value is None:
            value = self.advanced_g_settings
        if G.master_instance and G.device_type != G.current_device_config_scope:
            utils.allow_foreground_switch()
            G.ipc_instance.send_broadcast_message(f'SHOW ADV G;{G.current_device_config_scope};{value}')
        else:
            if self.adv_g_dialog is None:
                self.adv_g_dialog = AdvancedGDialog(parent=G.main_window, settings=value, device=G.current_device_config_scope)
                self.adv_g_dialog.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint)
                self.adv_g_dialog.accepted.connect(self.update_advanced_g_effect)
                self.adv_g_dialog.show()
            else:
                self.adv_g_dialog.showme(settings=value)

    def advanced_spring_button_clicked(self, value=None):
        if value is None:
            value = self.advanced_spring_settings
        if G.master_instance and G.device_type != G.current_device_config_scope:
            utils.allow_foreground_switch()
            G.ipc_instance.send_broadcast_message(f'SHOW ADV SPR;{G.current_device_config_scope};{value}')  # use semicolon for delimiter as value contains colons
        else:
            if self.adv_spr_dialog is None:
                self.adv_spr_dialog = AdvancedSpringDialog(parent=G.main_window, settings=value, device=G.current_device_config_scope, sim=G.settings_mgr.current_sim)
                self.adv_spr_dialog.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint)
                self.adv_spr_dialog.accepted.connect(self.update_advanced_spring_gains)
                self.adv_spr_dialog.show()
            else:
                self.adv_spr_dialog.showme(settings=value, sim=G.settings_mgr.current_sim)

    def configurator_button_clicked(self):
        """
        User clicked the configurator gain override settings button.
        If the current settings scope is not the master device, send the command over IPC to have the child instance
        pop its dialog window.
        """
        if G.master_instance and G.device_type != G.current_device_config_scope:
            utils.allow_foreground_switch()
            G.ipc_instance.send_broadcast_message(f'SHOW GAIN OVD:{G.current_device_config_scope}')
        else:
            # utils.dbprint('red', f"CFG Clicked: {value}")
            # dbprint("red", f"Device = {G.device_type}")
            # dbprint("green", f"Scope = {G.current_device_config_scope}")
            value = G.settings_mgr.read_setting_from_xml("configurator_gains", G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern)
            if not value or value == 'none':
                gains_state = None
                # utils.dbprint('green', f'{G.device_type}" RESET UI!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!')
            else:
                gains_state = json.loads(value)
                # utils.dbprint('blue', f'{G.device_type}" LOADING SETTINGS!!!!{gains_state}')

            G.gain_override_dialog.load_and_show(gains_state)

    def erase_configurator_overrides(self):
        if G.master_instance and G.device_type != G.current_device_config_scope:
            G.ipc_instance.send_broadcast_message(f'ERASE GAIN OVD:{G.current_device_config_scope}')
        else:
            G.gain_override_dialog.revert_gains()
            G.gain_override_dialog.reset_to_vpconf()
            # Keep the canonical flag in sync (children report it to the
            # master over IPC); the property forwards it to AppState.
            if G.telem_manager is not None:
                G.telem_manager.gain_overrides_active = False

    def update_advanced_g_effect(self, g_effect_curves: str):
        self.trigger_form_reload = True
        """
        Called when signal received that user saved the advanced g-effect settings
        """
        G.settings_mgr.write_to_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, g_effect_curves,"gforce_effect_adv_curve")
        self.show_erase_button("config_gforce_effect_adv_curve")
        # self.adv_spr_button.setText("Edit Spring Gains")
        # self.adv_spr_button.clicked.disconnect(lambda: self.advanced_spring_button_clicked(spring_gain_curves))
        self.reload_caller()

    def trim_cal_button_clicked(self):
        """Open the elevator trim calibration dialog from the settings row.

        Reuses the MainWindow-owned dialog instance (created on first use)
        so the settings-row button and the Utilities menu share one window.
        """
        G.main_window.open_trim_calibration_dialog()

    def save_trim_calibration(self, payload_json: str):
        """Persist the auto-calibration state for the current aircraft.

        Connected to TrimCalibrationDialog.result_saved. The payload carries
        the multi-speed curve family ("curves", written as the family JSON),
        the use-curve choice, and optionally the trimmed-stick-position
        mode. A legacy "curve" (single dict) payload is accepted and
        wrapped. The static virtual_y gain is deliberately NOT written —
        the curve is the product, and the gain is entangled with the
        physical-gain setting at solve time. Mirrors the write + reload
        pattern of the advanced spring editor.

        Always written to the JOYSTICK device scope: the curve settings are
        joystick-only, and the default device is the settings window's
        current config scope, which may be a child device (e.g. trimwheel).
        """
        try:
            payload = json.loads(payload_json)
        except json.JSONDecodeError:
            logging.error("Invalid trim calibration payload; nothing saved")
            return
        self.trigger_form_reload = True
        sim = G.settings_mgr.current_sim
        cls = G.settings_mgr.current_class
        pattern = G.settings_mgr.current_pattern
        curves = payload.get("curves")
        if curves is None:
            curve = payload.get("curve")
            curves = [curve] if curve else []
        speeds = ", ".join(f"{float(c.get('ias_kt') or 0):.0f}" for c in curves)
        logging.info(
            f"Trim calibration saved: {len(curves)} speed(s) ({speeds} kt) "
            f"for '{pattern}' [{sim}]"
            + (f", stick position '{payload['stick_position']}'"
               if payload.get("stick_position") else ""))
        G.settings_mgr.write_to_xml(
            sim, cls, pattern,
            json.dumps({"curves": curves}) if curves else "none",
            "joystick_trim_follow_curve_y", the_device="joystick")
        G.settings_mgr.write_to_xml(
            sim, cls, pattern,
            "true" if payload.get("use_curve") else "false",
            "joystick_trim_follow_use_curve_y", the_device="joystick")
        if payload.get("stick_position"):
            G.settings_mgr.write_to_xml(
                sim, cls, pattern,
                payload["stick_position"], "joystick_trim_follow_stick_position",
                the_device="joystick")
        # Reveal the erase-override button on the curve row: with shipped
        # default calibrations, erasing the user override means "revert to
        # the factory calibration".
        self.show_erase_button("config_joystick_trim_follow_curve_y")
        self.reload_caller()

    def save_trim_position_mode(self, value: str):
        """Persist the trimmed-stick-position mode alone — the calibration
        dialog's pulldown is usable post-calibration without a fresh run."""
        self.trigger_form_reload = True
        logging.info(f"Trimmed stick position set to '{value}' for "
                     f"'{G.settings_mgr.current_pattern}'")
        G.settings_mgr.write_to_xml(
            G.settings_mgr.current_sim, G.settings_mgr.current_class,
            G.settings_mgr.current_pattern, value,
            "joystick_trim_follow_stick_position", the_device="joystick")
        self.reload_caller()

    def save_trimwheel_setting(self, name: str, value: str):
        """Persist one of the calibration dialog's trim write settings under
        the TRIMWHEEL device scope of the current aircraft's active profile —
        the rows a trimwheel instance flies with (a Built-In profile forks to
        Auto User, as for any edit). A running trimwheel child picks the
        change up through its own config-change reload."""
        self.trigger_form_reload = True
        logging.info(f"Trimwheel setting {name} set to '{value}' for "
                     f"'{G.settings_mgr.current_pattern}'")
        G.settings_mgr.write_to_xml(
            G.settings_mgr.current_sim, G.settings_mgr.current_class,
            G.settings_mgr.current_pattern, value, name, the_device="trimwheel")
        self.reload_caller()

    def update_advanced_spring_gains(self, spring_gain_curves: str, scale: str, units: str):
        self.trigger_form_reload = True
        """
        Called when signal received that user saved the advanced spring gain settings
        """
        G.settings_mgr.write_to_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, spring_gain_curves, "adv_spr_gains")
        # G.settings_mgr.write_to_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, str(scale), "vne_override", unit=units)
        self.show_erase_button("config_adv_spr_gains")
        # self.adv_spr_button.setText("Edit Spring Gains")
        # self.adv_spr_button.clicked.disconnect(lambda: self.advanced_spring_button_clicked(spring_gain_curves))
        self.reload_caller()

    def update_configurator_overrides(self, gain_dict):
        self.trigger_form_reload = False
        """
        Called when signal received that user saved the configurator gain settings
        convert dictionary to text string and write to config.
        """
        gain_dict_json = json.dumps(gain_dict)
        G.settings_mgr.write_to_xml(G.settings_mgr.current_sim, G.settings_mgr.current_class, G.settings_mgr.current_pattern, gain_dict_json, "configurator_gains")
        self.reload_layout(None)
        self.show_erase_button("config_configurator_gains")
        if hasattr(self, 'configurator_button'):
            # button may not exist in child instance if master is setting on behalf of child instance
            self.configurator_button.setText("Edit Gain Overrides")

    def pct_df_slider_changed(self, write=True):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('dfsld_', '')
        value_label_name = 'vl_' + self.sender().objectName().replace('dfsld_', '')
        sliderfactor_name = 'sf_' + self.sender().objectName().replace('dfsld_', '')
        unit_dropbox_name = 'ud_' + self.sender().objectName().replace('dfsld_', '')

        unit_dropbox = self.mainwindow.findChild(NoWheelComboBox, unit_dropbox_name)
        unit = unit_dropbox.currentText() if unit_dropbox is not None else ''

        value_label = self.mainwindow.findChild(QLabel, value_label_name)
        sliderfactor_label = self.mainwindow.findChild(QLabel, sliderfactor_name)

        factor = 1.0
        if sliderfactor_label is not None:
            factor = float(sliderfactor_label.text())

        # slider integer → percent float
        slider_pos = self.sender().value()  # e.g., 43 when 43.0%
        percent_value = slider_pos * factor  # with factor 0.1 → 4.3%
        decimal_value = round(percent_value / 100.0, 4)  # → 0.043

        if value_label is not None:
            decimals = 3 if factor < 0.1 else 2 if factor < 1.0 else 1
            value_label.setText(f"{percent_value:.{decimals}f}%")

        if self.show_slider_debug:
            logging.debug(
                f"pct_df_Slider {self.sender().objectName()} changed. "
                f"pos={slider_pos} factor={factor} percent={percent_value:.3f}% save={decimal_value}"
            )

        if write:
            # stored as decimal percent
            self.write_or_revert(setting_name, str(decimal_value), unit)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def slider_changed(self, write=True):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('sld_', '')
        value_label_name = 'vl_' + self.sender().objectName().replace('sld_', '')
        sliderfactor_name = 'sf_' + self.sender().objectName().replace('sld_', '')
        value_label = self.mainwindow.findChild(QLabel, value_label_name)
        sliderfactor_label = self.mainwindow.findChild(QLabel, sliderfactor_name)
        value = 0
        factor = 1.0
        if value_label is not None:
            value_label.setText(str(self.sender().value()) + '%')
            value = int(self.sender().value())
        if sliderfactor_label is not None:
            factor = float(sliderfactor_label.text())
        value_to_save = str(round(value * factor / 100, 4))
        if self.show_slider_debug:
            logging.debug(f"Slider {self.sender().objectName()} changed. New value: {value} factor: {factor}  saving: {value_to_save}")
        if write:
            self.write_or_revert(setting_name, value_to_save)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def cfg_slider_changed(self, write=True):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('sld_', '')
        value_label_name = 'vl_' + self.sender().objectName().replace('sld_', '')

        value_label = self.mainwindow.findChild(QLabel, value_label_name)
        value = 0
        factor = 1.0
        if value_label is not None:
            value_label.setText(str(self.sender().value()) + '%')
            value = int(self.sender().value())

        value_to_save = str(round(value / 100, 4))
        if self.show_slider_debug:
            logging.debug(f"Slider {self.sender().objectName()} cfg changed. New value: {value}  saving: {value_to_save}")
        if write:
            self.write_or_revert(setting_name, value_to_save)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def d_slider_changed(self, write=True):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('dsld_', '')
        value_label_name = 'vl_' + self.sender().objectName().replace('dsld_', '')
        sliderfactor_name = 'sf_' + self.sender().objectName().replace('dsld_', '')
        unit_dropbox_name = 'ud_' + self.sender().objectName().replace('dsld_', '')
        unit_dropbox = self.mainwindow.findChild(NoWheelComboBox, unit_dropbox_name)
        unit = ''
        if unit_dropbox is not None:
            unit = unit_dropbox.currentText()
        value_label = self.mainwindow.findChild(QLabel, value_label_name)
        sliderfactor_label = self.mainwindow.findChild(QLabel, sliderfactor_name)
        factor = 1
        if sliderfactor_label is not None:
            factor = float(sliderfactor_label.text())
        if value_label is not None:
            value = self.sender().value()
            value_to_save = str(round(value * factor))
            value_label.setText(value_to_save)
        if self.show_slider_debug:
            logging.debug(f"d_Slider {self.sender().objectName()} changed. New value: {value} factor: {factor}  saving: {value_to_save}{unit}")
        if write:
            self.write_or_revert(setting_name, value_to_save, unit)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    def df_slider_changed(self, write=True):
        self.trigger_form_reload = False
        setting_name = self.sender().objectName().replace('dfsld_', '')
        value_label_name = 'vl_' + self.sender().objectName().replace('dfsld_', '')
        sliderfactor_name = 'sf_' + self.sender().objectName().replace('dfsld_', '')
        unit_dropbox_name = 'ud_' + self.sender().objectName().replace('dfsld_', '')
        unit_dropbox = self.mainwindow.findChild(NoWheelComboBox, unit_dropbox_name)
        unit = ''
        if unit_dropbox is not None:
            unit = unit_dropbox.currentText()
        value_label = self.mainwindow.findChild(QLabel, value_label_name)
        sliderfactor_label = self.mainwindow.findChild(QLabel, sliderfactor_name)
        factor = 1
        if sliderfactor_label is not None:
            factor = float(sliderfactor_label.text())
        if value_label is not None:
            value = self.sender().value()
            value_to_save = str(round(value * factor, 2))
            value_label.setText(value_to_save)
        if self.show_slider_debug:
            logging.debug(f"df_Slider {self.sender().objectName()} changed. New value: {value} factor: {factor}  saving: {value_to_save}{unit}")
        if write:
            self.write_or_revert(setting_name, value_to_save, unit)
        if G.settings_mgr.timed_out:
            self.reload_caller()

    # # prevent slider from sending values as you drag
    # def sldDisconnect(self):
    #     self.sender().valueChanged.disconnect()
    #
    # # reconnect slider after you let go
    # def sldReconnect(self):
    #     self.sender().valueChanged.connect(self.slider_changed)
    #     self.sender().valueChanged.emit(self.sender().value())
    #
    # def cfg_sldReconnect(self):
    #     self.sender().valueChanged.connect(self.cfg_slider_changed)
    #     self.sender().valueChanged.emit(self.sender().value())
    #
    # def d_sldReconnect(self):
    #     self.sender().valueChanged.connect(self.d_slider_changed)
    #     self.sender().valueChanged.emit(self.sender().value())
    #
    # def df_sldReconnect(self):
    #     self.sender().valueChanged.connect(self.df_slider_changed)
    #     self.sender().valueChanged.emit(self.sender().value())