"""xmlutils.compare_profiles: two profiles of one aircraft pattern, setting
by setting, as the Profile Manager's comparison shows them."""
from unittest.mock import MagicMock

import pytest

import telemffb.globals as G
from telemffb import xmlutils

pytestmark = [pytest.mark.unit]

DEFAULTS = """\
<?xml version="1.0" encoding="UTF-8"?>
<TelemFFB>
  <defaults>
    <datatype>group</datatype><grouping>Basic</grouping><order>50.0</order>
    <name>basic_group</name><displayname>Basic Settings</displayname>
    <MSFS>true</MSFS><joystick>true</joystick><pedals>true</pedals><value>true</value>
  </defaults>
  <defaults>
    <datatype>n_float</datatype><grouping>Basic</grouping><order>100.0</order>
    <name>aileron_expo</name><displayname>Aileron Expo</displayname>
    <MSFS>true</MSFS><joystick>true</joystick><value>0.3</value><unit></unit>
  </defaults>
  <defaults>
    <datatype>n_float</datatype><grouping>Basic</grouping><order>110.0</order>
    <name>max_aileron_coeff</name><displayname>Max Aileron</displayname>
    <MSFS>true</MSFS><joystick>true</joystick><value>0.5</value><unit></unit>
  </defaults>
  <defaults>
    <datatype>convert</datatype><grouping>Basic</grouping><order>120.0</order>
    <name>vs0</name><displayname>Stall Speed</displayname>
    <MSFS>true</MSFS><joystick>true</joystick><value>40</value><unit>kt</unit>
  </defaults>
  <defaults>
    <datatype>bool</datatype><grouping>Pedals</grouping><order>130.0</order>
    <name>pedal_spring_enabled</name><displayname>Pedal Spring</displayname>
    <MSFS>true</MSFS><pedals>true</pedals><value>false</value><unit></unit>
  </defaults>
  <models><name>type</name><model>C172.*</model><value>PropellerAircraft</value><sim>MSFS</sim><device>any</device></models>
  <models><name>max_aileron_coeff</name><model>C172.*</model><value>0.8</value><sim>MSFS</sim><device>joystick</device></models>
</TelemFFB>
"""

USERCONFIG = """\
<?xml version="1.0" encoding="UTF-8"?>
<TelemFFB>
  <models><name>aileron_expo</name><model>C172.*</model><value>0.6</value><sim>MSFS</sim><device>joystick</device><profile>Smooth</profile></models>
  <models><name>max_aileron_coeff</name><model>C172.*</model><value>0.8</value><sim>MSFS</sim><device>joystick</device><profile>Smooth</profile></models>
  <models><name>vs0</name><model>C172.*</model><value>10</value><unit>kt</unit><sim>MSFS</sim><device>joystick</device><profile>Smooth</profile></models>
  <models><name>vs0</name><model>C172.*</model><value>5.1444</value><unit>m/s</unit><sim>MSFS</sim><device>joystick</device><profile>Firm</profile></models>
  <models><name>pedal_spring_enabled</name><model>C172.*</model><value>true</value><sim>MSFS</sim><device>pedals</device><profile>Firm</profile></models>
</TelemFFB>
"""

SIM, PATTERN, CLS = "MSFS", "C172.*", "PropellerAircraft"


@pytest.fixture
def store(tmp_path, monkeypatch):
    d = tmp_path / "defaults.xml"
    u = tmp_path / "userconfig_v3.xml"
    d.write_text(DEFAULTS)
    u.write_text(USERCONFIG)
    xmlutils.update_vars("joystick", str(u), str(d))
    monkeypatch.setattr(G, "userconfig_path", str(u), raising=False)
    monkeypatch.setattr(G, "defaults_path", str(d), raising=False)
    sm = MagicMock()
    sm.active_profile = "Built-In"
    monkeypatch.setattr(G, "settings_mgr", sm, raising=False)
    system_settings = MagicMock()
    system_settings.get = lambda key, default=False: default
    monkeypatch.setattr(G, "system_settings", system_settings, raising=False)
    xmlutils.update_roots()
    yield
    xmlutils.device = ""
    xmlutils.userconfig_path = ""
    xmlutils.defaults_path = ""


def _by_name(entries):
    return {e['name']: e for e in entries}


def test_a_value_one_profile_stores_differs_from_the_other_profiles_inherited_value(store):
    e = _by_name(xmlutils.compare_profiles(SIM, PATTERN, CLS, "Smooth", "Firm", "joystick"))['aileron_expo']
    assert (e['a'], e['own_a']) == ("0.6", True)
    assert (e['b'], e['own_b']) == ("0.3", False)
    assert e['differs']


def test_equal_values_in_different_units_do_not_differ(store):
    e = _by_name(xmlutils.compare_profiles(SIM, PATTERN, CLS, "Smooth", "Firm", "joystick"))['vs0']
    assert not e['differs']


def test_the_builtin_stores_nothing_and_carries_the_model_defaults(store):
    e = _by_name(xmlutils.compare_profiles(SIM, PATTERN, CLS, "Built-In", "Smooth", "joystick"))['max_aileron_coeff']
    assert (e['a'], e['own_a']) == ("0.8", False)
    assert (e['b'], e['own_b']) == ("0.8", True)
    assert not e['differs']


def test_the_comparison_is_per_device(store):
    joystick = _by_name(xmlutils.compare_profiles(SIM, PATTERN, CLS, "Smooth", "Firm", "joystick"))
    pedals = _by_name(xmlutils.compare_profiles(SIM, PATTERN, CLS, "Smooth", "Firm", "pedals"))
    assert 'pedal_spring_enabled' not in joystick
    assert pedals['pedal_spring_enabled']['differs']


def test_section_headings_are_left_out(store):
    entries = _by_name(xmlutils.compare_profiles(SIM, PATTERN, CLS, "Smooth", "Firm", "joystick"))
    assert 'basic_group' not in entries
