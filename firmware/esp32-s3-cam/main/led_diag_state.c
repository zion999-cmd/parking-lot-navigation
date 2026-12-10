/*
 * The LED diagnostic bookkeeping, host-testable.
 *
 * The bugs this module exists to prevent, each of which was observed:
 *
 *   1. "fetched" and "parsed" reported as the same moment, so a JSON failure looked like a
 *      successful fetch.
 *   2. A JSON or spots failure leaving the previous output mode in place, so a strip that was
 *      black reported itself as still showing business colours.
 *   3. A failed RMT transmit overwritten by the caller setting transmit_ok = true after a
 *      successful frame build.
 *   4. Never having transmitted reported as success, because the flag started at true.
 *   5. All-UNKNOWN with a navigation target reported as "dark", though the target pixel is
 *      yellow and therefore lit.
 *
 * Every one of those is a matter of which order things are recorded in, not of formatting,
 * so every one is testable here without hardware.
 */
#include "led_diag_state.h"

#include <stdio.h>

/* ------------------------------------------------------------------------- */

const char *led_diag_mode_name(int mode)
{
    switch (mode) {
    case LED_MODE_DISABLED:     return "disabled";
    case LED_MODE_STALE:        return "dark-stale";
    case LED_MODE_DARK_UNKNOWN: return "dark-unknown";
    case LED_MODE_BUSINESS:     return "business";
    default:                    return "?";
    }
}

static void reset_pipeline(led_diag_state_t *s)
{
    s->http_ok = LED_STAGE_UNREACHED;
    s->json_ok = LED_STAGE_UNREACHED;
    s->spots_ok = LED_STAGE_UNREACHED;
    s->fresh_ok = LED_STAGE_UNREACHED;
    s->route_http_ok = LED_STAGE_UNREACHED;
    s->route_ok = LED_STAGE_UNREACHED;
}

static void reset_last(led_diag_state_t *s)
{
    s->last_http_ok = LED_STAGE_UNREACHED;
    s->last_http_code = 0;
    s->last_json_ok = LED_STAGE_UNREACHED;
    s->last_spots_ok = LED_STAGE_UNREACHED;
    s->last_fresh_ok = LED_STAGE_UNREACHED;
    s->last_route_http_ok = LED_STAGE_UNREACHED;
    s->last_route_ok = LED_STAGE_UNREACHED;
}

void led_diag_state_init(led_diag_state_t *s)
{
    if (s == NULL) {
        return;
    }
    memset(s, 0, sizeof(*s));
    reset_pipeline(s);
    reset_last(s);
    s->mode = LED_MODE_DISABLED;
    s->last_attempt_us = -1;
    s->last_http_ok_us = -1;
    s->last_json_ok_us = -1;
    s->last_spots_ok_us = -1;
    s->last_doc_change_us = -1;
    s->document_ts = -1;
    s->rmt_ok = LED_STAGE_UNREACHED;
}

/* ------------------------------------------------------------------------- */

void led_diag_state_begin(led_diag_state_t *s, int64_t now_us,
                          const char *state_url, const char *route_url)
{
    if (s == NULL) {
        return;
    }
    if (state_url != NULL) {
        snprintf(s->url, sizeof(s->url), "%s", state_url);
    }
    if (route_url != NULL) {
        snprintf(s->route_url, sizeof(s->route_url), "%s", route_url);
    }
    s->last_attempt_us = now_us;
    /*
     * Reset, not carry over. A poll that fails at the first stage must not leave the previous
     * poll's "json: ok" standing, or the page reports a parse that did not happen this time.
     */
    reset_pipeline(s);
    s->in_flight = 1;
}

void led_diag_state_end(led_diag_state_t *s)
{
    if (s == NULL) {
        return;
    }
    /* Publish this pass as the completed one, so a reader sees stages and output from the same
     * moment rather than the output of the last pass next to the stages of this one. */
    s->last_http_ok = s->http_ok;
    s->last_http_code = s->http_code;
    s->last_json_ok = s->json_ok;
    s->last_spots_ok = s->spots_ok;
    s->last_fresh_ok = s->fresh_ok;
    s->last_route_http_ok = s->route_http_ok;
    s->last_route_ok = s->route_ok;
    s->in_flight = 0;
}

void led_diag_state_http(led_diag_state_t *s, int64_t now_us, int ok, int http_code)
{
    if (s == NULL) {
        return;
    }
    s->http_ok = ok ? 1 : 0;
    s->http_code = http_code;
    if (ok) {
        /* Only a successful fetch advances this. It used to be shared with the parse
         * timestamp, which is how a document that never parsed still reported a fresh
         * "last ok". */
        s->last_http_ok_us = now_us;
    }
}

void led_diag_state_json(led_diag_state_t *s, int64_t now_us, int ok)
{
    if (s == NULL) {
        return;
    }
    s->json_ok = ok ? 1 : 0;
    if (ok) {
        s->last_json_ok_us = now_us;
    }
}

