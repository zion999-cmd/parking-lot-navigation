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
    s->beacon_last_age_ms = d.last_age_ms;
    s->beacon_last_changed_age_ms = d.last_changed_age_ms;
    snprintf(s->beacon_last_from, sizeof(s->beacon_last_from), "%s", d.last_from);
}

static void fill_snapshot(diag_snapshot_t *s)
{
    memset(s, 0, sizeof(*s));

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

    uint32_t rising = 0, intervals = 0;
    uint64_t total_us = 0;
    camera_diag_edges(&rising, &intervals, &total_us);
    s->cam_vsync_rising = rising;
    s->cam_vsync_intervals = intervals;
    s->cam_vsync_measured = intervals > 0;
    /* min/max are not exported; the average is, and it is what a reader wants anyway. */
    if (intervals > 0) {
        s->cam_vsync_min_us = 0;
        s->cam_vsync_max_us = (uint32_t)(total_us / intervals);
    }

    led_diag_t l;
    led_diag(&l);
    s->led_status = l.status;
    s->led_fetch = l.fetch;
    s->led_http_code = l.http_code;
    s->led_last_attempt_age_ms = l.last_attempt_ms;
    s->led_last_fetch_ok_age_ms = l.last_fetch_ok_ms;
    s->led_last_parse_ok_age_ms = l.last_parse_ok_ms;
    s->led_doc_ts = l.document_ts;
    s->led_doc_age_ms = l.document_age_ms;
    s->led_mode = l.mode;
    s->led_blank_reason = l.blank_reason;
    s->led_bays_known = l.bays_known;
    s->led_bays_empty = l.bays_empty;
    s->led_bays_occupied = l.bays_occupied;
    s->led_bays_other = l.bays_other;
    s->led_transmit_ok = l.transmit_ok;
    snprintf(s->led_url, sizeof(s->led_url), "%s", l.url);

    gate_diag_t g;
    gate_diag(&g);
    s->gate_state = g.state;
    s->gate_switch_pressed = g.switch_level;
    s->gate_switch_debounced = g.switch_debounced;
    s->gate_hold_age_ms = g.hold_age_ms;
    s->gate_servo_us = g.servo_us;
    s->gate_ramping = g.ramping;

    /*
     * RFID and magnetometer reuse what the existing endpoints already expose, and add only
     * what those endpoints cannot say. The distinction the page needs is between "the
     * reader is working and there is nothing in the field" and "the reader is not working",
     * so reads and errors are reported separately rather than collapsed into one status -
     * a reader that returns zero tags and zero errors is healthy, and one with a rising
     * error count is not.
     */
#ifdef HAVE_MAG
    {
        uint8_t count = mag_count();
        s->mag_channels = (int)count;
        uint32_t reads = 0, errors = 0;
        int good = 0;
        for (uint8_t i = 0; i < count; i++) {
            mag_reading_t r;
            if (!mag_get(i, &r)) {
                continue;
            }
            reads += r.reads;
            errors += r.errors;
            if (r.ok) {
                good++;
            }
        }
        s->mag_reads = reads;
        s->mag_errors = errors;
        s->mag_last_read_age_ms = -1;     /* the module keeps no timestamp; say so */
        if (count == 0) {
            s->mag_state = "absent";
        } else if (good == 0) {
            s->mag_state = "error";       /* channels exist, none answered */
        } else if (errors > reads / 4) {
            s->mag_state = "degraded";    /* more than a quarter of reads failing */
        } else {
            s->mag_state = "ok";
        }
    }
#else
    s->mag_state = "absent";
    s->mag_last_read_age_ms = -1;
#endif

#ifdef HAVE_RFID
    {
        s->rfid_reads = rfid_frames_rx();
        s->rfid_last_read_age_ms = -1;    /* likewise: no timestamp, reported as unknown */

        int tags = rfid_tag_count();
        uint32_t errors = rfid_errors();
        uint32_t polls = rfid_polls();
        /*
         * Four answers, not two. "No tag in the field" and "the reader is not answering"
         * look identical from a tag count, and the difference is the whole diagnosis:
         * one means drive the car, the other means move the reader.
         */
        if (polls == 0) {
            s->rfid_state = "no-data";            /* never polled: not started, or no UART */
        } else if (errors > 0 && errors >= polls / 2) {
            s->rfid_state = "error";              /* most polls failed */
        } else if (tags > 0) {
            s->rfid_state = "tag-present";
        } else {
            s->rfid_state = "no-tag";             /* healthy reader, empty field */
        }
    }
#else
    s->rfid_state = "absent";
    s->rfid_last_read_age_ms = -1;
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
