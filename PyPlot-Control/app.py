import os
import sys
import time
import threading
import shutil
import uuid
import re
import math
from flask import Flask, render_template, request, jsonify
from serial.tools import list_ports
from main import AutoPen, convert_svg_to_gcode_vpype, execute_raw_gcode_from_file

app = Flask(__name__)

# --- globals ---
pen = None
pen_lock = threading.Lock()
plot_thread = None
plot_event = threading.Event()       # set = running, cleared = paused
stop_event = threading.Event()       # set = stop requested
is_plotting = False
plotting_lock = threading.Lock()
plot_started_at = None
plot_total_seconds = None
plot_elapsed_seconds = 0.0
plot_remaining_seconds = None
plot_paused_at = None
plot_paused_seconds = 0.0

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

REMEMBER_PEN_HEIGHT = 9  # height to lower pen to when drawing
DEFAULT_PEN_UP_SPEED = 18000.0
DEFAULT_PEN_DOWN_SPEED = 6000.0
MIN_SPEED = 50.0
MAX_SPEED = 18000.0
# Allow GRBL to keep its planner full while still giving pause/stop a bounded
# synchronization point for long plots.
MOTION_SYNC_INTERVAL = 2048

# ----------------------------------------------------------------
#  helpers
# ----------------------------------------------------------------

def _get_pen():
    global pen, pen_lock
    with pen_lock:
        return pen


def _set_pen(p):
    global pen, pen_lock
    with pen_lock:
        pen = p


def _plot_is_active():
    with plotting_lock:
        return is_plotting or bool(plot_thread and plot_thread.is_alive())


def _estimate_plot_seconds(commands, offset_x, offset_y, pen_up_speed, pen_down_speed):
    """Estimate movement time from the converted, speed-annotated G-code."""
    current_x = float(offset_x)
    current_y = float(offset_y)
    current_z = 0.0
    feed = pen_up_speed
    absolute = True
    seconds = math.hypot(current_x, current_y) / max(pen_up_speed, MIN_SPEED) * 60

    number_pattern = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
    for command in commands:
        upper = command.upper()
        if re.search(r"\bG90\b", upper):
            absolute = True
        elif re.search(r"\bG91\b", upper):
            absolute = False

        feed_match = re.search(rf"\bF\s*({number_pattern})", upper)
        if feed_match:
            feed = max(float(feed_match.group(1)), MIN_SPEED)

        if re.search(r"\bG92\b", upper):
            for axis, current in (("X", current_x), ("Y", current_y), ("Z", current_z)):
                match = re.search(rf"\b{axis}\s*({number_pattern})", upper)
                if match:
                    if axis == "X":
                        current_x = float(match.group(1))
                    elif axis == "Y":
                        current_y = float(match.group(1))
                    else:
                        current_z = float(match.group(1))
            continue

        if not re.match(r"^G0(?:0)?\b|^G0?1\b", upper):
            continue

        targets = {}
        for axis in ("X", "Y", "Z"):
            match = re.search(rf"\b{axis}\s*({number_pattern})", upper)
            if match:
                targets[axis] = float(match.group(1))

        if not targets:
            continue

        target_x = targets.get("X", 0.0 if not absolute else current_x)
        target_y = targets.get("Y", 0.0 if not absolute else current_y)
        target_z = targets.get("Z", 0.0 if not absolute else current_z)
        if not absolute:
            target_x += current_x
            target_y += current_y
            target_z += current_z

        distance = math.sqrt(
            (target_x - current_x) ** 2
            + (target_y - current_y) ** 2
            + (target_z - current_z) ** 2
        )
        seconds += distance / max(feed, MIN_SPEED) * 60
        current_x, current_y, current_z = target_x, target_y, target_z

    # Account for the final planner barrier and small serial/controller gaps.
    return max(seconds * 1.05, 0.0)


def _plot_timing():
    now = time.monotonic()
    with plotting_lock:
        if plot_started_at is None:
            return plot_elapsed_seconds, plot_remaining_seconds
        paused_seconds = plot_paused_seconds
        if plot_paused_at is not None:
            paused_seconds += now - plot_paused_at
        elapsed = max(0.0, now - plot_started_at - paused_seconds)
        remaining = None
        if plot_total_seconds is not None:
            remaining = max(0.0, plot_total_seconds - elapsed)
        return elapsed, remaining