void led_diag_state_spots(led_diag_state_t *s, int64_t now_us, int ok)
{
    if (s == NULL) {
        return;
    }
    s->spots_ok = ok ? 1 : 0;
    if (ok) {
        s->last_spots_ok_us = now_us;
    }
}

void led_diag_state_fresh(led_diag_state_t *s, int ok)
{
    if (s == NULL) {
        return;
    }
    s->fresh_ok = ok ? 1 : 0;
}

void led_diag_state_document_ts(led_diag_state_t *s, int64_t now_us, int64_t ts)
{
    if (s == NULL) {
        return;
    }
    if (ts != s->document_ts) {
        s->document_ts = ts;
        s->last_doc_change_us = now_us;
    }
}

void led_diag_state_route(led_diag_state_t *s, int ok_http, int ok_parsed)
{
    if (s == NULL) {
        return;
    }
    s->route_http_ok = ok_http ? 1 : 0;
    s->route_ok = ok_parsed ? 1 : 0;
}

void led_diag_state_output(led_diag_state_t *s, int mode, int known, int empty,
                           int occupied, int unknown, int navigation)
{
    if (s == NULL) {
        return;
    }
    s->mode = mode;
    s->bays_known = known;
    s->bays_empty = empty;
    s->bays_occupied = occupied;
    s->bays_unknown = unknown;
    s->bays_navigation = navigation;
}

void led_diag_state_rmt(led_diag_state_t *s, int ok)
{
    if (s == NULL) {
        return;
    }
    s->rmt_ok = ok ? 1 : 0;
    if (!ok) {
        s->rmt_failures++;
    }
}

/* ------------------------------------------------------------------------- */

static int64_t age_ms(int64_t now_us, int64_t stamp_us)
{
    if (stamp_us < 0) {
        return -1;
    }
    return (now_us - stamp_us) / 1000;
}

static const char *derive_blank_reason(const led_diag_state_t *s)
{
    /*
     * The first stage that did not succeed is the answer, in pipeline order. Walking it in
     * order is what makes the reason and the reported stages agree: the page can check the
     * reason against the stage it names and see the same fact.
     */
    switch (s->mode) {
    case LED_MODE_DISABLED:
        return "LED_ORDER is empty or the strip never started";
    case LED_MODE_STALE:
        if (s->http_ok == LED_STAGE_UNREACHED) {
            return "Wi-Fi is down, so no document was requested";
        }
        if (s->http_ok == 0) {
            return (s->http_code > 0)
                ? "the state document request returned a non-200 status"
                : "the state document request could not connect";
        }
        if (s->json_ok == 0) {
            return "the state document is not valid JSON";
        }
        if (s->spots_ok == 0) {
            return "the state document has no \"spots\" object";
        }
        if (s->fresh_ok == 0) {
            return "the state document stopped changing (is main.py running?)";
        }
        return "no fresh state";
    case LED_MODE_DARK_UNKNOWN:
        return "the document is fresh but nothing on it can be drawn: every bay reports "
               "something other than EMPTY/OCCUPIED, and there is no navigation target";
    default:
        return "";
    }
}

void led_diag_state_read(const led_diag_state_t *s, int64_t now_us, led_diag_out_t *out)
{
    if (s == NULL || out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    /* The completed pass; `in_flight` says whether a newer one is being taken. */
    out->http_ok = s->last_http_ok;
    out->http_code = s->last_http_code;
    out->json_ok = s->last_json_ok;
    out->spots_ok = s->last_spots_ok;
    out->fresh_ok = s->last_fresh_ok;
    out->route_http_ok = s->last_route_http_ok;
    out->route_ok = s->last_route_ok;
    out->in_flight = s->in_flight;
    out->last_attempt_ms = age_ms(now_us, s->last_attempt_us);
    out->last_http_ok_ms = age_ms(now_us, s->last_http_ok_us);
    out->last_json_ok_ms = age_ms(now_us, s->last_json_ok_us);
    out->last_spots_ok_ms = age_ms(now_us, s->last_spots_ok_us);
    out->document_ts_changed_ms = age_ms(now_us, s->last_doc_change_us);
    out->document_ts = s->document_ts;
    out->mode = led_diag_mode_name(s->mode);
    out->bays_known = s->bays_known;
    out->bays_empty = s->bays_empty;
    out->bays_occupied = s->bays_occupied;
    out->bays_unknown = s->bays_unknown;
    out->bays_navigation = s->bays_navigation;
    out->rmt_ok = s->rmt_ok;
    out->rmt_failures = s->rmt_failures;
    memcpy(out->url, s->url, sizeof(out->url));
    memcpy(out->route_url, s->route_url, sizeof(out->route_url));
    out->blank_reason = derive_blank_reason(s);
}
