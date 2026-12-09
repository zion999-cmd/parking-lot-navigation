/*
 * Host test for the board's diagnostic document.
 *
 * The formatter is the part of the firmware that can be wrong without the board being
 * wrong: a missing field, an age of 0 where the honest answer is "never", a truncation
 * that still parses. All three are checkable here, on a laptop, with no hardware.
 */
#include "diag.h"
#include "discovery.h"

#include <stdio.h>
#include <stdlib.h>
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

static void check_contains(const char *doc, const char *needle, const char *what)
{
    if (strstr(doc, needle) == NULL) {
        printf("  FAIL %s (missing %s)\n", what, needle);
        printf("       document: %s\n", doc);
        failures++;
    } else {
        printf("  ok   %s\n", what);
    }
}

int main(void)
{
    static char doc[8192];
    diag_snapshot_t s;
    memset(&s, 0, sizeof(s));

    /* -- everything absent -------------------------------------------------- */
    s.device_id = "esp32-aabbccddeeff";
    s.discovery_proto = 2;
    s.firmware = "0.3.0";
    s.ip = "192.168.3.118";
    s.wifi_state = "disconnected";
    s.rssi_dbm = -127;
    s.uptime_ms = 1000;
    s.server_host[0] = '\0';
    strcpy(s.server_host_config, "192.168.3.102");
    s.beacon_count = 0;
    s.beacon_last_age_ms = -1;
    s.beacon_last_changed_age_ms = -1;
    s.cam_vsync_measured = 0;
    s.led_status = "no-data";
    strcpy(s.led_url, "http://192.168.3.102:8010/out/parking_state.json");
    s.led_http_ok = -1;
    s.led_json_ok = -1;
    s.led_spots_ok = -1;
    s.led_fresh_ok = -1;
    s.led_route_http_ok = -1;
    s.led_route_ok = -1;
    s.led_last_attempt_ms = -1;
    s.led_last_http_ok_ms = -1;
    s.led_last_json_ok_ms = -1;
    s.led_last_spots_ok_ms = -1;
    s.led_doc_ts_changed_ms = -1;
    s.led_doc_ts = -1;
    s.led_rmt_ok = -1;
    s.led_mode = "disabled";
    s.gate_state = "off";
    s.gate_switch_pressed = -1;
    s.gate_hold_age_ms = -1;
    s.rfid_state = "absent";
    s.rfid_last_round = "never";
    s.rfid_current = "never";
    s.rfid_last_round_ok = -1;
    s.rfid_last_round_age_ms = -1;
    s.mag_state = "unknown";
    s.mag_last_ok_age_ms = -1;

    int n = diag_json(&s, doc, sizeof(doc));
    check(n > 0 && n < (int)sizeof(doc), "fits in the buffer");
    check_contains(doc, "\"schema\":\"p0015.diag/1\"", "carries a schema");
    check_contains(doc, "\"device_id\":\"esp32-aabbccddeeff\"", "identity is not the address");
    check_contains(doc, "\"device_type\":\"camera\"", "the type is its own field");
    check_contains(doc, "\"discovery_proto\":2", "the protocol version is stated");
    check_contains(doc, "\"source\":\"board\"", "says where it came from");
    check_contains(doc, "\"last_age_ms\":null", "never heard a beacon is null, not 0");
    check_contains(doc, "\"certainty\":\"unknown\"", "unmeasured things say unknown");
    check_contains(doc, "\"rising\":null", "an absent camera tap is null");
    check_contains(doc, "the driver tap is not compiled", "and says why");
    check_contains(doc, "\"document_ts\":null", "no document yet is null");
    check_contains(doc, "\"http\":\"not-reached\"", "an unreached stage says so");
    check_contains(doc, "\"document_age_ms\":null", "no cross-device age is invented");
    check_contains(doc, "\"physically_verified\":false", "never claims the strip is lit");
    check_contains(doc, "\"confirmed\":false", "never claims the arm position");
    check_contains(doc, "\"level\":null", "a gate that never ran has no switch level");

    /* -- everything present ------------------------------------------------- */
    strcpy(s.server_host, "192.168.3.102");
    s.server_from_beacon = 1;
    s.beacon_count = 412;
    s.beacon_last_age_ms = 900;
    s.beacon_replies = 402;
    s.beacon_last_reply_age_ms = 900;
    s.beacon_last_changed_age_ms = 55000;
    strcpy(s.beacon_last_from, "192.168.3.102");
    s.cam_fps = 27.5f;
    s.cam_frames_sent = 12345;
    s.cam_clients = 1;
    s.cam_vsync_measured = 1;
    s.cam_vsync_rising = 900;
    s.cam_vsync_intervals = 899;
    s.cam_vsync_min_us = 33000;
    s.cam_vsync_max_us = 41000;
    s.cam_vsync_total_us = 900 * 36000ULL;
    s.led_status = "ok";
    s.led_http_ok = 1;
    s.led_http_code = 200;
    s.led_json_ok = 1;
    s.led_spots_ok = 1;
    s.led_fresh_ok = 1;
    s.led_route_http_ok = 1;
    s.led_route_ok = 1;
    s.led_last_attempt_ms = 120;
    s.led_last_http_ok_ms = 120;
    s.led_last_json_ok_ms = 120;
    s.led_last_spots_ok_ms = 120;
    s.led_doc_ts_changed_ms = 400;
    s.led_doc_ts = 1796800000;
    s.led_mode = "business";
    s.led_bays_known = 48;
    s.led_bays_empty = 46;
    s.led_bays_occupied = 2;
    s.led_rmt_ok = 1;
    s.gate_state = "open";
    s.gate_switch_pressed = 1;
    s.gate_switch_debounced = 1;
    s.gate_hold_age_ms = 4500;
    s.gate_servo_us = 1900;
    s.rfid_state = "tag-present";
    s.rfid_last_round = "ok";
    s.rfid_current = "ok";
    s.rfid_last_round_ok = 1;
    s.rfid_last_round_age_ms = 300;
    s.rfid_polls = 77;
    s.rfid_tags = 1;
    s.mag_state = "ok";
    s.mag_channels = 4;
    s.mag_ok_channels = 4;
    s.mag_last_ok_age_ms = 250;
    s.mag_reads = 9000;
    s.mag_errors = 3;

    n = diag_json(&s, doc, sizeof(doc));
    check(n > 0 && n < (int)sizeof(doc), "full document still fits");
    check_contains(doc, "\"source\":\"beacon\"", "the address came from a beacon");
    check_contains(doc, "\"count\":412", "beacon count is the board's own");
    check_contains(doc, "\"mode\":\"business\"", "business output when bays are known");
    check_contains(doc, "\"json\":\"ok\"", "each stage is reported separately");
    check_contains(doc, "\"avg_us\"", "the average is a separate number from min and max");
    check_contains(doc, "\"occupied\":2", "bay counts are reported");
    check_contains(doc, "\"rising\":900", "the tap is reported when it exists");
    check_contains(doc, "\"state\":\"open\"", "gate state");
    check_contains(doc, "\"history\":{\"reads\":9000,\"errors\":3}",
                   "cumulative counters are labelled as history, not health");

    /* Every top-level section the page expects must be present. */
    const char *sections[] = {"identity", "server", "beacon", "camera", "led",
                              "gate", "rfid", "mag"};
    for (size_t i = 0; i < sizeof(sections) / sizeof(sections[0]); i++) {
        char needle[64];
        snprintf(needle, sizeof(needle), "\"%s\":{", sections[i]);
        check_contains(doc, needle, sections[i]);
    }

    /* -- truncation is detectable, not silent ------------------------------- */
    static char small[256];
    int needed = diag_json(&s, small, sizeof(small));
    check(needed > (int)sizeof(small), "a short buffer reports how much it needed");
    check(small[sizeof(small) - 1] != '\0' || strlen(small) == sizeof(small) - 1,
          "the short buffer is filled, not left empty");

    /* -- escaping ----------------------------------------------------------- */
    diag_snapshot_t evil;
    memset(&evil, 0, sizeof(evil));
    evil.device_id = "esp32-00";
    evil.firmware = "1.0\"quoted\\and\nnewline";
    evil.ip = "1.2.3.4";
    evil.wifi_state = "connected";
    evil.led_status = "ok";
    evil.led_http_ok = 1;
    evil.led_json_ok = 1;
    evil.led_spots_ok = 1;
    evil.led_fresh_ok = 1;
    evil.led_route_http_ok = 1;
    evil.led_route_ok = 1;
    evil.led_rmt_ok = 1;
    evil.led_mode = "business";
    evil.gate_state = "off";
    evil.rfid_state = "ok";
    evil.mag_state = "ok";
    evil.beacon_last_age_ms = -1;
    evil.beacon_last_changed_age_ms = -1;
    evil.led_last_attempt_ms = -1;
    evil.led_last_http_ok_ms = -1;
    evil.led_last_json_ok_ms = -1;
    evil.led_last_spots_ok_ms = -1;
    evil.led_doc_ts_changed_ms = -1;
    evil.led_doc_ts = -1;
    evil.gate_hold_age_ms = -1;
    evil.gate_switch_pressed = -1;
    evil.rfid_last_round_age_ms = -1;
    evil.mag_last_ok_age_ms = -1;
    diag_json(&evil, doc, sizeof(doc));
    check_contains(doc, "1.0\\\"quoted\\\\and\\nnewline", "quotes, backslashes and newlines are escaped");
    /* A stray quote would end the JSON string early and the object would not close. */
    int depth = 0, in_string = 0, escaped = 0;
    for (const char *p = doc; *p; p++) {
        if (in_string) {
            if (escaped) { escaped = 0; }
            else if (*p == '\\') { escaped = 1; }
            else if (*p == '"') { in_string = 0; }
            continue;
        }
        if (*p == '"') { in_string = 1; }
        else if (*p == '{') { depth++; }
        else if (*p == '}') { depth--; }
    }
    check(depth == 0, "braces balance after escaping");
    check(in_string == 0, "no unterminated string after escaping");

    /* The loop-prevention rule the device relies on: a reply is not a request. */
    check(strstr("PARKINGLOT/1 REPLY {}", DISCOVERY_REPLY_TAG) != NULL,
          "a reply packet is recognisable");
    check(strstr("PARKINGLOT/1 {\"host\":\"1.2.3.4\"}", DISCOVERY_REPLY_TAG) == NULL,
          "a request is not mistaken for a reply");
    check(DISCOVERY_PROTO == 2, "the reply protocol version is stated");

    printf(failures ? "\n  %d failure(s)\n" : "\n  all diag_json checks passed\n", failures);
    return failures ? 1 : 0;
}
