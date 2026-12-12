Aircon Controller
=================

Introduction
------------
Flask based air conditioner controller running on raspberry pi.

Locations
^^^^^^^^^
The documentation is stored in github pages: `https://xanderhendriks.github.io/aircon-controller <https://xanderhendriks.github.io/aircon-controller>`_ and the source files are in github: `https://github.com/xanderhendriks/aircon-controller <https://github.com/xanderhendriks/aircon-controller>`_

Installation
------------
The Aircon Controller runs on a standard RaspOS Lite image. Before inserting the SD Card in the RPi create an empty file with the name ssh in the boot drive to enable ssh.

Once started up connect to the device and change the hostname to **aircon-controller** by replacing **raspberrypi** in the following files:

- /etc/hosts
- /etc/hostname

Having a static IP can be convenient to find the device on the LAN and this can be done by updating the **/etc/dhcpcd.conf**. The **Example static IP configuration** section in the file shows how.

clone the repo in the **/home/pi** directory and execute the following commands:

1. Install lgpio (already present on recent Raspberry Pi OS images): ``sudo apt-get install python3-lgpio``. The **pi** user needs to be in the **gpio** group.
2. Install the required Python packages: ``sudo apt-get install python3-flask python3-paho-mqtt``
3. Create a symbolic link for the service: ``sudo ln -s /home/pi/aircon-controller/linux/etc/systemd/system/aircon-controller.service /etc/systemd/system/aircon-controller.service``

Configuration
-------------
The device listens to the MQTT broker as specified in the AirconControllerMqtt class with the following parameters:

- MQTT_SERVER: set to 192.168.0.253
- MQTT_PORT: set to 1883

Usage
-----
Start the service with the following command:

``sudo systemctl start aircon-controller``

Now the device can be access at the following url: `aircon-controller:5000 <http://aircon-controller:5000>`_

Controller data bus
-------------------
The service decodes the data bus of the Actron AM24-1 wall controller, read on GPIO 14 through the opto-coupler interface board.

The controller sends a status frame about every 250 ms. Each bit is a pulse of about 35 µs, and its value is the time from one pulse start to the next: about 475 µs is a 1 and about 1440 µs is a 0. A pause of more than 7 ms separates frames.

Frames are sent most significant bit first, so bit 40 arrives first and bit 0 last. Bit 40 is a long gap of about 2900 µs at the start of the frame, which reads as 0. The controller leaves that gap out in AUTO and while the TIMER light is on, which makes those frames 40 bits long; the other bits are the same.

Status bits
^^^^^^^^^^^

=======  =====================================================================================================
Bit      Meaning
=======  =====================================================================================================
40       Start gap, not data (missing from 40-bit frames)
39       COOL (also set in AUTO when cooling)
38       AUTO (set together with COOL or HEAT)
37       Unknown, never seen set
36       RUN: steady while the compressor and fan run, flashing during start-up and the compressor restart delay
35-33    Unknown, never seen set
32       TIMER light (flashes while the timer is being set)
31       Fan CONT (continuous)
30       Fan HIGH
29       Fan MID
28       Fan LOW
27       Zone 3
26       Unknown, never seen set; probably zone 4, which is not enabled on this controller
25       Zone 2
24       HEAT
23-16    Third display digit (tenths), apart from bit 18
18       Zone 1
15-8     Second display digit (units) and the decimal point
7-0      First display digit (tens)
=======  =====================================================================================================

The unit is off when COOL and HEAT are both clear. The fan bits are clear while the compressor is idle.

Display digits
^^^^^^^^^^^^^^
The display normally shows the set temperature, in steps of 0.5 up to a maximum of 30.0. While the TIMER button is being used it shows the timer setting in hours (0.5 to 24) instead, with the decimal point and the TIMER bit flashing together. A temperature always has its decimal point lit, which is how the service tells the two apart.

Each digit has its own segment wiring. The second digit is fully known:

====  =======  ====  =======
Bit   Segment  Bit   Segment
====  =======  ====  =======
8     a        12    e
9     d        13    g
10    c        14    f
11    point    15    b
====  =======  ====  =======

The display draws 6 without segment a and 9 without segment d.

For the first and third digits only the patterns seen so far are known:

=====  ============  ================================================================================
Digit  Bits          Patterns
=====  ============  ================================================================================
First  7-0           0x00 blank, 0x30 '1', 0x9D '2', 0xB5 '3'. Segment b is bit 4, c bit 5 and e bit 3;
                     a, d and g are bits 0, 2 and 7 in an unknown order; bits 1 and 6 have not been seen
Third  23-16         Masked with 0xFB to leave out zone 1: 0xDB '0', 0xE9 '5'. Segment g is bit 21
=====  ============  ================================================================================

Example
^^^^^^^
``0x9010ED6F9D`` decodes as COOL (bit 39), RUN (bit 36), fan LOW (bit 28), zone 1 (bit 18) and a display of 25.5: 0x9D is '2', 0x6F is '5' with the decimal point and 0xED masked with 0xFB is 0xE9, '5'.

Frames of other lengths, frames whose display does not decode and frames that are not repeated are written to **aircon_unknown_frames.log** with their raw timings, for further analysis.
