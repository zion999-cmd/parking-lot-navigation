#pragma once

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * The board's runtime diagnostics, as data.
 *
 * Two files, on purpose:
 *
 *   diag.h / diag_json.c   a plain struct and a formatter. No ESP-IDF, no tasks, no
 *                          sockets - it compiles with cc on the host, so the JSON the
 *                          board emits can be tested without a board.
 *   diag.c                 fills the struct from the modules that own the state
 *                          (led, gate, discovery, camera_diag, stream) and registers
 *                          the URI.
 *
 * Why one endpoint rather than one per subsystem: a diagnosis is almost always a
 * question about the relationship between two things - is the camera producing frames
 * while the strip says it cannot read the document - and answering that from six
 * separate requests means six different moments. One response, one moment.
 *
 * Read-only. Nothing here fetches a document, takes a camera frame, moves the servo or
 * changes a threshold. Every field is a counter or a timestamp that some other module
 * was already keeping.
 *
 * Time: ages are computed on the board, from esp_timer_get_time(), which is monotonic
 * since boot. The PC's clock is not consulted and not assumed to agree with this one.
 */

/* Whether a value is something we looked at, something we worked out, or nothing. */
typedef enum {
    DIAG_KNOWN = 0,     /* read from the source this request, or a counter it maintains */
    DIAG_INFERRED = 1,  /* derived from another observation; say so, do not present as measured */
    DIAG_UNKNOWN = 2,   /* never observed, or the source is not running */
} diag_certainty_t;

typedef struct {
    /* -- identity ------------------------------------------------------- */
    /*
     * Identity is not the address. `device_id` is the Wi-Fi MAC, stable across reboots,
     * DHCP changes and OTA; it is what lets the PC tell "the same board came back" from
     * "a different board took that address". It is an identity, not an authentication -
     * see discovery.h.
     */
    const char *device_id;
    int discovery_proto;            /* 2 = replies to beacons */
    const char *firmware;
    const char *ip;
    const char *wifi_state;         /* "connected" / "disconnected" */
    int rssi_dbm;
    int wifi_configured;            /* 1 if credentials are stored */
    int64_t uptime_ms;

    /* -- server address, and where it came from ------------------------- */
    char server_host[64];           /* resolved host currently in effect, "" if none */
    char server_host_config[64];    /* the compiled-in one, for comparison */
    int server_from_beacon;         /* 1 = a beacon supplied it, 0 = configured */
    int64_t beacon_last_age_ms;     /* -1 = never heard */
    uint32_t beacon_count;
    int64_t beacon_last_changed_age_ms;   /* -1 = never changed */
    char beacon_last_from[64];
    unsigned beacon_replies;        /* unicast replies sent to the PC */
    int64_t beacon_last_reply_age_ms;
    unsigned beacon_replies_suppressed;

    /* -- camera --------------------------------------------------------- */
    uint32_t cam_frames_sent;
    int cam_clients;
    float cam_fps;
    /* Passive taps. Without the driver patch these are zero, and zero means "not
     * measured", not "no edges" - the formatter says so. */
    uint32_t cam_vsync_rising;
    uint32_t cam_vsync_falling;
    uint32_t cam_vsync_intervals;
    uint64_t cam_vsync_total_us;
    uint32_t cam_vsync_min_us;      /* 0 when no interval has been recorded yet */
    uint32_t cam_vsync_max_us;
    int cam_vsync_measured;         /* 0 = the tap is not compiled in; nothing below is a reading */

    /* -- LED ------------------------------------------------------------ */
    /*
     * The pipeline, stage by stage. -1 not reached, 0 failed, 1 succeeded.
     * Fetching, parsing, finding "spots", finding the document fresh and transmitting are
     * five different facts; reporting them as one status is what made a black strip with a
     * healthy fetch indistinguishable from a strip that could not reach the PC.
     */
    const char *led_status;         /* existing led_status(): ok/stale/no-data/disabled */
    char led_url[192];              /* the URL actually being polled */
    char led_route_url[192];        /* the second request, kept separate on purpose */
    int led_http_ok;
    int led_http_code;              /* 0 = no response at all */
    int led_json_ok;
    int led_spots_ok;
    int led_fresh_ok;
    int led_route_http_ok;
    int led_route_ok;
    int64_t led_last_attempt_ms;    /* monotonic ages on this device; -1 = never */
    int64_t led_last_http_ok_ms;
    int64_t led_last_json_ok_ms;
    int64_t led_last_spots_ok_ms;
    int64_t led_doc_ts_changed_ms;  /* since the document's timestamp last moved */
    int64_t led_doc_ts;             /* the raw number the document carried; -1 = none */
    const char *led_mode;           /* business / dark-unknown / dark-stale / disabled */
    const char *led_blank_reason;   /* "" when it is not dark */
    int led_bays_known, led_bays_empty, led_bays_occupied, led_bays_unknown, led_bays_navigation;
    int led_rmt_ok;                 /* -1 never transmitted, 0 last transmit failed, 1 ok */
    int led_rmt_failures;
    int led_in_flight;              /* a poll is in progress; the stages describe the last one */

    /* -- gate ----------------------------------------------------------- */
    const char *gate_state;         /* off/closed/opening/open/closing */
    int gate_switch_pressed;        /* debounced contact level, -1 = not run */
    int gate_switch_debounced;
    int64_t gate_hold_age_ms;       /* how long the switch has been held, -1 = not held */
    int gate_servo_us;              /* current commanded pulse width */
    int gate_ramping;
    int gate_arm_confirmed;         /* 0: the pulse is a command, not a position */

    /* -- readers -------------------------------------------------------- */
    /*
     * Current health first, history second. A cumulative error ratio cannot say whether the
     * reader is working now; the last round's outcome and its age can. "no tag" and "reader
     * broken" are different answers and both are sayable.
     */
    const char *rfid_state;         /* tag-present / no-tag / error / no-data / absent */
    const char *rfid_last_round;    /* ok / timeout / select / never */
    const char *rfid_current;       /* ok / stale / error / never */
    int rfid_last_round_ok;         /* -1 never, 0 failed, 1 ok */
    int64_t rfid_last_round_age_ms;
    int64_t rfid_stale_after_ms;    /* the threshold in use, so it can be stated */
    int rfid_tags;
    uint32_t rfid_polls;            /* history */
    uint32_t rfid_errors;

    const char *mag_state;          /* ok / degraded / stale / error / absent */
    int mag_channels;
    /*
     * Per channel, because it is the actual unit of "works": one dead sensor of four is a
     * different problem from four dead ones, and the aggregate hid it.
     */
    struct {
        int channel;
        const char *state;          /* ok / stale / failing / never */
        int ok;
        uint32_t reads;
        uint32_t errors;
        int64_t last_ok_age_ms;     /* -1 = never */
    } mag_ch[8];
    int mag_ok_channels;
    int mag_stale_channels;
    int mag_failing_channels;
    int64_t mag_last_ok_age_ms;     /* the freshest channel's last success, -1 = never */
    uint32_t mag_reads;             /* history */
    uint32_t mag_errors;
} diag_snapshot_t;

/**
 * Format the snapshot as one JSON object.
 *
 * Returns the number of bytes the document needs, like snprintf: a return value >= size
 * means it was truncated, and the caller must say so rather than sending half a document
 * that still parses.
 */
int diag_json(const diag_snapshot_t *snap, char *out, size_t size);

/* diag_register() lives in diag_http.h: it needs esp_http_server.h, and this header has to
 * stay compilable with a plain cc so the formatter can be tested on the host. */

#ifdef __cplusplus
}
#endif
