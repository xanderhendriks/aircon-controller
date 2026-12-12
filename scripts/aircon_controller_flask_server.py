#!/usr/bin/env python

import csv
import json
import lgpio
import logging
import os
import time
import threading
from flask import Flask, render_template
import paho.mqtt.subscribe as subscribe
import paho.mqtt.client as mqttClient

logger = logging.getLogger('aircon_flask_server')
logger.setLevel(logging.DEBUG)
# create file handler which logs even debug messages
file_handle = logging.FileHandler('/home/pi/aircon-controller/aircon_comms.log')
file_handle.setLevel(logging.DEBUG)
# create formatter and add it to the handlers
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
file_handle.setFormatter(formatter)

# add the handlers to the logger
logger.addHandler(file_handle)

# Frames that do not fit the status frame format go to a separate log for analysis
frame_logger = logging.getLogger('aircon_unknown_frames')
frame_logger.setLevel(logging.DEBUG)
frame_handle = logging.FileHandler('/home/pi/aircon-controller/aircon_unknown_frames.log')
frame_handle.setFormatter(logging.Formatter('%(asctime)s - %(message)s'))
frame_logger.addHandler(frame_handle)
frame_logger.propagate = False

# Every 30 s the zone sensor temperatures are written here with the aircon status, to work out
# the controller's temperature hysteresis
TEMPERATURE_LOG = '/home/pi/aircon-controller/aircon_temperatures.csv'


app = Flask(__name__)
GPIO_CHIP = 0
GPIO_COMMS_IN = 14
GPIO_ON_OFF_OUT = 15

gpio_handle = lgpio.gpiochip_open(GPIO_CHIP)
comms_callback = None
mqtt_client = mqttClient.Client(mqttClient.CallbackAPIVersion.VERSION2, "Python")
mqtt_client.connect('192.168.0.253', 1883)

# The wall controller (Actron AM24-1) sends a frame about every 250 ms. Each bit is a pulse of about
# 35 us, and the bit value is encoded in the time from one pulse start to the next (microseconds):
# about 475 us is a 1, about 1440 us is a 0 and anything over INTER_WORD_TIME separates frames.
# The pulses are so short that the edge events often report the wrong level (both edges of a pulse
# come through as falling), so the decoder ignores the level and uses only the edge timestamps:
# edges less than MIN_BIT_TIME after a pulse start belong to that same pulse.
INTER_WORD_TIME = 7000
MIN_BIT_TIME = 200
ONE_ZERO_BOUNDARY = 900

# A status frame is 41 bits, most significant bit first, so bit 40 arrives first and bit 0 last.
# Bit 40 is not data: it is a long gap of about 2900 us at the start of the frame, which decodes
# as 0. The controller leaves that gap out of some frames (in AUTO, and while the TIMER light is
# on), making them 40 bits with the other bits unchanged. Frames of other lengths are ignored.
STATUS_FRAME_LENGTHS = (40, 41)

# Status frame bits for the controller's indicator lights
ZONE_BITS = {1: 18, 2: 25, 3: 27}
HEAT_BIT = 24
FAN_SPEED_BITS = {'low': 28, 'mid': 29, 'high': 30}
FAN_CONTINUOUS_BIT = 31
TIMER_BIT = 32
RUN_BIT = 36
AUTO_BIT = 38
COOL_BIT = 39
# Bits never seen set so far: probably lights such as FILTER or a fault, and bit 26 zone 4 (not
# enabled here). They are part of the status, so any change to them is logged.
UNKNOWN_BITS = (26, 33, 34, 35, 37)

# The RUN light flashes, changing every 250 to 750 ms, while the compressor restart delay runs.
# It counts as flashing while its last two changes were less than this many seconds apart.
RUN_FLASH_TIME = 2.0

