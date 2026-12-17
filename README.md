# OLED stats

Status display for a 128x32 SSD1306 OLED on a Raspberry Pi, run as a container.
It cycles through short two-line screens and interrupts with an inverted alert
screen when something needs attention.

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

## Settings

| Variable              | Default              | Meaning                                    |
|-----------------------|----------------------|--------------------------------------------|
| `OLED_ROTATION`       | `1`                  | `2` rotates the display 180 degrees        |
| `OLED_SCREEN_SECONDS` | `8`                  | Seconds per screen                         |
| `OLED_SCREENS`        | `host,docker,system` | Screens to show, in order                  |
| `OLED_TEMP_WARN`      | `75`                 | Alert at this temperature (C)              |
| `OLED_DISK_WARN`      | `85`                 | Alert at this disk usage (%)               |
| `OLED_RAM_WARN`       | `90`                 | Alert at this RAM usage (%)                |
| `OLED_DISK_PATH`      | `/`                  | Path whose filesystem is measured          |
| `OLED_I2C_ADDR`       | `0x3C`               | I2C address of the display                 |
| `OLED_DODGE_BURN_IN`  | `1`                  | `0` turns off burn-in dodging (see below)  |

Inside the container `/` sits on the filesystem that holds Docker's data, which
on a default Pi install is the root filesystem.

## Burn-in dodging

These panels spent months showing `IP: <address>` and `Container: <count>` in
the same place, which wore those pixels out: they are dimmer now, so text
drawn across them looks like it has pixels missing. Each line is therefore
moved sideways, and a few pixels up or down, to wherever it crosses the fewest
worn pixels. That is why lines do not all start at the left edge. Inverted
alert screens are left alone. Set `OLED_DODGE_BURN_IN=0` on a panel that never
ran the old display.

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
