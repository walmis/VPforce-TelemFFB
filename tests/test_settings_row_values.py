"""A settings row whose stored value does not fit its slider still builds.

A whole-number slider row (``d_int``) used to parse its stored value with
``int()``: a value such as ``15.5`` in a user's config raised in the row
generator, and the form stopped building at that row.
"""
import os
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import telemffb.globals as G
from tests.test_device_switch import app  # noqa: F401

pytestmark = pytest.mark.unit


def _item(value, datatype='d_int'):
    return {
        'name': 'buffet_aoa', 'displayname': 'Buffet Onset AoA',
        'datatype': datatype, 'value': value, 'unit': '',
        'validvalues': '0,30', 'order': '11000.4', 'info': '',
        'replaced': 'Sim Default', 'prereq': 'aoa_buffeting_enabled',
        'has_expander': 'false', 'prereq_count': '', 'hasbump': 'false',
        'grouping': 'Airflow', 'indent': 1, 'is_visible': 'true',
        'sliderfactor': '1', 'force_disabled': False,
    }


@pytest.fixture
def layout(app, monkeypatch):  # noqa: F811
    from PyQt6 import QtWidgets
    from telemffb.ui.widgets.SettingsLayout import SettingsLayout
    monkeypatch.setattr(G, 'settings_mgr', SimpleNamespace(
        current_sim='DCS', current_class='JetAircraft', current_pattern='F-104',
        timed_out=False, offline_mode=False), raising=False)

    # the row generator walks three widget levels up to register sliders
    class SliderHost(QtWidgets.QWidget):
        def addSlider(self, slider):
            pass
    outer = SliderHost()
    host = QtWidgets.QWidget(QtWidgets.QWidget(outer))
    grid = SettingsLayout.__new__(SettingsLayout)
    QtWidgets.QGridLayout.__init__(grid, host)
    grid.exclusive_list = []
    grid.revert_targets = {}
    grid.parent_expander_dict = {}
    grid.mainwindow = None
    yield host, grid
    outer.deleteLater()


def _slider(host, prefix, name='buffet_aoa'):
    from PyQt6 import QtWidgets
    return host.findChild(QtWidgets.QSlider, f'{prefix}_{name}')


def _shipped_item(name, value):
    root = ET.parse(Path(__file__).resolve().parents[1] / 'defaults.xml').getroot()
    entry = next(e for e in root.iter('defaults') if e.findtext('name') == name)
    item = _item(value, entry.findtext('datatype'))
    item.update(name=name, validvalues=entry.findtext('validvalues'),
                sliderfactor=entry.findtext('sliderfactor') or '1')
    return item


@pytest.mark.parametrize('value, position', [('15.5', 16), ('12', 12)])
def test_a_whole_number_slider_takes_any_number(layout, value, position):
    host, grid = layout
    grid.generate_settings_row(_item(value), 1)
    assert _slider(host, 'dsld').value() == position


@pytest.mark.parametrize('name', ['buffet_aoa', 'stall_aoa'])
@pytest.mark.parametrize('value, degrees', [('15.5', 15.5), ('30', 30.0)])
def test_the_aoa_sliders_hold_a_tenth_of_a_degree(layout, name, value, degrees):
    host, grid = layout
    item = _shipped_item(name, value)
    grid.generate_settings_row(item, 1)
    slider = _slider(host, 'dfsld', name)
    assert slider.value() * float(item['sliderfactor']) == pytest.approx(degrees)
    assert slider.minimum() * float(item['sliderfactor']) == pytest.approx(0.0)
    assert slider.maximum() * float(item['sliderfactor']) == pytest.approx(30.0)
