# OLED stats

Status display for an SSD1306 OLED on a Raspberry Pi, run as a container.
It cycles through short two-line screens and interrupts with an inverted alert
screen when something needs attention. Once an hour a train crosses a row of
displays.

Based on `container.py` from [lareeth/OLED_Stats](https://github.com/lareeth/OLED_Stats),
itself a fork of [mklements/OLED_Stats](https://github.com/mklements/OLED_Stats).

## Screens

| Name     | Line 1              | Line 2                              |
|----------|---------------------|-------------------------------------|
| `host`   | Hostname            | IP address                          |
| `docker` | Containers up/total | `All healthy` or `N need attention` |
| `system` | CPU % and temp      | RAM % and disk %                    |
| `uptime` | Uptime              | Load average (1 and 5 min)          |

`host`, `docker` and `system` are shown by default.

## Alerts

When any of these is true, an inverted alert screen takes the first half of each
screen's time, one alert at a time:

- a container is unhealthy, restarting or dead
- the Pi reports under-voltage or throttling right now
- temperature, disk or RAM is over its threshold

## Keeping several displays in sync

Screen changes follow the clock rather than a timer started at boot. Pis with
the same `OLED_SCREENS` and `OLED_SCREEN_SECONDS`, and clocks synced by NTP,
change screen at the same moment, including while one of them is showing alerts.

## The train

Every hour, on the hour, the displays named in `OLED_TRAIN_HOSTS` stop showing
stats for about 20 seconds: a track is laid across all of them, a steam train
runs from the first display to the last, and the track is lifted again.

Each Pi finds its own hostname in the list to learn which part of the track it
shows, so the same setting goes on every Pi. A Pi that is not in the list, or
has the setting empty, never shows the train. Like the screen changes, the
train follows the clock, so the Pis need clocks synced by NTP.

`OLED_TRAIN_GAP` is the space between two neighbouring displays, in pixels of
the display (a 128-pixel display is about 22 mm wide, so roughly 6 pixels a
millimetre). The train takes that long to cross the gap, which is what makes
it look like one train instead of six.

## Settings

| Variable              | Default              | Meaning                                    |
|-----------------------|----------------------|--------------------------------------------|
| `OLED_SIZE_PRESET`    | `1`                  | Display size: `1` is 128x32                |
| `OLED_ROTATION`       | `1`                  | `2` rotates the display 180 degrees        |
| `OLED_SCREEN_SECONDS` | `8`                  | Seconds per screen                         |
| `OLED_SCREENS`        | `host,docker,system` | Screens to show, in order                  |
| `OLED_TEMP_WARN`      | `75`                 | Alert at this temperature (C)              |
| `OLED_DISK_WARN`      | `85`                 | Alert at this disk usage (%)               |
| `OLED_RAM_WARN`       | `90`                 | Alert at this RAM usage (%)                |
| `OLED_DISK_PATH`      | `/`                  | Path whose filesystem is measured          |
| `OLED_I2C_ADDR`       | `0x3C`               | I2C address of the display                 |
| `OLED_BRIGHTNESS`     | `255`                | Panel brightness, 0 to 255                 |
| `OLED_TRAIN_HOSTS`    | empty                | Hostnames the train crosses, left to right |
| `OLED_TRAIN_GAP`      | `32`                 | Pixels between neighbouring displays       |
| `OLED_TRAIN_MINUTES`  | `60`                 | Minutes between trains                     |

Inside the container `/` sits on the filesystem that holds Docker's data, which
on a default Pi install is the root filesystem.

## Run

```sh
docker compose up -d --build
```

See `compose.yml`. The container runs privileged (for the I2C bus), with host
networking (for the real hostname and IP) and a read-only mount of the Docker
socket.

## Preview without a Pi

Renders one pass of the screens to PNG files, using this machine's stats:

```sh
pip install pillow psutil
python container.py --preview frames
```

## Font

Text is drawn in [Pixel Operator](https://notabug.org/HarvettFox96/ttf-pixeloperator) by Jayvee Enaguas (CC0), the same font the original [OLED_Stats](https://github.com/lareeth/OLED_Stats) scripts use.
