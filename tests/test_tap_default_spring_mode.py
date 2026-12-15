"""With the DirectInput Tap capturing a sim, the Tap's spring mode is the
default there.

Game Managed (spring mode NONE) renders none of the game's forces once the
Tap captures them, so the shipped Game Managed default is replaced.  A
user's own choice still wins.
"""
import pytest

import telemffb.globals as G
import telemffb.xmlutils as xmlutils
from telemffb.SettingsManager import SettingsManager
from telemffb.xml.read import ConfigResolver
from telemffb.xml.store import XmlStore

pytestmark = pytest.mark.unit

DEFAULTS = """<?xml version="1.0" encoding="UTF-8"?>
<TelemFFB>
  <defaults>
    <datatype>enumlist</datatype>
    <grouping>Spring Mode</grouping>
    <order>700.0</order>
    <name>spring_mode</name>
    <displayname>Joystick Spring Mode</displayname>
    <value>{sim_value}</value>
    <DCS>true</DCS>
    <joystick>true</joystick>
    <validvalues>DCS_IL2_JOYSTICK_SPRING_MODE</validvalues>
  </defaults>
  <models>
    <name>type</name>
    <model>F-16.*</model>
    <value>JetAircraft</value>
    <sim>DCS</sim>
    <device>joystick</device>
  </models>{class_rows}
</TelemFFB>
"""

CLASS_DEFAULT = """
  <classdefaults_DCS>
    <name>spring_mode</name>
    <type>JetAircraft</type>
    <value>{value}</value>
    <sim>DCS</sim>
    <device>joystick</device>
  </classdefaults_DCS>"""

USER_EMPTY = '<?xml version="1.0"?><TelemFFB></TelemFFB>'

USER_CHOSE_GAME_MANAGED = """<?xml version="1.0"?>
<TelemFFB>
  <classSettings>
    <name>spring_mode</name>
    <value>NONE</value>
    <type>JetAircraft</type>
    <sim>DCS</sim>
    <device>joystick</device>
  </classSettings>
</TelemFFB>
"""


def write_config(tmp_path, shipped='NONE', layer='class', user=USER_EMPTY):
    """Write defaults shipping ``shipped`` in the sim or class layer, and a
    userconfig; return their paths."""
    if layer == 'sim':
        text = DEFAULTS.format(sim_value=shipped, class_rows='')
    else:
        text = DEFAULTS.format(sim_value='STATIC',
                               class_rows=CLASS_DEFAULT.format(value=shipped))
    defaults = tmp_path / 'defaults.xml'
    userconfig = tmp_path / 'userconfig.xml'
    defaults.write_text(text)
    userconfig.write_text(user)
    return str(defaults), str(userconfig)


def spring_mode_row(rows):
    return next(row for row in rows if row['name'] == 'spring_mode')


def tap_policy(sim, name, value):
    if sim == 'DCS' and name == 'spring_mode' and value == 'NONE':
        return 'DINPUT_TAP'
    return None


def spring_mode(tmp_path, shipped_default=None, **config):
    defaults, userconfig = write_config(tmp_path, **config)
    store = XmlStore('joystick', userconfig, defaults)
    store.update_roots()
    resolver = ConfigResolver(store, shipped_default=shipped_default)
    _, _, rows = resolver.resolve('DCS', 'F-16C_50')
    return spring_mode_row(rows)


