# Written using Claude Code (https://claude.com/claude-code), see README.md.

import unittest

from onewire2mqtt.data_types import DataConverter, guess_data_type
from onewire2mqtt.families import normalize_ow_id, topic_from_property, default_references


class TestDataTypes(unittest.TestCase):

    def test_float(self):
        conv = DataConverter('float')
        self.assertEqual(conv.ow2py('     21.5625'), 21.5625)
        self.assertEqual(conv.ow2py(b'  -3.5'), -3.5)
        self.assertEqual(conv.mqtt2ow('21.5'), b'21.5')
        self.assertEqual(conv.mqtt2ow('20', scaling=2.0, offset=0.0), b'10')
        with self.assertRaises(ValueError):
            conv.ow2py('')

    def test_int(self):
        conv = DataConverter('int')
        self.assertEqual(conv.ow2py('       12345'), 12345)
        self.assertEqual(conv.mqtt2ow('0x10'), b'16')
        self.assertEqual(conv.mqtt2ow('7', offset=2), b'5')

    def test_bool(self):
        conv = DataConverter('bool')
        self.assertIs(conv.ow2py('1'), True)
        self.assertIs(conv.ow2py(' 0'), False)
        self.assertIs(conv.ow2py(True), True)
        for on in ('ON', 'on', 'true', '1', 'yes'):
            self.assertEqual(conv.mqtt2ow(on), b'1')
        for off in ('OFF', 'false', '0', 'no'):
            self.assertEqual(conv.mqtt2ow(off), b'0')
        with self.assertRaises(ValueError):
            conv.mqtt2ow('maybe')

    def test_string(self):
        conv = DataConverter('string')
        self.assertEqual(conv.ow2py('  DS18B20  '), 'DS18B20')
        self.assertEqual(conv.mqtt2ow('abc'), b'abc')

    def test_unknown_type(self):
        with self.assertRaises(ValueError):
            DataConverter('float32LE')

    def test_guess(self):
        self.assertEqual(guess_data_type('temperature'), 'float')
        self.assertEqual(guess_data_type('HIH4000/humidity'), 'float')
        self.assertEqual(guess_data_type('counter.A'), 'int')
        self.assertEqual(guess_data_type('PIO.A'), 'bool')
        self.assertEqual(guess_data_type('sensed.7'), 'bool')
        self.assertEqual(guess_data_type('@present'), 'bool')
        self.assertEqual(guess_data_type('type'), 'string')


class TestFamilies(unittest.TestCase):

    def test_normalize_ow_id(self):
        self.assertEqual(normalize_ow_id('28.FF1234567890'), '28.FF1234567890')
        self.assertEqual(normalize_ow_id('28-ff1234567890'), '28.FF1234567890')
        self.assertEqual(normalize_ow_id('28ff1234567890'), '28.FF1234567890')
        self.assertEqual(normalize_ow_id('28.FF1234567890.C6'), '28.FF1234567890')
        with self.assertRaises(ValueError):
            normalize_ow_id('28.FF12')

    def test_topic_from_property(self):
        self.assertEqual(topic_from_property('PIO.A'), 'pio-a')
        self.assertEqual(topic_from_property('HIH4000/humidity'), 'hih4000-humidity')
        self.assertEqual(topic_from_property('@present'), 'present')

    def test_default_references(self):
        refs = default_references('28', 'C')
        self.assertEqual(refs[0]['property'], 'temperature')
        self.assertEqual(refs[0]['unit_of_measurement'], '°C')
        self.assertEqual(refs[0]['invalid-values'], [85.0])
        self.assertEqual(default_references('28', 'F')[0]['unit_of_measurement'], '°F')
        self.assertEqual(len(default_references('29')), 16)
        self.assertEqual(default_references('EE'), [])
        # every call returns fresh dicts
        default_references('28')[0]['topic'] = 'x'
        self.assertEqual(default_references('28')[0]['topic'], 'temperature')
