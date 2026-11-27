// RAM ring buffer of recent readings, so the Pi can catch up after an outage.
//
// RAM rather than flash: nothing wears out, at the cost of losing the buffer on
// reboot or power loss (the Pi holds the permanent copy). 8 bytes per reading;
// 2880 readings = 24 h at one reading per 30 s = 23 KB of the ESP32's ~180 KB.
//
// Every reading gets a sequence number (0, 1, 2… since boot). The Pi asks for
// "everything after seq N" through the get_history API action in co2sensor.yaml.
// boot_id changes on every restart, so the Pi knows when numbering started over.
#pragma once
#include <cmath>
#include <cstdint>
#include "esp_random.h"
#include "esp_timer.h"

namespace co2hist {

static constexpr uint32_t CAPACITY = 2880;
static constexpr int16_t NO_TEMP = INT16_MIN;

struct Entry {
  uint32_t uptime_s;  // seconds since boot when the reading was taken
  uint16_t co2;       // ppm
  int16_t temp10;     // °C × 10, NO_TEMP if unknown
};

inline Entry buffer[CAPACITY];
inline uint32_t total = 0;  // readings pushed since boot; next seq number
inline uint32_t boot_id = 0;

inline uint32_t uptime_s() { return (uint32_t) (esp_timer_get_time() / 1000000); }

inline uint32_t get_boot_id() {
  if (boot_id == 0) boot_id = esp_random() | 1;  // never 0
  return boot_id;
}

inline void push(float co2, float temp) {
  if (std::isnan(co2)) return;
  Entry &e = buffer[total % CAPACITY];
  e.uptime_s = uptime_s();
  e.co2 = (uint16_t) lroundf(co2);
  e.temp10 = std::isnan(temp) ? NO_TEMP : (int16_t) lroundf(temp * 10);
  total++;
}

// Oldest seq still held (older ones have been overwritten).
inline uint32_t oldest() { return total > CAPACITY ? total - CAPACITY : 0; }

inline const Entry &at(uint32_t seq) { return buffer[seq % CAPACITY]; }

}  // namespace co2hist
