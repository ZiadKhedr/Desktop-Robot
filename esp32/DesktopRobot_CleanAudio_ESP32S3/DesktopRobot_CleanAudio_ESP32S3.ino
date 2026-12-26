/*
 * ============================================================================
 * Desktop Robot — Clean Audio Edition for ESP32-S3 (Zero Capacitors)
 *   DesktopRobot_CleanAudio_ESP32S3 — Anti-Clipping Loud-Audio Edition
 * ============================================================================
 * Combines ALL 4 subsystems on ONE ESP32-S3 over ONE USB Serial port:
 *   1. MAX9814 Microphone  (GPIO 4  / ADC1_CH3, 16 kHz DMA + HP/LP + Soft AGC + Limiter)
 *   2. 1.8" ST7735 Screen  (GPIO 10..14 / FSPI, GFXcanvas16 flicker-free smooth eyes)
 *   3. PAM8403 Speaker     (GPIO 15 / 8-bit @ 312.5 kHz APB LEDC PWM, 48 kHz 2x-interpolated HW ISR,
 *                           220 Hz voice HPF + fast-attack compressor/limiter + 38% ceiling)
 *   4. 6 Servos LL/RL/LF/RF + LA/RA (GPIO 16, 17, 18, 21 + 1, 2 / 50 Hz 14-bit LEDC, non-blocking smooth)
 *
 * Arduino IDE Settings (Tools):
 *   - Board:            ESP32S3 Dev Module
 *   - USB CDC On Boot:  Enabled  (if plugged into Native USB port — RECOMMENDED)
 *                       Disabled (if plugged into UART/COM port)
 *   - Libraries needed: ONLY Adafruit_GFX + Adafruit_ST7735 (NO extra eye library!)
 *
 * Exact Pin Map (Matches DesktopRobot_Final_Wiring_Plan.pdf — Zero Capacitors):
 *   MAX9814 Mic:     VDD->3V3 (NEVER 5V!), GND->ESP GND, OUT->GPIO 4,
 *                    GAIN->GND (50 dB) or Floating (60 dB), AR->Floating (1:4000)
 *   Analog Guard:    GPIO 5 left unused
 *   ST7735 Screen:   VCC->5V, LED/BL->3V3, GND->GND,
 *                    CS->GPIO 10, MOSI->GPIO 11, SCK->GPIO 12, DC->GPIO 13, RST->GPIO 14
 *   PAM8403 Speaker: L->GPIO 15 (direct wire), R->GND, G/⊥->GND,
 *                    +5V->Ext 5V (max 5.5V), '-'->Star GND, L+/L- -> Speaker ONLY
 *   6 Servos:        Legs/Feet: LL->GPIO 16, RL->GPIO 17, LF->GPIO 18, RF->GPIO 21
 *                    Arms:      LA->GPIO 1,  RA->GPIO 2
 *                    Red->Ext 5V (>=3A recommended), Brown->Star GND
 *
 * Dual-Core Task Layout (Zero WDT resets, Zero audio jitter):
 *   - HW Timer ISR:      Jitter-free 48 kHz (2x interpolated 24 kHz) PAM8403 @ 312.5 kHz APB LEDC PWM
 *   - Core 1 (loop):     Chime synthesizer + idle yield
 *   - Core 0 (micTask):  16 kHz MAX9814 DMA capture + DSP -> framed USB packets
 *   - Core 0 (ctrlTask): Serial RX parser + smooth GFXcanvas16 eyes + smooth servos
 *
 * Interactive Serial Monitor Commands (921600 baud, Newline):
 *   Moods:   IDLE, LISTENING, SPEAKING, THINKING, HAPPY, LAUGH, SAD, TIRED, ANGRY, CONFUSED, BLINK
 *   Speaker: BEEP, VOL 90, +, -, CEIL 38, COMP ON | COMP OFF, PWM 312 | PWM 156 | PWM 72
 *   Servos:  SERVO HOME, SERVO TEST, SERVO DANCE, SERVO DANCE_LEGS, SERVO DANCE_ARMS,
 *            SERVO WAVE, SERVO HAPPY, SERVO CHEER, SERVO NOD, SERVO SAD, SERVO RELAX,
 *            SERVO SET LA 120, SERVO ARMS 125 55, SERVO POSE 90 90 90 90 90 90
 *   Mic:     MIC TEST, MIC START, MIC STOP
 *   Other:   RESET, HELP
 * ============================================================================
 */

#include <Arduino.h>
#include <SPI.h>
#include <Adafruit_GFX.h>
#include <Adafruit_ST7735.h>
#include <math.h>
#include <stdarg.h>
#include <string.h>
#include <esp_arduino_version.h>

#include "esp_adc/adc_continuous.h"
#include "esp_timer.h"
#include "soc/ledc_struct.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

// Declared before all functions so Arduino IDE's auto-prototype generator sees RobotMood
enum RobotMood : uint8_t {
  MOOD_IDLE = 0,
  MOOD_LISTENING,
  MOOD_SPEAKING,
  MOOD_THINKING,
  MOOD_HAPPY,
  MOOD_LAUGH,
  MOOD_SAD,
  MOOD_ANGRY,
  MOOD_CONFUSED
};

static void setEyeMoodTarget(RobotMood m);

#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
  #define USE_LEDC_V3 1
#else
  #define USE_LEDC_V3 0
#endif

// ============================================================================
// 1. UNIFIED PIN MAP (Zero Pin Conflicts, Zero Capacitors)
// ============================================================================
static constexpr int MIC_PIN       = 4;   // MAX9814 OUT   (ADC1_CH3)
// GPIO 5 intentionally unused as analog noise guard next to GPIO 4
static constexpr int TFT_CS        = 10;  // ST7735 CS     (FSPI)
static constexpr int TFT_MOSI      = 11;  // ST7735 SDA    (FSPI)
static constexpr int TFT_SCLK      = 12;  // ST7735 SCL    (FSPI)
static constexpr int TFT_DC        = 13;  // ST7735 DC/A0
static constexpr int TFT_RST       = 14;  // ST7735 RES
static constexpr int AUDIO_PIN     = 15;  // PAM8403 L In  (Direct wire, 70 kHz 10-bit PWM)
static constexpr int SERVO_LL_PIN  = 16;  // Left Leg
static constexpr int SERVO_RL_PIN  = 17;  // Right Leg
static constexpr int SERVO_LF_PIN  = 18;  // Left Foot
static constexpr int SERVO_RF_PIN  = 21;  // Right Foot
static constexpr int SERVO_LA_PIN  = 1;   // Left Arm  (Right header, opposite Mic GPIO 4)
static constexpr int SERVO_RA_PIN  = 2;   // Right Arm (Right header, opposite Mic GPIO 4)

static constexpr unsigned long SERIAL_BAUD = 921600;

// ============================================================================
// 2. BINARY FULL-DUPLEX PACKET PROTOCOL (0xAA 0x55 <type> <len_lo> <len_hi> <payload>)
// ============================================================================
static constexpr uint8_t  PKT_SYNC1        = 0xAA;
static constexpr uint8_t  PKT_SYNC2        = 0x55;
// Downlink (PC -> ESP32-S3)
static constexpr uint8_t  PKT_TYPE_AUDIO   = 0x01; // 24 kHz int16 mono PCM chunks
static constexpr uint8_t  PKT_TYPE_STOP    = 0x02; // Immediate audio flush (barge-in)
static constexpr uint8_t  PKT_TYPE_MOOD    = 0x03; // Mood / BEEP / VOL / RESET ASCII
static constexpr uint8_t  PKT_TYPE_SERVO   = 0x04; // Servo ASCII command
static constexpr uint8_t  PKT_TYPE_MICCTRL = 0x05; // "START"/"1", "STOP"/"0", "TEST"/"T"
// Uplink (ESP32-S3 -> PC)
static constexpr uint8_t  PKT_TYPE_MICDATA = 0x11; // 16 kHz int16 mono PCM frames (512 bytes)
static constexpr uint8_t  PKT_TYPE_LOG     = 0x12; // Framed UTF-8 status/log text
static constexpr uint16_t MAX_PKT_LEN      = 4096;

static SemaphoreHandle_t serialTxMutex = nullptr;
static volatile bool binaryModeActive  = false; // Auto-enabled when PC sends framed packets
static Stream *hostPort = &Serial;

#if (!defined(ARDUINO_USB_CDC_ON_BOOT) || !ARDUINO_USB_CDC_ON_BOOT) && defined(ARDUINO_USB_MODE) && (ARDUINO_USB_MODE == 1)
  #include "HWCDC.h"
  #define DUAL_USB_SERIAL_FALLBACK 1
  static HWCDC nativeUsbPort;
#else
  #define DUAL_USB_SERIAL_FALLBACK 0
#endif

