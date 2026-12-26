# DesktopRobot_Final_ESP32S3 — All-in-One ESP32-S3 Firmware (Zero Capacitors)

The final unified desktop robot firmware running on a **single ESP32-S3** over one USB cable, combining:
1. **Smooth Eyes (1.8" ST7735):** `GFXcanvas16` double-buffering for flicker-free colors and expressions, with a calm `IDLE` state and natural human-like listening motion.
2. **Speaker (PAM8403):** Latest configuration (`8-bit @ 312.5 kHz APB LEDC PWM`, `48 kHz` 2x-interpolated hardware timer ISR, default volume `90%`, direct wire on `GPIO 15` with zero capacitors).
3. **Microphone (MAX9814):** `GPIO 4 / ADC1_CH3`, `16 kHz DMA`, `HP=0.03` / `LP=0.75` filters, Soft AGC + Soft Limiter.
4. **6 Servos (4 legs/feet + 2 arms):** Legs/feet (`GPIO 16, 17, 18, 21`) and arms (`LA -> GPIO 1`, `RA -> GPIO 2`) with non-blocking smooth `50 Hz / 14-bit` PWM on channels `2..7` (Timers 1–3).

## 1. Arduino IDE Settings
- **Board:** `ESP32S3 Dev Module`
- **USB CDC On Boot:** `Enabled` *(recommended when connected to the Native USB port for bidirectional audio streaming)* or `Disabled` *(UART port)*
- **Required libraries:** `Adafruit GFX Library` + `Adafruit ST7735 and ST7789 Library` (no extra eye library needed).
- After uploading, **close the Serial Monitor** before running [`main.py`](../../main.py) (`python main.py`).

## 2. Quick Serial Monitor Test Commands (`921600` baud, Newline)
- **Moods / Expressions:** `IDLE`, `LISTENING`, `SPEAKING`, `THINKING`, `HAPPY`, `LAUGH`, `SAD`, `ANGRY`, `CONFUSED`, `BLINK`
- **Speaker:** `BEEP`, `VOL 90`, `+`, `-`
- **Servos:** `SERVO HOME`, `SERVO TEST`, `SERVO DANCE`, `SERVO DANCE_LEGS`, `SERVO DANCE_ARMS`, `SERVO WAVE`, `SERVO HAPPY`, `SERVO CHEER`, `SERVO NOD`, `SERVO SAD`, `SERVO RELAX`, `SERVO SET LA 120`, `SERVO ARMS 125 55`
- **Microphone:** `MIC TEST`
- **Display:** `RESET`
