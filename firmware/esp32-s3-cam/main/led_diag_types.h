#pragma once

#include <stdint.h>

/*
 * The LED output modes, and the diagnostic state.
 *
 * Both live in their own header because two translation units need them: led.c, which
 * produces them, and led_diag_state.c, which keeps them. Nothing here includes ESP-IDF.
 */

typedef enum {
    LED_MODE_DISABLED = 0,     /* not running: no mapping, or the strip never started */
    LED_MODE_STALE,            /* dark because the document is unusable or not moving */
    LED_MODE_DARK_UNKNOWN,     /* fresh document, nothing drawable: no bay and no target */
    LED_MODE_BUSINESS,         /* at least one pixel lit from the document */
} led_output_mode_t;

/* -1 = this stage was not reached in the last poll (an earlier one failed). */
#define LED_STAGE_UNREACHED (-1)

typedef struct {
    /* state document pipeline, for the pass in progress */
    int http_ok;
    int http_code;
    int json_ok;
    int spots_ok;
    int fresh_ok;

    /*
     * The same five, as of the last *completed* pass.
     *
     * A snapshot taken mid-poll used to show the previous pass's `mode` next to this pass's
     * freshly reset stages - "business" and "not-reached" at the same time, which cannot both
     * be true. The reported stages must describe the same moment as the reported output.
     */
    int last_http_ok;
    int last_http_code;
    int last_json_ok;
    int last_spots_ok;
    int last_fresh_ok;
    int last_route_http_ok;
    int last_route_ok;
    int in_flight;               /* 1 = a pass has begun and not finished */

    /* the route document: a second request with its own answer */
    int route_http_ok;
    int route_ok;

    /* monotonic timestamps, µs; -1 = never */
    int64_t last_attempt_us;
    int64_t last_http_ok_us;
    int64_t last_json_ok_us;
    int64_t last_spots_ok_us;
    int64_t last_doc_change_us;
    int64_t document_ts;         /* the raw number the document carried; -1 = unknown */

    /* what the sent frame contained */
    int mode;
    int bays_known;
    int bays_empty;
    int bays_occupied;
    int bays_unknown;
    int bays_navigation;

    /* the wire */
    int rmt_ok;                  /* -1 never attempted, 0 last failed, 1 last ok */
    int rmt_failures;

    char url[192];
    char route_url[192];
} led_diag_state_t;

/* A copy with ages already turned into milliseconds, for the JSON formatter. */
typedef struct {
    const char *status;
    int http_ok;
    int http_code;
    int json_ok;
    int spots_ok;
    int fresh_ok;
    int route_http_ok;
    int route_ok;
    int64_t last_attempt_ms;
    int64_t last_http_ok_ms;
    int64_t last_json_ok_ms;
    int64_t last_spots_ok_ms;
    int64_t document_ts_changed_ms;
    int64_t document_ts;
    const char *mode;
    const char *blank_reason;
    int in_flight;
    int bays_known;
    int bays_empty;
    int bays_occupied;
    int bays_unknown;
    int bays_navigation;
    int rmt_ok;
    int rmt_failures;
    char url[192];
    char route_url[192];
} led_diag_out_t;
