"""Unified pure-Python CLI entrypoint for the AI Desktop Robot Assistant.

Combines:
  - Unified ESP32-S3 hardware controller (ST7735 eyes, PAM8403 speaker, MAX9814 mic, 6 servos)
  - Gemini 3.8 Live bidirectional voice call (Egyptian Arabic & English with barge-in)
  - Meta Muse Spark 1.3 tool agent (live web search, personal Telegram, Google Calendar, Gmail)
  - Live console status output matching DesktopRobot_Final.ipynb (LISTENING, SPEAKING, moods, servos)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import shutil
import time
from pathlib import Path
from typing import Any

import sounddevice as sd
from dotenv import load_dotenv
from google import genai
from google.genai import types
from openai import OpenAI

from esp32_mic import VoiceCallAudioFilter
from esp32_robot import VALID_MOODS, UnifiedRobotESP, open_unified_mic_stream
from google_tools import (
    GOOGLE_TOOL_NAMES,
    GOOGLE_WORKSPACE_TOOLS,
    get_local_time_context,
    google_auth_status,
    google_login,
    list_calendar_events,
    read_gmail_messages,
    run_google_tool,
)
from telegram_user import (
    MY_TELEGRAM_TOOLS,
    list_telegram_chats,
    run_my_telegram_tool,
    telegram_auth_status,
    telegram_login,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
CHANNELS = 1
CHUNK_FRAMES = 1024

DEFAULT_ESP_PORT = "auto"
DEFAULT_ESP_BAUD = 921600
DEFAULT_AUDIO_OUTPUT = "esp32"
DEFAULT_AUDIO_INPUT = "esp32"
DEFAULT_MIC_PORT = "same"
DEFAULT_MIC_BAUD = 921600
DEFAULT_SPEAKER_VOLUME = 90
DEFAULT_GEMINI_VOICE = "Kore"

EXPRESSIVE_MOODS = {"HAPPY", "LAUGH", "SAD", "ANGRY", "CONFUSED"}


def _load_env() -> None:
    load_dotenv(ENV_PATH, override=True)


def _get_settings() -> dict[str, Any]:
    return {
        "esp_port": (os.getenv("ESP_PORT") or os.getenv("ESP32_PORT") or DEFAULT_ESP_PORT).strip(),
        "esp_baud": int(os.getenv("ESP_BAUD", str(DEFAULT_ESP_BAUD))),
        "audio_output": (os.getenv("AUDIO_OUTPUT") or DEFAULT_AUDIO_OUTPUT).strip().lower(),
        "audio_input": (os.getenv("AUDIO_INPUT") or DEFAULT_AUDIO_INPUT).strip().lower(),
        "mic_port": (os.getenv("MIC_PORT") or DEFAULT_MIC_PORT).strip(),
        "mic_baud": int(os.getenv("MIC_BAUD", str(DEFAULT_MIC_BAUD))),
        "speaker_volume": int(os.getenv("SPEAKER_VOLUME", str(DEFAULT_SPEAKER_VOLUME))),
        "use_headphones": os.getenv("USE_HEADPHONES", "false").strip().lower() in {"1", "true", "yes"},
        "mic_rms_threshold": float(os.getenv("MIC_RMS_THRESHOLD", "0")),
        "gemini_voice": (os.getenv("GEMINI_VOICE") or DEFAULT_GEMINI_VOICE).strip(),
    }


def _key_status(name: str, placeholder: str = "") -> str:
    val = os.getenv(name, "").strip()
    if not val or (placeholder and val == placeholder):
        return "MISSING"
    return "OK"


def print_status_summary() -> None:
    """Print configuration, API key, auth, and hardware port status."""
    _load_env()
    s = _get_settings()
    google_state = google_auth_status(BASE_DIR)

    print("BASE_DIR:          ", BASE_DIR)
    print("GEMINI_API_KEY:    ", _key_status("GEMINI_API_KEY", "PUT_YOUR_GEMINI_API_KEY_HERE"))
    print("META_API_KEY:      ", "OK" if (os.getenv("META_API_KEY") or os.getenv("MODEL_API_KEY")) else "MISSING")
    print("TELEGRAM:          ", telegram_auth_status())
    print("GOOGLE (Cal+Gmail):", google_state["status"], f"(tz={google_state['timezone']})")
    print(
        f"ESP32-S3 Port:      {s['esp_port']} @ {s['esp_baud']} "
        f"| Speaker={s['audio_output']} (vol={s['speaker_volume']}%) "
        f"| Mic={s['audio_input']} ({s['mic_port']})"
    )


def parse_robot_json(raw_text: str) -> tuple[str, str]:
    """Parse JSON {mood, reply} safely with plain-text fallback."""
    text = (raw_text or "").strip()
    try:
        data = json.loads(text)
        mood = str(data.get("mood", "IDLE")).upper()
        reply = str(data.get("reply", text))
        return (mood if mood in VALID_MOODS else "IDLE"), reply
    except Exception:
        return "IDLE", text


# ---------------------------------------------------------------------------
# Gemini Live & Meta Muse Spark Configuration
# ---------------------------------------------------------------------------
LIVE_SYSTEM_PROMPT = (
    "You are a friendly, natural desktop robot voice assistant having a real-time call. "
    "You ONLY speak and understand Egyptian Arabic and English. Never switch to other languages, "
    "and ignore faint background noise. Reply concisely in Egyptian Arabic or English to match the user. "
    "Your physical ESP32-S3 eyes smoothly morph between moods with human-like blinking and calm motion. "
    "Call `set_robot_mood` whenever your emotional state changes (IDLE, HAPPY, LAUGH, SAD, ANGRY, CONFUSED, LISTENING, THINKING, SPEAKING): "
    "if the user says something upsetting or dislikes you -> 'SAD' or 'ANGRY'; "
    "if warm/kind/funny -> 'HAPPY' or 'LAUGH'; if puzzled -> 'CONFUSED'; if neutral/normal conversation -> 'SPEAKING' or 'IDLE'. "
    "If the user explicitly asks you to show a mood (e.g. 'make a sad/angry/happy face'), ALWAYS call `set_robot_mood` immediately. "
    "You also have 6 physical servos (4 leg/foot servos + 2 arm servos LA/RA) controlled via `move_robot_body` "
    "(HOME, WAVE, NOD, DANCE, DANCE_LEGS, DANCE_ARMS, HAPPY, CHEER, SAD, RELAX). "
    "Use `move_robot_body` naturally when asked to dance/wave/raise arms/move, or sparingly for big greetings/celebrations: "
    "use `DANCE` for a full-body dance with arms and legs, `DANCE_ARMS` to dance with arms only, `DANCE_LEGS` for a legs-only dance without swinging arms, "
    "`WAVE` to wave your arm, `CHEER` to raise both arms happily, and `HAPPY`/`SAD` for expressive body+arm emotions. "
    "Whenever the user asks to search the web or asks about live/up-to-date information "
    "(news, prices, exchange rates, weather, sports scores, dates, or recent facts), "
    "immediately call `spark_web_search` with a clear query, briefly say you are checking, and speak the result naturally. "
    "Whenever the user asks to send/read personal Telegram messages, list Telegram chats, "
    "check/create/update/delete Google Calendar events or meetings, or read/search/draft/send Gmail emails, "
    "immediately call `run_spark_agent` preserving ALL details verbatim (names, emails, dates, times, subjects, and exact message text), "
    "and briefly say you are handling it while it runs."
)

RUN_SPARK_AGENT_DECL = types.FunctionDeclaration(
    name="run_spark_agent",
    description=(
        "Delegate personal Telegram, Google Calendar, Gmail, or combined web-search + personal-account tasks to Meta Muse Spark 1.3. "
        "Preserve exact user-specified details (recipients, email addresses, dates/times, subjects, and message wording) verbatim."
    ),
    behavior="NON_BLOCKING",
    parameters={
        "type": "OBJECT",
        "properties": {
            "task": {"type": "STRING", "description": "Full task description, including exact message text if any."}
        },
        "required": ["task"],
    },
)

SPARK_WEB_SEARCH_DECL = types.FunctionDeclaration(
    name="spark_web_search",
    description="Search the web using Meta Muse Spark 1.3 for live or up-to-date info (news, weather, prices, sports, facts).",
    behavior="NON_BLOCKING",
    parameters={
        "type": "OBJECT",
        "properties": {
            "query": {"type": "STRING", "description": "Clear, specific search query to look up on the web."}
        },
        "required": ["query"],
    },
)

SET_MOOD_DECL = types.FunctionDeclaration(
    name="set_robot_mood",
    description="Smoothly transition the ESP32-S3 ST7735 eyes to a mood expression.",
    behavior="NON_BLOCKING",
    parameters={
        "type": "OBJECT",
        "properties": {
            "mood": {
                "type": "STRING",
                "description": "One of: IDLE, LISTENING, SPEAKING, THINKING, HAPPY, LAUGH, SAD, ANGRY, CONFUSED.",
            }
        },
        "required": ["mood"],
    },
)

MOVE_BODY_DECL = types.FunctionDeclaration(
    name="move_robot_body",
    description="Move the desktop robot's 6 servos (4 legs/feet + 2 arms) smoothly (non-blocking).",
    behavior="NON_BLOCKING",
    parameters={
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "One of: HOME, WAVE, NOD, DANCE, DANCE_LEGS, DANCE_ARMS, HAPPY, CHEER, SAD, RELAX.",
            }
        },
        "required": ["action"],
    },
)


def build_live_config(voice_name: str = DEFAULT_GEMINI_VOICE) -> types.LiveConnectConfig:
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            )
        ),
        system_instruction=types.Content(parts=[types.Part(text=LIVE_SYSTEM_PROMPT)]),
        tools=[
            types.Tool(
                function_declarations=[
                    RUN_SPARK_AGENT_DECL,
                    SPARK_WEB_SEARCH_DECL,
                    SET_MOOD_DECL,
                    MOVE_BODY_DECL,
                ]
            )
        ],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()
        ),
    )


SEARCH_SYSTEM_PROMPT = (
    "You are the web search backend for a desktop voice robot. "
    "Always use web search for live, current, or time-sensitive facts. "
    "Return a concise, accurate, voice-friendly factual summary (2-5 short sentences) "
    "in plain text without markdown tables or raw URLs, matching the user's query language."
)


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _extract_responses_text_and_sources(response: Any) -> tuple[str, list[dict[str, str]]]:
    answer = str(_get_field(response, "output_text", "") or "").strip()
    text_parts: list[str] = []
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for item in (_get_field(response, "output", None) or []):
        if _get_field(item, "type") != "message":
            continue
        for part in (_get_field(item, "content", None) or []):
            part_text = _get_field(part, "text", "")
            if isinstance(part_text, str) and part_text.strip():
                text_parts.append(part_text.strip())
            for ann in (_get_field(part, "annotations", None) or []):
                if _get_field(ann, "type") == "url_citation":
                    url = str(_get_field(ann, "url", "") or "").strip()
                    title = str(_get_field(ann, "title", "") or "").strip()
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        sources.append({"title": title or url, "url": url})
                        if len(sources) >= 5:
                            break
        if len(sources) >= 5:
            break

    if not answer and text_parts:
        answer = "\n".join(text_parts).strip()
    return answer, sources[:5]


def run_spark_web_search_sync(
    spark_client: OpenAI,
    query: str,
    esp: UnifiedRobotESP | None = None,
    set_mood_fn: Any = None,
) -> dict[str, Any]:
    clean_query = (query or "").strip()
    if not clean_query:
        return {
            "status": "error",
            "backend": "none",
            "query": "",
            "answer": "Search query cannot be empty.",
            "sources": [],
        }

    if set_mood_fn is not None:
        set_mood_fn("THINKING")
    elif esp is not None:
        esp.set_mood("THINKING")

    try:
        response = spark_client.responses.create(
            model="muse-spark-1.3",
            instructions=SEARCH_SYSTEM_PROMPT,
            input=clean_query,
            tools=[{"type": "web_search"}],
        )
        answer, sources = _extract_responses_text_and_sources(response)
        if not answer:
            raise ValueError("Empty response from MuseSpark native web_search")
        return {
            "status": "ok",
            "backend": "muse-spark-1.3:web_search",
            "query": clean_query,
            "answer": answer,
            "sources": sources,
        }
    except Exception as exc:
        if set_mood_fn is not None:
            set_mood_fn("CONFUSED")
        elif esp is not None:
            esp.set_mood("CONFUSED")
        return {
            "status": "error",
            "backend": "muse-spark-1.3:web_search",
            "query": clean_query,
            "answer": f"Web search failed: {exc}",
            "sources": [],
        }


SPARK_SEARCH_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the web using MuseSpark for live or up-to-date information.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query to look up on the web."}
            },
            "required": ["query"],
        },
    },
}

SPARK_AGENT_TOOLS = MY_TELEGRAM_TOOLS + GOOGLE_WORKSPACE_TOOLS + [SPARK_SEARCH_TOOL_SPEC]

AGENT_SYSTEM_PROMPT = (
    "You are a smart desktop robot assistant acting through the user's personal Telegram, Google Calendar, and Gmail accounts. "
    "Available tools:\n"
    "- Telegram: `send_telegram_message(text, recipient)`, `read_telegram_messages(chat, limit)`, `list_telegram_chats(limit)`\n"
    "- Google Calendar: `list_calendar_events(time_min, time_max, query, max_results)`, "
    "`create_calendar_event(summary, start_time, end_time, duration_minutes, description, location, attendees)`, "
    "`update_calendar_event(event_id, summary, start_time, end_time, description, location)`, "
    "`delete_calendar_event(event_id, query)`\n"
    "- Gmail: `read_gmail_messages(query, max_results, unread_only)`, `get_gmail_message(message_id, max_chars)`, "
    "`send_gmail_message(to, subject, body, cc, reply_to_message_id)`, `create_gmail_draft(to, subject, body, cc)`\n"
    "- Web: `web_search(query)`\n"
    "Rules:\n"
    "1. Use the provided current local date/time to resolve relative dates/times (e.g., today, tomorrow, next Sunday) into ISO-8601 format.\n"
    "2. Keep the user's exact message/email text verbatim; if the user asked for a draft, call `create_gmail_draft` instead of sending.\n"
    "3. When updating/deleting a calendar event or reading a full email body, fetch the ID first with `list_calendar_events` or `read_gmail_messages` if needed.\n"
    "4. When finished, ALWAYS respond with valid JSON ONLY containing two keys: "
    "'mood' (IDLE, HAPPY, LAUGH, SAD, ANGRY, CONFUSED) and 'reply' (short voice-friendly summary or confirmation in the user's language)."
)


async def run_spark_agent(
    spark_client: OpenAI,
    esp: UnifiedRobotESP,
    task: str,
    set_mood_fn: Any = None,
    log_break_fn: Any = None,
) -> dict[str, Any]:
    if set_mood_fn is not None:
        set_mood_fn("THINKING")
    else:
        esp.set_mood("THINKING")

    system_prompt = f"{AGENT_SYSTEM_PROMPT}\n\n{get_local_time_context()}"
    messages: list[Any] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": task},
    ]
    tools_used: list[str] = []

    for _ in range(6):
        res = await asyncio.to_thread(
            spark_client.chat.completions.create,
            model="muse-spark-1.3",
            messages=messages,
            tools=SPARK_AGENT_TOOLS,
        )
        msg = res.choices[0].message
        if not msg.tool_calls:
            mood, reply = parse_robot_json(msg.content or "")
            if set_mood_fn is not None:
                set_mood_fn(mood)
            else:
                esp.set_mood(mood)
            return {"mood": mood, "reply": reply, "tools_used": tools_used}

        messages.append(msg)
        for call in msg.tool_calls:
            args = json.loads(call.function.arguments or "{}")
            if call.function.name == "web_search":
                search_res = await asyncio.to_thread(
                    run_spark_web_search_sync, spark_client, str(args.get("query", "")), None
                )
                result = json.dumps(search_res, ensure_ascii=False)
            elif call.function.name in GOOGLE_TOOL_NAMES:
                result = await asyncio.to_thread(run_google_tool, call.function.name, args)
            else:
                result = await run_my_telegram_tool(call.function.name, args)
            tools_used.append(call.function.name)
            if log_break_fn is not None:
                log_break_fn()
            print(f"[Spark Tool {call.function.name}] -> {result}")
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})

    if set_mood_fn is not None:
        set_mood_fn("CONFUSED")
    else:
        esp.set_mood("CONFUSED")
    return {"mood": "CONFUSED", "reply": "Tool execution timed out.", "tools_used": tools_used}


# ---------------------------------------------------------------------------
# Hardware & Tool Test Helpers (matching DesktopRobot_Final.ipynb)
# ---------------------------------------------------------------------------
def _open_esp() -> UnifiedRobotESP:
    _load_env()
    s = _get_settings()
    esp = UnifiedRobotESP(port=s["esp_port"], baud=s["esp_baud"])
    if esp.is_connected:
        esp.set_volume(s["speaker_volume"])
    return esp


def test_eyes_smooth() -> None:
    """Test smooth flicker-free mood transitions + calm IDLE & human LISTENING."""
    esp = _open_esp()
    try:
        sequence = [
            ("IDLE", 5.5, "Calm IDLE: steady center + gentle slow micro-gaze & human blink"),
            ("LISTENING", 4.5, "Human LISTENING: attentive green + subtle smooth up/down drift"),
            ("THINKING", 3.0, "THINKING: warm amber upward glance"),
            ("HAPPY", 2.5, "HAPPY: smooth arched smiling eyes"),
            ("LAUGH", 2.5, "LAUGH: playful bounce"),
            ("CONFUSED", 3.0, "CONFUSED: asymmetric curious eyes"),
            ("SAD", 2.5, "SAD: drooping outer lids + soft blue"),
            ("ANGRY", 2.5, "ANGRY: furrowed red brow"),
            ("SPEAKING", 2.5, "SPEAKING: lively cyan"),
            ("IDLE", 2.0, "Back to calm IDLE"),
        ]
        for mood, dur, desc in sequence:
            print(f"[EYES TEST] {mood:10s} ({dur:.1f}s) — {desc}")
            esp.set_mood(mood, force=True)
            time.sleep(dur)
    finally:
        esp.close()


def test_speaker(volume: int | None = None) -> None:
    """Test PAM8403 speaker chime on GPIO 15."""
    esp = _open_esp()
    try:
        if volume is not None:
            esp.set_volume(volume)
        esp.set_mood("HAPPY")
        esp.test_speaker()
        time.sleep(1.6)
    finally:
        esp.close()


def test_mic() -> None:
    """Run 3-second MAX9814 VU-bar mic test on GPIO 4 via unified USB port."""
    esp = _open_esp()
    try:
        esp.set_mood("LISTENING")
        esp.test_mic(timeout=7.0)
    finally:
        esp.close()


def record_mic(seconds: int = 5, out_file: str = "esp32_final_mic_test.wav", play: bool = True) -> dict[str, Any]:
    """Record a WAV from ESP32-S3 MAX9814 over the unified USB port and optionally play it."""
    esp = _open_esp()
    try:
        esp.set_mood("LISTENING")
        return esp.record_mic_wav(BASE_DIR / out_file, seconds=seconds, play=play)
    finally:
        esp.close()


def _sweep_single_servo(
    esp: UnifiedRobotESP,
    label: str,
    code: str,
    gpio: int,
    first_angle: int = 115,
    second_angle: int = 65,
) -> None:
    print(f"  -> Testing {label:22s} ({code} @ GPIO {gpio:2d}): 90 -> {first_angle} -> {second_angle} -> 90")
    esp.move_servo(code, first_angle)
    time.sleep(0.75)
    esp.move_servo(code, second_angle)
    time.sleep(0.95)
    esp.move_servo(code, 90)
    time.sleep(0.65)


def _print_servo_status(esp: UnifiedRobotESP) -> None:
    if not esp.is_connected:
        return
    esp._clear_logs()
    esp.servo("STATUS")
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        try:
            line = esp._log_queue.get(timeout=0.1)
        except queue.Empty:
            continue
        print(" ", line)
        if "SERVO_STATUS" in line:
            break


def test_arms() -> None:
    """Focused test of the 2 arm servos: Left Arm (LA @ GPIO 1) & Right Arm (RA @ GPIO 2)."""
    esp = _open_esp()
    try:
        esp.set_mood("HAPPY")
        _print_servo_status(esp)
        esp.servo("HOME")
        time.sleep(0.9)

        print("\n[ARMS TEST] Testing Left Arm (LA @ GPIO 1) & Right Arm (RA @ GPIO 2) one-by-one:")
        _sweep_single_servo(esp, "Left Arm (LA)", "LA", 1, first_angle=125, second_angle=60)
        _sweep_single_servo(esp, "Right Arm (RA)", "RA", 2, first_angle=55, second_angle=120)

        print("\n[ARMS TEST] Running WAVE (Right Arm)...")
        esp.servo("WAVE")
        time.sleep(3.5)

        print("[ARMS TEST] Running CHEER (Both Arms Up)...")
        esp.servo("CHEER")
        time.sleep(3.2)

        print("[ARMS TEST] Running DANCE_ARMS...")
        esp.servo("DANCE_ARMS")
        time.sleep(4.2)

        esp.servo("HOME")
        time.sleep(0.8)
        esp.servo("RELAX")
        time.sleep(0.4)
        print(
            "\n[DONE] Arms test finished! "
            "(If either arm moved opposite to UP/DOWN, flip ARM_LA_DIR or ARM_RA_DIR in .ino)"
        )
    finally:
        esp.close()


def test_servos() -> None:
    """Step-by-step pre-call test of ALL 6 servos (LL=16, RL=17, LF=18, RF=21, LA=1, RA=2)."""
    esp = _open_esp()
    try:
        esp.set_mood("HAPPY")
        _print_servo_status(esp)
        esp.servo("HOME")
        time.sleep(1.0)

        print("\n[6-SERVO TEST] Sweeping every servo individually so you can check each pin & direction:")
        _sweep_single_servo(esp, "[1/6] Left Leg", "LL", 16, 115, 65)
        _sweep_single_servo(esp, "[2/6] Right Leg", "RL", 17, 115, 65)
        _sweep_single_servo(esp, "[3/6] Left Foot", "LF", 18, 115, 65)
        _sweep_single_servo(esp, "[4/6] Right Foot", "RF", 21, 115, 65)
        _sweep_single_servo(esp, "[5/6] Left Arm", "LA", 1, 125, 60)
        _sweep_single_servo(esp, "[6/6] Right Arm", "RA", 2, 55, 120)

        print("\n[6-SERVO TEST] Running WAVE (Right Arm)...")
        esp.servo("WAVE")
        time.sleep(3.5)

        print("[6-SERVO TEST] Running CHEER (Both Arms Up)...")
        esp.servo("CHEER")
        time.sleep(3.2)

        print("[6-SERVO TEST] Running DANCE (All 6 Servos)...")
        esp.servo("DANCE")
        time.sleep(5.5)

        esp.servo("HOME")
        time.sleep(0.8)
        esp.servo("RELAX")
        time.sleep(0.5)
        print("\n[DONE] All 6 servos tested and relaxed!")
    finally:
        esp.close()


def test_all_hardware() -> None:
    """Complete pre-call check: Speaker + Smooth Eyes + ALL 6 Servos + MAX9814 Mic."""
    esp = _open_esp()
    try:
        print("=== 1/4 Testing Speaker (8-bit @ 312.5 kHz APB / 48 kHz ISR on GPIO 15) ===")
        esp.set_mood("HAPPY")
        esp.test_speaker()
        time.sleep(1.5)

        print("\n=== 2/4 Testing Smooth Eyes (IDLE -> LISTENING -> HAPPY -> THINKING) ===")
        for mood, dur in [("IDLE", 2.5), ("LISTENING", 2.5), ("HAPPY", 1.8), ("THINKING", 1.8)]:
            esp.set_mood(mood, force=True)
            time.sleep(dur)

        print("\n=== 3/4 Testing ALL 6 Servos (LL=16, RL=17, LF=18, RF=21, LA=1, RA=2) ===")
        esp.set_mood("HAPPY")
        _print_servo_status(esp)
        esp.servo("HOME")
        time.sleep(0.9)
        _sweep_single_servo(esp, "[1/6] Left Leg", "LL", 16, 115, 65)
        _sweep_single_servo(esp, "[2/6] Right Leg", "RL", 17, 115, 65)
        _sweep_single_servo(esp, "[3/6] Left Foot", "LF", 18, 115, 65)
        _sweep_single_servo(esp, "[4/6] Right Foot", "RF", 21, 115, 65)
        _sweep_single_servo(esp, "[5/6] Left Arm", "LA", 1, 125, 60)
        _sweep_single_servo(esp, "[6/6] Right Arm", "RA", 2, 55, 120)
        print("  -> Running WAVE + CHEER...")
        esp.servo("WAVE")
        time.sleep(3.5)
        esp.servo("CHEER")
        time.sleep(3.0)
        esp.servo("HOME")
        time.sleep(0.8)
        esp.servo("RELAX")

        print("\n=== 4/4 Testing MAX9814 Mic (3s VU test on GPIO 4) ===")
        esp.set_mood("LISTENING")
        esp.test_mic(timeout=7.0)
        esp.set_mood("IDLE")
        print("\n=== ALL HARDWARE CHECKS COMPLETED — READY FOR CALL! ===")
    finally:
        esp.close()


def test_spark_search(query: str = "What is the weather in Cairo today?") -> dict[str, Any]:
    _load_env()
    meta_key = (os.getenv("META_API_KEY") or os.getenv("MODEL_API_KEY") or "").strip()
    if not meta_key or meta_key == "PUT_YOUR_META_API_KEY_HERE":
        print(f"Add META_API_KEY in {ENV_PATH} first.")
        return {
            "status": "error",
            "backend": "none",
            "query": query,
            "answer": "Missing META_API_KEY",
            "sources": [],
        }

    spark_client = OpenAI(api_key=meta_key, base_url="https://api.meta.ai/v1")
    result = run_spark_web_search_sync(spark_client, query, esp=None)
    print("Backend:", result.get("backend"))
    print("Answer: ", result.get("answer"))
    for s in result.get("sources") or []:
        print(f"  - {s.get('title')}: {s.get('url')}")
    return result


# ---------------------------------------------------------------------------
# Full Live Voice Call Loop
# ---------------------------------------------------------------------------
def _clear_queue(queue_obj: asyncio.Queue[bytes]) -> None:
    while not queue_obj.empty():
        try:
            queue_obj.get_nowait()
        except asyncio.QueueEmpty:
            break


async def start_robot_call() -> None:
    """Start the full live Desktop Robot session (Mic + Speaker + Smooth Eyes + 6 Servos + AI)."""
    print_status_summary()
    print()

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    meta_key = (os.getenv("META_API_KEY") or os.getenv("MODEL_API_KEY") or "").strip()

    if not gemini_key or gemini_key == "PUT_YOUR_GEMINI_API_KEY_HERE":
        print(f"Add GEMINI_API_KEY in {ENV_PATH} first.")
        return
    if not meta_key or meta_key == "PUT_YOUR_META_API_KEY_HERE":
        print(f"Add META_API_KEY in {ENV_PATH} first.")
        return

    s = _get_settings()
    esp = UnifiedRobotESP(port=s["esp_port"], baud=s["esp_baud"])
    if esp.is_connected:
        esp.set_volume(s["speaker_volume"])

    use_esp_speaker = (s["audio_output"] == "esp32") and esp.is_connected
    spark_client = OpenAI(api_key=meta_key, base_url="https://api.meta.ai/v1")
    gemini_client = genai.Client(api_key=gemini_key, http_options={"api_version": "v1beta"})
    config = build_live_config(voice_name=s["gemini_voice"])

    loop = asyncio.get_running_loop()
    audio_in_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
    audio_out_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
    bg_tasks: set[asyncio.Task[Any]] = set()
    stop_event = asyncio.Event()

    robot_speaking_until = 0.0
    last_activity_ts = time.monotonic()
    last_speaker: str | None = None
    explicit_turn_mood: str | None = None
    explicit_mood_hold_until = 0.0
    in_tool_work = False

    def _break_transcript_line() -> None:
        nonlocal last_speaker
        if last_speaker is not None:
            print()
            last_speaker = None

    def _set_mood_clean(mood: str, force: bool = False) -> None:
        clean = (mood or "IDLE").strip().upper()
        if clean not in VALID_MOODS:
            clean = "IDLE"
        if force or clean != esp._last_mood:
            _break_transcript_line()
        esp.set_mood(clean, force=force)

    def _servo_clean(action: str) -> None:
        _break_transcript_line()
        esp.servo(action)

    def mic_callback(indata: bytes, frames: int, time_info: Any, status: Any) -> None:
        if stop_event.is_set():
            return
        chunk = bytes(indata)

        def _enqueue() -> None:
            if audio_in_q.full():
                try:
                    audio_in_q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            audio_in_q.put_nowait(chunk)

        loop.call_soon_threadsafe(_enqueue)

    async def mic_sender(session: Any) -> None:
        silence_frame = b"\x00" * (CHUNK_FRAMES * 2)
        while not stop_event.is_set():
            try:
                chunk = await asyncio.wait_for(audio_in_q.get(), timeout=0.064)
            except asyncio.TimeoutError:
                if not audio_out_q.empty() or time.monotonic() < robot_speaking_until:
                    chunk = silence_frame
                else:
                    continue
            if not s["use_headphones"] and (
                not audio_out_q.empty() or time.monotonic() < robot_speaking_until
            ):
                out_chunk = b"\x00" * len(chunk)
            else:
                out_chunk = chunk
            await session.send_realtime_input(
                audio=types.Blob(data=out_chunk, mime_type="audio/pcm;rate=16000")
            )

    async def speaker_player() -> None:
        nonlocal robot_speaking_until, last_activity_ts
        if use_esp_speaker:
            while not stop_event.is_set():
                chunk = await audio_out_q.get()
                now = time.monotonic()
                robot_speaking_until = now + 0.65
                last_activity_ts = now
                await asyncio.to_thread(esp.send_audio, chunk, OUTPUT_SAMPLE_RATE)
                robot_speaking_until = time.monotonic() + 0.65
            return

        with sd.RawOutputStream(
            samplerate=OUTPUT_SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=CHUNK_FRAMES,
        ) as out_stream:
            while not stop_event.is_set():
                chunk = await audio_out_q.get()
                now = time.monotonic()
                robot_speaking_until = now + 0.55
                last_activity_ts = now
                await asyncio.to_thread(out_stream.write, chunk)
                robot_speaking_until = time.monotonic() + 0.55

    async def mood_settler() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(0.4)
            if in_tool_work:
                continue
            now = time.monotonic()
            speaking_now = (not audio_out_q.empty()) or (now < robot_speaking_until)
            if speaking_now or now < explicit_mood_hold_until:
                continue

            quiet_for = now - last_activity_ts
            if quiet_for >= 10.0:
                _set_mood_clean("IDLE")
            elif quiet_for >= 2.2:
                _set_mood_clean("LISTENING")

    async def handle_spark_task(session: Any, call_id: str, call_name: str, task_text: str) -> None:
        nonlocal in_tool_work, last_activity_ts, explicit_mood_hold_until
        in_tool_work = True
        _break_transcript_line()
        print(f"\n[Spark Agent] Running: {task_text}")
        try:
            result = await run_spark_agent(
                spark_client,
                esp,
                task_text,
                set_mood_fn=_set_mood_clean,
                log_break_fn=_break_transcript_line,
            )
            explicit_mood_hold_until = time.monotonic() + 3.0
        except Exception as exc:
            _set_mood_clean("SAD")
            result = {"mood": "SAD", "reply": f"Agent error: {exc}", "tools_used": []}
        finally:
            in_tool_work = False
            last_activity_ts = time.monotonic()

        await session.send_tool_response(
            function_responses=[types.FunctionResponse(id=call_id, name=call_name, response=result)]
        )

    async def handle_spark_search(session: Any, call_id: str, call_name: str, query_text: str) -> None:
        nonlocal in_tool_work, last_activity_ts
        in_tool_work = True
        _break_transcript_line()
        print(f"\n[Spark Search] Query: {query_text}")
        try:
            result = await asyncio.to_thread(
                run_spark_web_search_sync, spark_client, query_text, esp, _set_mood_clean
            )
        except Exception as exc:
            _set_mood_clean("SAD")
            result = {
                "status": "error",
                "backend": "none",
                "query": query_text,
                "answer": f"Search error: {exc}",
                "sources": [],
            }
        finally:
            in_tool_work = False
            last_activity_ts = time.monotonic()

        _break_transcript_line()
        print(f"[Spark Search] ({result.get('backend')}) -> {result.get('answer')}")
        for src in result.get("sources") or []:
            print(f"  - {src.get('title')}: {src.get('url')}")
        await session.send_tool_response(
            function_responses=[types.FunctionResponse(id=call_id, name=call_name, response=result)]
        )

    async def receiver(session: Any) -> None:
        nonlocal robot_speaking_until, last_activity_ts, last_speaker
        nonlocal explicit_turn_mood, explicit_mood_hold_until

        while not stop_event.is_set():
            async for response in session.receive():
                if stop_event.is_set():
                    break
                content = response.server_content
                if content:
                    if content.interrupted is True:
                        _clear_queue(audio_out_q)
                        if use_esp_speaker:
                            esp.stop_audio()
                        robot_speaking_until = 0.0
                        explicit_turn_mood = None
                        explicit_mood_hold_until = 0.0
                        last_activity_ts = time.monotonic()
                        _set_mood_clean("LISTENING")

                    if content.model_turn:
                        for part in content.model_turn.parts:
                            if part.inline_data and part.inline_data.data:
                                now = time.monotonic()
                                robot_speaking_until = now + 0.65
                                last_activity_ts = now
                                if (
                                    explicit_turn_mood not in EXPRESSIVE_MOODS
                                    and now >= explicit_mood_hold_until
                                    and not in_tool_work
                                ):
                                    _set_mood_clean("SPEAKING")
                                await audio_out_q.put(part.inline_data.data)

                    if content.input_transcription and content.input_transcription.text:
                        last_activity_ts = time.monotonic()
                        if last_speaker != "user":
                            explicit_turn_mood = None
                            if not in_tool_work:
                                _set_mood_clean("LISTENING")
                            print("\nYou: ", end="", flush=True)
                            last_speaker = "user"
                        print(content.input_transcription.text, end="", flush=True)

                    if content.output_transcription and content.output_transcription.text:
                        last_activity_ts = time.monotonic()
                        if last_speaker != "robot":
                            print("\nRobot: ", end="", flush=True)
                            last_speaker = "robot"
                        print(content.output_transcription.text, end="", flush=True)

                    if content.turn_complete:
                        _break_transcript_line()
                        explicit_turn_mood = None
                        last_activity_ts = time.monotonic()

                if response.tool_call and response.tool_call.function_calls:
                    for call in response.tool_call.function_calls:
                        args = dict(call.args or {})
                        if call.name == "set_robot_mood":
                            mood = str(args.get("mood", "IDLE")).strip().upper()
                            explicit_turn_mood = mood
                            if mood in EXPRESSIVE_MOODS:
                                explicit_mood_hold_until = time.monotonic() + 3.5
                            last_activity_ts = time.monotonic()
                            _set_mood_clean(mood)
                            await session.send_tool_response(
                                function_responses=[
                                    types.FunctionResponse(
                                        id=call.id,
                                        name=call.name,
                                        response={"status": "ok", "mood": mood},
                                    )
                                ]
                            )
                        elif call.name == "move_robot_body":
                            action = str(args.get("action", "HOME")).strip().upper()
                            _servo_clean(action)
                            last_activity_ts = time.monotonic()
                            await session.send_tool_response(
                                function_responses=[
                                    types.FunctionResponse(
                                        id=call.id,
                                        name=call.name,
                                        response={"status": "ok", "action": action},
                                    )
                                ]
                            )
                        elif call.name == "run_spark_agent":
                            task_text = str(args.get("task", ""))
                            t = asyncio.create_task(
                                handle_spark_task(session, call.id, call.name, task_text)
                            )
                            bg_tasks.add(t)
                            t.add_done_callback(bg_tasks.discard)
                        elif call.name == "spark_web_search":
                            query_text = str(args.get("query", ""))
                            t = asyncio.create_task(
                                handle_spark_search(session, call.id, call.name, query_text)
                            )
                            bg_tasks.add(t)
                            t.add_done_callback(bg_tasks.discard)

    print("Connecting to Gemini 3.8 Live + Meta Muse Spark 1.3...")
    print(
        "Speaker output: "
        f"{'ESP32-S3 PAM8403 (8-bit @ 312.5 kHz APB / 48 kHz ISR)' if use_esp_speaker else 'Laptop Speaker'}"
    )
    post_filter = VoiceCallAudioFilter(noise_gate_rms=s["mic_rms_threshold"])

    try:
        async with gemini_client.aio.live.connect(model="gemini-3.8-live", config=config) as session:
            with open_unified_mic_stream(
                esp=esp,
                audio_input=s["audio_input"],
                mic_port=s["mic_port"],
                mic_baud=s["mic_baud"],
                sample_rate=INPUT_SAMPLE_RATE,
                channels=CHANNELS,
                chunk_frames=CHUNK_FRAMES,
                callback=mic_callback,
                post_filter=post_filter,
            ) as (_, active_mic):
                print(f"Mic input:      {active_mic}")
                print("Connected! Speak naturally in Egyptian Arabic or English (Press Ctrl+C to hang up).\n")
                _set_mood_clean("LISTENING")
                await asyncio.gather(
                    mic_sender(session),
                    speaker_player(),
                    receiver(session),
                    mood_settler(),
                )
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    except Exception as exc:
        print(f"\n[ERROR] {type(exc).__name__}: {exc}")
    finally:
        stop_event.set()
        for t in list(bg_tasks):
            t.cancel()
        esp.close()
        print("\nCall ended. Eyes returned to calm IDLE and servos relaxed.")


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI Desktop Robot Assistant — Pure-Python Unified CLI"
    )
    parser.add_argument("--check", action="store_true", help="Print API key, auth, and ESP32-S3 config status")
    parser.add_argument("--login-telegram", action="store_true", help="One-time personal Telegram sign-in (Telethon)")
    parser.add_argument("--login-google", action="store_true", help="One-time Google Calendar & Gmail OAuth2 sign-in")
    parser.add_argument("--force", action="store_true", help="Force re-authentication for --login-telegram or --login-google")
    parser.add_argument("--google-creds", default="", help="Optional path to OAuth client JSON for --login-google")

    parser.add_argument("--test-hardware", action="store_true", help="Run full check: speaker, eyes, 6 servos, and mic")
    parser.add_argument("--test-eyes", action="store_true", help="Test smooth eye moods and transitions")
    parser.add_argument("--test-speaker", action="store_true", help="Test PAM8403 speaker chime")
    parser.add_argument("--test-servos", action="store_true", help="Test all 6 servos and routines")
    parser.add_argument("--test-arms", action="store_true", help="Test only Left Arm (LA) and Right Arm (RA)")
    parser.add_argument("--test-mic", action="store_true", help="Run 3-second MAX9814 VU-bar mic test")
    parser.add_argument(
        "--record-mic",
        type=int,
        nargs="?",
        const=5,
        metavar="SECONDS",
        help="Record audio from ESP32-S3 mic to WAV and play back (default: 5s)",
    )

    parser.add_argument("--test-search", metavar="QUERY", help="Test Meta Muse Spark 1.3 native web search")
    parser.add_argument("--test-telegram", action="store_true", help="List recent personal Telegram chats")
    parser.add_argument("--test-calendar", action="store_true", help="List upcoming Google Calendar events")
    parser.add_argument("--test-gmail", action="store_true", help="List recent unread Gmail messages")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    _load_env()

    if args.check:
        print_status_summary()
        return 0

    if args.login_telegram:
        asyncio.run(telegram_login(force=args.force))
        return 0

    if args.login_google:
        if args.google_creds:
            src = Path(args.google_creds).expanduser()
            if not src.exists():
                raise FileNotFoundError(f"JSON credentials file not found at: {src}")
            dst = BASE_DIR / "google_credentials.json"
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
                print(f"Copied credentials file to: {dst}")
        google_login(force_reauth=args.force, base_dir=BASE_DIR)
        return 0

    if args.test_hardware:
        test_all_hardware()
        return 0
    if args.test_eyes:
        test_eyes_smooth()
        return 0
    if args.test_speaker:
        test_speaker()
        return 0
    if args.test_servos:
        test_servos()
        return 0
    if args.test_arms:
        test_arms()
        return 0
    if args.test_mic:
        test_mic()
        return 0
    if args.record_mic is not None:
        record_mic(seconds=args.record_mic, play=True)
        return 0

    if args.test_search:
        test_spark_search(args.test_search)
        return 0
    if args.test_telegram:
        print(asyncio.run(list_telegram_chats(5)))
        return 0
    if args.test_calendar:
        print(list_calendar_events(max_results=5))
        return 0
    if args.test_gmail:
        print(read_gmail_messages(max_results=5, unread_only=True))
        return 0

    try:
        asyncio.run(start_robot_call())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
