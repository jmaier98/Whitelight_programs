"""
Agent tool definitions for the white-light microscope.

dispatch() returns either
  - dict  → plain JSON result
  - list  → multipart content [image blocks…, text block] (scans, camera, procedures)
"""
import json

import procedure_loader
from controller import MicroscopeController

_EMPTY = {"type": "object", "properties": {}, "required": []}


def _tool(name, description, properties=None, required=None):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": properties or {},
                             "required": required or []}}


TOOLS = [
    _tool("list_procedures",
          "List the saved measurement procedures (PDFs). Call this when the user asks to run "
          "or follow a named procedure or standard setup."),
    _tool("get_procedure",
          "Load a procedure by name: its written steps as text plus an image of every page "
          "(including reference images of good/bad results). Then carry out the steps in order.",
          {"name": {"type": "string", "description": "Procedure name from list_procedures"}},
          ["name"]),

    _tool("get_state",
          "Current microscope state: connected instruments, instruments that failed to open, "
          "and every setting (stage X/Y in µm, alignment offsets, delay in ps and mm, Z, "
          "wavelength, rotation mounts, gate voltages, photon-counter settings, Arduino states)."),
    _tool("list_instrument_controls",
          "List every single-value control in the Instrument Controls tab (e.g. 'X pos (µm)', "
          "'Delay (ps)', 'Top gate (V)', 'Waveplate angle (°)') with its current value."),
    _tool("list_instrument_buttons",
          "List the command buttons in the Instrument Controls tab (e.g. 'Reset alignment "
          "offsets', 'Ramp both gates to 0 V')."),
    _tool("set_instrument_control",
          "Set one control to a value and wait until it is there (like typing a value and "
          "pressing Go). Gate voltages are always ramped and abort (ramping BOTH gates to 0 V) "
          "if either gate leaks more than the gate current limit.",
          {"control": {"type": "string", "description": "Control label (case-insensitive)"},
           "value": {"type": "number"}},
          ["control", "value"]),
    _tool("press_instrument_button", "Press a command button in the Instrument Controls tab.",
          {"button": {"type": "string", "description": "Button label (case-insensitive)"}},
          ["button"]),

    _tool("get_1d_scan_settings",
          "Return every 1D Scan tab setting plus the available axes, measurements and the data "
          "channels the selected measurement produces."),
    _tool("set_1d_scan_settings",
          "Configure any subset of the 1D Scan tab. start/end/step (or custom=true with "
          "custom_values like '0, 1, 5'), averages = number of repeated scans, wait_s in "
          "SECONDS. All fields optional.",
          {"axis": {"type": "string"}, "measurement": {"type": "string"},
           "start": {"type": "number"}, "end": {"type": "number"}, "step": {"type": "number"},
           "custom": {"type": "boolean"}, "custom_values": {"type": "string"},
           "averages": {"type": "integer"}, "wait_s": {"type": "number"},
           "interleave": {"type": "boolean"},
           "line_cut_bg_start": {"type": "number"}, "line_cut_bg_end": {"type": "number"},
           "align_enabled": {"type": "boolean"}, "align_every_n": {"type": "integer"},
           "plot_1_channel": {"type": "string"}, "plot_2_channel": {"type": "string"},
           "averages_only": {"type": "boolean"},
           "device": {"type": "string"}, "pump_power": {"type": "string"},
           "pump_wavelength": {"type": "string"}, "probe_power": {"type": "string"},
           "probe_wavelength": {"type": "string"}, "notes": {"type": "string"},
           "folder": {"type": "string"}, "filename": {"type": "string"},
           "autosave": {"type": "boolean"}}),
    _tool("run_1d_scan",
          "Run the 1D scan with the current 1D Scan tab settings and wait. Returns a plot and, "
          "per data channel, min/max/mean of the average and the axis value at the maximum."),
    _tool("save_1d_scan", "Save the most recent 1D scan (.txt + .png).",
          {"filename": {"type": "string"}}),

    _tool("get_2d_scan_settings",
          "Return every 2D Scan tab setting plus the available axis names, measurement names "
          "and the data channels (data1…data9) the selected measurement produces. Call this "
          "before configuring a scan."),
    _tool("set_2d_scan_settings",
          "Configure any subset of the 2D Scan tab. X is the fast axis, Y the slow axis. "
          "Ranges are start/end/step; or set custom_x/custom_y with comma-separated values. "
          "For 'Gate line cut (TG, BG)' the axis values are the top gate and the back gate "
          "runs from line_cut_bg_start to line_cut_bg_end over the same points. "
          "wait_s is the wait per point in SECONDS. All fields optional.",
          {"x_axis": {"type": "string"}, "y_axis": {"type": "string"},
           "measurement": {"type": "string"},
           "x_start": {"type": "number"}, "x_end": {"type": "number"}, "x_step": {"type": "number"},
           "y_start": {"type": "number"}, "y_end": {"type": "number"}, "y_step": {"type": "number"},
           "averages": {"type": "integer", "description": "Number of full scans to average"},
           "wait_s": {"type": "number", "description": "Wait per point (s)"},
           "custom_x": {"type": "boolean"}, "custom_x_values": {"type": "string"},
           "custom_x_backgate_values": {"type": "string"},
           "custom_y": {"type": "boolean"}, "custom_y_values": {"type": "string"},
           "custom_y_backgate_values": {"type": "string"},
           "line_cut_bg_start": {"type": "number"}, "line_cut_bg_end": {"type": "number"},
           "align_before_each_scan": {"type": "boolean"},
           "align_every_n_rows": {"type": "boolean"}, "align_n": {"type": "integer"},
           "image_1_channel": {"type": "string", "description": "'data1'…'data9'"},
           "image_2_channel": {"type": "string", "description": "'data1'…'data9'"},
           "show_average": {"type": "boolean"},
           "device": {"type": "string"}, "pump_power": {"type": "string"},
           "pump_wavelength": {"type": "string"}, "probe_power": {"type": "string"},
           "probe_wavelength": {"type": "string"}, "notes": {"type": "string"},
           "folder": {"type": "string"}, "filename": {"type": "string"},
           "autosave": {"type": "boolean"}, "save_picture": {"type": "boolean"}}),
    _tool("run_2d_scan",
          "Run the 2D scan with the current 2D Scan tab settings and wait for it to finish. "
          "Returns a picture of the plots plus min/max/mean of every data channel. If autosave "
          "is on the data is saved automatically."),
    _tool("save_2d_scan",
          "Save the most recent 2D scan (.txt with full header incl. instrument state, plus "
          ".png). Never overwrites — a numeric suffix is added if needed.",
          {"filename": {"type": "string", "description": "Optional base filename (no extension)"}}),

    _tool("get_3d_scan_settings",
          "Return every 3D Scan tab setting plus the available axis names, measurement names "
          "and data channels. A 3D scan has X, Y and Z axes (each can be any axis); fast axis "
          "'X fast'/'Y fast' takes an XY image per Z layer, 'Z fast' sweeps Z at every XY point."),
    _tool("set_3d_scan_settings",
          "Configure any subset of the 3D Scan tab. Each axis takes start/end/step. wait_s and "
          "z_reset_s are in SECONDS. All fields optional.",
          {"fast_axis": {"type": "string", "description": "'X fast', 'Y fast' or 'Z fast'"},
           "z_axis": {"type": "string"}, "x_axis": {"type": "string"}, "y_axis": {"type": "string"},
           "z_start": {"type": "number"}, "z_end": {"type": "number"}, "z_step": {"type": "number"},
           "x_start": {"type": "number"}, "x_end": {"type": "number"}, "x_step": {"type": "number"},
           "y_start": {"type": "number"}, "y_end": {"type": "number"}, "y_step": {"type": "number"},
           "measurement": {"type": "string"},
           "wait_s": {"type": "number"}, "z_reset_s": {"type": "number"},
           "line_cut_bg_start": {"type": "number"}, "line_cut_bg_end": {"type": "number"},
           "align_enabled": {"type": "boolean"},
           "align_every_n": {"type": "integer", "description": "Align every N XY points"},
           "display_channel": {"type": "string", "description": "'data1'…'data9'"},
           "image_view": {"type": "string", "description": "'Selected Z layer' or 'Mean over Z'"},
           "folder": {"type": "string"}, "filename": {"type": "string"},
           "notes": {"type": "string"}, "autosave": {"type": "boolean"}}),
    _tool("run_3d_scan",
          "Run the 3D scan with the current 3D Scan tab settings and wait for it to finish. "
          "Returns a picture of the plots plus min/max/mean of the displayed channel. Check the "
          "'size' from get_3d_scan_settings first — 3D scans can take hours."),
    _tool("save_3d_scan", "Save the most recent 3D scan (.txt, .npz cube, .png).",
          {"filename": {"type": "string"}}),

    _tool("get_4d_scan_settings",
          "Return every 4D Scan tab setting plus available axes, measurements, channels and map "
          "reductions. A 4D scan is a spatial map (outer X, Y) with a full inner 2D scan over "
          "two other axes (A, B — e.g. delay time and waveplate angle) at every pixel."),
    _tool("set_4d_scan_settings",
          "Configure any subset of the 4D Scan tab. Each axis takes start/end/step. wait_s and "
          "inner_reset_s are in SECONDS. repeats = number of times the whole 4D scan is "
          "repeated for averaging. All fields optional.",
          {"spatial_fast_axis": {"type": "string", "description": "'X fast' or 'Y fast'"},
           "inner_fast_axis": {"type": "string", "description": "'A fast' or 'B fast'"},
           "x_axis": {"type": "string"}, "y_axis": {"type": "string"},
           "a_axis": {"type": "string"}, "b_axis": {"type": "string"},
           "x_start": {"type": "number"}, "x_end": {"type": "number"}, "x_step": {"type": "number"},
           "y_start": {"type": "number"}, "y_end": {"type": "number"}, "y_step": {"type": "number"},
           "a_start": {"type": "number"}, "a_end": {"type": "number"}, "a_step": {"type": "number"},
           "b_start": {"type": "number"}, "b_end": {"type": "number"}, "b_step": {"type": "number"},
           "interleave_a": {"type": "boolean",
                            "description": "Visit A as -3,-1,1,3,2,0,-2 (coarse pass first)"},
           "interleave_b": {"type": "boolean"},
           "measurement": {"type": "string"},
           "wait_s": {"type": "number"}, "inner_reset_s": {"type": "number"},
           "repeats": {"type": "integer"},
           "line_cut_bg_start": {"type": "number"}, "line_cut_bg_end": {"type": "number"},
           "align_enabled": {"type": "boolean"}, "align_every_n": {"type": "integer"},
           "align_basis": {"type": "string", "description": "'spatial pixels' or 'inner points'"},
           "display_channel": {"type": "string"},
           "map_reduction": {"type": "string",
                             "description": "'mean','max','min','peak-to-peak','std','at (A idx, B idx)'"},
           "pick_a_index": {"type": "integer"}, "pick_b_index": {"type": "integer"},
           "show_average": {"type": "boolean"}, "follow_live_pixel": {"type": "boolean"},
           "folder": {"type": "string"}, "filename": {"type": "string"},
           "notes": {"type": "string"}, "autosave": {"type": "boolean"}}),
    _tool("run_4d_scan",
          "Run the 4D scan with the current settings and wait for it to finish. Returns a "
          "picture (spatial map + inner scan of the last pixel) and min/max/mean of the "
          "displayed channel. Total points = Nx*Ny*Na*Nb*repeats — check 'size' first."),
    _tool("save_4d_scan", "Save the most recent 4D scan (.txt, .npz cube, .png).",
          {"filename": {"type": "string"}}),

    _tool("get_alignment_settings",
          "Return the Alignment tab settings: cut start position, directions, distances, fit "
          "model, target position, and the current origin and X/Y offsets."),
    _tool("set_alignment_settings", "Configure any subset of the Alignment tab settings.",
          {"x_init_um": {"type": "number"}, "y_init_um": {"type": "number"},
           "x_direction": {"type": "string", "description": "'right' or 'left'"},
           "y_direction": {"type": "string", "description": "'down' or 'up'"},
           "x_distance_um": {"type": "number"}, "y_distance_um": {"type": "number"},
           "fit_model": {"type": "string",
                         "description": "'double sigmoid (hat)' or 'single sigmoid (step)'"},
           "hat_width_um": {"type": "number"}, "settle_s": {"type": "number"},
           "move_to_target": {"type": "boolean"},
           "x_target_um": {"type": "number"}, "y_target_um": {"type": "number"}}),
    _tool("run_alignment",
          "Sweep across the feature in X and Y with lock-in 1, fit each cut, and either set "
          "the reference origin (set_origin=true) or measure the drift from it and store it as "
          "the X/Y offset applied to every later stage move.",
          {"set_origin": {"type": "boolean", "default": False}}),

    _tool("get_gate_settings",
          "Return the Gate Breakdown tab settings and both gates' present voltage and output "
          "state, compliance, the sweep parameters and the last breakdown voltage."),
    _tool("set_gate_settings",
          "Configure any subset of the Gate Breakdown tab. Compliance values are sent to the "
          "Keithleys immediately. All fields optional.",
          {"sweep_gate": {"type": "string", "description": "'top' or 'back'"},
           "v_start": {"type": "number"}, "v_end": {"type": "number"},
           "v_step": {"type": "number"}, "dwell_ms": {"type": "integer"},
           "abort_current_a": {"type": "number",
                               "description": "Stop when |I| of EITHER gate reaches this (A)"},
           "ramp_down_v_per_s": {"type": "number"},
           "top_compliance_a": {"type": "number"}, "back_compliance_a": {"type": "number"},
           "log_scale": {"type": "boolean"},
           "folder": {"type": "string"}, "filename": {"type": "string"}}),
    _tool("set_gate_voltage",
          "Ramp the top or back gate to a voltage and wait until it is there (never jumps).",
          {"gate": {"type": "string", "description": "'top' or 'back'"},
           "volts": {"type": "number"}},
          ["gate", "volts"]),
    _tool("run_gate_sweep",
          "Run a breakdown sweep with the current Gate Breakdown settings and wait. Stops when "
          "either gate's |I| reaches the abort current or the source hits compliance, then "
          "ALWAYS ramps the swept gate back to 0 V. Returns an I-V plot and the breakdown "
          "voltage (null if none)."),
    _tool("save_gate_sweep", "Save the most recent gate sweep (.txt + .png).",
          {"filename": {"type": "string"}}),

    _tool("get_webcam_state",
          "Return the Webcam tab state: camera on/off, stage X/Y (µm) and Z (mm) positions, "
          "jog step sizes, and the Arduino hardware (shutter, pellicle, beam splitter, LED, "
          "steering motor step counts) with the valid action names."),
    _tool("webcam_jog",
          "Jog the sample stage while watching the camera: axis 'x' or 'y' (µm, ESP301 "
          "stage) or 'z' (mm, Z stage), direction '+' or '-', count steps of the Webcam tab's "
          "step size (or give step explicitly). Waits until the move is done. Use "
          "capture_camera_frame afterwards to see the result.",
          {"axis": {"type": "string"}, "direction": {"type": "string"},
           "count": {"type": "integer", "default": 1},
           "step": {"type": "number", "description": "Optional step (µm for x/y, mm for z)"}},
          ["axis", "direction"]),
    _tool("arduino_action",
          "Run one Arduino action: open_shutter, close_shutter, insert_pellicle, "
          "remove_pellicle, insert_bs, remove_bs, release_a, release_b.",
          {"action": {"type": "string"}}, ["action"]),
    _tool("move_steering_motor",
          "Move a beam-steering motor by a number of steps: motor 'A' = vertical, "
          "'B' = horizontal. Negative steps move the other way.",
          {"motor": {"type": "string"}, "steps": {"type": "integer"}}, ["motor", "steps"]),
    _tool("set_led", "Set the illumination LED brightness (0-255).",
          {"brightness": {"type": "integer"}}, ["brightness"]),
    _tool("capture_camera_frame",
          "Capture one frame from the sample camera and return it as an image so you can see "
          "the sample (works whether or not the live view is on)."),

    _tool("get_focus_settings",
          "Return the Find Focus tab settings: the line cut (direction +X/-X/+Y/-Y, start "
          "position, length and speed in µm, lock-in signal), the Z search (start, rough/fine "
          "heights and steps in mm), the Z max height and the last result."),
    _tool("set_focus_settings",
          "Configure any subset of the Find Focus tab. The cut starts at (start_x_um, "
          "start_y_um) and runs cut_length_um in cut_direction; it must cross ONE edge (e.g. an "
          "electrode edge). All fields optional.",
          {"cut_direction": {"type": "string",
                             "description": "'+X' (right), '-X' (left), '+Y' (up) or '-Y' (down)"},
           "start_x_um": {"type": "number"}, "start_y_um": {"type": "number"},
           "cut_length_um": {"type": "number", "description": "Cut length (µm, positive)"},
           "cut_speed_um_s": {"type": "number"}, "signal": {"type": "string"},
           "z_start_mm": {"type": "number"}, "rough_heights": {"type": "integer"},
           "rough_step_mm": {"type": "number"}, "fine_heights": {"type": "integer"},
           "fine_step_mm": {"type": "number"}, "settle_s": {"type": "number"},
           "folder": {"type": "string"}, "filename": {"type": "string"}}),
    _tool("run_find_focus",
          "Run the focus search (rough then fine Z, a stage line cut across the edge at each "
          "height, sigmoid fit, smallest 25-75 % edge width wins) and move Z to the best "
          "focus. Returns the best Z, the spot size and a picture of the cuts and the "
          "spot-size-vs-Z curve."),
    _tool("save_focus", "Save the focus search (spot size vs Z, .txt + .png).",
          {"filename": {"type": "string"}}),

    _tool("get_temperature_settings",
          "Return the Temperature tab state (Lakeshore 335): latest temperature (K), heater "
          "output (%), setpoint, heater range and mode, PID, and the settle rule used by "
          "'Set and wait' and the 'Temperature (K)' scan axis."),
    _tool("set_temperature",
          "Set the temperature setpoint (K) and WAIT until the sample has settled there "
          "(within the settle tolerance for the settle time). Can take many minutes.",
          {"kelvin": {"type": "number"}}, ["kelvin"]),
    _tool("set_temperature_settings",
          "Change heater range ('off','low','medium','high'), heater mode ('closed loop' or "
          "'manual' with manual_output_percent), PID ([P, I, D]), the settle rule, and the "
          "background temperature monitoring (monitoring_paused pauses it now; "
          "pause_during_scans pauses it automatically while any scan, sweep, alignment or "
          "focus search runs). All fields optional.",
          {"heater_range": {"type": "string"}, "heater_mode": {"type": "string"},
           "manual_output_percent": {"type": "number"},
           "pid": {"type": "array", "items": {"type": "number"}},
           "settle_tolerance_k": {"type": "number"}, "settle_time_s": {"type": "number"},
           "settle_timeout_s": {"type": "number"},
           "monitoring_paused": {"type": "boolean"}, "pause_during_scans": {"type": "boolean"}}),
    _tool("save_temperature_log", "Save the recorded temperature/heater log to a .txt file.",
          {"filename": {"type": "string"}}),

    _tool("get_powermeter_settings",
          "Return the Power Meter tab state (Thorlabs PM16, placed in the beam by hand): "
          "whether the live reading is running, the last live power (µW), wavelength (nm), "
          "range, and the integration time (ms) every reading averages over."),
    _tool("set_powermeter_settings",
          "Change the power meter: wavelength_nm (calibration wavelength), range ('AUTO' or "
          "the largest expected power in µW), integration_ms (averaging time per reading, "
          "also used by the 'Power meter' scan measurement), live (true starts the live "
          "reading, false stops it), pause_during_scans. All fields optional.",
          {"wavelength_nm": {"type": "number"}, "range": {"type": "string"},
           "integration_ms": {"type": "number"}, "live": {"type": "boolean"},
           "pause_during_scans": {"type": "boolean"}}),
    _tool("read_power",
          "Take one power reading (µW), averaged over the integration time. The power meter "
          "is placed by hand, so the reading is only meaningful when the operator has put it "
          "in the beam."),

    _tool("get_log", "Return the last N controller log lines.",
          {"last_n": {"type": "integer", "default": 20}}),
]