def _parse_speed(value, label, default):
    if value is None or value == "":
        value = default
    try:
        speed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number")
    if not math.isfinite(speed) or not MIN_SPEED <= speed <= MAX_SPEED:
        raise ValueError(f"{label} must be between {MIN_SPEED:g} and {MAX_SPEED:g}")
    return speed


def _set_command_speed(command, speed):
    """Set or append an F word on a movement command."""
    speed_text = f"F{speed:g}"
    if re.search(r"\bF\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)", command, re.IGNORECASE):
        return re.sub(
            r"\bF\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)",
            speed_text,
            command,
            count=1,
            flags=re.IGNORECASE,
        )
    motion_match = re.match(r"^\s*(G0?1\b)", command, re.IGNORECASE)
    if motion_match:
        return f"{motion_match.group(1)} {speed_text}{command[motion_match.end():]}"
    return f"{command} {speed_text}"


def _apply_plot_speeds(command, pen_up_speed, pen_down_speed):
    """Apply separate feed rates to rapid and drawing XY moves."""
    upper = command.upper()
    if not re.search(r"\b[XY]\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)", upper):
        return command
    if re.match(r"^G0(?:0)?\b", upper):
        # GRBL ignores feed rates on G0/G00 rapid moves. Convert controlled
        # pen-up travel to G01 so the configured speed is actually applied.
        command = re.sub(r"^G0(?:0)?\b", "G01", command, count=1, flags=re.IGNORECASE)
        return _set_command_speed(command, pen_up_speed)
    if re.match(r"^G0?1\b", upper):
        return _set_command_speed(command, pen_down_speed)
    return command


def _is_motion_command(command):
    upper = command.upper()
    return bool(
        re.match(r"^G0(?:0)?\b", upper) or re.match(r"^G0?1\b", upper)
    ) and bool(re.search(r"\b[XYZ]\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)", upper))


def _plot_worker(
    svg_path,
    offset_x,
    offset_y,
    pen_up_speed=DEFAULT_PEN_UP_SPEED,
    pen_down_speed=DEFAULT_PEN_DOWN_SPEED,
):
    global is_plotting, pen, plot_event, stop_event, plot_thread
    global plot_started_at, plot_total_seconds, plot_elapsed_seconds
    global plot_remaining_seconds, plot_paused_at, plot_paused_seconds

    try:
        p = _get_pen()
        if p is None:
            return

        gcode_path = os.path.join(TEMP_DIR, f"{uuid.uuid4().hex}.gcode")
        convert_svg_to_gcode_vpype(svg_path, gcode_path, profile="idrawv2")

        commands = []
        with open(gcode_path, 'r') as f:
            for line in f:
                cmd = line.strip().split(";")[0]
                if cmd:
                    commands.append(_apply_plot_speeds(cmd, pen_up_speed, pen_down_speed))

        with plotting_lock:
            plot_started_at = time.monotonic()
            plot_total_seconds = _estimate_plot_seconds(
                commands, offset_x, offset_y, pen_up_speed, pen_down_speed
            )
            plot_elapsed_seconds = 0.0
            plot_remaining_seconds = plot_total_seconds
            plot_paused_at = None
            plot_paused_seconds = 0.0

        # Ensure pen is up before traveling to offset
        p.set_pen_height(0)
        # move to offset position first (pen up)
        if offset_x != 0 or offset_y != 0:
            p.move_xy_constant_speed(offset_x, offset_y, speed=pen_up_speed)
            p.wait_until_idle(cancel_event=stop_event)

        motion_count = 0
        for cmd in commands:
            if stop_event.is_set():
                break

            # wait while paused
            while not plot_event.is_set():
                if stop_event.is_set():
                    break
                time.sleep(0.05)

            if stop_event.is_set():
                break

            p.send_gcode(cmd, cancel_event=stop_event)
            if _is_motion_command(cmd):
                motion_count += 1
                if motion_count % MOTION_SYNC_INTERVAL == 0:
                    p.wait_until_idle(cancel_event=stop_event)

        # Keep the UI active until the controller has physically completed
        # the final buffered moves, without serializing every segment.
        if not stop_event.is_set():
            p.wait_until_idle(cancel_event=stop_event)

    except Exception as e:
        print(f"Plot worker error: {e}", file=sys.stderr)
    finally:
        final_elapsed, final_remaining = _plot_timing()
        p = _get_pen()
        if p is not None:
            with p.state_lock:
                p.is_paused = False
        with plotting_lock:
            # An old worker must not clear the state of a newer plot.
            if plot_thread is threading.current_thread():
                plot_elapsed_seconds = final_elapsed
                plot_remaining_seconds = final_remaining
                if plot_total_seconds is not None:
                    plot_remaining_seconds = 0.0
                plot_started_at = None
                plot_paused_at = None
                is_plotting = False
                plot_thread = None
                stop_event.clear()
                plot_event.set()  # reset to "running" state


