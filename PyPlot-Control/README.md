# PyPlot-Control — Web UI for iDraw Pen Plotter

A Flask-based web interface to control an iDraw H A0 or Bachin Draw pen plotter. Provides SVG upload, visual positioning on a virtual A-series bed, and full plot control (start/pause/resume/stop) with pen up/down and manual jogging. Select the machine profile before plotting so the coordinate origin is correct: iDraw uses a bottom-left origin, while Bachin Draw uses a top-left origin.

## How it works

`app.py` is a Flask server that imports `AutoPen` from `iDraw-Control/main.py` for serial communication with the plotter. SVG files are converted to G-code using `vpype` (via `vpype-settings.toml`) and executed line-by-line in a background thread with pause/stop support.

## Quick start

```bash
cd PyPlot-Control
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python app.py [port]
```

Python 3.13 is the supported runtime. The requirements file contains only
the packages used by this UI; vpype's runtime dependencies are installed
automatically, while its optional viewer dependencies are not needed.

The virtual environment supplies the `python` command after activation. If you
do not use a virtual environment, run `python3 app.py [port]` instead.

The default port is `3000`. Open `http://127.0.0.1:3000` in a browser, or use
the Raspberry Pi's LAN address from another device.

## Features

- **Connect / Disconnect** — serial connection to the plotter device
- **SVG upload** — drag & drop or file picker; auto-converts units to mm for vpype
- **Visual bed** — drag the uploaded SVG to position it on an A0-sized virtual bed; offset X/Y is sent to the plotter
- **Start / Pause / Resume / Stop** — threaded plot execution with pause (pen up) and stop (emergency lift)
- **Separate plot speeds** — configure pen-up and pen-down speeds in mm/min (50–18000); defaults are 18000 pen-up and 6000 pen-down
- **Pen controls** — pen up/down, configurable pen height (0–9)
- **Manual move** — jog X/Y axes, home to (0,0)
- **Status polling** — live connection, plotting, and pen state

## Dependencies

- Flask — web server
- pyserial — serial communication with the plotter
- vpype + vpype-gcode — SVG to G-code conversion
- tqdm — progress bar for raw G-code execution

## Tips

- Put the pen in the bottom-left corner of the bed before plotting
- vpype converts curves to line segments; run `linemerge` / `linesort` / `reloop` / `linesimplify` in advance for cleaner output
- The pen height range is 0 (up) to 9 (down); default drawing height is set via `REMEMBER_PEN_HEIGHT` in `app.py`
- Offsets are in mm; drag the SVG preview to set them visually
