/* UHF RFID reader (4D four-antenna module) on UART1.

   Wiring, settled by the GPIO audit:
     module TX -> GPIO1  (UART1 RX)
     module RX <- GPIO2  (UART1 TX)
     module VCC -> 5V, GND common, EN -> 3.3V (the module needs EN > 1.1 V)

   3.3 V TTL on both sides, so no level shifter. UART0 on 43/44 stays the console: it is the only
   debugging channel on this board (external JTAG pins are taken by the IR switch, the magnetometer
   I2C and the servo; native USB D-/D+ are the LCD's SCLK/MOSI).

   This module reports presence, not position: no phase, and a ~30 cm read radius, so it answers
   "which tags are on the table" and, at best, "which antenna zone", never a bay coordinate.
*/
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

typedef struct {
    bool valid;
    uint8_t epc[12];        /* EPC as reported, 96 bit */
    int8_t rssi;            /* dBm, signed */
    int8_t port;            /* 1..4, the HOST port that was selected when this was read */
    uint32_t age_ms;        /* since last read */
    uint32_t reads;         /* total reads since boot */
    /* Gap statistics: how long between two sightings of this EPC. These are what the TTL should
       be derived from, which is why they are measured rather than guessed. */
    uint32_t last_gap_ms;
    uint32_t max_gap_ms;
    uint32_t gap_sum_ms;
    uint32_t gap_count;
} rfid_tag_t;

typedef struct {
    bool present;
    uint32_t select_ok;
    uint32_t select_fail;
    uint32_t inventory_ok;
    uint32_t inventory_timeout;
    uint32_t tags;
} rfid_port_stat_t;

esp_err_t rfid_start(void);
bool rfid_available(void);
int rfid_tag_count(void);
/* Copies up to `max` live tags, newest first. Returns how many were copied. */
int rfid_snapshot(rfid_tag_t *out, int max);
uint32_t rfid_polls(void);
uint32_t rfid_errors(void);
uint32_t rfid_frames_rx(void);
uint32_t rfid_notifications(void);
uint32_t rfid_bytes_rx(void);
bool rfid_port_stats(int port, rfid_port_stat_t *out);   /* port = 1..4 */

/*
 * The reader's current state, as opposed to its history.
 *
 * Cumulative counters answer "how has it been doing"; a diagnosis needs "is it working now".
 * A reader that has timed out 5000 times since boot and answered every round for the last ten
 * seconds is healthy, and dividing the totals cannot tell you that. So the last round's outcome
 * and how long ago it was are exposed, and the cumulative numbers ride along as background.
 *
 *   polls            rounds actually started
 *   last_round       outcome of the most recent round: "ok" / "timeout" / "select" / "never"
 *   last_round_age_ms  time since that round, monotonic, -1 = never
 *   tags             how many tags are in the field right now
 */
/*
 * `current` is the answer to "is it working now", and it is not the same as the counters:
 *
 *   ok       the last round completed recently enough to count
 *   stale    the last round succeeded, but so long ago that the task has stopped
 *            (a hung task would otherwise keep reporting "no tag" forever, which reads
 *            as "the reader is fine and the field is empty" - the opposite of the truth)
 *   error    the last round failed
 *   never    no round has completed at all
 *
 * "Recently enough" is derived from the configured poll period, not invented: three periods
 * plus a margin is a task that has stopped rather than one that is merely slow.
 */
typedef struct {
    uint32_t polls;
    uint32_t errors;              /* cumulative; history, not health */
    const char *last_round;
    int64_t last_round_age_ms;
    int last_round_ok;            /* -1 never, 0 the last round failed, 1 it succeeded */
    int tags;
    int ports_with_select_failures;
    const char *current;          /* ok / stale / error / never */
    int64_t stale_after_ms;       /* the threshold used, so the page can state it */
} rfid_health_t;

void rfid_health(rfid_health_t *out);
