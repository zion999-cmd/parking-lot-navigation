#pragma once
#include "esp_err.h"
#include "esp_http_server.h"

esp_err_t camera_diag_start(int vsync_pin);
esp_err_t camera_diag_register(httpd_handle_t server);

/*
 * Read-only edge snapshot for the on-screen diagnostics page. No network request,
 * no side effects: it copies the counters the ISR is already maintaining.
 */
void camera_diag_edges(uint32_t *rising, uint32_t *intervals, uint64_t *total_us);

/*
 * The same counters, with the extremes and an explicit "was this measured at all".
 *
 * The aggregate diagnostic needs min/max/average as three separate numbers. The first version
 * of /api/diag reported the average in a field called max_us, which is the kind of thing that
 * looks like data and is not: a reader can only conclude the wrong thing from it. Unknown
 * minimums are reported as null rather than 0 for the same reason.
 */
typedef struct {
    int measured;          /* 0 = the driver tap is not in this image: nothing below is a reading */
    uint32_t rising;
    uint32_t falling;
    uint32_t intervals;
    uint64_t total_us;
    uint32_t min_us;       /* 0 when no interval has been recorded yet */
    uint32_t max_us;
} camera_diag_vsync_t;

camera_diag_vsync_t camera_diag_vsync(void);