static void sendPacketRaw(uint8_t pktType, const uint8_t *payload, uint16_t len) {
  if (hostPort == nullptr) return;
  uint8_t hdr[5] = {
    PKT_SYNC1,
    PKT_SYNC2,
    pktType,
    (uint8_t)(len & 0xFF),
    (uint8_t)((len >> 8) & 0xFF)
  };
  if (serialTxMutex && xSemaphoreTake(serialTxMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
    hostPort->write(hdr, sizeof(hdr));
    if (len > 0 && payload != nullptr) {
      hostPort->write(payload, len);
    }
    xSemaphoreGive(serialTxMutex);
  }
}

static void logLine(const char *msg) {
  if (hostPort == nullptr || msg == nullptr) return;
  size_t len = strlen(msg);
  if (binaryModeActive) {
    if (len > 512) len = 512;
    sendPacketRaw(PKT_TYPE_LOG, (const uint8_t *)msg, (uint16_t)len);
  } else {
    if (serialTxMutex && xSemaphoreTake(serialTxMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
      hostPort->println(msg);
      xSemaphoreGive(serialTxMutex);
    }
  }
}

static void logPrintf(const char *fmt, ...) {
  char buf[220];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(buf, sizeof(buf), fmt, ap);
  va_end(ap);
  logLine(buf);
}

// ============================================================================
// 3. LATEST SPEAKER SETTINGS (PAM8403 — 8-bit @ 312.5 kHz APB LEDC PWM, 48 kHz 2x ISR)
//    312.5 kHz carrier sits ABOVE PAM8403's ~250 kHz Class-D oscillator (zero beat crackle!)
// ============================================================================
static constexpr uint32_t AUDIO_SAMPLE_RATE = 24000;
static constexpr uint32_t AUDIO_ISR_RATE    = 48000;  // 2x linear interpolation @ 48 kHz
static constexpr uint32_t PWM_FREQ          = 312500; // 80 MHz / 256 (exact div=1.000, ultrasonic above PAM8403!)
static constexpr uint8_t  PWM_RES           = 8;      // 8-bit (0..255) + 48 kHz noise shaping = >10.5-bit SNR
static constexpr uint8_t  PWM_CH_AUDIO      = 0;      // Channel 0 / Timer 0

static uint32_t pwmFreqCur = PWM_FREQ;
static uint8_t  pwmResCur  = PWM_RES;
static uint16_t pwmMid     = 128;
static uint16_t pwmMax     = 255;
static volatile float    speakerVolume       = 0.90f; // Mapped smoothly inside calibrated PAM8403 ceiling
static volatile uint8_t  speakerCeilPct      = 38;    // Direct-wire PAM8403 anti-clipping ceiling (20..100%)
static volatile bool     speakerCompEnabled  = true;  // Real-time 220 Hz HPF + fast-attack peak limiter
static volatile int32_t  speakerGain         = 43;    // Precomputed integer gain for ISR (vol * ceil * (pwmMid - 1))
static volatile bool     audioResetRequested = false;
static volatile bool     playChimeRequested  = false; // Stay dead-silent at boot; trigger with BEEP
static volatile uint16_t speakerAudioLevel   = 0;     // Smoothed voice level
static volatile bool     speakerIsPlaying    = false;
static volatile bool     speakerPwmActive    = false; // True only while audio is actively playing

static constexpr uint32_t SPEAKER_IDLE_MUTE_MS = 900UL; // Stay warm across sentence pauses; mute to 0V DC after speech

// 128 KB Lock-Free SPSC Ring Buffer (~2.73 s @ 24 kHz int16 mono — zero underruns!)
static constexpr uint32_t RING_BUF_SIZE       = 131072U;
static constexpr uint32_t RING_BUF_MASK       = RING_BUF_SIZE - 1U;
static constexpr uint32_t PREBUF_BYTES        = 7680U; // ~160 ms prebuffer @ 24 kHz int16 mono
static constexpr uint32_t PREBUF_WAIT_MS      = 160UL;
static constexpr uint32_t AUDIO_RAMP_TICKS    = 1200U; // 25 ms pop-free wake/mute ramp @ 48 kHz
static constexpr uint32_t PREBUF_WAIT_TICKS   = PREBUF_WAIT_MS * 48U;
static constexpr uint32_t IDLE_MUTE_TICKS     = SPEAKER_IDLE_MUTE_MS * 48U;

static uint8_t           ringBuf[RING_BUF_SIZE];
static volatile uint32_t ringHead       = 0; // Written ONLY by producer (protected by audioPushMutex)
static volatile uint32_t ringTail       = 0; // Written ONLY by consumer (onAudioTimer ISR)
static SemaphoreHandle_t audioPushMutex = nullptr;
static hw_timer_t       *audioTimer     = nullptr;

enum AudioIsrState : uint8_t {
  AUDIO_OFF = 0,
  AUDIO_WAKING,
  AUDIO_PLAYING,
  AUDIO_HOLD_MID,
  AUDIO_MUTING
};

static volatile AudioIsrState audioState = AUDIO_OFF;
static volatile uint16_t isrCurDuty      = 0;
static volatile uint16_t isrRampFrom     = 0;
static volatile uint16_t isrRampTo       = 0;
static volatile uint32_t isrRampStep     = 0;
static volatile uint32_t isrWaitTicks    = 0;
static volatile uint32_t isrIdleTicks    = 0;
static volatile int32_t  isrQErr         = 0;
static volatile uint8_t  isrSubPhase     = 0;
static volatile int32_t  isrPrevSample   = 0;
static volatile int32_t  isrNextSample   = 0;
static volatile uint8_t  isrDecayLeft    = 0;
static volatile int32_t  isrHpPrevIn     = 0;
static volatile int32_t  isrHpPrevOut    = 0;
static volatile int32_t  isrCompEnv      = 0;
static volatile uint32_t isrAbsAccum     = 0;
static volatile uint16_t isrLevelCount   = 0;

static inline void writeAudioPwm(uint16_t duty) {
#if USE_LEDC_V3
  ledcWrite(AUDIO_PIN, duty);
#else
  ledcWrite(PWM_CH_AUDIO, duty);
#endif
}

// IRAM-safe direct Channel 0 duty update (~150 ns, zero HAL locks or float math)
static inline void IRAM_ATTR writeAudioPwmIsr(uint16_t duty) {
  isrCurDuty = duty;
  LEDC.channel_group[0].channel[PWM_CH_AUDIO].duty.duty = ((uint32_t)duty) << 4;
  LEDC.channel_group[0].channel[PWM_CH_AUDIO].conf1.duty_start = 1;
  LEDC.channel_group[0].channel[PWM_CH_AUDIO].conf0.low_speed_update = 1;
}

static inline void IRAM_ATTR resetAudioDspStateIsr() {
  isrQErr       = 0;
  isrSubPhase   = 0;
  isrPrevSample = 0;
  isrNextSample = 0;
  isrDecayLeft  = 0;
  isrHpPrevIn   = 0;
  isrHpPrevOut  = 0;
  isrCompEnv    = 0;
}

static void updateSpeakerGain() {
  float eff = speakerVolume * ((float)speakerCeilPct / 100.0f);
  int32_t g = (int32_t)lroundf(eff * (float)(pwmMid - 1));
  if (g < 1) g = 1;
  if (g > (int32_t)(pwmMid - 2)) g = (int32_t)(pwmMid - 2);
  speakerGain = g;
}

static void setSpeakerVolume(float vol) {
  if (vol < 0.10f) vol = 0.10f;
  if (vol > 1.00f) vol = 1.00f;
  speakerVolume = vol;
  updateSpeakerGain();
  logPrintf("OK: VOL %.0f%% (ceil=%u%% gain=%ld/%u)", vol * 100.0f, (unsigned)speakerCeilPct, (long)speakerGain, (unsigned)(pwmMid - 1));
}

static void setSpeakerCeiling(int pct) {
  if (pct < 20) pct = 20;
  if (pct > 100) pct = 100;
  speakerCeilPct = (uint8_t)pct;
  updateSpeakerGain();
  logPrintf("OK: CEIL %u%% (gain=%ld/%u)", (unsigned)speakerCeilPct, (long)speakerGain, (unsigned)(pwmMid - 1));
}

static inline uint32_t ringAvailable() {
  uint32_t h = ringHead;
  uint32_t t = ringTail;
  return h - t;
}

static inline uint32_t ringFree() {
  return (RING_BUF_SIZE - 1U) - ringAvailable();
}

// Strict SPSC producer push (never touches ringTail; serialized via audioPushMutex)
static void ringPushBytes(const uint8_t *data, size_t len) {
  if (data == nullptr) return;
  size_t alignedLen = len & ~((size_t)1U);
  if (alignedLen == 0) return;

  if (audioPushMutex) xSemaphoreTake(audioPushMutex, portMAX_DELAY);

  uint32_t freeBytes = ringFree() & ~1U;
  size_t toWrite = (alignedLen <= freeBytes) ? alignedLen : (size_t)freeBytes;
  if (toWrite > 0) {
    uint32_t head = ringHead;
    size_t idx = head & RING_BUF_MASK;
    size_t firstPart = RING_BUF_SIZE - idx;
    if (firstPart >= toWrite) {
      memcpy(&ringBuf[idx], data, toWrite);
    } else {
      memcpy(&ringBuf[idx], data, firstPart);
      memcpy(&ringBuf[0], data + firstPart, toWrite - firstPart);
    }
    __sync_synchronize();
    ringHead = head + (uint32_t)toWrite;
  }

  if (audioPushMutex) xSemaphoreGive(audioPushMutex);
}

// Jitter-free 48 kHz Hardware Timer ISR: 2x linear interpolation + gentle 1st-order noise shaping
static void IRAM_ATTR onAudioTimer() {
  if (audioResetRequested) {
    ringTail = ringHead;
    resetAudioDspStateIsr();
    isrWaitTicks = 0;
    isrIdleTicks = 0;
    isrAbsAccum = 0;
    isrLevelCount = 0;
    speakerIsPlaying = false;
    speakerAudioLevel = 0;
    if (audioState != AUDIO_OFF && isrCurDuty > 0) {
      isrRampFrom = isrCurDuty;
      isrRampTo = 0;
      isrRampStep = 0;
      audioState = AUDIO_MUTING;
    } else {
      writeAudioPwmIsr(0);
      speakerPwmActive = false;
      audioState = AUDIO_OFF;
    }
    audioResetRequested = false;
    return;
  }

  uint32_t head = ringHead;
  uint32_t tail = ringTail;
  uint32_t avail = (head - tail) & ~1U;

  switch (audioState) {
    case AUDIO_OFF: {
      speakerIsPlaying = false;
      speakerPwmActive = false;
      speakerAudioLevel = 0;
      if (avail >= PREBUF_BYTES) {
        isrWaitTicks = 0;
        isrRampFrom = 0;
        isrRampTo = pwmMid;
        isrRampStep = 0;
        speakerPwmActive = true;
        speakerIsPlaying = true;
        audioState = AUDIO_WAKING;
      } else if (avail > 0) {
        isrWaitTicks++;
        if (isrWaitTicks >= PREBUF_WAIT_TICKS) {
          isrWaitTicks = 0;
          isrRampFrom = 0;
          isrRampTo = pwmMid;
          isrRampStep = 0;
          speakerPwmActive = true;
          speakerIsPlaying = true;
          audioState = AUDIO_WAKING;
        }
      } else {
        isrWaitTicks = 0;
      }
      break;
    }

    case AUDIO_WAKING: {
      isrRampStep++;
      uint32_t d = ((uint32_t)isrRampTo * isrRampStep) / AUDIO_RAMP_TICKS;
      if (d > pwmMax) d = pwmMax;
      writeAudioPwmIsr((uint16_t)d);
      if (isrRampStep >= AUDIO_RAMP_TICKS) {
        resetAudioDspStateIsr();
        isrAbsAccum = 0;
        isrLevelCount = 0;
        audioState = AUDIO_PLAYING;
      }
      break;
    }

    case AUDIO_PLAYING: {
      int32_t s = 0;
      if (isrSubPhase == 0) {
        if (avail >= 2U) {
          uint32_t idx = tail & RING_BUF_MASK;
          uint16_t lo = ringBuf[idx];
          uint16_t hi = ringBuf[(idx + 1U) & RING_BUF_MASK];
          int32_t raw = (int32_t)(int16_t)(lo | (hi << 8));
          ringTail = tail + 2U;
          isrDecayLeft = 128;

          if (speakerCompEnabled) {
            // 1) 220 Hz voice-band HPF (strips sub-bass spikes that sag 5V rail & rattle speaker)
            int32_t hpAcc = 242 * (isrHpPrevOut + raw - isrHpPrevIn);
            int32_t hpOut = (hpAcc >= 0) ? ((hpAcc + 128) >> 8) : -(((-hpAcc) + 128) >> 8);
            isrHpPrevIn = raw;
            if (hpOut > 32767) hpOut = 32767;
            else if (hpOut < -32768) hpOut = -32768;
            isrHpPrevOut = hpOut;

            // 2) Fast-attack (~0.17 ms) / smooth-release (~43 ms) peak envelope follower
            int32_t absX = (hpOut >= 0) ? hpOut : -hpOut;
            if (absX > isrCompEnv) {
              isrCompEnv += ((absX - isrCompEnv) + 3) >> 2;
            } else {
              isrCompEnv -= (isrCompEnv - absX) >> 10;
            }

            // 3) 8:1 dynamic vocal compressor + 1.35x makeup boost below knee
            int32_t gainQ12 = 5530; // 1.35x clean vocal makeup
            if (isrCompEnv > 8000) {
              int32_t targetOut = 10800 + ((isrCompEnv - 8000) >> 3);
              if (targetOut > 14000) targetOut = 14000;
              gainQ12 = (targetOut << 12) / isrCompEnv;
            }
            int32_t comp = (hpOut * gainQ12) >> 12;

            // 4) Zero-latency C1 hyperbolic safety soft-wall (strictly < +/-16384 -> scaled < +/-32768)
            if (comp > 14000) {
              int32_t ex = comp - 14000;
              comp = 14000 + ((ex * 2384) / (ex + 2384));
            } else if (comp < -14000) {
              int32_t ex = -14000 - comp;
              comp = -14000 - ((ex * 2384) / (ex + 2384));
            }
            int32_t scaled = comp << 1;
            if (scaled > 32767) scaled = 32767;
            else if (scaled < -32768) scaled = -32768;
            isrNextSample = scaled;
          } else {
            isrNextSample = raw;
          }
        } else if (isrDecayLeft > 0) {
          // Smooth ~2.7 ms fade-to-zero on brief underrun prevents pop/click
          isrNextSample = (isrNextSample * 29) >> 5;
          isrDecayLeft--;
        } else {
          isrIdleTicks = 0;
          speakerIsPlaying = false;
          speakerAudioLevel = 0;
          resetAudioDspStateIsr();
          writeAudioPwmIsr(pwmMid);
          audioState = AUDIO_HOLD_MID;
          break;
        }
        s = (isrPrevSample + isrNextSample) >> 1;
        isrSubPhase = 1;
      } else {
        s = isrNextSample;
        isrPrevSample = isrNextSample;
        isrSubPhase = 0;
      }

      if (!speakerCompEnabled) {
        if (s > 32000) s = 32000;
        else if (s < -32000) s = -32000;
      }

      // Upgraded 1st-order noise shaping (0.75 feedback) for +6 dB cleaner voice SNR at calibrated PAM8403 ceiling
      int32_t shaped = (s * speakerGain) - ((isrQErr * 3) >> 2);
      int32_t delta = (shaped + 16384) >> 15;
      int32_t qErr = (delta << 15) - shaped;
      if (qErr > 32768) qErr = 32768;
      else if (qErr < -32768) qErr = -32768;
      isrQErr = qErr;

      int32_t duty = (int32_t)pwmMid + delta;
      if (duty < 0) duty = 0;
      else if (duty > (int32_t)pwmMax) duty = (int32_t)pwmMax;
      writeAudioPwmIsr((uint16_t)duty);

      int32_t absS = (s >= 0) ? s : -s;
      isrAbsAccum += (uint32_t)(absS >> 8);
      isrLevelCount++;
      if (isrLevelCount >= 512U) {
        uint16_t avg = (uint16_t)(isrAbsAccum >> 1);
        speakerAudioLevel = (uint16_t)((speakerAudioLevel * 3U + avg) >> 2);
        isrAbsAccum = 0;
        isrLevelCount = 0;
      }
      break;
    }

    case AUDIO_HOLD_MID: {
      if (avail >= 2U) {
        // Immediate resume across sentence pauses without 160 ms prebuffer stutter
        resetAudioDspStateIsr();
        isrIdleTicks = 0;
        speakerIsPlaying = true;
        audioState = AUDIO_PLAYING;
        break;
      }
      isrIdleTicks++;
      if (isrIdleTicks >= IDLE_MUTE_TICKS) {
        isrRampFrom = isrCurDuty;
        isrRampTo = 0;
        isrRampStep = 0;
        audioState = AUDIO_MUTING;
      }
      break;
    }

    case AUDIO_MUTING: {
      isrRampStep++;
      int32_t d = (int32_t)isrRampFrom - (((int32_t)isrRampFrom * (int32_t)isrRampStep) / (int32_t)AUDIO_RAMP_TICKS);
      if (d < 0) d = 0;
      writeAudioPwmIsr((uint16_t)d);
      if (isrRampStep >= AUDIO_RAMP_TICKS) {
        writeAudioPwmIsr(0);
        speakerPwmActive = false;
        speakerIsPlaying = false;
        audioState = AUDIO_OFF;
      }
      break;
    }
  }
}

static bool attachSpeakerChannel(uint32_t freqHz, uint8_t resBits) {
#if USE_LEDC_V3
  bool ok = ledcAttachChannel(AUDIO_PIN, freqHz, resBits, PWM_CH_AUDIO);
  if (!ok) return false;
#else
  ledcSetup(PWM_CH_AUDIO, freqHz, resBits);
  ledcAttachPin(AUDIO_PIN, PWM_CH_AUDIO);
#endif
  pwmFreqCur = freqHz;
  pwmResCur  = resBits;
  pwmMid     = (uint16_t)(1U << (resBits - 1U));
  pwmMax     = (uint16_t)((1U << resBits) - 1U);
  updateSpeakerGain();
  writeAudioPwm(0);
  isrCurDuty = 0;
  return true;
}

static bool reconfigureSpeakerPwm(uint32_t freqHz, uint8_t resBits) {
  if (audioTimer != nullptr) {
    timerStop(audioTimer);
  }
  ringTail = ringHead;
  resetAudioDspStateIsr();
  isrWaitTicks = 0;
  isrIdleTicks = 0;
  speakerIsPlaying = false;
  speakerPwmActive = false;
  speakerAudioLevel = 0;
  audioState = AUDIO_OFF;

#if USE_LEDC_V3
  ledcDetach(AUDIO_PIN);
#endif
  bool ok = attachSpeakerChannel(freqHz, resBits);
  if (!ok) {
    attachSpeakerChannel(PWM_FREQ, PWM_RES);
  }
  if (audioTimer != nullptr) {
    timerStart(audioTimer);
  }
  logPrintf("OK: PWM %luHz %u-bit (max=%u)", (unsigned long)pwmFreqCur, (unsigned)pwmResCur, pwmMax);
  return ok;
}

static void initSpeakerPwm() {
#if USE_LEDC_V3
  // Force 80 MHz APB clock BEFORE attaching any LEDC channels so 312.5kHz/156kHz/72kHz all work cleanly!
  ledcSetClockSource(LEDC_USE_APB_CLK);
#endif
  if (!attachSpeakerChannel(PWM_FREQ, PWM_RES)) {
    attachSpeakerChannel(62500, 8);
  }
  speakerPwmActive = false;
  speakerIsPlaying = false;

  // Start jitter-free 48 kHz hardware timer (40 MHz / 833 = 48,019.2 Hz = 2x interpolated 24 kHz)
  audioTimer = timerBegin(40000000);
  if (audioTimer != nullptr) {
    timerAttachInterrupt(audioTimer, &onAudioTimer);
    timerAlarm(audioTimer, 833, true, 0);
  }
}

static void pushToneToRing(float freqHz, int durationMs, float ampFrac) {
  int16_t buf[240];
  const uint32_t totalSamples = (AUDIO_SAMPLE_RATE * (uint32_t)durationMs) / 1000U;
  const uint32_t fadeSamples  = (AUDIO_SAMPLE_RATE * 12U) / 1000U;
  uint32_t pos = 0;

  while (pos < totalSamples && !audioResetRequested) {
    size_t chunk = totalSamples - pos;
    if (chunk > 240U) chunk = 240U;
    for (size_t i = 0; i < chunk; ++i) {
      uint32_t n = pos + (uint32_t)i;
      float env = 1.0f;
      if (n < fadeSamples) env = (float)n / (float)fadeSamples;
      else if (n > totalSamples - fadeSamples) env = (float)(totalSamples - n) / (float)fadeSamples;
      if (env < 0.0f) env = 0.0f;
      float s = sinf(2.0f * (float)M_PI * freqHz * ((float)n / (float)AUDIO_SAMPLE_RATE));
      buf[i] = (int16_t)lroundf(s * 28000.0f * ampFrac * env);
    }
    while ((ringFree() < (uint32_t)(chunk * sizeof(int16_t))) && !audioResetRequested) {
      vTaskDelay(pdMS_TO_TICKS(5));
    }
    if (audioResetRequested) return;
    ringPushBytes((const uint8_t *)buf, chunk * sizeof(int16_t));
    pos += (uint32_t)chunk;
  }
}

static void pushSilenceToRing(int durationMs) {
  int16_t zeros[240] = {0};
  uint32_t remaining = (AUDIO_SAMPLE_RATE * (uint32_t)durationMs) / 1000U;
  while (remaining > 0 && !audioResetRequested) {
    size_t chunk = (remaining > 240U) ? 240U : (size_t)remaining;
    while ((ringFree() < (uint32_t)(chunk * sizeof(int16_t))) && !audioResetRequested) {
      vTaskDelay(pdMS_TO_TICKS(5));
    }
    if (audioResetRequested) return;
    ringPushBytes((const uint8_t *)zeros, chunk * sizeof(int16_t));
    remaining -= (uint32_t)chunk;
  }
}

static void playChime() {
  pushToneToRing(523.25f, 110, 0.78f); // C5
  pushSilenceToRing(20);
  pushToneToRing(659.25f, 110, 0.78f); // E5
  pushSilenceToRing(20);
  pushToneToRing(783.99f, 145, 0.78f); // G5
}

// ============================================================================
// 4. LATEST MIC SETTINGS (MAX9814 — GPIO 4 / ADC1_CH3, 16 kHz DMA + Tuned DSP)
// ============================================================================
static constexpr uint32_t MIC_SAMPLE_RATE   = 16000;
static constexpr size_t   SAMPLES_PER_FRAME = 256;
static constexpr size_t   CONV_FRAME_SIZE   = SAMPLES_PER_FRAME * SOC_ADC_DIGI_RESULT_BYTES;
static constexpr size_t   MAX_STORE_BUF_SIZE = CONV_FRAME_SIZE * 8;

// Exact tuned DSP & Soft AGC parameters from DesktopRobot_Mic_ESP32S3.ino
static constexpr float HP_ALPHA        = 0.03f;
static constexpr float LP_ALPHA        = 0.75f;
static constexpr bool  ENABLE_SOFT_AGC = true;
static constexpr float BASE_GAIN       = 22.0f;
static constexpr float MIN_GAIN        = 10.0f;
static constexpr float MAX_GAIN        = 55.0f;
static constexpr float TARGET_RMS      = 6500.0f;
static constexpr float NOISE_FLOOR_ADC = 12.0f;
static constexpr float AGC_ATTACK      = 0.55f;
static constexpr float AGC_RELEASE     = 0.12f;

static adc_continuous_handle_t adc_handle  = nullptr;
static adc_channel_t           adc_channel = ADC_CHANNEL_3;
static bool                    adc_ready   = false;

static uint8_t  micRawBuf[CONV_FRAME_SIZE];
static float    micFiltBuf[SAMPLES_PER_FRAME];
static int16_t  micPcmBuf[SAMPLES_PER_FRAME];

static volatile bool micStreamRequested = false;
static volatile bool micTestRequested   = false;

static int16_t softLimit(float x) {
  if (x > 28000.0f) {
    float excess = x - 28000.0f;
    x = 28000.0f + excess / (1.0f + excess / 4500.0f);
  } else if (x < -28000.0f) {
    float excess = -28000.0f - x;
    x = -28000.0f - excess / (1.0f + excess / 4500.0f);
  }
  int32_t s = (int32_t)x;
  if (s > 32767) s = 32767;
  if (s < -32768) s = -32768;
  return (int16_t)s;
}

static bool initAdcContinuous() {
  adc_unit_t adc_unit = ADC_UNIT_1;
  esp_err_t err = adc_continuous_io_to_channel(MIC_PIN, &adc_unit, &adc_channel);
  if (err != ESP_OK || adc_unit != ADC_UNIT_1) {
    logPrintf("ERROR: GPIO %d is not ADC1.", MIC_PIN);
    return false;
  }

  adc_continuous_handle_cfg_t handle_cfg = {};
  handle_cfg.max_store_buf_size = MAX_STORE_BUF_SIZE;
  handle_cfg.conv_frame_size    = CONV_FRAME_SIZE;
  handle_cfg.flags.flush_pool   = 1;

  err = adc_continuous_new_handle(&handle_cfg, &adc_handle);
  if (err != ESP_OK) {
    logPrintf("ERROR: adc_continuous_new_handle=%d", (int)err);
    return false;
  }

  adc_digi_pattern_config_t pattern = {};
  pattern.atten     = ADC_ATTEN_DB_12;
  pattern.channel   = (uint8_t)adc_channel;
  pattern.unit      = ADC_UNIT_1;
  pattern.bit_width = SOC_ADC_DIGI_MAX_BITWIDTH; // 12-bit

  adc_continuous_config_t dig_cfg = {};
  dig_cfg.pattern_num    = 1;
  dig_cfg.adc_pattern    = &pattern;
  dig_cfg.sample_freq_hz = MIC_SAMPLE_RATE;
  dig_cfg.conv_mode      = ADC_CONV_SINGLE_UNIT_1;
  dig_cfg.format         = ADC_DIGI_OUTPUT_FORMAT_TYPE2;

  err = adc_continuous_config(adc_handle, &dig_cfg);
  if (err != ESP_OK) {
    logPrintf("ERROR: adc_continuous_config=%d", (int)err);
    adc_continuous_deinit(adc_handle);
    adc_handle = nullptr;
    return false;
  }
  return true;
}

static void runMicTest3s() {
  if (!adc_ready) {
    logLine("ERROR: Mic ADC not initialized.");
    logLine("TEST_DONE");
    return;
  }
  adc_continuous_flush_pool(adc_handle);
  if (adc_continuous_start(adc_handle) != ESP_OK) {
    logLine("ERROR: Failed to start Mic ADC.");
    logLine("TEST_DONE");
    return;
  }

  logLine("TEST_START: Speak into MAX9814 mic for 3 seconds...");
  uint32_t bytes_read = 0;
  adc_continuous_read(adc_handle, micRawBuf, CONV_FRAME_SIZE, &bytes_read, 100);

  uint64_t total_sum = 0;
  uint32_t total_count = 0;
  uint32_t max_p2p = 0;

  for (int interval = 1; interval <= 12; interval++) {
    uint32_t interval_start = millis();
    uint32_t min_val = 4095, max_val = 0;
    uint64_t sum_val = 0;
    uint32_t count = 0;

    while (millis() - interval_start < 250) {
      bytes_read = 0;
      esp_err_t err = adc_continuous_read(adc_handle, micRawBuf, CONV_FRAME_SIZE, &bytes_read, 60);
      if (err == ESP_OK && bytes_read > 0) {
        for (uint32_t i = 0; i + SOC_ADC_DIGI_RESULT_BYTES <= bytes_read; i += SOC_ADC_DIGI_RESULT_BYTES) {
          adc_digi_output_data_t *p = (adc_digi_output_data_t *)&micRawBuf[i];
          if (p->type2.channel == (uint32_t)adc_channel) {
            uint32_t v = p->type2.data;
            if (v < min_val) min_val = v;
            if (v > max_val) max_val = v;
            sum_val += v;
            count++;
          }
        }
      }
    }

    uint32_t avg = (count > 0) ? (uint32_t)(sum_val / count) : 0;
    uint32_t p2p = (count > 0 && max_val >= min_val) ? (max_val - min_val) : 0;
    total_sum += sum_val;
    total_count += count;
    if (p2p > max_p2p) max_p2p = p2p;

    int bars = (int)(p2p / 80);
    if (bars > 30) bars = 30;
    char vu[32];
    for (int b = 0; b < 30; b++) vu[b] = (b < bars) ? '#' : '.';
    vu[30] = '\0';

    logPrintf("[%2d/12] avg=%4lu min=%4lu max=%4lu p2p=%4lu |%s|",
              interval, (unsigned long)avg, (unsigned long)min_val,
              (unsigned long)max_val, (unsigned long)p2p, vu);
  }

  adc_continuous_stop(adc_handle);
  adc_continuous_flush_pool(adc_handle);

  uint32_t overall_avg = (total_count > 0) ? (uint32_t)(total_sum / total_count) : 0;
  logPrintf("SUMMARY: overall_avg=%lu, peak_p2p=%lu",
            (unsigned long)overall_avg, (unsigned long)max_p2p);
  if (overall_avg < 200 || overall_avg > 3900) {
    logLine("DIAGNOSIS: Abnormal DC bias! Check VDD->3.3V, GND->GND, OUT->GPIO4.");
  } else if (max_p2p < 40) {
    logLine("DIAGNOSIS: DC bias OK, low swing. Check mic capsule or GAIN pin.");
  } else {
    logLine("DIAGNOSIS: Healthy MAX9814 DC bias and audio signal detected!");
  }
  logLine("TEST_DONE");
}

static void micTask(void *arg) {
  (void)arg;
  bool running = false;
  float dc_offset = 1550.0f;
  float lp_state = 0.0f;
  float current_gain = BASE_GAIN;

  for (;;) {
    if (micTestRequested) {
      if (running) {
        adc_continuous_stop(adc_handle);
        adc_continuous_flush_pool(adc_handle);
        running = false;
      }
      micTestRequested = false;
      runMicTest3s();
      continue;
    }

    if (micStreamRequested && adc_ready) {
      if (!running) {
        adc_continuous_flush_pool(adc_handle);
        if (adc_continuous_start(adc_handle) == ESP_OK) {
          running = true;
          uint32_t bytes_read = 0;
          adc_continuous_read(adc_handle, micRawBuf, CONV_FRAME_SIZE, &bytes_read, 150);

          dc_offset = 1550.0f;
          bytes_read = 0;
          if (adc_continuous_read(adc_handle, micRawBuf, CONV_FRAME_SIZE, &bytes_read, 150) == ESP_OK && bytes_read > 0) {
            uint64_t sum = 0;
            uint32_t cnt = 0;
            for (uint32_t i = 0; i + SOC_ADC_DIGI_RESULT_BYTES <= bytes_read; i += SOC_ADC_DIGI_RESULT_BYTES) {
              adc_digi_output_data_t *p = (adc_digi_output_data_t *)&micRawBuf[i];
              if (p->type2.channel == (uint32_t)adc_channel) {
                sum += p->type2.data;
                cnt++;
              }
            }
            if (cnt > 0) dc_offset = (float)sum / (float)cnt;
          }
          lp_state = 0.0f;
          current_gain = BASE_GAIN;
        } else {
          vTaskDelay(pdMS_TO_TICKS(20));
          continue;
        }
      }

      uint32_t bytes_read = 0;
      esp_err_t err = adc_continuous_read(adc_handle, micRawBuf, CONV_FRAME_SIZE, &bytes_read, 30);
      if (err == ESP_OK && bytes_read > 0) {
        size_t sample_count = 0;
        float sum_sq = 0.0f;
        float frame_peak = 0.0f;

        for (uint32_t i = 0; i + SOC_ADC_DIGI_RESULT_BYTES <= bytes_read; i += SOC_ADC_DIGI_RESULT_BYTES) {
          adc_digi_output_data_t *p = (adc_digi_output_data_t *)&micRawBuf[i];
          if (p->type2.channel == (uint32_t)adc_channel) {
            uint32_t raw = p->type2.data;
            dc_offset += ((float)raw - dc_offset) * HP_ALPHA;
            float hp = (float)raw - dc_offset;
            lp_state += (hp - lp_state) * LP_ALPHA;

            micFiltBuf[sample_count++] = lp_state;
            sum_sq += lp_state * lp_state;
            float abs_val = fabsf(lp_state);
            if (abs_val > frame_peak) frame_peak = abs_val;
            if (sample_count >= SAMPLES_PER_FRAME) break;
          }
        }

        if (sample_count > 0) {
          float next_gain = BASE_GAIN;
          if (ENABLE_SOFT_AGC) {
            float frame_rms = sqrtf(sum_sq / (float)sample_count);
            float desired_gain = BASE_GAIN;
            if (frame_rms >= NOISE_FLOOR_ADC) {
              desired_gain = TARGET_RMS / frame_rms;
              if (desired_gain < MIN_GAIN) desired_gain = MIN_GAIN;
              if (desired_gain > MAX_GAIN) desired_gain = MAX_GAIN;
            }
            if (frame_peak > 1.0f && (frame_peak * desired_gain) > 29000.0f) {
              float peak_cap = 29000.0f / frame_peak;
              if (peak_cap < MIN_GAIN) peak_cap = MIN_GAIN;
              if (peak_cap < desired_gain) desired_gain = peak_cap;
            }
            float alpha = (desired_gain < current_gain) ? AGC_ATTACK : AGC_RELEASE;
            next_gain = current_gain + (desired_gain - current_gain) * alpha;
          } else {
            current_gain = BASE_GAIN;
          }

          float gain_step = (next_gain - current_gain) / (float)sample_count;
          float g = current_gain;
          for (size_t j = 0; j < sample_count; j++) {
            g += gain_step;
            micPcmBuf[j] = softLimit(micFiltBuf[j] * g);
          }
          current_gain = next_gain;

          // Pause mic USB uplink while speaker is actively playing so 100% of USB belongs to clean speech!
          if (!speakerIsPlaying && !speakerPwmActive) {
            sendPacketRaw(PKT_TYPE_MICDATA, (const uint8_t *)micPcmBuf,
                          (uint16_t)(sample_count * sizeof(int16_t)));
          }
        }
      }
    } else {
      if (running) {
        adc_continuous_stop(adc_handle);
        adc_continuous_flush_pool(adc_handle);
        running = false;
      }
      vTaskDelay(pdMS_TO_TICKS(15));
    }
  }
}

// ============================================================================
// 5. NON-BLOCKING SMOOTH 6-SERVO ENGINE (Legs/Feet 16,17,18,21 + Arms 1,2)
// ============================================================================
static constexpr int    NUM_SERVOS             = 6;
static const int        SERVO_PINS[NUM_SERVOS] = { SERVO_LL_PIN, SERVO_RL_PIN, SERVO_LF_PIN, SERVO_RF_PIN, SERVO_LA_PIN, SERVO_RA_PIN };
static const int8_t     SERVO_CHS[NUM_SERVOS]  = { 2, 3, 4, 5, 6, 7 }; // Channels 2..7 = Timers 1, 2, 3 (separate from Audio Ch 0 / Timer 0!)
static const char      *SERVO_CODES[NUM_SERVOS]= { "LL", "RL", "LF", "RF", "LA", "RA" };
static constexpr uint32_t SERVO_FREQ_HZ   = 50;
static constexpr float    SERVO_MIN_US    = 500.0f;
static constexpr float    SERVO_MAX_US    = 2500.0f;
static constexpr int      SERVO_MIN_DEG   = 30;
static constexpr int      SERVO_MAX_DEG   = 150;

// Arm servo calibration (mirrored side-mount defaults; flip DIR to +/-1 if an arm moves opposite)
static constexpr int ARM_LA_HOME = 90;  // Neutral resting angle for Left Arm
static constexpr int ARM_RA_HOME = 90;  // Neutral resting angle for Right Arm
static constexpr int ARM_LA_DIR  =  1;  // +1 raises Left Arm above home; set -1 if reversed
static constexpr int ARM_RA_DIR  = -1;  // -1 raises Right Arm below home (mirrored); set +1 if reversed

static inline int armLA(int raiseDeg) {
  return constrain(ARM_LA_HOME + ARM_LA_DIR * raiseDeg, SERVO_MIN_DEG, SERVO_MAX_DEG);
}

static inline int armRA(int raiseDeg) {
  return constrain(ARM_RA_HOME + ARM_RA_DIR * raiseDeg, SERVO_MIN_DEG, SERVO_MAX_DEG);
}

static uint8_t servoResBits  = 14;       // Auto-falls back to 12-bit if needed
static float   servoFullDuty = 16384.0f;
static int     servosAttachedCount = 0;

static float servoCur[NUM_SERVOS]    = { 90.0f, 90.0f, 90.0f, 90.0f, (float)ARM_LA_HOME, (float)ARM_RA_HOME };
static float servoTarget[NUM_SERVOS] = { 90.0f, 90.0f, 90.0f, 90.0f, (float)ARM_LA_HOME, (float)ARM_RA_HOME };
static float servoStepDeg   = 2.2f; // Max degrees per 15 ms tick (smooth, low current spike)
static bool  servosRelaxed  = true;
static bool  servoForceWrite = false;

// Non-blocking scripted pose queue for DANCE / DANCE_LEGS / DANCE_ARMS / WAVE / HAPPY / CHEER / NOD / SAD / TEST
struct ServoKeyframe {
  int16_t a[NUM_SERVOS];
  uint16_t holdMs;
  float speed;
};

static constexpr int MAX_KEYFRAMES = 32;
static ServoKeyframe servoQueue[MAX_KEYFRAMES];
static int           servoQueueHead   = 0;
static int           servoQueueCount  = 0;
static uint16_t      servoActiveHoldMs = 0;
static uint32_t      servoHoldUntilMs = 0;
static uint32_t      servoLastTickMs  = 0;
static SemaphoreHandle_t servoMutex   = nullptr;

static uint32_t angleToDuty(float angle) {
  if (angle < 0.0f) angle = 0.0f;
  if (angle > 180.0f) angle = 180.0f;
  float us = SERVO_MIN_US + (angle / 180.0f) * (SERVO_MAX_US - SERVO_MIN_US);
  float periodUs = 1000000.0f / (float)SERVO_FREQ_HZ;
  return (uint32_t)((us / periodUs) * servoFullDuty);
}

static void writeServoPwm(int idx, float angle) {
  if (idx < 0 || idx >= NUM_SERVOS) return;
  if (angle < (float)SERVO_MIN_DEG) angle = (float)SERVO_MIN_DEG;
  if (angle > (float)SERVO_MAX_DEG) angle = (float)SERVO_MAX_DEG;
  uint32_t duty = angleToDuty(angle);
#if USE_LEDC_V3
  ledcWrite(SERVO_PINS[idx], duty);
#else
  ledcWrite(SERVO_CHS[idx], duty);
#endif
}

static void relaxServos() {
  servoQueueCount = 0;
  servoQueueHead = 0;
  servoActiveHoldMs = 0;
  servoHoldUntilMs = 0;
  servosRelaxed = true;
  servoForceWrite = false;
  for (int i = 0; i < NUM_SERVOS; ++i) {
#if USE_LEDC_V3
    ledcWrite(SERVO_PINS[i], 0);
#else
    ledcWrite(SERVO_CHS[i], 0);
#endif
  }
}

static void initServos() {
  servosAttachedCount = 0;
  servoResBits = 14;
  servoFullDuty = 16384.0f;

  for (int i = 0; i < NUM_SERVOS; ++i) {
    bool ok = true;
#if USE_LEDC_V3
    // Explicitly assign Channels 2..7 (Timers 1, 2, 3) so Speaker Timer 0 NEVER interferes!
    ok = ledcAttachChannel(SERVO_PINS[i], SERVO_FREQ_HZ, servoResBits, SERVO_CHS[i]);
    if (!ok && i == 0 && servoResBits == 14) {
      // Fallback to 12-bit (0..4095) BEFORE attaching remaining servos so all 6 share identical scaling
      servoResBits = 12;
      servoFullDuty = 4096.0f;
      ok = ledcAttachChannel(SERVO_PINS[i], SERVO_FREQ_HZ, servoResBits, SERVO_CHS[i]);
    }
#else
    ledcSetup(SERVO_CHS[i], SERVO_FREQ_HZ, servoResBits);
    ledcAttachPin(SERVO_PINS[i], SERVO_CHS[i]);
#endif
    if (ok) {
      servosAttachedCount++;
      writeServoPwm(i, servoCur[i]);
    }
    delay(80); // Staggered 80 ms centering prevents simultaneous inrush current
  }
  delay(150);
  relaxServos();
}

static void clearServoQueue() {
  servoQueueHead = 0;
  servoQueueCount = 0;
  servoActiveHoldMs = 0;
  servoHoldUntilMs = 0;
  for (int i = 0; i < NUM_SERVOS; ++i) {
    servoTarget[i] = servoCur[i];
  }
}

static void enqueueServoPose(int ll, int rl, int lf, int rf, int la, int ra, uint16_t holdMs, float speed) {
  if (servoQueueCount >= MAX_KEYFRAMES) return;
  int slot = (servoQueueHead + servoQueueCount) % MAX_KEYFRAMES;
  servoQueue[slot].a[0] = constrain(ll, SERVO_MIN_DEG, SERVO_MAX_DEG);
  servoQueue[slot].a[1] = constrain(rl, SERVO_MIN_DEG, SERVO_MAX_DEG);
  servoQueue[slot].a[2] = constrain(lf, SERVO_MIN_DEG, SERVO_MAX_DEG);
  servoQueue[slot].a[3] = constrain(rf, SERVO_MIN_DEG, SERVO_MAX_DEG);
  servoQueue[slot].a[4] = constrain(la, SERVO_MIN_DEG, SERVO_MAX_DEG);
  servoQueue[slot].a[5] = constrain(ra, SERVO_MIN_DEG, SERVO_MAX_DEG);
  servoQueue[slot].holdMs = holdMs;
  servoQueue[slot].speed = speed;
  servoQueueCount++;
  if (servosRelaxed) {
    servoForceWrite = true; // Ensure PWM wakes up immediately even when target == current
  }
  servosRelaxed = false;
}

struct ScopedMutex {
  SemaphoreHandle_t m;
  bool locked;
  ScopedMutex(SemaphoreHandle_t mtx, TickType_t ticks) : m(mtx), locked(false) {
    if (m != nullptr) locked = (xSemaphoreTake(m, ticks) == pdTRUE);
    else locked = true;
  }
  ~ScopedMutex() {
    if (m != nullptr && locked) xSemaphoreGive(m);
  }
};

static void handleServoCommand(String cmd) {
  ScopedMutex guard(servoMutex, pdMS_TO_TICKS(50));
  if (!guard.locked) return;
  cmd.trim();
  cmd.toUpperCase();
  if (cmd.startsWith("SERVO ")) {
    cmd = cmd.substring(6);
    cmd.trim();
  }
  if (cmd.length() == 0) return;

  if (cmd == "RELAX" || cmd == "OFF") {
    relaxServos();
    logLine("OK: SERVO RELAX");
    return;
  }

  if (cmd == "HOME" || cmd == "CENTER" || cmd == "STOP") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 120, 2.0f);
    logLine("OK: SERVO HOME");
    return;
  }

  // Full-body dance: legs + feet groove + alternating arm pumps + double-arm finale
  if (cmd == "DANCE") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 90, 2.6f);
    for (int r = 0; r < 3; ++r) {
      enqueueServoPose(110, 110, 72, 72, armLA(30), armRA(-18), 120, 2.8f);
      enqueueServoPose(70, 70, 108, 108, armLA(-18), armRA(30), 120, 2.8f);
    }
    enqueueServoPose(90, 90, 78, 102, armLA(42), armRA(42), 180, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);
    logLine("OK: SERVO DANCE");
    return;
  }

  // Legs-only dance (keeps arms calm at neutral when arm movement is not wanted)
  if (cmd == "DANCE_LEGS" || cmd == "DANCE LEGS") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 100, 2.5f);
    for (int r = 0; r < 3; ++r) {
      enqueueServoPose(110, 110, 72, 72, armLA(0), armRA(0), 130, 2.4f);
      enqueueServoPose(70, 70, 108, 108, armLA(0), armRA(0), 130, 2.4f);
    }
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);
    logLine("OK: SERVO DANCE_LEGS");
    return;
  }

  // Arms-only boogie (legs & feet stay planted steadily while arms dance)
  if (cmd == "DANCE_ARMS" || cmd == "DANCE ARMS") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 80, 2.6f);
    for (int r = 0; r < 2; ++r) {
      enqueueServoPose(90, 90, 90, 90, armLA(38), armRA(-18), 110, 2.8f);
      enqueueServoPose(90, 90, 90, 90, armLA(-18), armRA(38), 110, 2.8f);
    }
    enqueueServoPose(90, 90, 90, 90, armLA(42), armRA(42), 120, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(10), armRA(10), 100, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(42), armRA(42), 160, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 140, 2.2f);
    logLine("OK: SERVO DANCE_ARMS");
    return;
  }

  // Friendly greeting wave with the Right Arm + gentle playful sway
  if (cmd == "WAVE") {
    clearServoQueue();
    enqueueServoPose(90, 90, 84, 96, armLA(-10), armRA(42), 110, 2.8f);
    enqueueServoPose(90, 90, 96, 84, armLA(-10), armRA(12), 100, 3.0f);
    enqueueServoPose(90, 90, 84, 96, armLA(-10), armRA(44), 100, 3.0f);
    enqueueServoPose(90, 90, 96, 84, armLA(-10), armRA(12), 100, 3.0f);
    enqueueServoPose(90, 90, 84, 96, armLA(-10), armRA(42), 130, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);
    logLine("OK: SERVO WAVE");
    return;
  }

  // Excited happy celebration: legs wiggle + both arms bounce up high
  if (cmd == "HAPPY") {
    clearServoQueue();
    enqueueServoPose(90, 90, 72, 108, armLA(40), armRA(40), 120, 2.8f);
    enqueueServoPose(105, 75, 108, 72, armLA(20), armRA(44), 120, 2.8f);
    enqueueServoPose(75, 105, 72, 108, armLA(44), armRA(20), 120, 2.8f);
    enqueueServoPose(90, 90, 80, 100, armLA(44), armRA(44), 160, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);
    logLine("OK: SERVO HAPPY");
    return;
  }

  // Quick double-arm cheer / arms-up gesture
  if (cmd == "CHEER" || cmd == "ARMS_UP" || cmd == "ARMS UP") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(44), armRA(44), 130, 2.8f);
    enqueueServoPose(90, 90, 84, 96, armLA(26), armRA(44), 100, 3.0f);
    enqueueServoPose(90, 90, 96, 84, armLA(44), armRA(26), 100, 3.0f);
    enqueueServoPose(90, 90, 90, 90, armLA(44), armRA(44), 160, 2.8f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 140, 2.2f);
    logLine("OK: SERVO CHEER");
    return;
  }

  if (cmd == "NOD") {
    clearServoQueue();
    enqueueServoPose(90, 90, 104, 76, armLA(6), armRA(6), 140, 2.0f);
    enqueueServoPose(90, 90, 80, 100, armLA(0), armRA(0), 140, 2.0f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 120, 2.0f);
    logLine("OK: SERVO NOD");
    return;
  }

  if (cmd == "SAD") {
    clearServoQueue();
    enqueueServoPose(80, 100, 102, 78, armLA(-28), armRA(-28), 350, 1.4f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 1.4f);
    logLine("OK: SERVO SAD");
    return;
  }

  if (cmd == "STATUS" || cmd == "INFO") {
    logPrintf("SERVO_STATUS: %d/%d attached (%ub, %s) LL(16)=%d RL(17)=%d LF(18)=%d RF(21)=%d LA(1)=%d RA(2)=%d",
              servosAttachedCount, NUM_SERVOS, (unsigned)servoResBits,
              servosRelaxed ? "RELAXED" : "ACTIVE",
              (int)lroundf(servoCur[0]), (int)lroundf(servoCur[1]),
              (int)lroundf(servoCur[2]), (int)lroundf(servoCur[3]),
              (int)lroundf(servoCur[4]), (int)lroundf(servoCur[5]));
    return;
  }

  if (cmd == "TEST_ARMS" || cmd == "TEST ARMS" || cmd == "ARMS_TEST") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    // Left Arm (GPIO 1): up -> down -> home
    enqueueServoPose(90, 90, 90, 90, armLA(35), armRA(0), 220, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(-25), armRA(0), 220, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    // Right Arm (GPIO 2): up -> down -> home
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(35), 220, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(-25), 220, 2.2f);
    // Both arms up together -> home
    enqueueServoPose(90, 90, 90, 90, armLA(40), armRA(40), 260, 2.4f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    logLine("OK: SERVO TEST_ARMS");
    return;
  }

  if (cmd == "TEST") {
    clearServoQueue();
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    // Test each of the 6 servos one by one gently (LL, RL, LF, RF, LA, RA)
    enqueueServoPose(115, 90, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(65, 90, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);

    enqueueServoPose(90, 115, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 65, 90, 90, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);

    enqueueServoPose(90, 90, 115, 90, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 65, 90, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);

    enqueueServoPose(90, 90, 90, 115, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 65, armLA(0), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);

    enqueueServoPose(90, 90, 90, 90, armLA(25), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(-25), armRA(0), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);

    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(25), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(-25), 180, 2.2f);
    enqueueServoPose(90, 90, 90, 90, armLA(0), armRA(0), 150, 2.2f);
    logLine("OK: SERVO TEST");
    return;
  }

  if (cmd.startsWith("ARMS ")) {
    int la = 90, ra = 90;
    int n = sscanf(cmd.c_str() + 5, "%d %d", &la, &ra);
    if (n == 2) {
      clearServoQueue();
      enqueueServoPose(
        (int)lroundf(servoCur[0]), (int)lroundf(servoCur[1]),
        (int)lroundf(servoCur[2]), (int)lroundf(servoCur[3]),
        la, ra, 80, 2.4f
      );
      logPrintf("OK: SERVO ARMS %d %d", constrain(la, SERVO_MIN_DEG, SERVO_MAX_DEG),
                constrain(ra, SERVO_MIN_DEG, SERVO_MAX_DEG));
      return;
    }
    logLine("ERR: Usage SERVO ARMS <LA 30..150> <RA 30..150>");
    return;
  }

  if (cmd.startsWith("SET ")) {
    int sp1 = cmd.indexOf(' ');
    int sp2 = cmd.indexOf(' ', sp1 + 1);
    if (sp2 > sp1) {
      String code = cmd.substring(sp1 + 1, sp2);
      int angle = constrain(cmd.substring(sp2 + 1).toInt(), SERVO_MIN_DEG, SERVO_MAX_DEG);
      int idx = -1;
      for (int i = 0; i < NUM_SERVOS; ++i) {
        if (code == SERVO_CODES[i]) idx = i;
      }
      if (idx >= 0) {
        clearServoQueue();
        int nextPose[NUM_SERVOS];
        for (int i = 0; i < NUM_SERVOS; ++i) nextPose[i] = (int)lroundf(servoCur[i]);
        nextPose[idx] = angle;
        enqueueServoPose(nextPose[0], nextPose[1], nextPose[2], nextPose[3], nextPose[4], nextPose[5], 60, 2.4f);
        logPrintf("OK: SERVO %s -> %d", SERVO_CODES[idx], angle);
        return;
      }
    }
    logLine("ERR: Usage SERVO SET <LL|RL|LF|RF|LA|RA> <30..150>");
    return;
  }

  if (cmd.startsWith("POSE ")) {
    int vals[NUM_SERVOS];
    int n = sscanf(cmd.c_str() + 5, "%d %d %d %d %d %d",
                   &vals[0], &vals[1], &vals[2], &vals[3], &vals[4], &vals[5]);
    if (n == 6) {
      clearServoQueue();
      enqueueServoPose(vals[0], vals[1], vals[2], vals[3], vals[4], vals[5], 100, 2.2f);
      logPrintf("OK: SERVO POSE %d %d %d %d %d %d",
                vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]);
      return;
    }
    if (n == 4) {
      clearServoQueue();
      enqueueServoPose(vals[0], vals[1], vals[2], vals[3],
                       (int)lroundf(servoCur[4]), (int)lroundf(servoCur[5]), 100, 2.2f);
      logPrintf("OK: SERVO POSE %d %d %d %d", vals[0], vals[1], vals[2], vals[3]);
      return;
    }
    logLine("ERR: Usage SERVO POSE <LL> <RL> <LF> <RF> [LA] [RA]");
    return;
  }

  logLine("ERR: Unknown SERVO cmd");
}

