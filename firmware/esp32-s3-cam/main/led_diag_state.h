#pragma once

#include <stdint.h>
#include <string.h>

#include "led_diag_types.h"

#ifdef __cplusplus
extern "C" {
#endif

/*
 * The LED diagnostic state machine, with no ESP-IDF in it.
 *
 * This lives apart from led.c for one reason: the interesting part of the diagnostics is not
 * the formatting, it is the bookkeeping - which stage was reached, which was skipped because
 * an earlier one failed, and what the final output mode follows from. That logic had bugs
 * that no JSON test could catch (a parse failure leaving the previous output mode in place, a
 * failed transmit overwritten by the caller's opinion), so it is here where a host test can
 * drive it through the exact sequences without a board.
 *
 * Time is an argument, never a call: `esp_timer_get_time()` µs, supplied by led.c. Nothing
 * in this file reads a clock, which is also what keeps it honest about the cross-device rule
 * - there is no wall clock here to subtract.
 *
 * Not thread safe by itself: led.c wraps every call in its mutex, and the host tests are
 * single threaded.
 */

void led_diag_state_init(led_diag_state_t *state);

/* Start of a poll. Resets the pipeline to "not reached" and records the URLs in effect. */
void led_diag_state_begin(led_diag_state_t *state, int64_t now_us,
                          const char *state_url, const char *route_url);

/* Each stage records itself. -1 never reaches these; they are called only when reached. */
void led_diag_state_http(led_diag_state_t *state, int64_t now_us, int ok, int http_code);
void led_diag_state_json(led_diag_state_t *state, int64_t now_us, int ok);
void led_diag_state_spots(led_diag_state_t *state, int64_t now_us, int ok);
void led_diag_state_fresh(led_diag_state_t *state, int ok);

/* The document's own timestamp. Records when *our* monotonic clock saw it change, which is
 * the only age that needs no agreement between two machines. */
void led_diag_state_document_ts(led_diag_state_t *state, int64_t now_us, int64_t ts);

void led_diag_state_route(led_diag_state_t *state, int ok_http, int ok_parsed);

/* The frame that was actually built and sent. `unknown` counts bays the document did not
 * name; `navigation` counts target pixels, which are lit and therefore mean "not dark". */
void led_diag_state_output(led_diag_state_t *state, int mode, int known, int empty,
                           int occupied, int unknown, int navigation);

/* The wire. -1 means never attempted; that is never reported as success. */
void led_diag_state_rmt(led_diag_state_t *state, int ok);

/* Mark the pass finished and publish its stages. Call after output/rmt, and on every
 * failure branch - a pass that never ends leaves the reader looking at the previous one. */
void led_diag_state_end(led_diag_state_t *s);

/* Take a consistent copy of the last *completed* pass and derive the blank reason. */
void led_diag_state_read(const led_diag_state_t *state, int64_t now_us, led_diag_out_t *out);

const char *led_diag_mode_name(int mode);

#ifdef __cplusplus
}
#endif
