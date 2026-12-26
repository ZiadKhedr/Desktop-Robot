# AI Desktop Robot Assistant

![Desktop Robot](robot_photos_v2/hero_banner.jpg)

An expressive, voice-enabled AI desktop robot powered by a single **ESP32-S3** over one USB cable, combining real-time bidirectional conversation (**Gemini 3.8 Live**) with tool-calling orchestration (**Meta Muse Spark 1.3**), flicker-free animated eyes, amplified voice playback, onboard microphone DSP, and 6-servo body motion.

## Key Features

- **Real-Time Voice Call (`Gemini 3.8 Live`):** Low-latency bidirectional audio in **Egyptian Arabic** and **English** with natural barge-in support.
- **Tool-Calling Agent (`Meta Muse Spark 1.3`):** Live web search, personal **Telegram** messaging (`Telethon` + `StringSession`), and **Google Calendar & Gmail** integration (`OAuth2`).
- **Live Terminal Status Output:** Prints startup checks, live `You:` / `Robot:` transcripts, eye mood transitions (`LISTENING`, `SPEAKING`, `THINKING`, `HAPPY`, `SAD`, `IDLE`), servo motions (`WAVE`, `CHEER`, `DANCE`, `HOME`), and background tool/search logs in real time.
- **All-in-One ESP32-S3 Firmware (`921600` baud framed USB protocol):**
  - **1.8" ST7735 Eyes:** Double-buffered `GFXcanvas16` rendering with smooth, flicker-free mood transitions (`IDLE`, `LISTENING`, `SPEAKING`, `THINKING`, `HAPPY`, `LAUGH`, `SAD`, `ANGRY`, `CONFUSED`, `BLINK`).
  - **PAM8403 Speaker:** `8-bit @ 312.5 kHz APB LEDC PWM`, `48 kHz` 2x-interpolated hardware timer ISR (zero-capacitor direct wire).
  - **MAX9814 Microphone:** `16 kHz` ADC DMA capture with high-pass/low-pass filtering, soft AGC, and soft limiter.
  - **6 Smooth Servos:** Non-blocking `50 Hz / 14-bit LEDC` motion across 4 leg/foot servos and 2 arm servos (`HOME`, `WAVE`, `NOD`, `DANCE`, `DANCE_LEGS`, `DANCE_ARMS`, `HAPPY`, `CHEER`, `SAD`, `TEST`, `RELAX`).
- **Automatic Fallback:** Runs in simulation mode using your laptop microphone and speaker when the ESP32-S3 is disconnected.

## Hardware & Pin Map

Matches [`DesktopRobot_Final_Wiring_Plan.pdf`](DesktopRobot_Final_Wiring_Plan.pdf) (zero-capacitor build on **ESP32-S3 DevKitC-1**):

| Subsystem | Pin / Signal | ESP32-S3 Connection / Notes |
| --- | --- | --- |
| **MAX9814 Mic** | `VDD` / `GND` / `OUT` | `VDD -> 3V3` (**never 5V**), `GND -> ESP GND`, `OUT -> GPIO 4` (`ADC1_CH3`). `GAIN -> GND` (50 dB) or Floating (60 dB), `AR -> Floating`. `GPIO 5` unused analog guard. |
| **1.8" ST7735 Display** | `VCC` / `LED (BL)` / `GND` | `VCC -> 5V`, `LED/BL -> 3V3`, `GND -> GND` |
| **1.8" ST7735 Display** | `CS` / `MOSI` / `SCK` / `DC` / `RST` | `CS -> GPIO 10`, `MOSI -> GPIO 11`, `SCK -> GPIO 12`, `DC -> GPIO 13`, `RST -> GPIO 14` |
| **PAM8403 Speaker** | `L` / `R` / `G (⊥)` / `+5V` / `-` | `L -> GPIO 15` (direct wire), `R -> GND`, `G/⊥ -> GND`, `+5V -> Ext 5V` (max 5.5V), `- -> Star GND` |
| **Servos (Legs/Feet)** | `LL` / `RL` / `LF` / `RF` | `LL -> GPIO 16`, `RL -> GPIO 17`, `LF -> GPIO 18`, `RF -> GPIO 21` |
| **Servos (Arms)** | `LA` / `RA` | `LA -> GPIO 1`, `RA -> GPIO 2` |
| **Servo Power** | `Red` / `Brown` | External **5V (>= 3A)** supply with common **Star GND** |

## Repository Structure

```text
desktop_robot/
├── main.py                                # Primary pure-Python CLI entrypoint (run, login, check, test)
├── esp32_robot.py                         # Unified ESP32-S3 USB controller (eyes, speaker, mic, 6 servos)
├── esp32_mic.py                           # MAX9814 USB streaming & DSP filter module
├── telegram_user.py                       # Personal Telegram integration (Telethon + StringSession)
├── google_tools.py                        # Google Calendar & Gmail OAuth2 tools
├── DesktopRobot_Final_Wiring_Plan.pdf     # Complete zero-capacitor wiring diagram
├── .env.example                           # Environment variable template
├── requirements.txt                       # Python dependencies
├── esp32/
│   ├── DesktopRobot_Final_ESP32S3/        # Main all-in-one ESP32-S3 firmware + README
│   └── DesktopRobot_CleanAudio_ESP32S3/   # Anti-clipping loud-audio firmware variant
├── robot_photos_v2/                       # Robot photos & hero banner
├── 3d_printing/                           # Printable STL/STEP enclosure & body parts
└── exhibition/                            # Project report & A0 exhibition poster (PDF)
```

## Setup & Quick Start

### 1. Flash the ESP32-S3 Firmware