static void updateServosNonBlocking() {
  if (servosRelaxed) return;
  uint32_t now = millis();
  if (now - servoLastTickMs < 15UL) return;
  ScopedMutex guard(servoMutex, pdMS_TO_TICKS(5));
  if (!guard.locked) return;
  servoLastTickMs = now;

  // Check if we're moving toward current target
  bool allReached = true;
  for (int i = 0; i < NUM_SERVOS; ++i) {
    float diff = servoTarget[i] - servoCur[i];
    if (fabsf(diff) > 0.25f) {
      if (diff > servoStepDeg) diff = servoStepDeg;
      else if (diff < -servoStepDeg) diff = -servoStepDeg;
      servoCur[i] += diff;
      writeServoPwm(i, servoCur[i]);
      allReached = false;
    } else if (servoForceWrite || servoCur[i] != servoTarget[i]) {
      servoCur[i] = servoTarget[i];
      writeServoPwm(i, servoCur[i]);
    }
  }
  servoForceWrite = false;

  if (allReached) {
    if (servoActiveHoldMs > 0 && servoHoldUntilMs == 0) {
      // Start dwell timer once target pose is actually reached
      servoHoldUntilMs = now + servoActiveHoldMs;
      servoActiveHoldMs = 0;
      return;
    }
    if (servoHoldUntilMs != 0) {
      if ((int32_t)(now - servoHoldUntilMs) < 0) return;
      servoHoldUntilMs = 0;
    }
    if (servoQueueCount > 0) {
      ServoKeyframe &kf = servoQueue[servoQueueHead];
      for (int i = 0; i < NUM_SERVOS; ++i) servoTarget[i] = (float)kf.a[i];
      servoStepDeg = kf.speed;
      servoActiveHoldMs = kf.holdMs;
      servoQueueHead = (servoQueueHead + 1) % MAX_KEYFRAMES;
      servoQueueCount--;
    }
  }
}