# Bits 0 to 23 drive the three display digits, left to right in bits 0-7, 8-15 and 16-23
# (bit 18 is zone 1, not a segment). Each digit has its own segment wiring. The middle
# digit's wiring is fully known; for the outer two only the patterns seen so far are.
DIGIT1_PATTERNS = {0x00: ' ', 0x30: '1', 0x9D: '2', 0xB5: '3'}
DIGIT2_SEGMENT_BITS = {'a': 0, 'd': 1, 'c': 2, 'e': 4, 'g': 5, 'f': 6, 'b': 7}
DIGIT2_DECIMAL_POINT_BIT = 3
DIGIT3_PATTERNS = {0x00: ' ', 0xE9: '5', 0xDB: '0'}
DIGIT3_MASK = 0xFB
DECIMAL_POINT_BIT = 8 + DIGIT2_DECIMAL_POINT_BIT

# While the TIMER button is being used the display shows the timer setting in hours (0.5 to 24)
# instead of the set temperature, with the decimal point and the TIMER bit flashing together.
# A temperature always has its decimal point lit, so a frame without it (or with a blank first
# digit) is the timer display. For TIMER_DISPLAY_HOLD seconds after one, the display bits and the
# TIMER bit are read as the timer setting; the rest of the frame still updates the status.
TIMER_DISPLAY_HOLD = 1.5
TIMER_DISPLAY_BITS = (0xFFFFFF & ~(1 << ZONE_BITS[1])) | (1 << TIMER_BIT)
SEVEN_SEGMENT_DIGITS = {'': ' ', 'abcdef': '0', 'bc': '1', 'abdeg': '2', 'abcdg': '3', 'bcfg': '4', 'acdfg': '5',
                        'acdefg': '6', 'cdefg': '6', 'abc': '7', 'abcf': '7', 'abcdefg': '8', 'abcdfg': '9', 'abcfg': '9'}

DELTA_TEMPERATURE = 0.75

# The on/off output wiring to the aircon is currently disconnected, so never drive it.
ON_OFF_CONTROL_ENABLED = False

# Zigbee sensors, read from zigbee2mqtt/<location>/<sensor>. hallway/aircon-controller sits right next to
# the wall controller.
SENSORS = ['outdoor_temperature', 'livingroom_temperature', 'homeoffice_temperature', 'masterbedroom_temperature',
           'hallway_aircon-controller']

last_pulse_tick = 0
frame_data = 0
frame_length = 0
frame_gaps = []
previous_frame = None
last_undecodable = [None]
last_timer_display = [None]
timer_display_time = [float('-inf')]
timer_setting = [None]
last_data = 0
last_data_time = None
run_changes = [float('-inf'), float('-inf')]
aircon_status = {}

sensor_payloads = {}
control_active = False
temperature_set = 20


@app.route("/")
def index():
    update_sensor_status()
    return render_template("index.html", temperatures=sensor_payloads)


@app.route("/control/toggle")
def control_toggle():
    global control_active

    toggle_on_off()
    return 'OK'


@app.route("/control/status")
def control_status():
    status = {}
    temperatures = {}

    status['raw'] = '0b' + format(last_data, '041b')
    status['frame_age'] = None if last_data_time is None else round(time.monotonic() - last_data_time, 1)
    status['aircon_active'] = is_aircon_active()
    status['aircon_mode'] = {'heat': 'heating', 'cool': 'cooling'}.get(aircon_status.get('mode'), 'off')
    for key in ('auto', 'fan', 'fan_continuous', 'run', 'timer', 'display', 'set_temperature', 'unknown_bits'):
        status[key] = aircon_status.get(key)
    status['timer_setting'] = timer_setting[0]
    status['control_active'] = control_active
    status['zone1'] = is_zone_active(1)
    status['zone2'] = is_zone_active(2)
    status['zone3'] = is_zone_active(3)
    temperatures['set'] = temperature_set
    update_sensor_status()
    for sensor in SENSORS:
        temperatures[sensor] = sensor_payloads[sensor]['temperature']

    status['temperatures'] = temperatures

    return json.dumps(status)


