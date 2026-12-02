# White-light microscope: agentic control

The same layout as `HRRWLPP/Master program v2 (AGENTIC)` (tabs, a controller, an agent
panel, a context file), built for the white-light microscope's own hardware. It
covers what `TwoDscan.py`, `arduino_control_v2.py` and `Gate_testing_breakdown.py` did.

Run it with:

```
python main.py
```

## Layout

| File / folder | What it is |
|---|---|
| `main.py` | Main window: tabs on top, agent panel (task box, chat, full log) below |
| `controller.py` | One API for the tabs and the agent: stage moves with alignment offsets, ps→mm delay, gate ramps that watch both gates, every scan axis and measurement |
| `microscope_state.py` | The state variable. Every driver writes what it just set into it. It is saved to `microscope_state.json` and copied into the header of every data file |
| `instrument_manager.py` | Opens each instrument. **The `INSTRUMENTS` table at the top holds every port/address**; edit it when the setup changes, or set an entry to `False` to skip hardware that is not installed |
| `agent_tools.py`, `agent_worker.py` | Tools the agent can call, and the Ollama loop (server address at the top of `agent_worker.py`) |
| `context.txt` | Operator norms the agent reads, one `[Section]` per tab (editable in the Context / Norms tab) |
| `drivers/` | ESP301 (COM7), BTT rotation mounts (COM4), SP2500 (COM5), MLJ050 Z stage (COM8), Arduino (COM3), three SR830 lock-ins (GPIB 8, 7, 26), SR400 photon counter (GPIB 23), Keithley top gate (GPIB 24) and back gate (GPIB 22), Lakeshore 335 (GPIB 12), Thorlabs PM16 power meter (USB) |
| `tabs/` | Instrument Controls, 1D Scan, 2D Scan, 3D Scan, 4D Scan, Alignment, Find Focus, Gate Breakdown, Temperature, Power Meter, Webcam |
| `helpers/` | Electrode fitter (copied from `v2 controls`), the state header writer, and `scan_common.py` (shared by the scan tabs) |
| `procedures/` | PDFs of standard procedures the agent can follow (needs `pip install pymupdf`) |

## Differences from the old programs

- **Saved 2D data** keeps the old column order (`Scan_Number Y X data…`, all header lines
  start with `#`), so `datavisualizerv2.py` still reads it. There are now 9 data columns
  (the 4-channel dichroism needs 9), unmeasured points are `nan` instead of `0`, and the
  header also lists the full instrument state.
- **Gate breakdown sweep** now really ramps the gate back to 0 V. The old code only wrote the
  first point of the ramp, which left the gate biased.
- **Y pos retry**: the old 2D scan retried a failed Y move by moving X. That is fixed.
- **Keithleys** stay connected instead of reconnecting on every command, and their output is
  not switched on or reset when the program starts.
- **Not carried over**: the `Delay time (ps)_yaxis` axes (they drove ESP axis 2, the sample Y
  stage, as a delay line), the unused polarisation sweep, and the old `Reverse delay time`
  axis. Its formula was the same as `Delay time (ps)` but it waited for the stage; that is
  now `Delay time (ps), wait for stage`.
- **Camera** opens with DirectShow (`cv2.CAP_DSHOW`), like the new microscope's webcam tab,
  instead of OpenCV's slow Windows default. It starts off; press "Camera on" in the
  Webcam tab.

## Z max height

"Z max height (mm)" in the Instrument Controls tab is the highest Z the program will move the
Z stage to; set it for each configuration of the instrument (default 48 mm, the stage travel).
It is saved in the state and every data file header. Any Z move above it is refused with a
pop-up and the stage does not move: the Instrument Controls Z entry, Webcam jogs and Go box,
the agent, and every scan tab (a scan whose Z range goes above it is refused before it starts).

## Find Focus tab

The new microscope's focus routine with this microscope's stage line cuts. At each Z height the
stage goes to the cut start, then one ESP301 axis is sent to the end (cut direction +X, -X, +Y or
-Y, i.e. right, left, up or down) at a slow speed while its
position is polled continuously and the lock-in read at every poll (the same method as the
alignment routine). A sigmoid fit gives the spot size (25 %–75 % edge width). Rough heights from
Z start, then fine heights around the best one; Z then goes back to the start and up to the best
height (same approach direction, to cancel backlash). The search is refused before it starts if
it would go above the Z max height.