// ============================================================================
// 6. SMOOTH HUMAN-LIKE ROBOT EYES ENGINE (GFXcanvas16 Double-Buffered, 0 Flicker)
// ============================================================================
static constexpr uint32_t TFT_SPI_SPEED = 4000000; // 4 MHz: jumper-wire safe & low EMI next to GPIO 15 speaker
static constexpr int EYE_WIDTH    = 34;
static constexpr int EYE_HEIGHT   = 36;
static constexpr int EYE_RADIUS   = 9;
static constexpr int EYE_SPACE    = 12;
static constexpr int EYE_OFFSET_X = 0; // Fine-tune faceplate bezel centering
static constexpr int EYE_OFFSET_Y = 0;

// Compact centered offscreen RGB565 sprite buffer: 120 x 80 x 2 = 19.2 KB
static constexpr int CANVAS_W = 120;
static constexpr int CANVAS_H = 80;
static constexpr int CANVAS_X = ((160 - CANVAS_W) / 2) + EYE_OFFSET_X; // 20
static constexpr int CANVAS_Y = ((128 - CANVAS_H) / 2) + EYE_OFFSET_Y; // 24

Adafruit_ST7735 tft = Adafruit_ST7735(TFT_CS, TFT_DC, TFT_RST);
static GFXcanvas16 *eyeCanvas = nullptr;

