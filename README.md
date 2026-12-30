# GPSD Manager

A web-based management interface for a local [gpsd](https://gpsd.io/) instance, built with FastAPI.

## Features

- **Web Interface** - Six pages (Overview, Satellites, Receiver, Fixed position, Time, gpsd), also for phones, in light and dark. It loads nothing from the internet
- **Health** - One sentence on whether everything works and what to do if not, also at `/api/health`
- **Clocks** - Compares the system clock with an NTP server and the GPS, and sets it from either
- **Service Control** - Start, stop, and restart gpsd via systemctl
- **Live GPS Data** - Real-time position, altitude, speed, heading, satellite count, SNR, and DOP values (updates every second)
- **Receiver Recognition** - Listens on the free serial ports and tells MCODE, GPS Print, u-blox and NMEA apart
- **Device Management** - Scan for available serial/USB GPS devices and configure them as sources
- **Other gpsd Servers** - Lets the local gpsd take its position from a gpsd on another computer, and reconnects it
- **Options** - Toggle gpsd flags (`-n`, `-N`, `-G`, `-b`) with support for combined flags (e.g. `-Gn`)
- **Config Persistence** - Save options and devices to `/etc/default/gpsd`
- **MCODE to NMEA Converter** - Support for proprietary GPS receivers that output MCODE format; automatically converts to NMEA for gpsd consumption
- **Terminal** - Send commands to a custom receiver and see what it answers
- **Log Viewer** - View recent gpsd logs from journald
- **Startup Checks** - Verifies gpsd is installed and checks permissions on launch

## Requirements

### Linux
- Python 3.10+
- gpsd installed (`sudo apt install gpsd gpsd-clients`)
- systemd (for service control)

### Windows
- Python 3.10+
- pyserial library (installed via requirements.txt)
- USB-to-Serial driver for your GPS device

## Installation

```bash
git clone https://github.com/Into69/gpsd_Manager.git
cd gpsd_Manager
pip install -r requirements.txt
```

## Usage

```bash
python gpsd_manager.py
```

Open the displayed URL (default: `http://0.0.0.0:8000`) in a browser.

### As a service, started at boot (Linux)

```bash
bash deploy/install.sh
```

Run it as your normal user, with the packages of `requirements.txt` installed (in `.venv`, for example). It adds a systemd service and a sudo rule that allows starting, stopping, restarting and checking gpsd, writing `/etc/default/gpsd` and setting the clock, and nothing else. Existing files that differ are kept in `/var/backups/gpsd-manager/`. The log: `journalctl -u gpsd-manager`.

### Clocks

The page *Time* shows the system clock, the time of an NTP server and the GPS time, all in UTC. The server (`pool.ntp.org`, can be changed) is asked every 15 minutes, or every 2 minutes while it does not answer.

On Linux, after `deploy/install.sh`, the system clock can be set from either, once with *Set system clock* or automatically. Automatic setting acts when the clock is off by more than 0.5 s; *NTP, or GPS without a network* suits a computer that is not always connected. GPS time is good to a few tenths of a second, and is not used while its date is uncertain. A battery clock is set as well.

If the system already keeps its clock from the network (systemd-timesyncd, chrony) or through chrony from the GPS, gpsd Manager leaves it alone. Its own setting makes chrony unnecessary for most uses.

### Setting the clock from GPS with chrony (Linux, optional)

```bash
bash deploy/clock-from-gps.sh on      # off undoes it, status shows chrony's sources
```

It installs chrony, which prefers network time and uses the GPS when there is none, to a few tenths of a second. The limit on whole weeks under *Date and time* applies to the clock too, until there is a network. On a computer with KrakenSDR it switches the service `krakensdr-clock` off, as only one program may set the clock.

## Configuration

The app reads and writes gpsd configuration from `/etc/default/gpsd`. Writing to this file requires appropriate permissions (root or passwordless sudo).

## Another gpsd Server as the Source

*Add gpsd server…* on the page *gpsd* makes the local gpsd read from a gpsd on another computer (`gpsd://server:2947` in `DEVICES`). That one must listen on the network (its option `-G`).

gpsd itself (measured with 3.22 and 3.25) ends if the server does not answer when it starts, and never connects again after it was lost. gpsd Manager therefore asks the server when no data arrive for 10 seconds, and restarts the local gpsd once the server has data. It does not if you have stopped gpsd.

## MCODE to NMEA Converter

For GPS receivers that output proprietary MCODE format (not standard NMEA):

### How it works
- Reads the receiver's messages from the serial port. With the data format *MCODE* it uses both kinds: MCODE for the position, and GPS Print for the week, the HDOP and the height above sea level
- Switches a kind on (`mcode atak enable`, `gps print enable`) only if it does not arrive, and leaves it on: the receiver saves every such command in its flash memory, which wears out. If a command does not help, it is repeated after 10 seconds, then with pauses that double, up to 1 hour
- Converts them to standard NMEA sentences (GGA for position, RMC for date and time)
- Offers them on TCP port 2948 of this computer (`tcp://127.0.0.1:2948`), for gpsd or any other program that reads NMEA over TCP

### Usage
1. Connect the receiver to a USB port
2. On the page *Receiver* click **Find receivers** and **Choose**, or choose the serial port, baud rate and data format yourself. Then click **Enable**. Finding only listens; an MCODE receiver that is still switched off sends nothing until you click **Ask for MCODE** beside it
3. On Linux gpsd is set up to read from the converter, and the data appears on the page *Overview*. gpsd itself does not run on Windows; the converter does.

Or with the API:
```bash
curl -X POST -H 'Content-Type: application/json' http://localhost:8000/api/converter/start \
     -d '{"port": "/dev/ttyACM0", "baudrate": 9600}'
```

### After a restart or a lost connection
- What was enabled, the converter or a manual position, starts again with gpsd Manager. **Disable** keeps it off.
- If the receiver is unplugged or silent, the page shows *Waiting for the receiver*. The port is tried again after 1 to 30 seconds.
- On Linux the port is saved under its `/dev/serial/by-id/` name, as `ttyACM0` can become `ttyACM1`.
- gpsd does not connect again by itself after the converter has restarted, and it ends if it starts before the converter. gpsd Manager then restarts it, but not if it is already receiving or was stopped.
- A manual position is sent with the computer's time. Once the clock is set from GPS (see above) it is sent without a time, or the clock would follow itself.
- A manual position replaces all of gpsd's devices while it is in use. They return when it is cleared.

Settings are in `~/.config/gpsd-manager/` (Windows: `%APPDATA%\gpsd-manager\`).

`/tmp/mcode_debug.json` (Windows: `%TEMP%`) holds the latest data, replaced with every set that arrives. Other programs read it: `serial_data_buffer` has the receiver's lines as received, newest last.

### Average position

For a fixed installation, *Average the receiver* on the page *Fixed position* averages the position over 2 minutes to 12 hours. *Fill in average* then puts it in the form, and *Use this position* applies it. The spread shown says how much the positions varied, not how far the average is from the truth: errors of a few metres can last for hours.

### Date and time

gpsd gets the receiver's own time, in UTC. MCODE messages have the GPS time of week but **not which week it is**. The GPS Print messages have the week, but **one too high**, which is corrected. Whenever there is network time the two are compared, and if other firmware counts differently, that is remembered. The page and `/api/gps` (`gps_time.week_source`) tell where the week comes from:

| `week_source` | Meaning |
|---|---|
| `network` | The computer's clock follows network time. Certain. |
| `receiver` | From the receiver's GPS Print messages, corrected. |
| `last known` | From the latest of the computer's clock, the last good time (saved every 10 minutes in the settings folder) and the date of this program version. |

At the start, the time is left empty for up to 6 seconds while the receiver's week is awaited.

**Limit:** without GPS Print messages, a computer without a clock battery that was off for more than about 6 days and has no network gets a date that is off by whole weeks, until it has network time again. The time of day is right all the same. A computer clock that is ahead by more than 12 hours, without network time, can also give a wrong week.

Without a valid time from the receiver the time is left empty; the computer's clock is never used in its place. Only a position entered by hand is sent with the computer's clock, and labelled as such.

GPS time is ahead of UTC by 18 leap seconds, unchanged since 2017. If another is ever announced, change `GPS_UTC_LEAP_SECONDS` in `gps_time.py`.

### Raw data

*Download raw data*, in the menu of the page *Receiver* (`/api/converter/raw`), gives what the receiver sent during the last 10 minutes, each line with the computer's time of arrival. A recording while driving, and one without sky view, can settle the unconfirmed fields below. It contains your position.

### Terminal

The tab *Terminal* on the page *Receiver* sends commands to the receiver and shows what it sends back. The arrow keys up and down bring back earlier commands.

- **While the custom GPS is enabled**, commands go through the converter and the position keeps coming. If the position messages stop for 10 seconds, the converter opens the port again and switches them on.
- **While it is disabled**, **Connect** opens the chosen port and sends nothing by itself. The port is closed by **Disconnect**, by **Enable**, or 5 minutes after the last page was closed. A port that gpsd uses is refused.

Commands are sent exactly as typed, and some may change the receiver's settings for good. The page has no login: whoever can open it can send them too.

### MCODE Format

One message, cut into parts after 63 characters, even in the middle of a number. The parts are joined with nothing in between, then split at the commas. Counted from 0:

| `$MCODE` | Meaning |
|---|---|
| 0, 1 | Latitude, longitude (decimal degrees) |
| 2 | Altitude (m) above the ellipsoid: it differs from the one in GPS Print by the geoid separation |
| 4 | Horizontal accuracy (m), likely |
| 5 | GPS time of week (s) |
| 3, 6, 7 | Not confirmed: shown on the page as received |

| `$MCODESETTINGS` | Meaning |
|---|---|
| 0 | MGRS position |
| 7 | Satellites used, probably |
| 1, 8, 9 | Not confirmed: shown on the page as received |

### GPS Print Format

```
[GPS TIME] week=2452 tow=142107.000 gps_sec= lo=0x00000000 hi=0x00000000
ZED Alt: 95.70000  Lat: 45.10000  Lon: -76.20000  HDOP: 0.71  Fix:1  SV:12
```

The week is one too high. The altitude is above sea level. `Fix` is probably as in NMEA: 0 none, 1 GPS, 2 GPS with corrections. The position has only 5 decimals, about 1 m.

### What gpsd gets

Only what the receiver states, otherwise the field is empty:

- **Speed** is not sent, as no field is confirmed to hold it. gpsd itself then reports `0`; `/api/gps` reports `null`.
- **Course** is calculated from successive positions, while moving at least 10 m and three times the accuracy within 10 seconds. It disappears within 10 seconds of stopping. Walking or poor accuracy may be too slow for one.
- **Altitude** is sent above sea level, with the geoid separation, from which gpsd calculates the height above the ellipsoid. With MCODE it is left empty until GPS Print messages have shown the difference, usually for a second or two; without them it stays empty, and gpsd reports a 2D fix.
- **Accuracy** in metres is in `/api/gps` as `h_accuracy_m`. NMEA has no field for it that gpsd passes on.
- **No fix** is sent as such (GGA quality 0, RMC status `V`), without a position.

## Project Structure

```
gpsd_manager.py      - Application (FastAPI server + gpsd management logic)
mcode_converter.py   - MCODE to NMEA converter (runs as subprocess)
gps_time.py          - UTC from the GPS time of week
average.py           - Average position
detect.py            - Recognises receivers
remote_gpsd.py       - Other gpsd servers as a source
terminal.py          - The terminal for the serial port
health.py            - The health summary
system_clock.py      - Compares and sets the system clock
storage.py           - Where settings and data are kept
deploy/              - systemd service, sudo rule, chrony settings and install scripts
tests/               - Tests: pip install pytest, then run pytest
web/                 - Web interface, without a build step or other libraries
requirements.txt     - Python dependencies
```
