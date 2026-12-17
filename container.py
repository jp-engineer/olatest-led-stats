#!/usr/bin/env python3
"""Multi-screen status display for a 128x32 SSD1306 OLED on a Raspberry Pi.

Cycles through a few two-line screens. When something needs attention
(unhealthy container, under-voltage, high temperature, full disk, high RAM)
an inverted alert screen takes the first half of each screen's time.

Screen changes follow the clock, so several Pis with the same settings and
synced clocks change screen together.

Configuration is by environment variable; see README.md.
"""

import argparse
import functools
import glob
import os
import signal
import socket
import sys
import time

import psutil
from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 128, 32
LINE_Y = (0, 16)
# How far each line may move up or down to dodge worn pixels (see place()).
LINE_SHIFTS = (range(-4, 4), range(-3, 2))

# Bits of the Raspberry Pi firmware "throttled" value that describe right now
# (the upper bits only say that it happened at some point since boot).
THROTTLE_FLAGS = (
    (0x1, ("Under-voltage", "Check power supply")),
    (0x4, ("CPU throttled", "Power or heat")),
    (0x2, ("CPU freq capped", "Power or heat")),
    (0x8, ("Soft temp limit", "Improve cooling")),
)


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

class Config:
    def __init__(self, env):
        self.rotation = int(env.get("OLED_ROTATION", "1"))
        self.i2c_addr = int(env.get("OLED_I2C_ADDR", "0x3C"), 0)
        self.seconds = float(env.get("OLED_SCREEN_SECONDS", "8"))
        self.screens = [
            name.strip()
            for name in env.get("OLED_SCREENS", "host,docker,system").split(",")
            if name.strip()
        ]
        self.temp_warn = float(env.get("OLED_TEMP_WARN", "75"))
        self.disk_warn = float(env.get("OLED_DISK_WARN", "85"))
        self.ram_warn = float(env.get("OLED_RAM_WARN", "90"))
        self.disk_path = env.get("OLED_DISK_PATH", "/")
        self.dodge_burn_in = env.get("OLED_DODGE_BURN_IN", "1") != "0"
        self.brightness = int(env.get("OLED_BRIGHTNESS", "255"))
        self.shift_minutes = float(env.get("OLED_SHIFT_MINUTES", "10"))

        unknown = [name for name in self.screens if name not in SCREENS]
        if unknown or not self.screens:
            raise SystemExit(
                f"OLED_SCREENS: unknown or empty screen list {unknown or ''}. "
                f"Available: {', '.join(SCREENS)}"
            )
        if not 0 <= self.brightness <= 255:
            raise SystemExit("OLED_BRIGHTNESS must be between 0 and 255")
        if self.seconds <= 0:
            raise SystemExit("OLED_SCREEN_SECONDS must be greater than 0")


# --------------------------------------------------------------------------
# Collecting data
# --------------------------------------------------------------------------

