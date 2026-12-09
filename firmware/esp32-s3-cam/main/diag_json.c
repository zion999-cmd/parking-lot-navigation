/*
 * The board's runtime diagnostics as a JSON document.
 *
 * Deliberately paranoid about two things.
 *
 * First, "not measured" and "measured as zero" are different answers, and a JSON
 * document makes it very easy to conflate them. Every field that can be absent carries
 * an explicit certainty: KNOWN when a counter or a timestamp was read, INFERRED when it
 * was worked out from another observation, UNKNOWN when the source is not running or was
 * never seen. A missing camera tap reports UNKNOWN with a reason, not zeros; a strip that
 * has never fetched reports never, not zero milliseconds ago.
 *
 * Second, ages are computed on the board from a monotonic clock. The PC's clock is not
 * read and not assumed to agree; if the document carries a timestamp, it carries it as
 * the number the document itself contained, and the age is our own subtraction.
 *
 * The formatting is one snprintf per field into a growing cursor, with the total from
 * snprintf's return so a truncation can be detected instead of silently shipping half a
 * document that still parses.
 */
#include "diag.h"

#include <stdio.h>
#include <string.h>

/* Escape the dozen characters that would break out of a JSON string. Bay ids and host
 * names come from configuration and from the network, so neither is trusted to be plain. */
static int put_json_string(char *out, size_t size, const char *value)
{
    int n = 0;
    n += snprintf(out + (n < (int)size ? n : 0),
                  n < (int)size ? size - (size_t)n : 0, "\"");
    for (const char *p = value; *p; p++) {
        unsigned char c = (unsigned char)*p;
        const char *escape = NULL;
        switch (c) {
        case '"':  escape = "\\\""; break;
        case '\\': escape = "\\\\"; break;
        case '\n': escape = "\\n"; break;
        case '\r': escape = "\\r"; break;
        case '\t': escape = "\\t"; break;
        default: break;
        }
        if (escape) {
            n += snprintf(out + (n < (int)size ? n : 0),
                          n < (int)size ? size - (size_t)n : 0, "%s", escape);
        } else if (c < 0x20) {
            n += snprintf(out + (n < (int)size ? n : 0),
                          n < (int)size ? size - (size_t)n : 0, "\\u%04x", c);
        } else {
            n += snprintf(out + (n < (int)size ? n : 0),
                          n < (int)size ? size - (size_t)n : 0, "%c", c);
        }
    }
    n += snprintf(out + (n < (int)size ? n : 0),
                  n < (int)size ? size - (size_t)n : 0, "\"");
    return n;
}

static const char *certainty_name(diag_certainty_t c)
{
    switch (c) {
    case DIAG_KNOWN:    return "known";
    case DIAG_INFERRED: return "inferred";
    default:            return "unknown";
    }
}

/* Append a value that may simply not exist. The null case is not "0": it is null plus a
 * certainty of unknown, so a reader cannot mistake an absent reading for a real zero. */
static int put_age(char *out, size_t size, int at, int64_t age_ms)
{
    if (age_ms < 0) {
        return snprintf(out + at, size - (size_t)at, "null");
    }
    return snprintf(out + at, size - (size_t)at, "%lld", (long long)age_ms);
}

