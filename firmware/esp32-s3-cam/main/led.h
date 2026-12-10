#pragma once

#include <stdint.h>

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Bay status lights: one WS2812B ("2812") pixel per parking bay, driven from the
 * bay states that PC Vision already publishes.
 *
 * The colour is the whole interface, and it is a three-state semantic, not a
 * decoration:
 *
 *   green   EMPTY      the bay can be taken
 *   red     OCCUPIED   the bay is taken
 *   yellow  NAVIGATION reserved: the bay the current route targets
 *   off     UNKNOWN / no data
 *
 * Two rules this module will not break, because the consequences are worse than
 * a dark pixel:
 *
 *   1. UNKNOWN is dark, never green. parking_state/1 defines UNKNOWN for frames
 *      that are missing, and contract.py is explicit that a bay with no fresh
 *      frame must not be reported as EMPTY. A strip that goes green when the
 *      vision side stops talking is worse than a strip that goes dark: it
 *      advertises free bays it has not looked at.
 *   2. A failed poll blanks the strip and says so. Stale colour is the same lie,
 *      just slower.
 *
 * Where the state comes from: GET CONFIG_LED_STATE_URL, which is what
 * src/serve.py already serves for the web pages. The device pulls; nothing
 * pushes into the camera node, so the one-way video boundary is widened into
 * "video out, state in" and not into an inbound control channel.
 *
 * Which pixel is which bay is an installation fact (where the strip was glued),
 * so it is configured in LED_ORDER rather than inferred from the map.
 */

/**
 * Start the light task. Safe to call once at boot, before Wi-Fi is up: the task
 * waits for a connection on its own and blanks the strip whenever it cannot
 * read a fresh state document.
 *
 * Returns false if the strip could not be set up. The camera node is unaffected
 * either way - like the status panel, the lights are best effort.
 */
bool led_start(void);

/** Short status for the diagnostics line: "ok" / "stale" / "off" / "disabled". */
const char *led_status(void);

/*
 * The strip's runtime state, for /api/diag.
 *
 * led_status() answers one question - is the last poll healthy - and that turned out not
 * to be enough to diagnose anything: "the strip is black" has several causes that all
 * look like "not ok" from outside, and one of them (every bay UNKNOWN) leaves the status
 * as "ok" because nothing is wrong with the fetch. So the counters behind the judgement
 * are exposed, including which stage failed and what the colours would have been.
 *
 * Read-only: copies counters. It does not fetch anything and does not touch RMT.
 */
typedef struct {
    const char *status;          /* led_status(): ok / stale / no-data / disabled */

    /*
     * The state-document pipeline, one field per stage. They are separate because they are
     * separate facts: a 200 response that is not JSON, JSON without a "spots" object, a
     * document that has stopped moving, and a request that never connected are four
     * different problems with four different fixes.
     *
     *   -1 = this stage was not reached in the last pass (an earlier one failed)
     *    0 = reached and failed
     *    1 = reached and succeeded
     */
    int http_ok;
    int http_code;               /* 0 = no response at all */
    int json_ok;
    int spots_ok;
    int fresh_ok;

    /* The route document is a second request to a second URL. It gets its own answer: a
     * missing route costs only the yellow target, a missing state document costs everything. */
    int route_http_ok;
    int route_ok;

    /* Monotonic ages, computed on this device. -1 = never. The PC's clock is not consulted. */
    int64_t last_attempt_ms;
    int64_t last_http_ok_ms;
    int64_t last_json_ok_ms;
    int64_t last_spots_ok_ms;
    int64_t document_ts_changed_ms;   /* since the document's timestamp last moved */

    /* The raw timestamp the document carried, exactly as it appeared. Its age is not
     * computed here: that would mean subtracting the PC's wall clock from ours, and the two
     * are not synchronised. */
    int64_t document_ts;

    int in_flight;               /* 1 = a poll is running; the stages describe the last完成 pass */
    const char *mode;            /* business / dark-unknown / dark-stale / dark-disabled */
    const char *blank_reason;    /* "" when the output is not dark */
    int bays_known, bays_empty, bays_occupied, bays_unknown, bays_navigation;

    /* The wire. -1 = never transmitted, so "not sent" is never reported as "sent fine". */
    int rmt_ok;
    int rmt_failures;
    int transmit_attempts;

    char url[192];
    char route_url[192];
} led_diag_t;

void led_diag(led_diag_t *out);

#ifdef __cplusplus
}
#endif
