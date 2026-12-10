/*
 * GET /api/diag - everything the board can say about itself, in one read-only request.
 *
 * The rule this file exists to obey: a diagnostic must not disturb the system it is
 * measuring. So the handler
 *
 *   - does not call esp_camera_fb_get(). The camera has one frame queue and every consumer
 *     divides it, so a "just one frame" diagnostic would cost real viewers frames. The
 *     camera section reports counters the stream already keeps (frames sent, clients,
 *     fps) plus the vsync tap camera_diag.c maintains from an ISR.
 *   - does not fetch the state or route document. Those are the LED task's job on its own
 *     beat; asking again from here would double the HTTP load on the PC and could change
 *     what the strip shows by racing it.
 *   - does not touch the servo or the strip.
 *
 * Everything is a copy out of a counter that some other task was already updating, with a
 * mutex where the counter is a struct.
 */
#include "diag_http.h"
#include "diag.h"

#include <stdio.h>
#include <string.h>

#include <esp_app_desc.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <sdkconfig.h>

#include "camera_diag.h"
#include "discovery.h"
#include "gate.h"
#include "led.h"
#include "stream.h"

#include <string.h>
#include "wifi.h"

static const char *TAG = "diag";

#if __has_include("mag.h")
#include "mag.h"
#define HAVE_MAG 1
#endif

#if __has_include("rfid.h")
#include "rfid.h"
#define HAVE_RFID 1
#endif

/* One document, sized from the measured worst case with room to spare. The formatter
 * reports truncation, so an overflow is a logged 500 rather than half a document. */
#define DIAG_BODY_MAX 4096

static char s_body[DIAG_BODY_MAX];

/* The LED task owns its own copy of the resolved URL; diag only reads it, so this is where
 * the "which URL is actually in effect" answer comes from when discovery is live. */
static void fill_server(diag_snapshot_t *s)
{
    discovery_diag_t d;
    discovery_diag(&d);

    snprintf(s->server_host_config, sizeof(s->server_host_config), "%s",
             CONFIG_LED_STATE_URL);

    char host[64] = "";
    discovery_host(host, sizeof(host));
    if (d.live && host[0] != '\0') {
        snprintf(s->server_host, sizeof(s->server_host), "%s", host);
        s->server_from_beacon = 1;
    } else {
        /* No beacon in use: report the configured host, extracted from the configured URL
         * so the two fields cannot disagree. This is the "and here is what it would have
         * been" half of the answer - it is inferred, and the formatter says so. */
        const char *p = strstr(CONFIG_LED_STATE_URL, "://");
        p = p ? p + 3 : CONFIG_LED_STATE_URL;
        size_t n = strcspn(p, ":/");
        if (n >= sizeof(s->server_host)) {
            n = sizeof(s->server_host) - 1;
        }
        memcpy(s->server_host, p, n);
        s->server_host[n] = '\0';
        s->server_from_beacon = 0;
    }

    s->beacon_count = d.count;
    s->beacon_replies = d.replies_sent;
    s->beacon_last_reply_age_ms = d.last_reply_age_ms;
    s->beacon_replies_suppressed = d.replies_suppressed;
    s->beacon_last_age_ms = d.last_age_ms;
    s->beacon_last_changed_age_ms = d.last_changed_age_ms;
    snprintf(s->beacon_last_from, sizeof(s->beacon_last_from), "%s", d.last_from);
}