def _image_result(png_b64: str, payload) -> list:
    return [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
        {"type": "text", "text": json.dumps(payload, default=str)},
    ]


def _settings_result(warnings, applied) -> dict:
    out = {"status": "ok", "applied": applied}
    if warnings:
        out["warnings"] = warnings
    return out


def dispatch(controller: MicroscopeController, name: str, args: dict, tabs: dict | None = None):
    tabs = tabs or {}
    controller.clear_stop()

    def tab(key, label):
        t = tabs.get(key)
        if t is None:
            raise LookupError(f"{label} tab not available")
        return t

    try:
        match name:
            case "list_procedures":
                return {"procedures": procedure_loader.list_procedures()}
            case "get_procedure":
                images, text = procedure_loader.load_procedure(args["name"])
                blocks = [{"type": "image", "source": {"type": "base64",
                           "media_type": "image/png", "data": b}} for b in images]
                return blocks + [{"type": "text", "text": text}]

            case "get_state":
                return controller.get_state()
            case "list_instrument_controls":
                return {"controls": tab("controls", "Instrument Controls").list_controls()}
            case "list_instrument_buttons":
                return {"buttons": tab("controls", "Instrument Controls").list_buttons()}
            case "set_instrument_control":
                label = tab("controls", "Instrument Controls").set_control(
                    args["control"], float(args["value"]))
                return {"status": "ok", "control": label, "value": args["value"]}
            case "press_instrument_button":
                return {"status": "ok", **tab("controls", "Instrument Controls")
                        .press_button(args["button"])}

            case "get_2d_scan_settings":
                return tab("2d_scan", "2D Scan").get_settings()
            case "set_2d_scan_settings":
                return _settings_result(tab("2d_scan", "2D Scan").apply_settings(args), args)
            case "run_2d_scan":
                res = tab("2d_scan", "2D Scan").run_scan_blocking()
                if "error" in res:
                    return res
                return _image_result(res["png_b64"], res["stats"])
            case "save_2d_scan":
                return {"status": "saved",
                        "path": tab("2d_scan", "2D Scan").save_data(args.get("filename") or None)}

            case "get_1d_scan_settings":
                return tab("1d_scan", "1D Scan").get_settings()
            case "set_1d_scan_settings":
                return _settings_result(tab("1d_scan", "1D Scan").apply_settings(args), args)
            case "run_1d_scan":
                res = tab("1d_scan", "1D Scan").run_scan_blocking()
                if "error" in res:
                    return res
                return _image_result(res["png_b64"], res["stats"])
            case "save_1d_scan":
                return {"status": "saved",
                        "path": tab("1d_scan", "1D Scan").save_data(args.get("filename") or None)}

            case "get_3d_scan_settings" | "get_4d_scan_settings":
                key = name[4:6]
                return tab(f"{key}_scan", f"{key.upper()} Scan").get_settings()
            case "set_3d_scan_settings" | "set_4d_scan_settings":
                key = name[4:6]
                return _settings_result(
                    tab(f"{key}_scan", f"{key.upper()} Scan").apply_settings(args), args)
            case "run_3d_scan" | "run_4d_scan":
                key = name[4:6]
                res = tab(f"{key}_scan", f"{key.upper()} Scan").run_scan_blocking()
                if "error" in res:
                    return res
                return _image_result(res["png_b64"], res["stats"])
            case "save_3d_scan" | "save_4d_scan":
                key = name[5:7]
                return {"status": "saved", "path": tab(f"{key}_scan", f"{key.upper()} Scan")
                        .save_data(args.get("filename") or None)}

            case "get_alignment_settings":
                return tab("alignment", "Alignment").get_settings()
            case "set_alignment_settings":
                return _settings_result(tab("alignment", "Alignment").apply_settings(args), args)
            case "run_alignment":
                return tab("alignment", "Alignment").run_alignment_blocking(
                    bool(args.get("set_origin", False)))

            case "get_gate_settings":
                return tab("gate_breakdown", "Gate Breakdown").get_settings()
            case "set_gate_settings":
                return _settings_result(
                    tab("gate_breakdown", "Gate Breakdown").apply_settings(args), args)
            case "set_gate_voltage":
                return tab("gate_breakdown", "Gate Breakdown").set_gate_voltage_blocking(
                    args["gate"], float(args["volts"]))
            case "run_gate_sweep":
                res = tab("gate_breakdown", "Gate Breakdown").run_sweep_blocking()
                if "error" in res:
                    return res
                return _image_result(res["png_b64"], res["stats"])
            case "save_gate_sweep":
                return {"status": "saved", "path": tab("gate_breakdown", "Gate Breakdown")
                        .save_data(args.get("filename") or None)}

            case "get_webcam_state":
                return tab("webcam", "Webcam").get_settings()
            case "webcam_jog":
                return tab("webcam", "Webcam").jog(args["axis"], args["direction"],
                                                    int(args.get("count", 1)), args.get("step"))
            case "arduino_action":
                return tab("webcam", "Webcam").run_action(str(args["action"]))
            case "move_steering_motor":
                return tab("webcam", "Webcam").move_motor(str(args["motor"]), int(args["steps"]))
            case "set_led":
                return tab("webcam", "Webcam").set_led(int(args["brightness"]))
            case "capture_camera_frame":
                b64 = tab("webcam", "Webcam").capture_frame_b64()
                if b64 is None:
                    return {"error": "Could not capture a frame (no camera?)"}
                return _image_result(b64, {"status": "Camera frame captured."})

            case "get_focus_settings":
                return tab("find_focus", "Find Focus").get_settings()
            case "set_focus_settings":
                return _settings_result(tab("find_focus", "Find Focus").apply_settings(args), args)
            case "run_find_focus":
                res = tab("find_focus", "Find Focus").run_find_focus_blocking()
                if "error" in res:
                    return res
                png = res.pop("png_b64")
                return _image_result(png, res)
            case "save_focus":
                return {"status": "saved", "path": tab("find_focus", "Find Focus")
                        .save_data(args.get("filename") or None)}

            case "get_temperature_settings":
                return tab("temperature", "Temperature").get_settings()
            case "set_temperature":
                return tab("temperature", "Temperature").set_temperature_blocking(float(args["kelvin"]))
            case "set_temperature_settings":
                return _settings_result(tab("temperature", "Temperature").apply_settings(args), args)
            case "save_temperature_log":
                return {"status": "saved", "path": tab("temperature", "Temperature")
                        .save_data(args.get("filename") or None)}

            case "get_powermeter_settings":
                return tab("powermeter", "Power Meter").get_settings()
            case "set_powermeter_settings":
                return _settings_result(tab("powermeter", "Power Meter").apply_settings(args), args)
            case "read_power":
                return tab("powermeter", "Power Meter").read_power()

            case "get_log":
                return {"log": controller.get_log(int(args.get("last_n", 20)))}
            case _:
                return {"error": f"Unknown tool: {name}"}
    except (KeyError, LookupError, ValueError, RuntimeError, FileNotFoundError) as e:
        return {"error": str(e)}