struct EyeState {
  // Smoothly interpolated current values
  float r = 0.0f, g = 235.0f, b = 255.0f;
  float gazeX = 0.0f, gazeY = 0.0f;
  float wL = EYE_WIDTH, wR = EYE_WIDTH;
  float hL = EYE_HEIGHT, hR = EYE_HEIGHT;
  float offYL = 0.0f, offYR = 0.0f;
  float happy = 0.0f;
  float angry = 0.0f;
  float sad   = 0.0f;
  float blink = 0.0f;

  // Target mood & base targets
  RobotMood mood = MOOD_IDLE;
  float tR = 0.0f, tG = 235.0f, tB = 255.0f;
  float baseGazeX = 0.0f, baseGazeY = 0.0f;
  float tWL = EYE_WIDTH, tWR = EYE_WIDTH;
  float tHL = EYE_HEIGHT, tHR = EYE_HEIGHT;
  float tOffYL = 0.0f, tOffYR = 0.0f;
  float tHappy = 0.0f;
  float tAngry = 0.0f;
  float tSad   = 0.0f;

  // Calm human micro-gaze scheduler (for IDLE & THINKING & CONFUSED)
  float microX = 0.0f, microY = 0.0f;
  uint32_t nextMicroMs  = 4500;
  bool     microAway    = false;