static void fill_snapshot(diag_snapshot_t *s)
{
    static char device_id[32];
    memset(s, 0, sizeof(*s));

    discovery_device_id(device_id, sizeof(device_id));
    s->device_id = device_id;
    s->discovery_proto = DISCOVERY_PROTO;
    s->firmware = esp_app_get_description()->version;
    s->ip = wifi_ip_string();
    s->wifi_state = wifi_is_connected() ? "connected" : "disconnected";
    s->wifi_configured = 1;
    s->rssi_dbm = wifi_rssi();
    s->uptime_ms = esp_timer_get_time() / 1000;

    fill_server(s);

    s->cam_fps = stream_fps();
    s->cam_frames_sent = stream_frames_sent();
    s->cam_clients = stream_client_count();

    /*
     * Straight from the tap, with nothing reinterpreted. The previous version put the
     * *average* interval into the max_us field, which reads like data and misleads: a reader
     * cannot tell a 36 ms maximum from a 36 ms mean. Average is now derived by the formatter
     * from total/intervals, and min/max are the values the ISR actually kept.
     */
    camera_diag_vsync_t vsync = camera_diag_vsync();
    s->cam_vsync_rising = vsync.rising;
    s->cam_vsync_falling = vsync.falling;
    s->cam_vsync_intervals = vsync.intervals;
    s->cam_vsync_total_us = vsync.total_us;
    s->cam_vsync_min_us = vsync.min_us;
    s->cam_vsync_max_us = vsync.max_us;
    s->cam_vsync_measured = vsync.measured;

    /*
     * The aggregate endpoint must not touch the detailed probe: /api/camera-diag performs
     * several SCCB register reads, which is fine for a one-off inspection and wrong for
     * something a page polls. camera_diag_vsync() only copies counters the ISR keeps.
     */


    led_diag_t l;
    led_diag(&l);
    s->led_status = l.status;
    s->led_http_ok = l.http_ok;
    s->led_http_code = l.http_code;
    s->led_json_ok = l.json_ok;
    s->led_spots_ok = l.spots_ok;
    s->led_fresh_ok = l.fresh_ok;
    s->led_route_http_ok = l.route_http_ok;
    s->led_route_ok = l.route_ok;
    s->led_last_attempt_ms = l.last_attempt_ms;
    s->led_last_http_ok_ms = l.last_http_ok_ms;
    s->led_last_json_ok_ms = l.last_json_ok_ms;
    s->led_last_spots_ok_ms = l.last_spots_ok_ms;
    s->led_doc_ts_changed_ms = l.document_ts_changed_ms;
    s->led_doc_ts = l.document_ts;
    s->led_mode = l.mode;
    s->led_blank_reason = l.blank_reason;
    s->led_bays_known = l.bays_known;
    s->led_bays_empty = l.bays_empty;
    s->led_bays_occupied = l.bays_occupied;
    s->led_bays_unknown = l.bays_unknown;
    s->led_bays_navigation = l.bays_navigation;
    s->led_rmt_ok = l.rmt_ok;
    s->led_rmt_failures = l.rmt_failures;
    s->led_in_flight = l.in_flight;
    snprintf(s->led_url, sizeof(s->led_url), "%s", l.url);
    snprintf(s->led_route_url, sizeof(s->led_route_url), "%s", l.route_url);

    gate_diag_t g;
    gate_diag(&g);
    s->gate_state = g.state;
    s->gate_switch_pressed = g.switch_level;
    s->gate_switch_debounced = g.switch_debounced;
    s->gate_hold_age_ms = g.hold_age_ms;
    s->gate_servo_us = g.servo_us;
    s->gate_ramping = g.ramping;

    /*
     * RFID and magnetometer: current health, then history.
     *
     * Both used to be judged from cumulative ratios, which cannot answer "is it working now":
     * a reader that timed out five thousand times since boot and has answered every round for
     * the last ten seconds is healthy. The per-round outcome and the per-channel ages are the
     * current facts; the counters ride along labelled as history.
     */
#ifdef HAVE_MAG
    {
        mag_channel_diag_t channels[8];
        int n = mag_diag_channels(channels, 8);
        int ok_count = 0, stale_count = 0, failing = 0;
        int64_t freshest = -1;
        uint32_t reads = 0, errors = 0;
        for (int i = 0; i < n && i < 8; i++) {
            s->mag_ch[i].channel = channels[i].channel;
            s->mag_ch[i].state = channels[i].state;
            s->mag_ch[i].ok = channels[i].ok;
            s->mag_ch[i].reads = channels[i].reads;
            s->mag_ch[i].errors = channels[i].errors;
            s->mag_ch[i].last_ok_age_ms = channels[i].last_ok_age_ms;

            reads += channels[i].reads;
            errors += channels[i].errors;
            if (strcmp(channels[i].state, "ok") == 0) {
                ok_count++;
            } else if (strcmp(channels[i].state, "stale") == 0) {
                stale_count++;
            } else {
                failing++;
            }
            if (channels[i].last_ok_age_ms >= 0 &&
                (freshest < 0 || channels[i].last_ok_age_ms < freshest)) {
                freshest = channels[i].last_ok_age_ms;
            }
        }
        s->mag_channels = n;
        s->mag_ok_channels = ok_count;
        s->mag_stale_channels = stale_count;
        s->mag_failing_channels = failing;
        s->mag_last_ok_age_ms = freshest;
        s->mag_reads = reads;
        s->mag_errors = errors;
        /*
         * The first version counted only ok and failing, so a channel that had stopped
         * (state "stale") fell through both and a strip of dead-but-recently-alive sensors
         * reported "ok". Every channel now has to be ok for the module to be ok, and a
         * module of only stale channels says so.
         */
        if (n == 0) {
            s->mag_state = "absent";
        } else if (ok_count == n) {
            s->mag_state = "ok";
        } else if (ok_count == 0 && stale_count == n) {
            s->mag_state = "stale";
        } else if (ok_count == 0) {
            s->mag_state = "error";
        } else {
            s->mag_state = "degraded";
        }
    }
#else
    s->mag_state = "absent";
    s->mag_last_ok_age_ms = -1;
#endif

#ifdef HAVE_RFID
    {
        rfid_health_t h;
        rfid_health(&h);
        s->rfid_polls = h.polls;
        s->rfid_errors = h.errors;
        s->rfid_last_round = h.last_round;
        s->rfid_current = h.current;
        s->rfid_last_round_ok = h.last_round_ok;
        s->rfid_last_round_age_ms = h.last_round_age_ms;
        s->rfid_stale_after_ms = h.stale_after_ms;
        s->rfid_tags = h.tags;
        /*
         * Five answers. "No tag" and "the reader stopped" look identical from a tag count,
         * and "the reader stopped" must not be reported as "the field is empty" - that is
         * the same mistake as calling an unexamined bay EMPTY.
         */
        if (strcmp(h.current, "never") == 0) {
            s->rfid_state = "no-data";
        } else if (strcmp(h.current, "stale") == 0) {
            s->rfid_state = "stale";
        } else if (strcmp(h.current, "error") == 0) {
            s->rfid_state = "error";
        } else if (h.tags > 0) {
            s->rfid_state = "tag-present";
        } else {
            s->rfid_state = "no-tag";
        }
    }
#else
    s->rfid_state = "absent";
#endif
}