@app.route("/control/temperature/set/<value>")
def control_temperature_set(value):
    global temperature_set

    temperature_set = int(value)
    return '%d' % temperature_set


@app.route("/control/temperature/get")
def control_temperature_get():
    return '%d' % temperature_set


@app.route("/log")
def log():
    file = open('/home/pi/aircon-controller/aircon-controller.log')
    logs = file.read()

    return logs


@app.route("/sense/<location>/<sensor>")
def sense_sensor(location, sensor):
    update_sensor_status()
    return json.dumps(sensor_payloads['%s_%s' % (location, sensor)])


def is_zone_active(zone):
    return bool(last_data >> ZONE_BITS[zone] & 1)


def is_aircon_active():
    # A flashing RUN light means the unit is on, waiting for the compressor restart delay
    return aircon_status.get('run', 'off') != 'off'


def active_sensor_temperature():
    zones = {1: 'masterbedroom_temperature', 2: 'homeoffice_temperature', 3: 'livingroom_temperature'}

    for zone in zones:
        if is_zone_active(zone):
            return sensor_payloads[zones[zone]]['temperature']


def decode_display(data):
    digit2 = data >> 8 & 0xFF
    segments = ''.join(sorted(segment for segment, bit in DIGIT2_SEGMENT_BITS.items() if digit2 >> bit & 1))

    display = DIGIT1_PATTERNS.get(data & 0xFF, '?')
    display += SEVEN_SEGMENT_DIGITS.get(segments, '?')
    display += '.' if digit2 >> DIGIT2_DECIMAL_POINT_BIT & 1 else ''
    display += DIGIT3_PATTERNS.get(data >> 16 & DIGIT3_MASK, '?')

    return display


def decode_status(data, run_flashing):
    display = decode_display(data)
    try:
        set_temperature = float(display)
    except ValueError:
        set_temperature = None

    if data >> HEAT_BIT & 1:
        mode = 'heat'
    elif data >> COOL_BIT & 1:
        mode = 'cool'
    else:
        mode = 'none'

    if run_flashing:
        run = 'flashing'
    else:
        run = 'on' if data >> RUN_BIT & 1 else 'off'

    fan = [speed for speed, bit in FAN_SPEED_BITS.items() if data >> bit & 1]

    return {'display': display,
            'set_temperature': set_temperature,
            'mode': mode,
            'auto': bool(data >> AUTO_BIT & 1),
            'fan': fan[0] if len(fan) == 1 else 'off' if not fan else '+'.join(fan),
            'fan_continuous': bool(data >> FAN_CONTINUOUS_BIT & 1),
            'run': run,
            'timer': bool(data >> TIMER_BIT & 1),
            'unknown_bits': [bit for bit in UNKNOWN_BITS if data >> bit & 1],
            'zones': [zone for zone, bit in ZONE_BITS.items() if data >> bit & 1]}


def format_status(data, status):
    text = 'Raw data: 0x%010X, Display: %s, Mode: %s%s, Fan: %s%s, Run: %s, Timer: %s, Zones: %s' % (
        data, status['display'], status['mode'], ' (auto)' if status['auto'] else '', status['fan'],
        ' (continuous)' if status['fan_continuous'] else '', status['run'], 'on' if status['timer'] else 'off',
        ','.join(str(zone) for zone in status['zones']) or 'none')
    if status['unknown_bits']:
        text += ', Unknown bits set: %s' % ','.join(str(bit) for bit in status['unknown_bits'])
    return text


def log_unknown_frame(kind, data, length, gaps):
    bits = format(data, '0%db' % length) if length else ''
    gap_list = ' '.join(str(gap) for gap in gaps)
    frame_logger.info('%s frame: %d bits, 0x%X, %s, gaps (us): %s' % (kind, length, data, bits, gap_list))


def is_timer_display(data):
    return data & 0xFF == 0 or not data >> DECIMAL_POINT_BIT & 1


