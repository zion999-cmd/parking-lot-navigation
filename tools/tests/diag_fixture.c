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
    s->firmware = "0.2.87";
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
    s->beacon_last_changed_age_ms = 55000;
    strcpy(s->beacon_last_from, "192.168.3.102");
    s->cam_fps = 27.8f;
    s->cam_frames_sent = 15230;
    s->cam_clients = 1;
    s->cam_vsync_measured = 1;
    s->cam_vsync_rising = 15230;
    s->cam_vsync_intervals = 15229;
    s->cam_vsync_min_us = 0;
    s->cam_vsync_max_us = 35900;
    s->led_status = "ok";
    strcpy(s->led_url, "http://192.168.3.102:8010/out/parking_state.json");
    s->led_fetch = "ok";
    s->led_http_code = 200;
    s->led_last_attempt_age_ms = 120;
    s->led_last_fetch_ok_age_ms = 120;
    s->led_last_parse_ok_age_ms = 120;
    s->led_mode = "business";
    s->led_blank_reason = "";
    s->led_transmit_ok = 1;
    s->gate_state = "closed";
    s->gate_switch_pressed = 0;
    s->gate_switch_debounced = 1;
    s->gate_servo_us = 1100;
    s->rfid_state = "no-tag";
    s->rfid_reads = 8123;
    s->mag_state = "ok";
    s->mag_channels = 4;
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
        s.led_doc_age_ms = 620;
        s.led_bays_known = 48;
        s.led_bays_empty = 46;
        s.led_bays_occupied = 2;
        s.gate_state = "open";
        s.gate_switch_pressed = 1;
        s.gate_hold_age_ms = 4500;
        s.gate_servo_us = 1900;
        s.rfid_state = "tag-present";
    } else if (strcmp(mode, "dark") == 0) {
        /* The case the section exists for: the fetch is fine and the strip is still black. */
        s.led_doc_ts = 1796800000;
        s.led_doc_age_ms = 400;
        s.led_mode = "dark-unknown";
        s.led_blank_reason = "the document is fresh but every bay reports something other "
                             "than EMPTY/OCCUPIED";
        s.led_bays_known = 48;
        s.led_bays_other = 48;
    } else if (strcmp(mode, "unreachable") == 0) {
        s.led_status = "stale";
        s.led_fetch = "http";
        s.led_http_code = 0;
        s.led_last_attempt_age_ms = 400;
        s.led_last_fetch_ok_age_ms = 42000;
        s.led_last_parse_ok_age_ms = 42000;
        s.led_mode = "dark-stale";
        s.led_blank_reason = "the state document could not be fetched";
        s.led_doc_ts = -1;
        s.led_doc_age_ms = -1;
        s.rfid_state = "no-data";
        s.mag_state = "error";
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
