#!/usr/bin/env python3
"""Multi-screen status display for an SSD1306 OLED on a Raspberry Pi.

Cycles through a few two-line screens. When something needs attention
(unhealthy container, under-voltage, high temperature, full disk, high RAM)
an inverted alert screen takes the first half of each screen's time.

Screen changes follow the clock, so several Pis with the same settings and
synced clocks change screen together.

Once an hour a train crosses every display in a row of Pis, one after another.

Configuration is by environment variable; see README.md.
"""

import argparse
import glob
import math
import os
import signal
import socket
import sys
import time

import psutil
from PIL import Image, ImageDraw, ImageFont

# Display sizes this script knows how to lay out, chosen with OLED_SIZE_PRESET.
# line_y is where each line of text starts.
SIZE_PRESETS = {
    1: {"width": 128, "height": 32, "line_y": (0, 16)},
}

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
        preset = env.get("OLED_SIZE_PRESET", "1")
        if not preset.isdigit() or int(preset) not in SIZE_PRESETS:
            raise SystemExit(
                f"OLED_SIZE_PRESET: unknown preset {preset!r}. "
                f"Available: {', '.join(map(str, SIZE_PRESETS))}"
            )
        self.size_preset = int(preset)
        self.width = SIZE_PRESETS[self.size_preset]["width"]
        self.height = SIZE_PRESETS[self.size_preset]["height"]
        self.line_y = SIZE_PRESETS[self.size_preset]["line_y"]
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
        self.brightness = int(env.get("OLED_BRIGHTNESS", "255"))
        # The displays the train crosses, as hostnames from left to right.
        self.train_hosts = [
            name.strip() for name in env.get("OLED_TRAIN_HOSTS", "").split(",") if name.strip()
        ]
        self.train_minutes = float(env.get("OLED_TRAIN_MINUTES", "60"))
        self.train_gap = int(env.get("OLED_TRAIN_GAP", "32"))

        unknown = [name for name in self.screens if name not in SCREENS]
        if unknown or not self.screens:
            raise SystemExit(
                f"OLED_SCREENS: unknown or empty screen list {unknown or ''}. "
                f"Available: {', '.join(SCREENS)}"
            )
        if not 0 <= self.brightness <= 255:
            raise SystemExit("OLED_BRIGHTNESS must be between 0 and 255")
        if self.train_minutes < 1 or self.train_gap < 0:
            raise SystemExit("OLED_TRAIN_MINUTES must be 1 or more and OLED_TRAIN_GAP 0 or more")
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


def render(lines, cfg, inverted=False):
    background, ink = (255, 0) if inverted else (0, 255)
    image = Image.new("1", (cfg.width, cfg.height), background)
    draw = ImageDraw.Draw(image)
    for y, text in zip(cfg.line_y, lines):
        draw.text((1, y), fit(draw, text, cfg.width - 2), font=FONT, fill=ink)
    return image


# --------------------------------------------------------------------------
# The train
# --------------------------------------------------------------------------

LOCO_LENGTH = 38
CARRIAGE_LENGTH = 30
COUPLING = 2
CARRIAGES = 3
TRAIN_LENGTH = LOCO_LENGTH + CARRIAGES * (CARRIAGE_LENGTH + COUPLING)
CHIMNEY_X = 26  # Chimney centre, measured from the back of the locomotive.

TRAIN_SPEED = 60    # Pixels a second.
TRACK_SECONDS = 1.5  # Time for the track to be laid, and later lifted.
TRAIN_WAIT = 0.5    # Pause on the finished track before the train appears.
SMOKE_SECONDS = 1.5  # How long a puff of smoke lasts.
SMOKE_EVERY = 16    # Pixels travelled between puffs.
FRAME_SECONDS = 1 / 15

HEART = ("## ##", "#####", "#####", " ### ", "  #  ")


