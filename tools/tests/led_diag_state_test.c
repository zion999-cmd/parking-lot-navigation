/*
 * Producer-level test for the LED diagnostic bookkeeping.
 *
 * Drives the state machine through the exact failure sequences that used to be reported
 * wrongly, and checks the derived reason against the stage it names. No board, no JSON: this
 * is the logic that produced the wrong answers, so this is where the regression lives.
 */
#include "led_diag_state.h"

#include <stdio.h>
#include <string.h>

static int failures;

static void check(int condition, const char *what)
{
    if (!condition) {
        printf("  FAIL %s\n", what);
        failures++;
    } else {
        printf("  ok   %s\n", what);
    }
}

static void check_streq(const char *got, const char *want, const char *what)
{
    if (got == NULL || strcmp(got, want) != 0) {
        printf("  FAIL %s (got %s, want %s)\n", what, got ? got : "(null)", want);
        failures++;
    } else {
        printf("  ok   %s\n", what);
    }
}

int main(void)
{
    led_diag_state_t s;
    led_diag_out_t out;
    const int64_t T0 = 1000000;      /* 1 s, arbitrary */

    /* -- never polled ------------------------------------------------------- */
    led_diag_state_init(&s);
    led_diag_state_read(&s, T0, &out);
    check_streq(out.mode, "disabled", "a fresh state is disabled");
    check(out.http_ok == LED_STAGE_UNREACHED, "no poll yet: http not reached");
    check(out.last_http_ok_ms == -1, "never fetched: age is -1, not 0");
    check(out.rmt_ok == LED_STAGE_UNREACHED, "never transmitted: rmt is unknown, not ok");
    check(out.document_ts == -1, "no document: ts is -1");

    /* -- HTTP fails: the later stages were never reached -------------------- */
    led_diag_state_begin(&s, T0, "http://pc/state.json", "http://pc/route.json");
    led_diag_state_http(&s, T0, 0, 0);
    led_diag_state_output(&s, LED_MODE_STALE, 0, 0, 0, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, T0, &out);
    check(out.http_ok == 0 && out.http_code == 0, "connection failure is http=0, code=0");
    check(out.json_ok == LED_STAGE_UNREACHED, "json not reached, not 'failed'");
    check(out.spots_ok == LED_STAGE_UNREACHED, "spots not reached");
    check_streq(out.blank_reason, "the state document request could not connect",
                "reason names the connection, not the parse");
    check(out.last_http_ok_ms == -1, "a failed fetch does not advance last_http_ok");

    /* -- HTTP 500 ------------------------------------------------------------ */
    led_diag_state_begin(&s, T0 + 500000, NULL, NULL);
    led_diag_state_http(&s, T0 + 500000, 0, 500);
    led_diag_state_output(&s, LED_MODE_STALE, 0, 0, 0, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, T0 + 500000, &out);
    check(out.http_code == 500, "the status code is kept");
    check_streq(out.blank_reason, "the state document request returned a non-200 status",
                "a 500 reads differently from a connection failure");

    /* -- HTTP ok, JSON fails -------------------------------------------------- */
    led_diag_state_begin(&s, T0 + 600000, NULL, NULL);
    led_diag_state_http(&s, T0 + 600000, 1, 200);
    led_diag_state_json(&s, T0 + 600000, 0);
    led_diag_state_output(&s, LED_MODE_STALE, 0, 0, 0, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, T0 + 600000, &out);
    check(out.http_ok == 1, "the fetch did succeed");
    check(out.json_ok == 0, "and the parse did not - separately readable");
    check(out.last_http_ok_ms == 0, "last_http_ok advanced by the successful fetch");
    check(out.last_json_ok_ms == -1, "last_json_ok did NOT advance: they are not the same event");
    check_streq(out.blank_reason, "the state document is not valid JSON", "reason names the parse");

    /* -- JSON ok, spots fails ------------------------------------------------- */
    led_diag_state_begin(&s, T0 + 700000, NULL, NULL);
    led_diag_state_http(&s, T0 + 700000, 1, 200);
    led_diag_state_json(&s, T0 + 700000, 1);
    led_diag_state_spots(&s, T0 + 700000, 0);
    led_diag_state_output(&s, LED_MODE_STALE, 0, 0, 0, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, T0 + 700000, &out);
    check(out.json_ok == 1 && out.spots_ok == 0, "json ok, spots failed");
    check_streq(out.blank_reason, "the state document has no \"spots\" object",
                "reason names the structure");

    /* -- everything fine, document stops moving ------------------------------ */
    led_diag_state_begin(&s, T0 + 800000, NULL, NULL);
    led_diag_state_http(&s, T0 + 800000, 1, 200);
    led_diag_state_json(&s, T0 + 800000, 1);
    led_diag_state_spots(&s, T0 + 800000, 1);
    led_diag_state_fresh(&s, 0);
    led_diag_state_output(&s, LED_MODE_STALE, 0, 0, 0, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, T0 + 800000, &out);
    check(out.fresh_ok == 0, "freshness failed");
    check_streq(out.blank_reason, "the state document stopped changing (is main.py running?)",
                "reason names the staleness");

    /* -- success: business mode, ages advance -------------------------------- */
    led_diag_state_begin(&s, T0 + 900000, NULL, NULL);
    led_diag_state_http(&s, T0 + 900000, 1, 200);
    led_diag_state_json(&s, T0 + 900000, 1);
    led_diag_state_spots(&s, T0 + 900000, 1);
    led_diag_state_fresh(&s, 1);
    led_diag_state_document_ts(&s, T0 + 900000, 1796800000);
    led_diag_state_route(&s, 1, 1);
    led_diag_state_output(&s, LED_MODE_BUSINESS, 48, 46, 2, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_rmt(&s, 1);
    led_diag_state_read(&s, T0 + 900000, &out);
    check_streq(out.mode, "business", "mode follows the frame that was sent");
    check_streq(out.blank_reason, "", "no blank reason when lit");
    check(out.document_ts == 1796800000, "the raw timestamp is carried through");
    check(out.document_ts_changed_ms == 0, "the change age is ours, computed on this device");
    check(out.last_spots_ok_ms == 0 && out.last_json_ok_ms == 0 && out.last_http_ok_ms == 0,
          "all three success ages advanced together, and separately");
    check(out.route_ok == 1, "the route parsed");

    /* -- the document timestamp has not moved: age grows, nothing else does -- */
    led_diag_state_begin(&s, T0 + 1400000, NULL, NULL);
    led_diag_state_document_ts(&s, T0 + 1400000, 1796800000);
    led_diag_state_read(&s, T0 + 1400000, &out);
    check(out.document_ts_changed_ms == 500, "the change age grew by half a second");
    led_diag_state_document_ts(&s, T0 + 1500000, 1796800001);
    led_diag_state_read(&s, T0 + 1500000, &out);
    check(out.document_ts_changed_ms == 0, "and resets when the timestamp moves");

    /* -- the route failed while the state document was fine ------------------ */
    led_diag_state_begin(&s, T0 + 1600000, NULL, NULL);
    led_diag_state_http(&s, T0 + 1600000, 1, 200);
    led_diag_state_json(&s, T0 + 1600000, 1);
    led_diag_state_spots(&s, T0 + 1600000, 1);
    led_diag_state_fresh(&s, 1);
    led_diag_state_route(&s, 0, 0);
    led_diag_state_output(&s, LED_MODE_BUSINESS, 48, 46, 2, 0, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, T0 + 1600000, &out);
    check(out.http_ok == 1 && out.route_http_ok == 0,
          "the state fetch and the route fetch are reported apart");
    check_streq(out.mode, "business", "a missing route does not black out the occupancy colours");

    /* -- a new poll starts a new pass ---------------------------------------- */
    /* The reader sees the last *completed* pass: mid-poll it must still describe a moment that
     * happened, not a half-reset pipeline next to the previous output mode. */
    led_diag_state_begin(&s, T0 + 1700000, NULL, NULL);
    led_diag_state_read(&s, T0 + 1700000, &out);
    check(out.in_flight == 1, "a pass in progress is declared");
    check(out.http_ok == 1, "and the stages still describe the last completed pass");
    led_diag_state_end(&s);
    led_diag_state_read(&s, T0 + 1700000, &out);
    check(out.in_flight == 0, "the completed pass is no longer in flight");
    check(out.http_ok == LED_STAGE_UNREACHED && out.json_ok == LED_STAGE_UNREACHED,
          "and a pass that never touched a stage reports not-reached");

    /* -- RMT: never sent is not "sent fine" ---------------------------------- */
    led_diag_state_init(&s);
    led_diag_state_read(&s, 0, &out);
    check(out.rmt_ok == LED_STAGE_UNREACHED, "a fresh state has never transmitted");
    led_diag_state_rmt(&s, 0);
    led_diag_state_read(&s, 0, &out);
    check(out.rmt_ok == 0 && out.rmt_failures == 1, "a failed transmit is recorded");
    led_diag_state_rmt(&s, 1);
    led_diag_state_read(&s, 0, &out);
    check(out.rmt_ok == 1 && out.rmt_failures == 1, "a following success does not erase the count");

    /* -- all UNKNOWN with a navigation target is not "dark" ------------------ */
    led_diag_state_init(&s);
    led_diag_state_output(&s, LED_MODE_BUSINESS, 48, 0, 0, 47, 1);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, 0, &out);
    check_streq(out.mode, "business", "one target pixel means the strip is not dark");
    check(out.bays_navigation == 1, "the target pixel is counted separately");
    check_streq(out.blank_reason, "", "and nothing is reported as blank");

    /* -- all UNKNOWN with no target is dark, and says so -------------------- */
    led_diag_state_output(&s, LED_MODE_DARK_UNKNOWN, 48, 0, 0, 48, 0);
    led_diag_state_end(&s);        /* the pass is complete: stages and mode now match */
    led_diag_state_read(&s, 0, &out);
    check_streq(out.mode, "dark-unknown", "no drawable bay and no target");
    check(strstr(out.blank_reason, "no navigation target") != NULL,
          "the reason distinguishes it from a fetch failure");

    printf(failures ? "\n  %d failure(s)\n" : "\n  all led_diag_state checks passed\n", failures);
    return failures ? 1 : 0;
}
