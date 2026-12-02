"""
AgentWorker — runs the local Ollama agent loop in a QThread so the GUI stays live.

Connects to an Ollama server over HTTP (no Anthropic API key required).
Configure OLLAMA_IP, OLLAMA_PORT, and OLLAMA_MODEL below.

Signals
-------
agent_message  : str            raw reasoning text (→ full log)
tool_called    : (str, str)     (tool_name, compact_result) (→ full log)
turn_summary   : (int, str)     (turn_number, summary) (→ chat box)
finished       : str            final conclusion
error          : str            error message
"""

import json
import requests
from PyQt6.QtCore import QThread, pyqtSignal

from controller import MicroscopeController
from agent_tools import TOOLS, dispatch

# ── Configuration — edit these to match your Ollama server ───────────────────
OLLAMA_IP      = "10.82.5.167"
OLLAMA_PORT    = 11434
OLLAMA_MODEL   = "gemma4:26b"
OLLAMA_NUM_CTX = 32768  # context window (tokens) requested on every call.
                        # Matches the server's OLLAMA_CONTEXT_LENGTH and the new
                        # microscope's program, which share the server: a request for a
                        # different size makes Ollama reload the model. To raise it, change
                        # the server and both programs together.
                        # When the conversation outgrows this, Ollama drops the oldest
                        # messages; the full log shows how much is used each turn.
BASE_URL       = f"http://{OLLAMA_IP}:{OLLAMA_PORT}"

SYSTEM_PROMPT = """\
You are an AI agent controlling the white-light scanning microscope. You have tools to \
read the instrument state, set single instrument controls (sample stage X/Y in µm, delay \
line in ps or mm, Z stage, spectrometer wavelength, waveplates and rotation mounts, top \
and back gate voltages, photon-counter settings), run 1D, 2D, 3D and 4D scans with any axis \
against any other (a 4D scan is a spatial map with a full inner 2D scan at every pixel), \
align to a feature (electrode) to correct stage drift, find focus, run gate breakdown sweeps, \
operate the Arduino beam-path hardware (shutter, pellicle, beam splitter, LED, steering \
motors), look through the sample camera while jogging the stage X/Y and Z, \
control the sample temperature (Lakeshore 335), and read the power meter (placed in the \
beam by hand).

If the user asks to run, set up, or follow a named procedure or standard setup, first \
call list_procedures, then get_procedure to load the written steps and reference images. \
Follow the steps in order and compare each result against the reference images.

After every set of tool calls, include a short (1-3 sentence) plain-English summary \
of what you just did and what you found. This is shown live to the operator.

Be methodical: call get_2d_scan_settings before configuring a scan so you use valid \
axis and measurement names. Gates are delicate devices: never change a gate voltage the \
operator did not ask for. When a scan is complete, report the key result (range, shape, \
notable features)."""


