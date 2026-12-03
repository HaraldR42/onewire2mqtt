# Written using Claude Code (https://claude.com/claude-code), see README.md.

import logging
import socket

__version__ = "0.1.0"
__myname__ = "onewire2mqtt"
__myname_short__ = "ow2m"
__min_version__ = (3, 11)

logging.basicConfig(format='%(asctime)s %(levelname)-8s %(message)s')
logger = logging.getLogger('main-logger')


###################################################################################################################
#
# Following dicts serve three purposes:
#   - Definition of yaml configuration options
#   - Provide default value for each option
#   - Store the actual values of options after parsing the config files
#
# For additional Home Assistant specific options see home_assistant.py
#

# Configuration options for daemon section with default values
DAEMON_OPTS_DEFAULTS = {
    'config':                   None,

    # owserver connection options
    'ow-host':                  'localhost',        # Host where owserver is running
    'ow-port':                  4304,               # TCP port of owserver
    'ow-timeout':               5.0,                # Timeout in seconds for a single owserver request
    'ow-persistent':            True,               # Ask owserver for persistent connections (fewer TCP handshakes)
    'ow-uncached':              False,              # Read all values via /uncached (bypass owserver's cache)
    'ow-check-rate':            10.0,               # Seconds between owserver liveness checks
    'temperature-scale':        'C',                # Temperature scale requested from owserver: C, F, K or R

    # MQTT broker options: All options for connecting to an MQTT broker
    'mqtt-host':                'localhost',        # MQTT server address
    'mqtt-port':                None,               # Defaults to 8883 for TLS or 1883 for non-TLS
    'mqtt-clientid':            f'ow2mqtt-{socket.gethostname().split(".")[0]}',
    'mqtt-user':                None,               # Username for authentication (optional)
    'mqtt-pass':                None,               # Password for authentication (optional)
    'mqtt-use-tls':             False,              # Use TLS
    'mqtt-insecure':            False,              # Use TLS without verifying the broker certificate
    'mqtt-cacerts':             None,               # Path to CA certificate bundle
    'mqtt-tls-version':         None,               # Minimum TLS version: tlsv1.2 or tlsv1.3

    # MQTT publish options: All options influencing the MQTT related behaviour
    'mqtt-topic':               'onewire/',         # Topic prefix to be used for subscribing/publishing
    'mqtt-value-qos':           0,                  # QoS value for publishing values
    'publish-seconds':          300,                # Publish values after n seconds (0=always), even if they did not change
    'retain-values':            False,              # Set retain flag for published values
    'extended-topics':          False,              # Also publish detailed diagnostic topics (1wS devices: raw values etc.)

    # Polling options
    'poll-rate':                30.0,               # Default poll rate in seconds for all devices
    'simultaneous-temperature': False,              # Trigger one bus-wide temperature conversion instead of one per sensor
    'simultaneous-rate':        None,               # Poll rate for simultaneous conversion. Defaults to poll-rate
    'conversion-time':          1.0,                # Seconds to wait after triggering a simultaneous conversion
    'max-consecutive-failures': 3,                  # Mark device unavailable after n failed polls in a row
    'device-reenable-seconds':  120,                # Retry an unavailable device after n seconds

    # Bus discovery
    'auto-discover':            False,              # Automatically add devices found on the bus (using family defaults)
    'discover-rate':            300,                # Seconds between bus scans when auto-discover is on

    # Misc options
    'diagnostics-rate':         0,                  # Seconds between publishing diagnostics (0 = off)
    'add-to-homeassistant':     False,              # Add devices to Home Assistant using MQTT discovery
    'hass-discovery-prefix':    'homeassistant',    # Home Assistant MQTT discovery prefix
    'verbosity':                'info',             # Verbosity level ('debug', 'info', 'warning', 'error', 'critical')
}
daemon_opts = dict(DAEMON_OPTS_DEFAULTS)

# Configuration options for device section with default values
device_opts = {
    'name':                 None,   # Name of the device, used in MQTT topics. Defaults to the 1-wire id
    'id':                   None,   # 1-wire id, e.g. 28.FF1234567890 (required)
    'path':                 None,   # owfs path of the device. Defaults to /<id>. Needed for devices behind a DS2409 hub
    'poll-rate':            None,   # Poll rate in seconds. Defaults to daemon option poll-rate
    'use-family-defaults':  None,   # Add the default references of the device family. Default: only if no References given
    'extended-topics':      None,   # Also publish detailed diagnostic topics. Defaults to daemon option extended-topics
    'enabled':              True,   # Set to false to ignore this device (also excludes it from auto-discovery)
}

# Configuration options for reference section with default values
ref_opts = {
    'topic':                None,   # MQTT topic part. Defaults to a name derived from property
    'property':             None,   # owfs property relative to the device, e.g. temperature, PIO.A, sensed.B, counter.A
    'write-property':       None,   # owfs property for writing, if different from property
    'readable':             True,
    'writeable':            False,
    'data-type':            None,   # float, int, bool, string. Guessed from property if not given
    'scaling':              None,   # Multiply value by this factor
    'offset':               None,   # Add this value (after scaling), e.g. for sensor calibration
    'format-str':           None,   # printf-like format string for publishing
    'invalid-values':       None,   # List of values that are never published (e.g. 85 = DS18B20 power-on reset)
    'poll-rate':            None,   # Poll rate in seconds. Defaults to the device's poll rate
    'static':               False,  # Value never changes (e.g. address, type): read once, then re-published from memory
    'uncached':             None,   # Read bypassing owserver's cache. Defaults to daemon option ow-uncached
    'enabled':              True,   # Set to false to drop this reference (e.g. one of the family defaults)
    'hass_entity_type':     None,   # Home Assistant entity type: sensor, binary_sensor, switch, number, select
}


def reset_daemon_opts() -> None:
    daemon_opts.clear()
    daemon_opts.update(DAEMON_OPTS_DEFAULTS)