def timer_display_received(data):
    # The decimal point flashes, so read every frame as if it were lit. Accept the value once two
    # frames in a row show it and at least one of them is unlit, so that the set temperature shown
    # just after the timer display (always lit) is not taken for a timer setting.
    display = decode_display(data | 1 << DECIMAL_POINT_BIT).strip()
    lit = bool(data >> DECIMAL_POINT_BIT & 1)
    previous = last_timer_display[0]
    if previous is not None and previous[0] == display and not (lit and previous[1]):
        try:
            hours = float(display)
        except ValueError:
            hours = None
        if hours is not None and hours != timer_setting[0]:
            timer_setting[0] = hours
            logger.info('Timer setting: %s hours' % display)
    last_timer_display[0] = (display, lit)


def frame_received(data, length, gaps, frame_time):
    """Handle a complete frame; gaps are its raw gaps between pulses (us), frame_time is in
    seconds, from the GPIO edge timestamps."""
    global previous_frame
    global last_data
    global last_data_time
    global aircon_status

    if length not in STATUS_FRAME_LENGTHS:
        log_unknown_frame('Odd-length', data, length, gaps)
        return

    # Some other messages are status length and even repeat, but their display bits do not
    # decode. Display patterns not seen yet end up here too, so they can be added.
    decodable = '?' not in decode_display(data | 1 << DECIMAL_POINT_BIT)
    if not decodable and data != last_undecodable[0]:
        log_unknown_frame('Undecodable', data, length, gaps)
        last_undecodable[0] = data

    raw_data = data
    if is_timer_display(data):
        timer_display_time[0] = frame_time
    if frame_time - timer_display_time[0] < TIMER_DISPLAY_HOLD:
        # The display is showing the timer setting: keep the last display and TIMER state
        if decodable:
            timer_display_received(data)
        data = (data & ~TIMER_DISPLAY_BITS) | (last_data & TIMER_DISPLAY_BITS)
    elif not decodable:
        return

    # Accept a frame once the next one repeats it, which drops glitches and one-off messages.
    # The RUN bit is left out of the comparison because it changes every frame while it flashes.
    repeated = previous_frame is not None and not (previous_frame[0] ^ data) & ~(1 << RUN_BIT)
    if not repeated and previous_frame is not None and not previous_frame[3]:
        # The previous frame matched neither the frame before it nor this one
        log_unknown_frame('One-off', previous_frame[4], *previous_frame[1:3])
    previous_frame = (data, length, gaps, repeated, raw_data)
    if not repeated:
        return

    if last_data_time is not None and (last_data ^ data) >> RUN_BIT & 1:
        run_changes[0] = run_changes[1]
        run_changes[1] = frame_time
    last_data = data
    last_data_time = time.monotonic()

    status = decode_status(data, frame_time - run_changes[0] < RUN_FLASH_TIME)
    if status != aircon_status:
        logger.info(format_status(data, status))
        aircon_status = status


def cbf(chip, gpio, level, timestamp):
    global last_pulse_tick
    global frame_data
    global frame_length
    global frame_gaps

    # lgpio timestamps are in nanoseconds; the protocol timings are in microseconds
    tick = timestamp // 1000
    timing = tick - last_pulse_tick

    if last_pulse_tick != 0 and timing < MIN_BIT_TIME:
        # Another edge of the pulse that started at last_pulse_tick
        return

    if last_pulse_tick == 0 or timing > INTER_WORD_TIME:
        if last_pulse_tick != 0:
            frame_received(frame_data, frame_length, frame_gaps, tick / 1e6)
        frame_data = 0
        frame_length = 0
        frame_gaps = []
    else:
        frame_gaps.append(timing)
        frame_data = (frame_data << 1) + (1 if timing < ONE_ZERO_BOUNDARY else 0)
        frame_length += 1

    last_pulse_tick = tick