## Temperature tab

Lakeshore 335 (GPIB 12, input A, heater output 1), as in the old `temperature_control_v2`:
live temperature and heater plot, setpoint, "Set and wait" (waits until the temperature has
settled), heater range, closed-loop PID or manual output %, PID values, and saving the log.
The background reads (once per "Read every" interval) can be paused by hand, and by default
pause automatically while any scan, gate sweep, alignment or focus search runs (the plot shows
a gap), so they add no GPIB traffic during measurements. Scans get a "Temperature (K)" axis that waits to settle at each point, and "Temperature" /
"deltaR/R and temperature" measurements. Nothing on the controller is changed at startup.
(The old program's manual-heater commands are not Model 335 commands; this uses OUTMODE/MOUT.)

## Power Meter tab

The new microscope's Thorlabs PM16 driver. The meter is placed in the beam by hand (no rail), and
there are no power tuners (not enough rotation mounts). Start / Stop the live reading (big readout
and rolling plot); set the wavelength (nm), the range (auto, or the largest power you expect in
µW) and the **integration time (ms)**: every reading averages the power for that long (default
100 ms). The scan tabs get a **"Power meter"** measurement (columns `P (µW)`, `P std (µW)`) that uses
the same integration time. The live view pauses automatically while a scan runs (untick to keep
it going). Wavelength, range and integration time are in the state and every data file header,
and are put back on the meter at startup.

The meter is found by searching USB (NI-VISA, then pyvisa-py if installed) for a PM16; the address
found is remembered. It must be plugged in when the program starts. Changes from the new
microscope's driver: wavelength uses `SENS:CORR:WAV` and auto range `SENS:POW:RANG:AUTO ON`
(the documented Thorlabs commands).

## Webcam tab (was the Arduino tab)

The camera (with a crosshair you can move by clicking or dragging on the image) beside jog controls for the sample
stage X/Y (ESP301, µm; this microscope has no galvo, the stage moves the spot) and the Z stage
(MLJ050, mm): arrow buttons with a choice of step, absolute Go boxes, and keyboard jogging
(click the camera, then arrows = X/Y, Page Up/Down = Z, Shift = 10× step). Quick repeated clicks
add up and the stage goes straight to the final position. "invert" boxes flip X or Y so the
spot moves the way the arrow points on the image. The Arduino shutter, pellicle, beam splitter,
LED and steering motors are on the same tab.

## 1D Scan

One axis against any measurement, averaged over repeated scans (individual scans shown faintly,
the average in bold, or the average only), with interleaved order, custom values and alignment.
Saves `.txt` with columns `ScanNumber X data…` (as the old OneDscanv6) plus `.png`.

## 3D and 4D scans

Modelled on the new microscope's tabs, using this microscope's axes and 9-channel measurements.

- **3D Scan**: X, Y, Z axes; 'X fast' / 'Y fast' (an XY image per Z layer) or 'Z fast' (a Z sweep at
  every XY point). Shows the XY image of a chosen Z layer (or the mean over Z) and the Z profile
  of a clicked pixel. Saves `.txt` (columns `Z Y X data…`), `.npz` (the full cube) and `.png`.
- **4D Scan**: a spatial X/Y map with a full inner A/B scan at every pixel, repeated for averaging,
  optional interleaved inner order, and alignment every N pixels or N inner points. Shows the map
  (mean / max / min / peak-to-peak / std / value at one A,B index) and the inner scan of the live
  or clicked pixel. Saves `.txt` (columns `Scan_Number Y X B A data…`), `.npz` and `.png`.

Both show the scan size and the minimum time it will take before you start.

## Startup with missing instruments

Every instrument has to answer a short query (`*IDN?`, the ESP301 `VE?`, the SP2500 `?NM`,
the SR400 `QA`) before it counts as present, because a GPIB address or COM port can open
with nothing behind it. Each lock-in is checked on its own. Missing instruments are listed:

- in the console, as a table with the reason and how long each check took
- in the window's status bar (orange if anything is missing; hover for the table)
- in the agent's full log, and in `get_state`, so the agent knows too

Their controls are greyed out, and axes and measurements that need them are not offered
(for example, without lock-in 3, "Lockin 3" and "Photocurrent and R" disappear).

The Z stage homes itself at startup if it is not already homed, which can take up to a
minute; the old TwoDscan did the same.