  // Natural human blink state machine
  uint8_t  blinkPhase   = 0; // 0=open, 1=closing, 2=opening
  uint32_t blinkStartMs = 0;
  uint32_t nextBlinkMs  = 3800;

  // Laugh burst timer
  uint32_t moodSetMs    = 0;
  uint32_t lastDrawMs   = 0;
  bool     forceDraw    = true;
};

static EyeState eye;
static volatile int8_t pendingMoodCmd      = -1;
static volatile bool   pendingBlinkCmd     = false;
static volatile bool   pendingDisplayReset = false;

static inline uint16_t packRGB565(float r, float g, float b) {
  uint8_t ri = (uint8_t)constrain((int)lroundf(r), 0, 255);
  uint8_t gi = (uint8_t)constrain((int)lroundf(g), 0, 255);
  uint8_t bi = (uint8_t)constrain((int)lroundf(b), 0, 255);
  return ((uint16_t)(ri & 0xF8) << 8) | ((uint16_t)(gi & 0xFC) << 3) | ((uint16_t)bi >> 3);
}

static void initDisplaySafe() {
  tft.initR(INITR_BLACKTAB);
  tft.setSPISpeed(4000000); // Ultra-safe 4 MHz during panel init
  uint8_t colmod = 0x05;    // 16-bit RGB565
  tft.sendCommand(ST77XX_SWRESET, (uint8_t *)nullptr, 0);
  delay(150);
  tft.sendCommand(ST77XX_SLPOUT, (uint8_t *)nullptr, 0);
  delay(150);
  tft.sendCommand(ST77XX_COLMOD, &colmod, 1);
  delay(10);
  tft.sendCommand(ST77XX_INVOFF, (uint8_t *)nullptr, 0);
  delay(10);
  tft.sendCommand(ST77XX_NORON, (uint8_t *)nullptr, 0);
  delay(10);
  tft.sendCommand(ST77XX_DISPON, (uint8_t *)nullptr, 0);
  delay(100);
  tft.setRotation(3); // 160x128 landscape (matches existing faceplate orientation)
  tft.fillScreen(ST77XX_BLACK);
  tft.setSPISpeed(TFT_SPI_SPEED);
}

static void setEyeMoodTarget(RobotMood m) {
  eye.mood = m;
  eye.moodSetMs = millis();
  eye.microX = 0.0f;
  eye.microY = 0.0f;
  eye.microAway = false;
  eye.baseGazeX = 0.0f;
  eye.baseGazeY = 0.0f;
  eye.tWL = EYE_WIDTH;
  eye.tWR = EYE_WIDTH;
  eye.tHL = EYE_HEIGHT;
  eye.tHR = EYE_HEIGHT;
  eye.tOffYL = 0.0f;
  eye.tOffYR = 0.0f;
  eye.tHappy = 0.0f;
  eye.tAngry = 0.0f;
  eye.tSad   = 0.0f;

  switch (m) {
    case MOOD_IDLE:
      eye.tR = 0;   eye.tG = 235; eye.tB = 255; // Calm cyan
      eye.nextMicroMs = millis() + (uint32_t)random(4500, 7500);
      break;
    case MOOD_LISTENING:
      eye.tR = 45;  eye.tG = 245; eye.tB = 135; // Soft attentive green
      eye.tHL = 38; eye.tHR = 38;               // Slightly open & attentive
      break;
    case MOOD_SPEAKING:
      eye.tR = 25;  eye.tG = 245; eye.tB = 255; // Bright lively cyan
      eye.tHappy = 0.22f;                       // Subtle friendly warmth
      break;
    case MOOD_THINKING:
      eye.tR = 255; eye.tG = 205; eye.tB = 35;  // Warm amber
      eye.tHL = 31; eye.tHR = 31;
      eye.microX = 7.0f;
      eye.microY = -6.0f;                       // Classic upward thoughtful glance
      eye.nextMicroMs = millis() + 1800;
      break;
    case MOOD_HAPPY:
      eye.tR = 20;  eye.tG = 255; eye.tB = 240; // Cheerful bright cyan
      eye.tHappy = 0.88f;
      eye.baseGazeY = -2.0f;
      break;
    case MOOD_LAUGH:
      eye.tR = 20;  eye.tG = 255; eye.tB = 245;
      eye.tHappy = 0.96f;
      eye.baseGazeY = -2.0f;
      break;
    case MOOD_SAD:
      eye.tR = 75;  eye.tG = 165; eye.tB = 255; // Gentle soft sky-blue
      eye.tHL = 32; eye.tHR = 32;
      eye.tSad = 0.86f;
      eye.baseGazeY = 4.0f;                     // Slight downward gaze
      break;
    case MOOD_ANGRY:
      eye.tR = 255; eye.tG = 52;  eye.tB = 42;  // Vivid red
      eye.tHL = 30; eye.tHR = 30;
      eye.tAngry = 0.92f;
      break;
    case MOOD_CONFUSED:
      eye.tR = 255; eye.tG = 185; eye.tB = 45;  // Warm gold
      eye.tHL = 39; eye.tHR = 27;               // Asymmetric curious raise/squint
      eye.tOffYL = -2.5f;
      eye.tOffYR = 2.5f;
      eye.microX = -4.0f;
      eye.nextMicroMs = millis() + 1400;
      break;
  }
  eye.forceDraw = true;
}

static void triggerBlinkNow() {
  if (eye.blinkPhase == 0) {
    eye.blinkPhase = 1;
    eye.blinkStartMs = millis();
  }
}