def _to_ollama_tools(anthropic_tools: list) -> list:
    """Convert Anthropic-format tool definitions to Ollama/OpenAI function format."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in anthropic_tools
    ]


class AgentWorker(QThread):
    agent_message = pyqtSignal(str)
    tool_called   = pyqtSignal(str, str)   # (tool_name, compact_result)
    turn_summary  = pyqtSignal(int, str)   # (turn#, summary)
    finished      = pyqtSignal(str)
    error         = pyqtSignal(str)
    context_used  = pyqtSignal(int, int)    # (tokens in the prompt this turn, window size)

    def __init__(self, controller: MicroscopeController, task: str,
                 context: str = "", tabs: dict | None = None, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.task = task
        self.context = context.strip()
        self.tabs = tabs or {}
        self._stop_requested = False

    def stop(self):
        self._stop_requested = True

    def run(self):
        ollama_tools = _to_ollama_tools(TOOLS)

        system = SYSTEM_PROMPT
        if self.context:
            system += f"\n\n---\nOPERATOR CONTEXT & NORMS\n{self.context}\n---"

        messages = [
            {"role": "system", "content": system},
            {"role": "user",   "content": self.task},
        ]
        max_turns = 30

        for turn_num in range(1, max_turns + 1):
            if self._stop_requested:
                self.finished.emit("Agent stopped by user.")
                return

            # ── Call Ollama ───────────────────────────────────────────────────
            try:
                resp = requests.post(
                    f"{BASE_URL}/api/chat",
                    json={"model": OLLAMA_MODEL, "messages": messages,
                          "tools": ollama_tools, "stream": False,
                          "options": {"num_ctx": OLLAMA_NUM_CTX}},
                    timeout=300,
                )
                resp.raise_for_status()
                data = resp.json()
            except requests.RequestException as e:
                self.error.emit(f"Ollama connection error: {e}")
                return

            # Ollama reports how many tokens the prompt (whole conversation) took.
            if isinstance(data.get("prompt_eval_count"), int):
                self.context_used.emit(data["prompt_eval_count"], OLLAMA_NUM_CTX)

            msg         = data.get("message", {})
            text        = (msg.get("content") or "").strip()
            tool_calls  = msg.get("tool_calls") or []

            if text:
                self.agent_message.emit(text)

            # ── No tool calls → agent is done ─────────────────────────────────
            if not tool_calls:
                conclusion = text or "Task complete."
                self.turn_summary.emit(turn_num, conclusion)
                self.finished.emit(conclusion)
                return

            # ── Record assistant turn ─────────────────────────────────────────
            assistant_record = {"role": "assistant", "content": text}
            if tool_calls:
                assistant_record["tool_calls"] = tool_calls
            messages.append(assistant_record)

            # ── Execute tools ─────────────────────────────────────────────────
            tool_results_msgs = []
            pending_images: list[str] = []
            tool_names: list[str] = []

            for tc in tool_calls:
                if self._stop_requested:
                    self.finished.emit("Agent stopped by user.")
                    return

                fn   = tc.get("function", {})
                name = fn.get("name", "")
                raw  = fn.get("arguments", {})
                args = raw if isinstance(raw, dict) else json.loads(raw)

                try:
                    result = dispatch(self.controller, name, args, tabs=self.tabs)
                except Exception as e:
                    result = {"error": str(e)}

                if isinstance(result, list):
                    # Multipart (image + text): extract pieces
                    text_part = next(
                        (b["text"] for b in result if b.get("type") == "text"), ""
                    )
                    for b in result:
                        if b.get("type") == "image":
                            pending_images.append(b["source"]["data"])
                    compact = text_part[:200] + ("…" if len(text_part) > 200 else "")
                    content = text_part
                else:
                    content = json.dumps(result)
                    compact = content[:200] + ("…" if len(content) > 200 else "")

                self.tool_called.emit(name, compact)
                tool_names.append(name)
                tool_results_msgs.append({"role": "tool", "content": content})

            messages.extend(tool_results_msgs)

            # Send images as a follow-up user message so the model can see them
            if pending_images:
                if "get_procedure" in tool_names:
                    caption = (
                        f"{len(pending_images)} procedure page(s) attached. These are the "
                        "written instructions and reference images for the requested setup. "
                        "Study them — including any 'good vs bad' example images — then carry "
                        "out the steps in order using your tools."
                    )
                elif "capture_camera_frame" in tool_names:
                    caption = (
                        f"{len(pending_images)} camera frame(s) attached — this is the live "
                        "view of the sample. Use it to inspect the sample, locate features, "
                        "or confirm the result, then decide your next step."
                    )
                else:
                    caption = (
                        f"Scan complete. {len(pending_images)} image(s) attached. "
                        "Use the image(s) and the JSON summary above to decide your next step."
                    )
                messages.append({
                    "role": "user",
                    "content": caption,
                    "images": pending_images,
                })

            # ── Turn summary for the chat box ─────────────────────────────────
            summary = text if text else f"Called: {', '.join(tool_names)}."
            self.turn_summary.emit(turn_num, summary)

        self.finished.emit("Reached max turns without completing the task.")