def toggle_on_off():
    if not ON_OFF_CONTROL_ENABLED:
        logger.info('On/off toggle requested but on/off control is disabled\n')
        return

    lgpio.gpio_write(gpio_handle, GPIO_ON_OFF_OUT, 1)
    time.sleep(0.5)
    lgpio.gpio_write(gpio_handle, GPIO_ON_OFF_OUT, 0)


def update_sensor_status():
    global sensor_payloads

    for sensor in SENSORS:
        message = subscribe.simple('zigbee2mqtt/%s' % sensor.replace('_', '/'), hostname='192.168.0.253')
        sensor_payloads[sensor] = json.loads(message.payload)


def update_control():
    aircon_active = is_aircon_active()
    aircon_heating = False  # aircon_status.get('mode') == 'heat'
    mqtt_client.publish('zigbee2mqtt/aircon/current_temperature/get', active_sensor_temperature(), 0, True)

    if not ON_OFF_CONTROL_ENABLED:
        return

    if control_active:
        if aircon_heating:
            if aircon_active:
                if int(active_sensor_temperature()) > (temperature_set + DELTA_TEMPERATURE):
                    toggle_on_off()
            else:
                if int(active_sensor_temperature()) < (temperature_set - DELTA_TEMPERATURE):
                    toggle_on_off()
        else:
            if aircon_active:
                if int(active_sensor_temperature()) < (temperature_set - DELTA_TEMPERATURE):
                    toggle_on_off()
            else:
                if int(active_sensor_temperature()) > (temperature_set + DELTA_TEMPERATURE):
                    toggle_on_off()

    else:
        if aircon_active:
            toggle_on_off()


def log_temperatures():
    if not aircon_status:
        # No status frame decoded yet, just after starting up
        return

    header = ['time', 'mode', 'auto', 'run', 'fan', 'zones', 'set_temperature', 'timer'] + SENSORS
    if os.path.exists(TEMPERATURE_LOG):
        with open(TEMPERATURE_LOG, newline='') as file:
            old_header = next(csv.reader(file), None)
        if old_header != header:
            # The columns changed (a sensor was added): keep the old file and start a new one
            os.rename(TEMPERATURE_LOG, TEMPERATURE_LOG.replace('.csv', time.strftime('-%Y%m%d-%H%M%S.csv')))

    new_file = not os.path.exists(TEMPERATURE_LOG)
    with open(TEMPERATURE_LOG, 'a', newline='') as file:
        writer = csv.writer(file)
        if new_file:
            writer.writerow(header)
        writer.writerow([time.strftime('%Y-%m-%d %H:%M:%S'), aircon_status.get('mode'), aircon_status.get('auto'),
                         aircon_status.get('run'), aircon_status.get('fan'),
                         ' '.join(str(zone) for zone in aircon_status.get('zones', [])),
                         aircon_status.get('set_temperature'), aircon_status.get('timer')] +
                        [sensor_payloads[sensor].get('temperature') for sensor in SENSORS])


def timer_30sec_callback():
    # Schedule the next run first, so that a failure (such as the MQTT broker not answering)
    # does not stop the updates for good
    threading.Timer(30, timer_30sec_callback).start()

    try:
        update_sensor_status()
        log_temperatures()
        update_control()
    except Exception as exception:
        logger.warning('Sensor update failed: %r' % exception)


def main():
    global comms_callback

    # Setup the on/off output
    lgpio.gpio_claim_output(gpio_handle, GPIO_ON_OFF_OUT, 0)

    # Setup aircon controller protocol parser
    lgpio.gpio_claim_alert(gpio_handle, GPIO_COMMS_IN, lgpio.BOTH_EDGES, lgpio.SET_PULL_UP)
    comms_callback = lgpio.callback(gpio_handle, GPIO_COMMS_IN, lgpio.BOTH_EDGES, cbf)

    # Start 30 sec timer
    timer_30sec_callback()

    # Setup flask server
    app.run(host='0.0.0.0')


if __name__ == "__main__":
    main()