# ----------------------------------------------------------------
#  flask routes
# ----------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    p = _get_pen()
    elapsed, remaining = _plot_timing()
    with plotting_lock:
        plotting = is_plotting or bool(plot_thread and plot_thread.is_alive())
    
    pen_state = "—"
    if p is not None:
        with p.state_lock:
            pen_state = "up" if p.current_z == 0 else "down"

    return jsonify({
        "connected": p is not None,
        "plotting": plotting,
        "paused": plotting and not plot_event.is_set(),
        "stop_requested": stop_event.is_set(),
        "pen": pen_state,
        "elapsed_seconds": elapsed,
        "remaining_seconds": remaining,
    })


@app.route("/api/devices")
def api_devices():
    """Return serial devices currently recognized by the host."""
    try:
        devices = []
        for port in sorted(list_ports.comports(), key=lambda item: item.device):
            label = port.description or "Unknown device"
            if port.manufacturer and port.manufacturer not in label:
                label = f"{label} ({port.manufacturer})"
            devices.append({
                "device": port.device,
                "label": label,
                "hwid": port.hwid,
            })
        return jsonify({"ok": True, "devices": devices})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "devices": []}), 500


@app.route("/api/connect", methods=["POST"])
def api_connect():
    global pen
    if _get_pen() is not None:
        return jsonify({"ok": False, "error": "Already connected"}), 400

    data = request.get_json(silent=True) or {}
    device = data.get("device")
    try:
        speed = _parse_speed(
            data.get("pen_up_speed", data.get("speed", DEFAULT_PEN_UP_SPEED)),
            "Pen-up speed",
            DEFAULT_PEN_UP_SPEED,
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    try:
        p = AutoPen(device_location=device, default_speed=speed)
        _set_pen(p)
        return jsonify({"ok": True})
    except Exception as e:
        print("SERIAL ERROR:", repr(e))
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/disconnect", methods=["POST"])
def api_disconnect():
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    if _plot_is_active():
        return jsonify({"ok": False, "error": "Stop plotting first"}), 400

    p.close()
    _set_pen(None)
    return jsonify({"ok": True})


@app.route("/api/pen-up", methods=["POST"])
def api_pen_up():
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400
    try:
        p.set_pen_height(0)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "pen": "up"})


@app.route("/api/pen-down", methods=["POST"])
def api_pen_down():
    global REMEMBER_PEN_HEIGHT
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400
    
    data = request.get_json(silent=True) or {}
    height = data.get("height", REMEMBER_PEN_HEIGHT)
    try:
        height = float(height)
        if not (0 <= height <= 9):
            return jsonify({"ok": False, "error": "Height must be between 0 and 9"}), 400
        REMEMBER_PEN_HEIGHT = height
        p.set_pen_height(height)
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid height"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "pen": "down"})