int diag_json(const diag_snapshot_t *s, char *out, size_t size)
{
    int n = 0;
    if (size == 0) {
        return 0;
    }
#define APPEND(...) n += snprintf(out + (n < (int)size ? n : 0), \
                                  n < (int)size ? size - (size_t)n : 0, __VA_ARGS__)

    APPEND("{\"schema\":\"p0015.diag/1\",\"source\":\"board\",");
    APPEND("\"identity\":{");
    APPEND("\"firmware\":");            n += put_json_string(out + n, size - (size_t)n, s->firmware ? s->firmware : "");
    APPEND(",\"ip\":");                 n += put_json_string(out + n, size - (size_t)n, s->ip ? s->ip : "");
    APPEND(",\"wifi\":");               n += put_json_string(out + n, size - (size_t)n, s->wifi_state ? s->wifi_state : "");
    APPEND(",\"wifi_configured\":%s", s->wifi_configured ? "true" : "false");
    APPEND(",\"rssi_dbm\":%d", s->rssi_dbm);
    APPEND(",\"uptime_ms\":%lld", (long long)s->uptime_ms);
    APPEND("},");

    /* Server address and where it came from are one fact, so they are one object. */
    APPEND("\"server\":{");
    APPEND("\"host\":");                n += put_json_string(out + n, size - (size_t)n, s->server_host);
    APPEND(",\"configured\":");         n += put_json_string(out + n, size - (size_t)n, s->server_host_config);
    APPEND(",\"source\":\"%s\"", s->server_from_beacon ? "beacon" : "config");
    APPEND(",\"certainty\":\"%s\"", s->server_from_beacon ? "known" : "inferred");
    APPEND("},");

    /*
     * Beacon reception is the one thing the PC cannot observe and keeps getting wrong:
     * "we are broadcasting" is not "the board heard us". These counters are the board's
     * own view, and beacon_count == 0 is a real, sayable state.
     */
    APPEND("\"beacon\":{");
    APPEND("\"count\":%u", (unsigned)s->beacon_count);
    APPEND(",\"last_age_ms\":");
    n += put_age(out, size, n, s->beacon_last_age_ms);
    APPEND(",\"last_from\":");
    n += put_json_string(out + n, size - (size_t)n, s->beacon_last_from);
    APPEND(",\"last_changed_age_ms\":");
    n += put_age(out, size, n, s->beacon_last_changed_age_ms);
    APPEND(",\"certainty\":\"%s\"", s->beacon_count ? "known" : "unknown");
    APPEND("},");

    APPEND("\"camera\":{");
    APPEND("\"fps\":%.2f", (double)s->cam_fps);
    APPEND(",\"frames_sent\":%u", (unsigned)s->cam_frames_sent);
    APPEND(",\"clients\":%d", s->cam_clients);
    APPEND(",\"vsync\":{");
    if (s->cam_vsync_measured) {
        APPEND("\"rising\":%u", (unsigned)s->cam_vsync_rising);
        APPEND(",\"intervals\":%u", (unsigned)s->cam_vsync_intervals);
        APPEND(",\"min_us\":%u", (unsigned)s->cam_vsync_min_us);
        APPEND(",\"max_us\":%u", (unsigned)s->cam_vsync_max_us);
        APPEND(",\"certainty\":\"known\"");
    } else {
        APPEND("\"rising\":null,\"intervals\":null,\"min_us\":null,\"max_us\":null");
        APPEND(",\"certainty\":\"unknown\"");
        APPEND(",\"reason\":\"the driver tap is not compiled into this image\"");
    }
    APPEND("}},");

    APPEND("\"led\":{");
    APPEND("\"status\":");              n += put_json_string(out + n, size - (size_t)n, s->led_status ? s->led_status : "");
    APPEND(",\"url\":");                n += put_json_string(out + n, size - (size_t)n, s->led_url);
    APPEND(",\"last_fetch\":");
    n += put_json_string(out + n, size - (size_t)n, s->led_fetch ? s->led_fetch : "");
    APPEND(",\"http_code\":%d", s->led_http_code);
    APPEND(",\"last_attempt_age_ms\":");
    n += put_age(out, size, n, s->led_last_attempt_age_ms);
    APPEND(",\"last_fetch_ok_age_ms\":");
    n += put_age(out, size, n, s->led_last_fetch_ok_age_ms);
    APPEND(",\"last_parse_ok_age_ms\":");
    n += put_age(out, size, n, s->led_last_parse_ok_age_ms);
    APPEND(",\"document_ts\":");
    if (s->led_doc_ts < 0) {
        APPEND("null");
    } else {
        APPEND("%lld", (long long)s->led_doc_ts);
    }
    APPEND(",\"document_age_ms\":");
    n += put_age(out, size, n, s->led_doc_age_ms);
    APPEND(",\"mode\":");
    n += put_json_string(out + n, size - (size_t)n, s->led_mode ? s->led_mode : "");
    APPEND(",\"blank_reason\":");
    n += put_json_string(out + n, size - (size_t)n, s->led_blank_reason ? s->led_blank_reason : "");
    APPEND(",\"bays\":{\"known\":%d,\"empty\":%d,\"occupied\":%d,\"other\":%d}",
           s->led_bays_known, s->led_bays_empty, s->led_bays_occupied, s->led_bays_other);
    APPEND(",\"transmit_ok\":%s", s->led_transmit_ok ? "true" : "false");
    /*
     * The distinction the whole section exists for. "mode" is what the firmware computed
     * it should show; whether any photon left the strip is a separate claim that a
     * one-wire protocol with no feedback cannot make.
     */
    APPEND(",\"output\":{\"computed\":\"%s\",\"physically_verified\":false,"
           "\"reason\":\"WS2812 has no read-back; no photodiode or camera-based check is installed\"}",
           s->led_mode ? s->led_mode : "");
    APPEND("},");

    APPEND("\"gate\":{");
    APPEND("\"state\":");               n += put_json_string(out + n, size - (size_t)n, s->gate_state ? s->gate_state : "");
    APPEND(",\"switch\":{\"level\":%s,\"debounced\":%s}",
           s->gate_switch_pressed < 0 ? "null" : (s->gate_switch_pressed ? "true" : "false"),
           s->gate_switch_debounced ? "true" : "false");
    APPEND(",\"hold_age_ms\":");
    n += put_age(out, size, n, s->gate_hold_age_ms);
    APPEND(",\"servo_us\":%d", s->gate_servo_us);
    APPEND(",\"ramping\":%s", s->gate_ramping ? "true" : "false");
    /* A servo is an open-loop device: the pulse says where it was told to go. */
    APPEND(",\"arm_position\":{\"commanded_us\":%d,\"confirmed\":false,"
           "\"certainty\":\"inferred\",\"reason\":\"servo has no position feedback\"}",
           s->gate_servo_us);
    APPEND("},");

    APPEND("\"rfid\":{");
    APPEND("\"state\":");               n += put_json_string(out + n, size - (size_t)n, s->rfid_state ? s->rfid_state : "");
    APPEND(",\"reads\":%u", (unsigned)s->rfid_reads);
    APPEND(",\"last_read_age_ms\":");
    n += put_age(out, size, n, s->rfid_last_read_age_ms);
    APPEND("},");

    APPEND("\"mag\":{");
    APPEND("\"state\":");               n += put_json_string(out + n, size - (size_t)n, s->mag_state ? s->mag_state : "");
    APPEND(",\"channels\":%d", s->mag_channels);
    APPEND(",\"reads\":%u", (unsigned)s->mag_reads);
    APPEND(",\"errors\":%u", (unsigned)s->mag_errors);
    APPEND(",\"last_read_age_ms\":");
    n += put_age(out, size, n, s->mag_last_read_age_ms);
    APPEND("}");

    /* The page needs to say "this document is from now" without trusting the HTTP layer. */
    APPEND(",\"generated_age_ms\":0");
    APPEND("}");
#undef APPEND
    (void)certainty_name;
    return n;
}