1. Open [`esp32/DesktopRobot_Final_ESP32S3/DesktopRobot_Final_ESP32S3.ino`](esp32/DesktopRobot_Final_ESP32S3/DesktopRobot_Final_ESP32S3.ino) (or the anti-clipping variant in [`esp32/DesktopRobot_CleanAudio_ESP32S3/`](esp32/DesktopRobot_CleanAudio_ESP32S3/DesktopRobot_CleanAudio_ESP32S3.ino)) in **Arduino IDE**.
2. Install the required libraries:
   - `Adafruit GFX Library`
   - `Adafruit ST7735 and ST7789 Library`
3. Configure **Tools**:
   - **Board:** `ESP32S3 Dev Module`
   - **USB CDC On Boot:** `Enabled` (recommended when plugged into the **Native USB** port; use `Disabled` for the UART/COM port)
4. Upload the sketch, then **close the Arduino Serial Monitor** so Python can open the COM port.

### 2. Install Python Dependencies

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 3. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your keys:

```bash
cp .env.example .env
```

- **Required for Voice & Agent:** `GEMINI_API_KEY` and `META_API_KEY`.
- **ESP32-S3 Port:** Set `ESP_PORT` (e.g., `COM8` on Windows, `/dev/ttyACM0` on Linux/macOS, or `auto`) and keep `ESP_BAUD=921600`.
- **Verify config anytime:** `python main.py --check`

### 4. Optional One-Time Account Logins

```bash
# Personal Telegram (Telethon + StringSession -> saves telegram_user.session.txt)
python main.py --login-telegram

# Google Calendar & Gmail (OAuth2 browser consent -> saves google_token.json)
python main.py --login-google
# Or copy a downloaded OAuth client JSON directly from anywhere:
python main.py --login-google --google-creds /path/to/client_secret.json
```

### 5. Optional Hardware & Tool Tests

```bash
python main.py --test-hardware      # Speaker + eyes + all 6 servos + MAX9814 mic
python main.py --test-eyes          # Smooth mood transitions
python main.py --test-speaker       # PAM8403 chime
python main.py --test-servos        # All 6 servos + WAVE + CHEER + DANCE
python main.py --test-arms          # Left Arm (LA) & Right Arm (RA) only
python main.py --test-mic           # 3-second VU-bar mic test
python main.py --record-mic 5       # Record 5s WAV and play back
python main.py --test-search "USD to EGP exchange rate today"
```

### 6. Run the Robot

```bash
python main.py
```

Speak naturally in **English** or **Egyptian Arabic**—you'll see live status updates (`LISTENING`, `SPEAKING`, `THINKING`, eye moods, servo actions, transcripts, and tool calls) directly in the terminal. Press `Ctrl+C` to hang up cleanly (eyes return to calm `IDLE` and servos relax).

## 3D Printing Files

All printable mechanical parts (STL + editable STEP assembly) are in [`3d_printing/`](3d_printing/):

- [`head.stl`](3d_printing/head.stl) — Robot head enclosure (ST7735 display & mic mount)
- [`body.stl`](3d_printing/body.stl) — Main torso enclosure
- [`arm.stl`](3d_printing/arm.stl) — Left/right arm linkage
- [`hand.stl`](3d_printing/hand.stl) — Hand / gripper attachment
- [`leg.stl`](3d_printing/leg.stl) — Leg linkage
- [`foot.stl`](3d_printing/foot.stl) — Foot base
- [`boot_button.stl`](3d_printing/boot_button.stl) — External BOOT button cap
- [`power_switch.stl`](3d_printing/power_switch.stl) — Power switch actuator
- [`otto_robot_enclosure.step`](3d_printing/otto_robot_enclosure.step) — Full editable CAD assembly (STEP)

## Documentation & Exhibition

- **Project Report (PDF):** [`exhibition/AI_Desktop_Robot_Assistant_Report.pdf`](exhibition/AI_Desktop_Robot_Assistant_Report.pdf)
- **A0 Exhibition Poster (PDF):** [`exhibition/AI_Desktop_Robot_Assistant_Poster_A0.pdf`](exhibition/AI_Desktop_Robot_Assistant_Poster_A0.pdf)
- **Wiring Plan (PDF):** [`DesktopRobot_Final_Wiring_Plan.pdf`](DesktopRobot_Final_Wiring_Plan.pdf)

## Interactive Serial Monitor Commands

Open the Arduino Serial Monitor at **`921600` baud** (`Newline`) to test hardware directly:

- **Moods / Eyes:** `IDLE`, `LISTENING`, `SPEAKING`, `THINKING`, `HAPPY`, `LAUGH`, `SAD`, `TIRED`, `ANGRY`, `CONFUSED`, `BLINK`
- **Speaker:** `BEEP`, `VOL 90`, `+`, `-`, `PWM 312`, `PWM 156`, `PWM 72`
- **Servos:** `SERVO HOME`, `SERVO TEST`, `SERVO WAVE`, `SERVO NOD`, `SERVO DANCE`, `SERVO DANCE_LEGS`, `SERVO DANCE_ARMS`, `SERVO HAPPY`, `SERVO CHEER`, `SERVO SAD`, `SERVO RELAX`, `SERVO SET LA 120`, `SERVO ARMS 125 55`
- **Microphone:** `MIC TEST`, `MIC START`, `MIC STOP`
- **System:** `RESET`, `HELP`

## Security Note

Never commit secrets or personal data to a public repository. Keep `.env`, `*.session`, `*.session-journal`, `telegram_user.session.txt`, `telegram_contacts.json`, `google_credentials.json`, `credentials.json`, `client_secret*.json`, and `google_token.json` excluded via [`.gitignore`](.gitignore).