@app.route("/api/start", methods=["POST"])
def api_start():
    global is_plotting, plot_thread, plot_event, stop_event
    global plot_started_at, plot_total_seconds, plot_elapsed_seconds
    global plot_remaining_seconds, plot_paused_at, plot_paused_seconds

    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    data = request.get_json(silent=True) or {}
    svg_content = data.get("svg")
    offset_x = data.get("offset_x", 0)
    offset_y = data.get("offset_y", 0)
    if not svg_content:
        return jsonify({"ok": False, "error": "No SVG content"}), 400
    try:
        pen_up_speed = _parse_speed(
            data.get("pen_up_speed"), "Pen-up speed", DEFAULT_PEN_UP_SPEED
        )
        pen_down_speed = _parse_speed(
            data.get("pen_down_speed"), "Pen-down speed", DEFAULT_PEN_DOWN_SPEED
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    with plotting_lock:
        if is_plotting or bool(plot_thread and plot_thread.is_alive()):
            return jsonify({"ok": False, "error": "Already plotting"}), 400
        is_plotting = True
        plot_started_at = None
        plot_total_seconds = None
        plot_elapsed_seconds = 0.0
        plot_remaining_seconds = None
        plot_paused_at = None
        plot_paused_seconds = 0.0

    svg_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}.svg")
    with open(svg_path, 'w') as f:
        f.write(svg_content)

    plot_event.set()
    stop_event.clear()

    plot_thread = threading.Thread(
        target=_plot_worker,
        args=(
            svg_path,
            offset_x,
            offset_y,
            pen_up_speed,
            pen_down_speed,
        ),
        daemon=True,
    )
    plot_thread.start()

    return jsonify({"ok": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    global is_plotting, pen

    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    with plotting_lock:
        if not (is_plotting or bool(plot_thread and plot_thread.is_alive())):
            return jsonify({"ok": True, "message": "Not plotting"})

    stop_event.set()
    plot_event.set()  # unblock in case paused
    try:
        p.set_pen_height(0)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

    return jsonify({"ok": True})


@app.route("/api/pause", methods=["POST"])
def api_pause():
    global plot_paused_at
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    with plotting_lock:
        if not (is_plotting or bool(plot_thread and plot_thread.is_alive())):
            return jsonify({"ok": False, "error": "Not plotting"}), 400

    if not plot_event.is_set():
        return jsonify({"ok": True, "message": "Already paused"})

    plot_event.clear()
    with plotting_lock:
        if plot_started_at is not None and plot_paused_at is None:
            plot_paused_at = time.monotonic()
    try:
        p.pause()
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "pen": "up"})


@app.route("/api/resume", methods=["POST"])
def api_resume():
    global plot_paused_at, plot_paused_seconds
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    with plotting_lock:
        if not (is_plotting or bool(plot_thread and plot_thread.is_alive())):
            return jsonify({"ok": False, "error": "Not plotting"}), 400

    if plot_event.is_set():
        return jsonify({"ok": True, "message": "Not paused"})

    try:
        p.resume()
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    with plotting_lock:
        if plot_paused_at is not None:
            plot_paused_seconds += time.monotonic() - plot_paused_at
            plot_paused_at = None
    plot_event.set()
    return jsonify({"ok": True, "pen": "down"})


@app.route("/api/move", methods=["POST"])
def api_move():
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    data = request.get_json(silent=True) or {}
    x = data.get("x", 0)
    y = data.get("y", 0)
    speed = data.get("speed")

    try:
        is_homing = (float(x) == 0.0 and float(y) == 0.0)
        
        if is_homing:
            p.set_absolute_coordinate_mode()
            if speed:
                p.move_xy_variable_speed(0.0, 0.0, float(speed), update_current_speed=False)
            else:
                p.move_xy_constant_speed(0.0, 0.0)
        else:
            with p.state_lock:
                was_absolute = p.is_absolute_coordinate_mode
            
            if was_absolute:
                p.set_relative_coordinate_mode()
                
            if speed:
                p.move_xy_variable_speed(float(x), float(y), float(speed), update_current_speed=False)
            else:
                p.move_xy_constant_speed(float(x), float(y))
                
            if was_absolute:
                p.set_absolute_coordinate_mode()
                
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/home", methods=["POST"])
def api_home():
    p = _get_pen()
    if p is None:
        return jsonify({"ok": False, "error": "Not connected"}), 400

    with plotting_lock:
        if is_plotting or bool(plot_thread and plot_thread.is_alive()):
            return jsonify({"ok": False, "error": "Stop plotting first"}), 400

    try:
        p.set_pen_height(0)
        p.set_absolute_coordinate_mode()
        # Use a controlled feed move instead of G00 so the command is
        # honored consistently by GRBL-based iDraw controllers.
        p.move_xy_constant_speed(0.0, 0.0, speed=DEFAULT_PEN_UP_SPEED)
        p.wait_until_idle()
        return jsonify({"ok": True, "pen": "up"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ----------------------------------------------------------------
#  entry point
# ----------------------------------------------------------------

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
    # Bind to all interfaces so the UI can be opened using the Pi's LAN
    # address from another device (while remaining available on localhost).
    print(f"Starting PlotPy-Control Web UI on port {port}")
    app.run(host="0.0.0.0", port=port, debug=True, use_reloader=False)
