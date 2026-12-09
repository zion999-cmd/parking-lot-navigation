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

    /* -- camera --------------------------------------------------------- */
    uint32_t cam_frames_sent;
    int cam_clients;
    float cam_fps;
    /* Passive taps. Without the driver patch these are zero, and zero means "not
     * measured", not "no edges" - the formatter says so. */
    uint32_t cam_vsync_rising;
    uint32_t cam_vsync_intervals;
    uint32_t cam_vsync_min_us;
    uint32_t cam_vsync_max_us;
    int cam_vsync_measured;         /* 0 = the tap is not compiled in */

    /* -- LED ------------------------------------------------------------ */
    const char *led_status;         /* existing led_status(): ok/stale/no-data/disabled */
    char led_url[192];              /* the URL actually being polled */
    const char *led_fetch;          /* ok / http / json / spots / stale / no-data */
    int led_http_code;              /* 0 = not a transport failure */
    int64_t led_last_attempt_age_ms;
    int64_t led_last_fetch_ok_age_ms;    /* -1 = never */
    int64_t led_last_parse_ok_age_ms;    /* -1 = never */
    int64_t led_doc_ts;                  /* the document's own timestamp, -1 = none */
    int64_t led_doc_age_ms;              /* now - doc_ts, -1 if unknown */
    const char *led_mode;           /* business / dark-unknown / dark-stale / disabled */
    const char *led_blank_reason;   /* "" when it is not dark */
    int led_bays_known;             /* bays the document named */
    int led_bays_empty;
    int led_bays_occupied;
    int led_bays_other;             /* UNKNOWN or missing: drawn dark */
    int led_transmit_ok;            /* last RMT transmit succeeded */

    /* -- gate ----------------------------------------------------------- */
    const char *gate_state;         /* off/closed/opening/open/closing */
    int gate_switch_pressed;        /* debounced contact level, -1 = not run */
    int gate_switch_debounced;
    int64_t gate_hold_age_ms;       /* how long the switch has been held, -1 = not held */
    int gate_servo_us;              /* current commanded pulse width */
    int gate_ramping;
    int gate_arm_confirmed;         /* 0: the pulse is a command, not a position */

    /* -- readers -------------------------------------------------------- */
    const char *rfid_state;         /* ok / absent / error / stale */
    uint32_t rfid_reads;
    int64_t rfid_last_read_age_ms;
    const char *mag_state;
    uint32_t mag_reads;
    uint32_t mag_errors;
    int64_t mag_last_read_age_ms;
    int mag_channels;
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