class Train:
    """An hourly train that crosses a row of displays.

    All the displays are treated as windows onto one long strip of track, with
    `gap` unseen pixels between neighbours. Where the train is on that strip
    depends only on the clock, so each Pi draws its own window and the train
    appears to run from one display to the next.
    """

    def __init__(self, cfg, hostname):
        self.width, self.height = cfg.width, cfg.height
        self.period = cfg.train_minutes * 60
        self.index = cfg.train_hosts.index(hostname) if hostname in cfg.train_hosts else None
        pitch = self.width + cfg.train_gap
        self.left = (self.index or 0) * pitch
        self.strip = max(len(cfg.train_hosts), 1) * pitch - cfg.train_gap
        # The front starts just off the left end and the run ends once the
        # back, and the last of the smoke, has left the right end.
        self.run_start = TRACK_SECONDS + TRAIN_WAIT
        self.run_end = self.run_start + (self.strip + TRAIN_LENGTH) / TRAIN_SPEED + SMOKE_SECONDS
        self.duration = self.run_end + TRACK_SECONDS

    def seconds_in(self, now):
        """Seconds since this period's show began, or None when it is over."""
        if self.index is None:
            return None
        t = now % self.period
        return t if t < self.duration else None

    def seconds_until(self, now):
        if self.index is None:
            return math.inf
        return self.period - now % self.period

    def render(self, t):
        image = Image.new("1", (self.width, self.height), 0)
        draw = ImageDraw.Draw(image)
        base = self.height - 32  # The train is drawn 32 pixels tall, at the bottom.
        self._track(draw, t, base)
        front = (t - self.run_start) * TRAIN_SPEED  # Position on the strip.
        if front > 0:
            self._smoke(draw, front, base)
            back = front - TRAIN_LENGTH - self.left  # Now in this display's pixels.
            for i in range(CARRIAGES):
                x = back + i * (CARRIAGE_LENGTH + COUPLING)
                self._carriage(draw, round(x), base, heart=i == 0)
            self._loco(draw, round(front - LOCO_LENGTH - self.left), base, front)
        return image

    def _track(self, draw, t, base):
        """Rail and sleepers, laid left to right along the whole strip, then lifted."""
        laid = self.strip * min(t / TRACK_SECONDS, 1)
        lifted = self.strip * max((t - self.run_end) / TRACK_SECONDS, 0)
        start = max(0, math.ceil(lifted - self.left))
        end = min(self.width, math.ceil(laid - self.left))
        if end <= start:
            return
        draw.line((start, base + 29, end - 1, base + 29), fill=255)
        for x in range(start, end):
            if (x + self.left) % 8 < 2:
                draw.line((x, base + 30, x, base + 31), fill=255)

    def _smoke(self, draw, front, base):
        """Puffs stay where the chimney let them go, rising and growing."""
        chimney = front - LOCO_LENGTH + CHIMNEY_X
        newest = int(chimney // SMOKE_EVERY)
        for n in range(newest, -1, -1):
            age = (chimney - n * SMOKE_EVERY) / TRAIN_SPEED
            if age > SMOKE_SECONDS or n * SMOKE_EVERY > self.strip:
                break
            x = round(n * SMOKE_EVERY - self.left - 3 * age)
            y = round(base + 3 - 4 * age / SMOKE_SECONDS)
            if n % 3 == 0:
                # Every third puff is a heart.
                for row, line in enumerate(HEART):
                    for col, mark in enumerate(line):
                        if mark == "#":
                            draw.point((x - 2 + col, y - 1 + row), fill=255)
            else:
                r = 1 + round(1.5 * age / SMOKE_SECONDS)
                draw.ellipse((x - r, y + 1 - r, x + r, y + 1 + r), outline=255)

    def _carriage(self, draw, x, base, heart=False):
        if x > self.width or x + CARRIAGE_LENGTH + COUPLING < 0:
            return
        y = base
        draw.rectangle((x, y + 10, x + 29, y + 24), fill=0, outline=255)
        draw.line((x + 1, y + 9, x + 28, y + 9), fill=255)  # Roof.
        draw.line((x + 30, y + 22, x + 31, y + 22), fill=255)  # Coupling.
        if heart:
            for row, line in enumerate(HEART):
                for col, mark in enumerate(line):
                    if mark == "#":
                        draw.rectangle(
                            (x + 10 + col * 2, y + 12 + row * 2, x + 11 + col * 2, y + 13 + row * 2),
                            fill=255,
                        )
        else:
            for window in range(3):
                left = x + 3 + window * 9
                draw.rectangle((left, y + 13, left + 5, y + 18), outline=255)
        for cx in (x + 6, x + 23):
            draw.ellipse((cx - 2, y + 24, cx + 2, y + 28), fill=255)

    def _loco(self, draw, x, base, travelled):
        if x > self.width or x + LOCO_LENGTH < 0:
            return
        y = base
        draw.rectangle((x + 12, y + 12, x + 32, y + 21), fill=0, outline=255)  # Boiler.
        draw.rectangle((x, y + 6, x + 12, y + 21), fill=0, outline=255)  # Cab.
        draw.line((x - 1, y + 5, x + 14, y + 5), fill=255)  # Cab roof.
        draw.rectangle((x + 3, y + 9, x + 8, y + 14), outline=255)  # Cab window.
        draw.rectangle((x + 25, y + 6, x + 27, y + 11), fill=255)  # Chimney.
        draw.line((x + 24, y + 5, x + 28, y + 5), fill=255)
        draw.pieslice((x + 16, y + 9, x + 21, y + 15), 180, 360, fill=255)  # Dome.
        draw.line((x, y + 22, x + 34, y + 22), fill=255)  # Footplate.
        draw.polygon(((x + 33, y + 22), (x + 37, y + 28), (x + 33, y + 28)), outline=255)
        # A wheel that rolls without slipping turns travelled / radius radians;
        # the connecting rod joins a pin on each driving wheel.
        a = travelled / 4
        pin_x, pin_y = round(2 * math.cos(a)), round(2 * math.sin(a))
        for cx in (x + 7, x + 19):
            draw.ellipse((cx - 4, y + 20, cx + 4, y + 28), fill=0, outline=255)
        draw.line((x + 7 + pin_x, y + 24 + pin_y, x + 19 + pin_x, y + 24 + pin_y), fill=255)
        draw.ellipse((x + 27, y + 24, x + 31, y + 28), fill=255)


class OledDisplay:
    def __init__(self, cfg):
        # Imported here so the rest of the file can run without the hardware.
        import adafruit_ssd1306
        import board

        self.oled = adafruit_ssd1306.SSD1306_I2C(
            cfg.width, cfg.height, board.I2C(), addr=cfg.i2c_addr, reset=None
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
        image.resize((image.width * 4, image.height * 4), Image.NEAREST).save(path)
        print(f"wrote {path}")

    def clear(self):
        pass


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def run(display, cfg, docker_stats):
    half = cfg.seconds / 2
    train = Train(cfg, socket.gethostname())
    last = None
    while True:
        t = train.seconds_in(time.time())
        if t is not None:
            # No stats are read while the train is running, so nothing slow
            # can hold up the animation.
            display.show(train.render(t))
            last = None
            # A little past the tick, so a wake-up just short of it cannot draw twice.
            time.sleep(FRAME_SECONDS - time.time() % FRAME_SECONDS + 0.002)
            continue
        snap = collect(cfg, docker_stats)
        now = time.time()
        frame = next_frame(now, snap, find_alerts(snap, cfg), cfg)
        if frame != last:
            display.show(render(frame[0], cfg, frame[1]))
            last = frame
        # Sleep to the next half-slot boundary on the clock, not for a fixed
        # time, so the screens never drift. Wake early if the train is due.
        now = time.time()
        time.sleep(min(half - now % half + 0.02, train.seconds_until(now)))


def preview(display, cfg, docker_stats):
    """Show each current alert, then each configured screen, once."""
    snap = collect(cfg, docker_stats)
    alerts = find_alerts(snap, cfg)
    for i, (headline, detail) in enumerate(alerts):
        display.show(render((f"{i + 1}/{len(alerts)} {headline}", detail), cfg, True))
    for name in cfg.screens:
        display.show(render(SCREENS[name](snap), cfg))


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