class TestTheResolver:
    def test_the_shipped_value_stands_without_a_policy(self, tmp_path):
        assert spring_mode(tmp_path)['value'] == 'NONE'

    @pytest.mark.parametrize('layer', ['sim', 'class'])
    def test_the_policy_replaces_the_shipped_value(self, tmp_path, layer):
        assert spring_mode(tmp_path, tap_policy, layer=layer)['value'] == 'DINPUT_TAP'

    def test_a_users_choice_wins(self, tmp_path):
        row = spring_mode(tmp_path, tap_policy, user=USER_CHOSE_GAME_MANAGED)
        assert row['value'] == 'NONE'

    def test_a_users_choice_is_compared_with_the_replaced_value(self, tmp_path):
        """The form drops a choice equal to the value beneath it: picking
        Game Managed must not be taken for picking the default."""
        row = spring_mode(tmp_path, tap_policy, user=USER_CHOSE_GAME_MANAGED)
        assert row['prior_value'] == 'DINPUT_TAP'

    def test_another_shipped_mode_is_kept(self, tmp_path):
        assert spring_mode(tmp_path, tap_policy, shipped='ADVANCED')['value'] == 'ADVANCED'


class Settings(dict):
    def get(self, name, default=None, instance=None):
        return dict.get(self, name, default)


@pytest.fixture
def tap_in(monkeypatch):
    def set_up(**toggles):
        monkeypatch.setattr(G, 'settings_mgr', SettingsManager(), raising=False)
        monkeypatch.setattr(G, 'system_settings', Settings(**toggles), raising=False)
    return set_up


class TestTheApplicationPolicy:
    def test_game_managed_becomes_the_tap_mode_where_the_tap_captures(self, tap_in):
        tap_in(enableTapDCS=True)
        assert xmlutils._shipped_default('DCS', 'spring_mode', 'NONE') == 'DINPUT_TAP'

    def test_only_in_the_sim_the_tap_captures(self, tap_in):
        tap_in(enableTapDCS=True)
        assert xmlutils._shipped_default('BMS', 'spring_mode', 'NONE') is None
        assert xmlutils._shipped_default('MSFS', 'spring_mode', 'NONE') is None

    def test_nothing_changes_without_the_tap(self, tap_in):
        tap_in()
        assert xmlutils._shipped_default('DCS', 'spring_mode', 'NONE') is None

    @pytest.mark.parametrize('name, value', [('spring_mode', 'STATIC'),
                                             ('spring_mode', 'ADVANCED'),
                                             ('damper_force', 'NONE')])
    def test_only_game_managed_is_replaced(self, tap_in, name, value):
        tap_in(enableTapDCS=True)
        assert xmlutils._shipped_default('DCS', name, value) is None

    def test_nothing_changes_before_the_settings_manager_exists(self, monkeypatch):
        monkeypatch.setattr(G, 'settings_mgr', None, raising=False)
        assert xmlutils._shipped_default('DCS', 'spring_mode', 'NONE') is None

    def test_a_failing_tap_check_keeps_the_shipped_value(self, monkeypatch):
        class Broken:
            def tap_captures_in(self, sim):
                raise OSError("unreadable")
        monkeypatch.setattr(G, 'settings_mgr', Broken(), raising=False)
        assert xmlutils._shipped_default('DCS', 'spring_mode', 'NONE') is None


class TestTheApplication:
    @pytest.fixture
    def config(self, tmp_path, monkeypatch):
        for name in ('_mgr', 'device', 'userconfig_path', 'defaults_path'):
            monkeypatch.setattr(xmlutils, name, getattr(xmlutils, name))
        monkeypatch.setattr(xmlutils, '_mgr', None)
        defaults, userconfig = write_config(tmp_path)
        xmlutils.update_vars('joystick', userconfig, defaults)
        xmlutils.update_roots()

    def test_an_aircraft_resolves_to_the_tap_mode_where_the_tap_captures(self, tap_in, config):
        tap_in(enableTapDCS=True)
        _, _, rows = xmlutils.read_single_model('DCS', 'F-16C_50')
        assert spring_mode_row(rows)['value'] == 'DINPUT_TAP'

    def test_an_aircraft_keeps_game_managed_without_the_tap(self, tap_in, config):
        tap_in()
        _, _, rows = xmlutils.read_single_model('DCS', 'F-16C_50')
        assert spring_mode_row(rows)['value'] == 'NONE'