static esp_err_t diag_handler(httpd_req_t *req)
{
    diag_snapshot_t snap;
    fill_snapshot(&snap);

    int needed = diag_json(&snap, s_body, sizeof(s_body));
    if (needed < 0 || needed >= (int)sizeof(s_body)) {
        /* Say so rather than send a document that parses but lies by omission. */
        ESP_LOGE(TAG, "diagnostic document needs %d bytes, buffer is %d", needed,
                 (int)sizeof(s_body));
        const char *msg = "{\"error\":\"diagnostic document exceeds the buffer\",\"schema\":\"p0015.diag/1\"}";
        httpd_resp_set_status(req, "500 Internal Server Error");
        httpd_resp_set_type(req, "application/json");
        return httpd_resp_sendstr(req, msg);
    }

    httpd_resp_set_type(req, "application/json");
    /* No caching anywhere: a cached diagnosis is the one kind of stale that is worse than
     * no diagnosis, because it looks like a fresh one. */
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, s_body, needed);
}

void diag_register(httpd_handle_t server)
{
    static const httpd_uri_t uri = {
        .uri = "/api/diag",
        .method = HTTP_GET,
        .handler = diag_handler,
        .user_ctx = NULL,
    };
    esp_err_t err = httpd_register_uri_handler(server, &uri);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "could not register /api/diag: %s", esp_err_to_name(err));
        return;
    }
    ESP_LOGI(TAG, "GET /api/diag ready (read-only: no camera frame, no fetch, no servo)");
}