def get_ip():
    """IP of the interface used for outbound traffic (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "no network"


def get_temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000
    except (OSError, ValueError):
        return None


def get_throttled():
    """Raspberry Pi firmware throttled flags, or None when not available."""
    for path in glob.glob("/sys/devices/platform/soc*/soc*firmware/get_throttled"):
        try:
            with open(path) as f:
                return int(f.read().strip(), 16)
        except (OSError, ValueError):
            continue
    return None


class DockerStats:
    """Container counts from the Docker socket. Reconnects if Docker restarts."""

    def __init__(self):
        self.client = None

    def read(self):
        """Return (running, total, problems) or None when Docker is unreachable.

        Each problem is a (what, container name) pair.
        """
        try:
            if self.client is None:
                import docker
                self.client = docker.DockerClient(
                    base_url="unix:///var/run/docker.sock", timeout=5
                )
            rows = self.client.api.containers(all=True)
        except Exception:
            # Missing socket, Docker restarting, timeout, or the docker package
            # not installed: all mean "no Docker data this round".
            self.client = None
            return None

        running = 0
        problems = []
        for row in rows:
            name = (row.get("Names") or ["?"])[0].lstrip("/")
            state = row.get("State", "")
            if state == "running":
                running += 1
            if state in ("restarting", "dead"):
                problems.append((state.capitalize(), name))
            elif "(unhealthy)" in row.get("Status", ""):
                problems.append(("Unhealthy", name))
        return running, len(rows), problems


def collect(cfg, docker_stats):
    try:
        disk = psutil.disk_usage(cfg.disk_path).percent
    except OSError:
        disk = None
    return {
        "hostname": socket.gethostname(),
        "ip": get_ip(),
        "cpu": psutil.cpu_percent(interval=None),
        "temp": get_temp_c(),
        "ram": psutil.virtual_memory().percent,
        "disk": disk,
        "uptime": time.time() - psutil.boot_time(),
        "load": psutil.getloadavg(),
        "throttled": get_throttled(),
        "docker": docker_stats.read(),
    }


def find_alerts(snap, cfg):
    """List of (headline, detail) pairs, one per thing that needs attention."""
    alerts = []
    if snap["docker"]:
        alerts.extend(snap["docker"][2])
    if snap["throttled"]:
        alerts.extend(alert for bit, alert in THROTTLE_FLAGS if snap["throttled"] & bit)
    if snap["temp"] is not None and snap["temp"] >= cfg.temp_warn:
        alerts.append(("High temp", f"{snap['temp']:.0f}C"))
    if snap["disk"] is not None and snap["disk"] >= cfg.disk_warn:
        alerts.append(("Disk filling up", f"{snap['disk']:.0f}% used"))
    if snap["ram"] >= cfg.ram_warn:
        alerts.append(("RAM nearly full", f"{snap['ram']:.0f}% used"))
    return alerts


# --------------------------------------------------------------------------
# Screens: each returns the two lines of text to show
# --------------------------------------------------------------------------

def screen_host(snap):
    return snap["hostname"], snap["ip"]


def screen_docker(snap):
    if snap["docker"] is None:
        return "Docker", "not reachable"
    running, total, problems = snap["docker"]
    detail = f"{len(problems)} need attention" if problems else "All healthy"
    return f"Docker {running}/{total} up", detail


def screen_system(snap):
    temp = "" if snap["temp"] is None else f"{snap['temp']:.0f}C"
    disk = "n/a" if snap["disk"] is None else f"{snap['disk']:.0f}%"
    return (
        f"CPU {snap['cpu']:.0f}%  {temp}".rstrip(),
        f"RAM {snap['ram']:.0f}%  Disk {disk}",
    )


def screen_uptime(snap):
    minutes = int(snap["uptime"] // 60)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    up = f"{days}d {hours}h" if days else f"{hours}h {mins}m"
    return f"Up {up}", f"Load {snap['load'][0]:.2f} {snap['load'][1]:.2f}"


SCREENS = {
    "host": screen_host,
    "docker": screen_docker,
    "system": screen_system,
    "uptime": screen_uptime,
}


def next_frame(now, snap, alerts, cfg):
    """Pick what to show at clock time `now`. Returns (lines, inverted).

    The choice depends only on the clock, so every Pi with the same settings
    and a synced clock changes screen at the same moment. Each screen owns a
    slot of `cfg.seconds`; when there are alerts, one takes the first half of
    the slot and the normal screen keeps the second half, so a panel showing
    alerts stays in step with the others.
    """
    half = int(now // (cfg.seconds / 2))
    slot = half // 2
    if alerts and half % 2 == 0:
        i = slot % len(alerts)
        headline, detail = alerts[i]
        return (f"{i + 1}/{len(alerts)} {headline}", detail), True
    name = cfg.screens[slot % len(cfg.screens)]
    return SCREENS[name](snap), False


# --------------------------------------------------------------------------
# Drawing
# --------------------------------------------------------------------------

# Pixel Operator is a bitmap-style font drawn for a 16px grid, so at size 16
# every stroke lands on whole pixels and two lines fill the 32px display.
FONT = ImageFont.truetype(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "PixelOperator.ttf"), 16
)


def fit(draw, text, max_width):
    """Trim text so it fits the display width."""
    while text and draw.textlength(text, font=FONT) > max_width:
        text = text[:-1]
    return text


def ink(text, x, y):
    """Set of (x, y) pixels lit by drawing `text` at that position."""
    image = Image.new("1", (WIDTH, HEIGHT), 0)
    ImageDraw.Draw(image).text((x, y), text, font=FONT, fill=255)
    pixels = image.load()
    left, top, right, bottom = image.getbbox() or (0, 0, 0, 0)
    return {(px, py) for px in range(left, right) for py in range(top, bottom) if pixels[px, py]}


@functools.lru_cache(maxsize=8)
def worn_pixels(ip):
    """Pixels the earlier version of this display kept lit, and so wore out.

    It showed "IP: <address>" and "Container: <count>" in Pillow's default
    font, in the same place, for months. Those pixels are now dimmer than
    their neighbours, so text drawn across them looks chipped.
    """
    font = ImageFont.load_default()
    image = Image.new("1", (WIDTH, HEIGHT), 0)
    draw = ImageDraw.Draw(image)
    draw.text((0, 0), f"IP: {ip}", font=font, fill=255)
    for count in range(40):
        draw.text((0, 16), f"Container: {count}", font=font, fill=255)
    pixels = image.load()
    return frozenset((x, y) for x in range(WIDTH) for y in range(HEIGHT) if pixels[x, y])


@functools.lru_cache(maxsize=64)
def place(lines, worn):
    """Choose where to draw each line so it crosses as few worn pixels as it can.

    Returns one (x, y) per line. Lines may slide sideways and a few pixels up
    or down, but never overlap each other. With nothing worn this is the plain
    layout: both lines at the left edge.
    """
    if not worn:
        return tuple((1, y) for y in LINE_Y)
    options = []
    for text, home, shifts in zip(lines, LINE_Y, LINE_SHIFTS):
        base = ink(text, 0, home)
        if not base:
            options.append([(0, 0, home + 16, 1, home)])
            continue
        width = max(x for x, _ in base) + 1
        rows = [y for _, y in base]
        found = []
        for dy in shifts:
            for x in range(1, max(2, WIDTH - width)):
                hits = sum((px + x, py + dy) in worn for px, py in base)
                # A worn pixel costs far more than distance from the left edge,
                # which only settles ties and stops text wandering for no gain.
                found.append((hits * 100 + x, min(rows) + dy, max(rows) + dy, x, home + dy))
        options.append(found)
    best = min(
        ((a[0] + b[0], a, b) for a in options[0] for b in options[1] if a[2] + 1 < b[1]),
        default=None,
    )
    if best is None:
        return tuple((1, y) for y in LINE_Y)
    return (best[1][3], best[1][4]), (best[2][3], best[2][4])


# Every position the layout drifts through: 8 across by 6 up and down.
DRIFT_X = range(0, 8)
DRIFT_Y = range(-4, 2)


def drift_at(now, cfg):
    """Offset of the whole layout at clock time `now`, as (dx, dy).

    An OLED pixel dims a little for every hour it is lit, so text that always
    sits in the same place leaves a ghost. Stepping the layout through 48
    positions spreads that wear over a patch instead of a 1-pixel outline.
    It follows the clock, so synced Pis move together.
    """
    if cfg.shift_minutes <= 0:
        return 0, 0
    step = int(now // (cfg.shift_minutes * 60))
    return DRIFT_X[step % len(DRIFT_X)], DRIFT_Y[(step // len(DRIFT_X)) % len(DRIFT_Y)]


def render(lines, inverted=False, worn=frozenset(), drift=(0, 0)):
    background, ink_colour = (255, 0) if inverted else (0, 255)
    image = Image.new("1", (WIDTH, HEIGHT), background)
    draw = ImageDraw.Draw(image)
    lines = tuple(fit(draw, text, WIDTH - 2) for text in lines)
    # On an inverted screen the text is the unlit part, so there is nothing to dodge.
    spots = place(lines, frozenset() if inverted else worn)
    if not worn:
        # Long lines have less room to move sideways, so hold them at the edge.
        spots = tuple(
            (max(1, min(x + drift[0], WIDTH - 1 - round(draw.textlength(text, font=FONT)))), y + drift[1])
            for (x, y), text in zip(spots, lines)
        )
    for (x, y), text in zip(spots, lines):
        draw.text((x, y), text, font=FONT, fill=ink_colour)
    return image


class OledDisplay:
    def __init__(self, cfg):
        # Imported here so the rest of the file can run without the hardware.
        import adafruit_ssd1306
        import board

        self.oled = adafruit_ssd1306.SSD1306_I2C(
            WIDTH, HEIGHT, board.I2C(), addr=cfg.i2c_addr, reset=None
        )
        if cfg.rotation == 2:
            try:
                self.oled.rotate(2)
            except AttributeError:
                self.oled.rotation = 2
        self.oled.contrast(cfg.brightness)

    def show(self, image):
        self.oled.image(image)
        self.oled.show()

    def clear(self):
        try:
            self.oled.fill(0)
            self.oled.show()
        except Exception:
            pass  # Best effort on shutdown; the bus may already be gone.


class PreviewDisplay:
    """Writes each frame to a PNG instead of the OLED, for use off the Pi."""

    def __init__(self, folder):
        self.folder = folder
        self.count = 0
        os.makedirs(folder, exist_ok=True)

    def show(self, image):
        self.count += 1
        path = os.path.join(self.folder, f"frame_{self.count:02d}.png")
        image.resize((WIDTH * 4, HEIGHT * 4), Image.NEAREST).save(path)
        print(f"wrote {path}")

    def clear(self):
        pass


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def run(display, cfg, docker_stats):
    half = cfg.seconds / 2
    last = None
    while True:
        snap = collect(cfg, docker_stats)
        now = time.time()
        drift = drift_at(now, cfg)
        frame = next_frame(now, snap, find_alerts(snap, cfg), cfg)
        if (frame, drift) != last:
            worn = worn_pixels(snap["ip"]) if cfg.dodge_burn_in else frozenset()
            display.show(render(*frame, worn=worn, drift=drift))
            last = (frame, drift)
        # Sleep to the next half-slot boundary on the clock, not for a fixed
        # time, so the screens never drift.
        time.sleep(half - time.time() % half + 0.02)


def preview(display, cfg, docker_stats):
    """Show each current alert, then each configured screen, once."""
    snap = collect(cfg, docker_stats)
    alerts = find_alerts(snap, cfg)
    worn = worn_pixels(snap["ip"]) if cfg.dodge_burn_in else frozenset()
    for i, (headline, detail) in enumerate(alerts):
        display.show(render((f"{i + 1}/{len(alerts)} {headline}", detail), True))
    for name in cfg.screens:
        display.show(render(SCREENS[name](snap), worn=worn))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--preview",
        metavar="FOLDER",
        help="render one pass of the screens to PNG files in FOLDER and exit "
        "(no OLED needed)",
    )
    args = parser.parse_args()
    cfg = Config(os.environ)

    # Docker stops containers with SIGTERM; turn it into a normal exit so the
    # display is cleared instead of left showing stale data.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    docker_stats = DockerStats()
    psutil.cpu_percent(interval=None)  # First call only sets the baseline.

    if args.preview:
        time.sleep(0.5)
        preview(PreviewDisplay(args.preview), cfg, docker_stats)
        return

    display = OledDisplay(cfg)
    try:
        run(display, cfg, docker_stats)
    finally:
        display.clear()


if __name__ == "__main__":
    main()
