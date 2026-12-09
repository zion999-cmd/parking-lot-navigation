/*
 * Print a /api/diag document built by the real firmware formatter.
 *
 *   diag_fixture normal   > board-normal.json
 *   diag_fixture dark     > board-dark.json
 *
 * Used to render the diagnostics page when no board is available, so the page can be
 * reviewed against the exact shape the firmware emits rather than against a hand-written
 * JSON that might disagree with it. The values are invented; the shape is not.
 */
#include "diag.h"

#include <stdio.h>
#include <string.h>

static void base(diag_snapshot_t *s)
{
    memset(s, 0, sizeof(*s));
    s->device_id = "esp32-3c71bfa1b2c3";
    s->discovery_proto = 2;
    s->firmware = "0.3.0";
    s->ip = "192.168.3.118";
    s->wifi_state = "connected";
    s->wifi_configured = 1;
    s->rssi_dbm = -38;
    s->uptime_ms = 549000;
    strcpy(s->server_host, "192.168.3.102");
    strcpy(s->server_host_config, "http://192.168.3.102:8010/out/parking_state.json");
    s->server_from_beacon = 1;
    s->beacon_count = 412;
    s->beacon_last_age_ms = 900;
    s->beacon_replies = 402;
    s->beacon_last_reply_age_ms = 900;
    s->beacon_replies_suppressed = 10;
    s->beacon_last_changed_age_ms = 55000;
    strcpy(s->beacon_last_from, "192.168.3.102");

    s->cam_fps = 27.8f;
    s->cam_frames_sent = 15230;
    s->cam_clients = 1;
    s->cam_vsync_measured = 1;
    s->cam_vsync_rising = 15230;
    s->cam_vsync_falling = 15230;
    s->cam_vsync_intervals = 15229;
    s->cam_vsync_total_us = 15229ULL * 35900ULL;
    s->cam_vsync_min_us = 33000;
    s->cam_vsync_max_us = 41000;

    /* The state document pipeline, every stage reached and succeeding. */
    s->led_status = "ok";
    strcpy(s->led_url, "http://192.168.3.102:8010/out/parking_state.json");
    strcpy(s->led_route_url, "http://192.168.3.102:8010/out/route.json");
    s->led_http_ok = 1;
    s->led_http_code = 200;
    s->led_json_ok = 1;
    s->led_spots_ok = 1;
    s->led_fresh_ok = 1;
    s->led_route_http_ok = 1;
    s->led_route_ok = 1;
    s->led_last_attempt_ms = 120;
    s->led_last_http_ok_ms = 120;
    s->led_last_json_ok_ms = 120;
    s->led_last_spots_ok_ms = 120;
    s->led_doc_ts_changed_ms = 400;
    s->led_mode = "business";
    s->led_blank_reason = "";
    s->led_rmt_ok = 1;

    s->gate_state = "closed";
    s->gate_switch_pressed = 0;
    s->gate_switch_debounced = 1;
    s->gate_servo_us = 1100;

    s->rfid_state = "no-tag";
    s->rfid_last_round = "ok";
    s->rfid_current = "ok";
    s->rfid_stale_after_ms = 1600;
    s->rfid_last_round_ok = 1;
    s->rfid_last_round_age_ms = 240;
    s->rfid_polls = 8123;
    s->rfid_errors = 2;

    s->mag_state = "ok";
    s->mag_channels = 4;
    for (int i = 0; i < 4; i++) {
        s->mag_ch[i].channel = (uint8_t)i;
        s->mag_ch[i].state = "ok";
        s->mag_ch[i].ok = 1;
        s->mag_ch[i].reads = 22000 + (uint32_t)i * 111;
        s->mag_ch[i].errors = i;
        s->mag_ch[i].last_ok_age_ms = 150 + i * 20;
    }
    s->mag_ok_channels = 4;
    s->mag_failing_channels = 0;
    s->mag_last_ok_age_ms = 180;
    s->mag_reads = 90012;
    s->mag_errors = 3;
}

int main(int argc, char **argv)
{
    static char doc[8192];
    diag_snapshot_t s;
    base(&s);

    const char *mode = argc > 1 ? argv[1] : "normal";
    if (strcmp(mode, "normal") == 0) {
        s.led_doc_ts = 1796800000;
        s.led_bays_known = 48;
        s.led_bays_empty = 46;
        s.led_bays_occupied = 2;
        s.gate_state = "open";
        s.gate_switch_pressed = 1;
        s.gate_hold_age_ms = 4500;
        s.gate_servo_us = 1900;
        s.rfid_state = "tag-present";
        s.rfid_tags = 1;
        s.rfid_tags = 1;
    } else if (strcmp(mode, "dark") == 0) {
        /* The case the section exists for: the fetch is fine and the strip is still black. */
        s.led_doc_ts = 1796800000;
        s.led_mode = "dark-unknown";
        s.led_bays_unknown = 48;
        /* The firmware derives this string in led_diag_state.c; the fixture must say the
         * same thing or the page is reviewed against text the board never produces. */
        s.led_blank_reason = "the document is fresh but nothing on it can be drawn: every "
                             "bay reports something other than EMPTY/OCCUPIED, and there is "
                             "no navigation target";
        s.led_bays_known = 48;
        s.led_bays_unknown = 48;
    } else if (strcmp(mode, "unreachable") == 0) {
        s.led_status = "stale";
        s.led_http_ok = 0;
        s.led_http_code = 0;
        /* Not reached: the poll failed at the first stage, so the later stages were never
         * asked. Reporting them as "ok" here would be the exact confusion this fixes. */
        s.led_json_ok = -1;
        s.led_spots_ok = -1;
        s.led_fresh_ok = -1;
        s.led_route_http_ok = -1;
        s.led_route_ok = -1;
        s.led_bays_known = 0;
        s.led_bays_empty = 0;
        s.led_bays_occupied = 0;
        s.led_bays_unknown = 0;
        s.led_bays_navigation = 0;
        s.led_last_attempt_ms = 400;
        s.led_last_http_ok_ms = 42000;
        s.led_last_json_ok_ms = 42000;
        s.led_last_spots_ok_ms = 42000;
        s.led_mode = "dark-stale";
        s.led_blank_reason = "the state document request could not connect";
        s.led_doc_ts = -1;
        s.rfid_state = "error";
        s.rfid_last_round = "timeout";
        s.rfid_current = "error";
        s.rfid_last_round_ok = 0;
        s.rfid_last_round_age_ms = 300;
        s.mag_state = "error";
        for (int i = 0; i < 4; i++) {
            s.mag_ch[i].state = "failing";
            s.mag_ch[i].ok = 0;
            s.mag_ch[i].last_ok_age_ms = -1;
        }
        s.mag_ok_channels = 0;
        s.mag_failing_channels = 4;
        s.mag_last_ok_age_ms = -1;
        s.mag_reads = 0;
        s.mag_errors = 120;
        s.beacon_count = 0;
        s.beacon_last_age_ms = -1;
        s.beacon_last_changed_age_ms = -1;
        s.beacon_last_from[0] = '\0';
        s.server_from_beacon = 0;
        strcpy(s.server_host, "192.168.3.102");
    } else {
        fprintf(stderr, "unknown mode %s\n", mode);
        return 2;
    }

    int n = diag_json(&s, doc, sizeof(doc));
    if (n <= 0 || n >= (int)sizeof(doc)) {
        fprintf(stderr, "document does not fit\n");
        return 1;
    }
    fwrite(doc, 1, (size_t)n, stdout);
    fputc('\n', stdout);
    return 0;
}
