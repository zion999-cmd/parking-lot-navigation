#pragma once

#include "esp_http_server.h"

/*
 * GET /api/diag - the board's read-only runtime diagnostics.
 *
 * Separate from diag.h only so that the JSON formatter stays compilable with a plain cc:
 * this header needs esp_http_server.h, and diag.h must not.
 *
 * Read-only, in the strict sense: the handler fills a snapshot from counters that other
 * modules already maintain. It does not call esp_camera_fb_get(), does not fetch the
 * state document, does not touch the servo or the strip. That matters because the one
 * thing a diagnostic must never do is disturb the system it is measuring - and the
 * camera has a single frame queue, so a "just one snapshot" consumer would cost every
 * other consumer frames.
 */
void diag_register(httpd_handle_t server);
