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
    const char *status;          /* led_status(), the existing one */
    const char *fetch;           /* ok / http / json / spots / stale / no-data / disabled */
    int http_code;               /* last HTTP status, 0 if the request never got one */
    int64_t last_attempt_ms;     /* age of the last fetch attempt, -1 = never */
    int64_t last_fetch_ok_ms;    /* age of the last successful fetch, -1 = never */
    int64_t last_parse_ok_ms;    /* age of the last successful parse, -1 = never */
    int64_t document_ts;         /* the timestamp the document itself carried, -1 = none */
    int64_t document_age_ms;     /* board clock now - that timestamp, -1 = unknown */
    char url[192];               /* the URL actually being polled (the discovered one when live) */
    const char *mode;            /* business / dark-unknown / dark-stale / dark-disabled */
    const char *blank_reason;    /* "" when the output is not dark */
    int bays_known, bays_empty, bays_occupied, bays_other;
    int transmit_ok;             /* last RMT transmit returned ESP_OK */
} led_diag_t;

void led_diag(led_diag_t *out);

#ifdef __cplusplus
}
#endif