static void drawSingleEye(float ecx, float ecy, float wF, float hF, uint16_t col, bool isLeft) {
  int w = max(6, (int)lroundf(wF));
  int hOpen = max(6, (int)lroundf(hF));
  int hDraw = max(3, (int)lroundf((float)hOpen * (1.0f - eye.blink * 0.90f)));
  int rDraw = min(EYE_RADIUS, min(w / 2, hDraw / 2));

  int x0 = (int)lroundf(ecx - (float)w * 0.5f);
  int y0 = (int)lroundf(ecy - (float)hDraw * 0.5f);

  // Main rounded eye shape
  eyeCanvas->fillRoundRect(x0, y0, w, hDraw, rDraw, col);

  // Soft glossy life-sparkle highlight when eye is open & calm
  if (hDraw >= 18 && eye.happy < 0.52f) {
    int hx = x0 + 6 + (int)lroundf(eye.gazeX * 0.18f);
    int hy = y0 + 6 + (int)lroundf(eye.gazeY * 0.18f);
    eyeCanvas->fillRoundRect(hx, hy, 5, 5, 2, 0xFFFF);
  }

  // Smooth happy lower cheek arch (^ ^)
  if (eye.happy > 0.02f && hDraw > 10) {
    int cheekRise = (int)lroundf(eye.happy * ((float)hDraw * 0.56f));
    int rad = (w / 2) + 4;
    int cyCheek = (y0 + hDraw) + (w / 2) - cheekRise + 2;
    eyeCanvas->fillCircle((int)lroundf(ecx), cyCheek, rad, 0x0000);
    int cutY = y0 + hDraw - cheekRise + (w / 3);
    if (cutY < CANVAS_H) {
      eyeCanvas->fillRect(x0 - 2, cutY, w + 4, CANVAS_H - cutY, 0x0000);
    }
  }

  // Smooth angry inner brow wedge
  if (eye.angry > 0.02f && hDraw > 10) {
    int drop = (int)lroundf(eye.angry * ((float)hDraw * 0.54f));
    if (isLeft) {
      eyeCanvas->fillTriangle(x0 - 1, y0 - 1, x0 + w + 1, y0 - 1, x0 + w + 1, y0 + drop, 0x0000);
    } else {
      eyeCanvas->fillTriangle(x0 - 1, y0 - 1, x0 + w + 1, y0 - 1, x0 - 1, y0 + drop, 0x0000);
    }
  }

  // Smooth sad/tired outer drooping eyelid
  if (eye.sad > 0.02f && hDraw > 10) {
    int drop = (int)lroundf(eye.sad * ((float)hDraw * 0.50f));
    if (isLeft) {
      eyeCanvas->fillTriangle(x0 - 1, y0 - 1, x0 + w + 1, y0 - 1, x0 - 1, y0 + drop, 0x0000);
    } else {
      eyeCanvas->fillTriangle(x0 - 1, y0 - 1, x0 + w + 1, y0 - 1, x0 + w + 1, y0 + drop, 0x0000);
    }
  }
}

static void updateEyesSmooth() {
  if (!eyeCanvas || !eyeCanvas->getBuffer()) return;
  uint32_t now = millis();
  if (now - eye.lastDrawMs < 30UL) return; // Smooth ~33 FPS cap
  eye.lastDrawMs = now;

  // 1) Calm, human-like autonomous micro-gaze per mood
  float dynamicY = 0.0f;
  float dynamicH = 0.0f;

  if (eye.mood == MOOD_IDLE) {
    // Calm human IDLE: stays still centered most of the time; rare gentle up/down micro-gaze
    if ((int32_t)(now - eye.nextMicroMs) >= 0) {
      if (!eye.microAway) {
        int roll = random(0, 100);
        if (roll < 42) {
          // Stay peaceful and centered
          eye.microX = 0.0f;
          eye.microY = 0.0f;
          eye.nextMicroMs = now + (uint32_t)random(4200, 7200);
        } else if (roll < 80) {
          // Subtle slow up or down glance (human relaxed look)
          eye.microX = 0.0f;
          eye.microY = (random(0, 2) == 0) ? -3.0f : 3.5f;
          eye.microAway = true;
          eye.nextMicroMs = now + (uint32_t)random(1400, 2400);
        } else {
          // Very subtle side glance
          eye.microX = (random(0, 2) == 0) ? -4.0f : 4.0f;
          eye.microY = 0.0f;
          eye.microAway = true;
          eye.nextMicroMs = now + (uint32_t)random(1300, 2100);
        }
      } else {
        // Glide calmly back to center
        eye.microX = 0.0f;
        eye.microY = 0.0f;
        eye.microAway = false;
        eye.nextMicroMs = now + (uint32_t)random(5000, 8500);
      }
    }
  } else if (eye.mood == MOOD_LISTENING) {
    // Real human listening: calm attentive breathing/nodding micro-drift (±2.2 px slowly)
    float tSec = (float)(now - eye.moodSetMs) * 0.001f;
    dynamicY = sinf(tSec * 1.35f) * 2.2f;
  } else if (eye.mood == MOOD_SPEAKING) {
    // Keep SPI silent during active speech to prevent digital crosstalk into GPIO 15 speaker
    float tSec = (float)(now - eye.moodSetMs) * 0.001f;
    if (!speakerIsPlaying) {
      dynamicY = sinf(tSec * 1.4f) * 1.2f;
    }
  } else if (eye.mood == MOOD_THINKING) {
    if ((int32_t)(now - eye.nextMicroMs) >= 0) {
      eye.microX = (eye.microX >= 0.0f) ? -6.5f : 7.0f;
      eye.microY = -6.0f;
      eye.nextMicroMs = now + (uint32_t)random(1700, 2600);
    }
  } else if (eye.mood == MOOD_LAUGH) {
    float elapsed = (float)(now - eye.moodSetMs) * 0.001f;
    if (elapsed < 1.8f) {
      dynamicY = sinf(elapsed * 20.0f) * 3.2f;
    }
  } else if (eye.mood == MOOD_CONFUSED) {
    if ((int32_t)(now - eye.nextMicroMs) >= 0) {
      eye.microX = -eye.microX;
      eye.nextMicroMs = now + 1400;
    }
  }

  // 2) Natural human blinking (paused while laughing or actively speaking to keep SPI silent)
  if (eye.mood != MOOD_LAUGH && !speakerIsPlaying) {
    if (eye.blinkPhase == 0 && (int32_t)(now - eye.nextBlinkMs) >= 0) {
      eye.blinkPhase = 1;
      eye.blinkStartMs = now;
    }
  }
  float prevBlink = eye.blink;
  if (eye.blinkPhase == 1) {
    float p = (float)(now - eye.blinkStartMs) / 85.0f;
    if (p >= 1.0f) {
      eye.blink = 1.0f;
      eye.blinkPhase = 2;
      eye.blinkStartMs = now;
    } else {
      eye.blink = p * p; // Ease-in close
    }
  } else if (eye.blinkPhase == 2) {
    float p = (float)(now - eye.blinkStartMs) / 135.0f;
    if (p >= 1.0f) {
      eye.blink = 0.0f;
      eye.blinkPhase = 0;
      eye.nextBlinkMs = now + (uint32_t)random(3800, 7200);
    } else {
      float inv = 1.0f - p;
      eye.blink = inv * inv; // Smooth ease-out open
    }
  } else {
    eye.blink = 0.0f;
  }

  // 3) Exponential smoothing toward targets (slower & calmer in IDLE/LISTENING!)
  float gazeAlpha  = (eye.mood == MOOD_IDLE || eye.mood == MOOD_LISTENING) ? 0.09f : 0.16f;
  float morphAlpha = 0.18f;
  float colorAlpha = 0.14f;

  float targetGX = eye.baseGazeX + eye.microX;
  float targetGY = eye.baseGazeY + eye.microY + dynamicY;
  float targetHL = eye.tHL + dynamicH;
  float targetHR = eye.tHR + dynamicH;

  float diff = 0.0f;
  auto ease = [&](float &cur, float tgt, float a) {
    float d = tgt - cur;
    if (fabsf(d) < 0.04f) {
      cur = tgt;
    } else {
      cur += d * a;
      diff += fabsf(d);
    }
  };

  ease(eye.r,     eye.tR,     colorAlpha);
  ease(eye.g,     eye.tG,     colorAlpha);
  ease(eye.b,     eye.tB,     colorAlpha);
  ease(eye.gazeX, targetGX,   gazeAlpha);
  ease(eye.gazeY, targetGY,   gazeAlpha);
  ease(eye.wL,    eye.tWL,    morphAlpha);
  ease(eye.wR,    eye.tWR,    morphAlpha);
  ease(eye.hL,    targetHL,   morphAlpha);
  ease(eye.hR,    targetHR,   morphAlpha);
  ease(eye.offYL, eye.tOffYL, morphAlpha);
  ease(eye.offYR, eye.tOffYR, morphAlpha);
  ease(eye.happy, eye.tHappy, morphAlpha);
  ease(eye.angry, eye.tAngry, morphAlpha);
  ease(eye.sad,   eye.tSad,   morphAlpha);

  bool blinkMoving = (eye.blinkPhase != 0) || (fabsf(eye.blink - prevBlink) > 0.005f);
  if (speakerIsPlaying && !eye.forceDraw && !blinkMoving && diff < 0.35f) {
    // Skip SPI transfers during active speech once eyes have settled so audio stays 100% crackle-free
    return;
  }
  if (!eye.forceDraw && !blinkMoving && diff < 0.06f) {
    // Completely settled! Skip SPI draw to keep display rock-steady & zero SPI noise.
    return;
  }
  eye.forceDraw = false;

  // 4) Render complete frame in RAM canvas and push in ONE flicker-free SPI transfer
  eyeCanvas->fillScreen(0x0000);
  uint16_t col = packRGB565(eye.r, eye.g, eye.b);

  const float halfSpan = ((float)EYE_SPACE * 0.5f) + ((float)EYE_WIDTH * 0.5f); // 23.0
  const float cx = (float)CANVAS_W * 0.5f + eye.gazeX;
  const float cy = (float)CANVAS_H * 0.5f + eye.gazeY;

  drawSingleEye(cx - halfSpan, cy + eye.offYL, eye.wL, eye.hL, col, true);
  drawSingleEye(cx + halfSpan, cy + eye.offYR, eye.wR, eye.hR, col, false);

  tft.drawRGBBitmap(CANVAS_X, CANVAS_Y, eyeCanvas->getBuffer(), CANVAS_W, CANVAS_H);
}

// ============================================================================
// 7. UNIFIED COMMAND & SERIAL PARSER (Binary Full-Duplex + ASCII Serial Monitor)
// ============================================================================
static void printHelp() {
  logLine("=== DesktopRobot_CleanAudio_ESP32S3 Commands ===");
  logLine("Moods:   IDLE, LISTENING, SPEAKING, THINKING, HAPPY, LAUGH, SAD, ANGRY, CONFUSED, BLINK");
  logLine("Speaker: BEEP, VOL 90, +, -, CEIL 38 (20..100), COMP ON | COMP OFF, PWM 312 | PWM 156 | PWM 72");
  logLine("Servos:  SERVO HOME | TEST | TEST_ARMS | STATUS | DANCE | DANCE_LEGS | DANCE_ARMS | WAVE | HAPPY | CHEER | NOD | SAD | RELAX");
  logLine("         SERVO SET <LL|RL|LF|RF|LA|RA> <30..150> | SERVO ARMS <LA> <RA> | SERVO POSE <LL RL LF RF [LA RA]>");
  logLine("Mic:     MIC TEST | MIC START | MIC STOP");
  logLine("Display: RESET");
}

static void handleMoodOrSystemCommand(String cmd) {
  cmd.trim();
  cmd.toUpperCase();
  if (cmd.length() == 0) return;

  if (cmd == "PING") {
    logLine("PONG:DesktopRobot_CleanAudio_ESP32S3");
    return;
  }
  if (cmd == "HELP" || cmd == "?") {
    printHelp();
    return;
  }
  if (cmd == "BEEP" || cmd == "TEST") {
    playChimeRequested = true;
    logLine("OK: BEEP");
    return;
  }
  if (cmd == "+") {
    setSpeakerVolume(speakerVolume + 0.10f);
    return;
  }
  if (cmd == "-") {
    setSpeakerVolume(speakerVolume - 0.10f);
    return;
  }
  if (cmd.startsWith("VOL ")) {
    int pct = cmd.substring(4).toInt();
    setSpeakerVolume((float)pct / 100.0f);
    return;
  }
  if (cmd.startsWith("CEIL ")) {
    int pct = cmd.substring(5).toInt();
    setSpeakerCeiling(pct);
    return;
  }
  if (cmd == "COMP ON" || cmd == "COMP 1") {
    speakerCompEnabled = true;
    logLine("OK: COMP ON");
    return;
  }
  if (cmd == "COMP OFF" || cmd == "COMP 0") {
    speakerCompEnabled = false;
    logLine("OK: COMP OFF");
    return;
  }
  if (cmd == "PWM 312" || cmd == "PWM 312500") {
    reconfigureSpeakerPwm(312500, 8);
    return;
  }
  if (cmd == "PWM 156" || cmd == "PWM 156250") {
    reconfigureSpeakerPwm(156250, 9);
    return;
  }
  if (cmd == "PWM 72" || cmd == "PWM 72000") {
    reconfigureSpeakerPwm(72000, 10);
    return;
  }
  if (cmd == "RESET" || cmd == "REFRESH") {
    pendingDisplayReset = true;
    logLine("OK: RESET");
    return;
  }
  if (cmd.startsWith("SERVO")) {
    handleServoCommand(cmd);
    return;
  }
  if (cmd == "MIC TEST" || cmd == "T") {
    micTestRequested = true;
    return;
  }
  if (cmd == "MIC START" || cmd == "MIC ON") {
    binaryModeActive = true;
    micStreamRequested = true;
    logLine("OK: MIC START");
    return;
  }
  if (cmd == "MIC STOP" || cmd == "MIC OFF") {
    micStreamRequested = false;
    logLine("OK: MIC STOP");
    return;
  }

  if (cmd == "BLINK") {
    pendingBlinkCmd = true;
    logLine("OK: BLINK");
    return;
  }

  bool matched = true;
  if      (cmd == "IDLE" || cmd == "DEFAULT" || cmd == "NEUTRAL") pendingMoodCmd = (int8_t)MOOD_IDLE;
  else if (cmd == "LISTENING")                                    pendingMoodCmd = (int8_t)MOOD_LISTENING;
  else if (cmd == "SPEAKING")                                     pendingMoodCmd = (int8_t)MOOD_SPEAKING;
  else if (cmd == "THINKING")                                     pendingMoodCmd = (int8_t)MOOD_THINKING;
  else if (cmd == "HAPPY")                                        pendingMoodCmd = (int8_t)MOOD_HAPPY;
  else if (cmd == "LAUGH")                                        pendingMoodCmd = (int8_t)MOOD_LAUGH;
  else if (cmd == "SAD" || cmd == "TIRED")                        pendingMoodCmd = (int8_t)MOOD_SAD;
  else if (cmd == "ANGRY")                                        pendingMoodCmd = (int8_t)MOOD_ANGRY;
  else if (cmd == "CONFUSED")                                     pendingMoodCmd = (int8_t)MOOD_CONFUSED;
  else matched = false;

  logLine(matched ? ("OK: " + cmd).c_str() : ("ERR: " + cmd).c_str());
}

static void handleMicCtrlPacket(const uint8_t *payload, uint16_t len) {
  if (len == 0) return;
  String s;
  s.reserve(len);
  for (uint16_t i = 0; i < len; ++i) s += (char)payload[i];
  s.trim();
  s.toUpperCase();

  if (s == "1" || s == "R" || s == "START" || s == "ON" || payload[0] == 1) {
    micStreamRequested = true;
    logLine("OK: MIC START");
  } else if (s == "0" || s == "S" || s == "STOP" || s == "OFF" || payload[0] == 0) {
    micStreamRequested = false;
    logLine("OK: MIC STOP");
  } else if (s == "T" || s == "TEST") {
    micTestRequested = true;
  }
}

enum RxState {
  WAIT_START,
  WAIT_SYNC2,
  WAIT_TYPE,
  WAIT_LEN_LO,
  WAIT_LEN_HI,
  READ_PAYLOAD
};

static RxState  rxState = WAIT_START;
static uint8_t  pktType = 0;
static uint16_t pktLen  = 0;
static uint16_t pktPos  = 0;
static uint8_t  pktBuf[MAX_PKT_LEN];
static String   asciiLine;

static void processSerialStream(Stream *port) {
  if (port == nullptr) return;
  int avail = port->available();
  if (avail <= 0) return;

  // Lock replies & mic stream onto whichever port the host is talking on
  hostPort = port;

  uint8_t rxTmp[1024];
  while (avail > 0) {
    int toRead = (avail > (int)sizeof(rxTmp)) ? (int)sizeof(rxTmp) : avail;
    int n = (int)port->readBytes((char *)rxTmp, (size_t)toRead);
    if (n <= 0) break;

    for (int i = 0; i < n; ++i) {
      uint8_t b = rxTmp[i];
      switch (rxState) {
        case WAIT_START:
          if (b == PKT_SYNC1) {
            rxState = WAIT_SYNC2;
          } else if (b == '\n' || b == '\r') {
            if (asciiLine.length() > 0) {
              binaryModeActive = false; // Human typing in Serial Monitor
              handleMoodOrSystemCommand(asciiLine);
              asciiLine = "";
            }
          } else if (b >= 32 && b < 127) {
            if (asciiLine.length() < 80) asciiLine += (char)b;
          }
          break;

        case WAIT_SYNC2:
          if (b == PKT_SYNC2) {
            asciiLine = "";
            binaryModeActive = true;
            rxState = WAIT_TYPE;
          } else if (b == PKT_SYNC1) {
            rxState = WAIT_SYNC2;
          } else {
            rxState = WAIT_START;
          }
          break;

        case WAIT_TYPE:
          pktType = b;
          rxState = WAIT_LEN_LO;
          break;

        case WAIT_LEN_LO:
          pktLen = b;
          rxState = WAIT_LEN_HI;
          break;

        case WAIT_LEN_HI:
          pktLen |= ((uint16_t)b << 8);
          pktPos = 0;
          if (pktLen > MAX_PKT_LEN) {
            rxState = WAIT_START;
          } else if (pktLen == 0) {
            if (pktType == PKT_TYPE_STOP) audioResetRequested = true;
            rxState = WAIT_START;
          } else {
            rxState = READ_PAYLOAD;
          }
          break;

        case READ_PAYLOAD:
          pktBuf[pktPos++] = b;
          if (pktPos >= pktLen) {
            if (pktType == PKT_TYPE_AUDIO) {
              ringPushBytes(pktBuf, pktLen);
            } else if (pktType == PKT_TYPE_STOP) {
              audioResetRequested = true;
            } else if (pktType == PKT_TYPE_MOOD) {
              String cmd;
              cmd.reserve(pktLen);
              for (uint16_t j = 0; j < pktLen; ++j) cmd += (char)pktBuf[j];
              handleMoodOrSystemCommand(cmd);
            } else if (pktType == PKT_TYPE_SERVO) {
              String cmd;
              cmd.reserve(pktLen);
              for (uint16_t j = 0; j < pktLen; ++j) cmd += (char)pktBuf[j];
              handleServoCommand(cmd);
            } else if (pktType == PKT_TYPE_MICCTRL) {
              handleMicCtrlPacket(pktBuf, pktLen);
            }
            rxState = WAIT_START;
          }
          break;
      }
    }
    avail = port->available();
  }
}

static void processSerialInput() {
  processSerialStream(&Serial);
#if DUAL_USB_SERIAL_FALLBACK
  processSerialStream(&nativeUsbPort);
#endif
}

// Core 0 HIGH-PRIORITY task: drains USB RX immediately so audio ringBuf NEVER underruns!
static void serialRxTask(void *arg) {
  (void)arg;
  for (;;) {
    processSerialInput();
    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

// Core 0 LOWER-PRIORITY task: smooth GFXcanvas16 eyes + smooth servos (never blocks USB audio!)
static void uiTask(void *arg) {
  (void)arg;
  for (;;) {
    if (pendingDisplayReset) {
      pendingDisplayReset = false;
      initDisplaySafe();
      eye.forceDraw = true;
    }
    int8_t m = pendingMoodCmd;
    if (m >= 0) {
      pendingMoodCmd = -1;
      setEyeMoodTarget((RobotMood)m);
    }
    if (pendingBlinkCmd) {
      pendingBlinkCmd = false;
      triggerBlinkNow();
    }
    updateServosNonBlocking();
    updateEyesSmooth();
    vTaskDelay(pdMS_TO_TICKS(8));
  }
}

// ============================================================================
// 8. SETUP & LOOP
// ============================================================================
void setup() {
  Serial.setRxBufferSize(8192);
  Serial.begin(SERIAL_BAUD);
  Serial.setTimeout(5);
#if defined(ARDUINO_USB_CDC_ON_BOOT) && ARDUINO_USB_CDC_ON_BOOT
  Serial.setTxTimeoutMs(20); // Never freeze HWCDC/USBCDC if host disconnects
  hostPort = &Serial;
#elif DUAL_USB_SERIAL_FALLBACK
  // Works even if Arduino IDE left "USB CDC On Boot: Disabled" on Native USB (303A:1001)!
  nativeUsbPort.setRxBufferSize(8192);
  nativeUsbPort.begin();
  nativeUsbPort.setTimeout(5);
  nativeUsbPort.setTxTimeoutMs(20);
  hostPort = &nativeUsbPort;
#else
  hostPort = &Serial;
#endif
  delay(250);

  serialTxMutex  = xSemaphoreCreateMutex();
  servoMutex     = xSemaphoreCreateMutex();
  audioPushMutex = xSemaphoreCreateMutex();
  randomSeed((uint32_t)esp_timer_get_time());

  // 1) Init 1.8" ST7735 TFT + 19.2 KB RAM double-buffer canvas (zero flicker)
  SPI.begin(TFT_SCLK, -1, TFT_MOSI, -1);
  initDisplaySafe();
  eyeCanvas = new GFXcanvas16(CANVAS_W, CANVAS_H);
  setEyeMoodTarget(MOOD_IDLE);
  updateEyesSmooth();

  // 2) Init PAM8403 Speaker (8-bit @ 312.5 kHz APB LEDC PWM on GPIO 15 — 48 kHz 2x HW Timer ISR)
  initSpeakerPwm();

  // 3) Init 6 Servos (50 Hz 14-bit LEDC PWM on GPIO 16, 17, 18, 21, 1, 2 — Timers 1..3)
  initServos();

  // 4) Init MAX9814 Mic (ADC1_CH3 on GPIO 4, 16 kHz DMA continuous)
  adc_ready = initAdcContinuous();

  // 5) Launch Core 0 tasks (Serial RX highest prio > Mic > UI so TFT SPI NEVER starves audio!)
  xTaskCreatePinnedToCore(serialRxTask, "serialRxTask", 4096, nullptr, 4, nullptr, 0);
  xTaskCreatePinnedToCore(micTask,      "micTask",      4096, nullptr, 2, nullptr, 0);
  xTaskCreatePinnedToCore(uiTask,       "uiTask",       6144, nullptr, 1, nullptr, 0);

  logPrintf("DesktopRobot_CleanAudio_ESP32S3 Ready! (PWM %luHz %ub max=%u, ceil=%u%%, comp=%s, 48kHz ISR=%s, Servos=%d/%d %ub, Mic=%s)",
            (unsigned long)pwmFreqCur, (unsigned)pwmResCur, pwmMax,
            (unsigned)speakerCeilPct, speakerCompEnabled ? "ON" : "OFF",
            (audioTimer != nullptr) ? "OK" : "ERR",
            servosAttachedCount, NUM_SERVOS, (unsigned)servoResBits, adc_ready ? "OK" : "ERR");
  logLine("Type HELP in Serial Monitor or connect from DesktopRobot_Final.ipynb");
}

void loop() {
  if (playChimeRequested) {
    playChimeRequested = false;
    playChime();
  }
  vTaskDelay(pdMS_TO_TICKS(10));
}

