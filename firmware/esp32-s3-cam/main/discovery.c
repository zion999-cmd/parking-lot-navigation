#include "discovery.h"

#include <errno.h>
#include <string.h>

#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <esp_log.h>
#include <esp_mac.h>
#include <esp_timer.h>
#include <lwip/inet.h>
#include <lwip/sockets.h>
#include <sdkconfig.h>

#include "ota.h"
#include "urlhost.h"
#include "wifi.h"

/*
 * Server discovery - implementation. Read discovery.h for why this exists and
 * what it deliberately does not do.
 *
 * The packet's *source address* is the answer; its contents are only a check that
 * this is our packet at all. A field inside the packet claiming to be the host
 * would be a second source of truth for the same fact, and the one that arrived
 * on the wire is the one that demonstrably works - a host that can reach this
 * device is exactly what the device needs.
 */

static const char *TAG = "discovery";

/* Any packet that starts with this is ours. Trailing content is ignored, so the
 * beacon can carry readable details for a human without this having to parse them. */
static const char MAGIC[] = "PARKINGLOT/1";

/* A beacon is sent every couple of seconds. Treating one older than this as gone
 * means a PC that walks away stops being used, and the configured address comes
 * back - rather than the device spending the rest of the day talking to a machine
 * that is no longer there. */
#define DISCOVERY_STALE_MS 15000

static char s_host[64];
static int64_t s_seen_us;                 /* 0 = never heard a beacon */

/*
 * Reception, counted here because nowhere else can.
 *
 * tools/beacon.py reports "N beacons sent" and has no way to know whether any of them
 * arrived; on a network that filters broadcast - a phone hotspot, a guest VLAN - the two
 * numbers differ by everything and the PC side looks healthy while the board hears
 * nothing. These counters are the board's own, and a zero is a real, sayable answer.
 */
static uint32_t s_beacon_count;
/* Replies: rate limited so a burst of beacons cannot turn the board into a reflector. */
static uint32_t s_reply_count, s_reply_suppressed;
static int64_t s_last_reply_us;
static int64_t s_host_changed_us;         /* 0 = the host has never changed */
static char s_last_from[64];              /* source address of the most recent packet */
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;

static volatile bool s_logged_fallback;

void discovery_url(const char *template_url, char *out, size_t size)
{
    char host[64];

    if (out == NULL || size == 0) {
        return;
    }

    discovery_host(host, sizeof(host));

    if (host[0] != '\0' && template_url != NULL) {
        snprintf(out, size, "%s", template_url);
        if (urlhost_rewrite(out, size, host)) {
            return;
        }
        /* urlhost refused (a template it cannot parse safely): fall through and
         * use the template as written rather than something half rewritten. */
    }

    snprintf(out, size, "%s", template_url ? template_url : "");
}

void discovery_host(char *out, size_t size)
{
    int64_t now = esp_timer_get_time();
    bool live;

    if (out == NULL || size == 0) {
        return;
    }

    /* The writer is another task, so the copy happens under the lock. Time is read
     * before taking it: a spinlock should not be held across a call that is not
     * part of the read-modify-write. */
    portENTER_CRITICAL(&s_lock);
    live = s_seen_us != 0 && (now - s_seen_us) / 1000 <= DISCOVERY_STALE_MS;
    snprintf(out, size, "%s", live ? s_host : "");
    portEXIT_CRITICAL(&s_lock);
}

static void note_beacon(const char *from_ip, const char *payload, int len)
{
    bool changed;

    portENTER_CRITICAL(&s_lock);
    changed = strcmp(s_host, from_ip) != 0;
    snprintf(s_host, sizeof(s_host), "%s", from_ip);
    snprintf(s_last_from, sizeof(s_last_from), "%s", from_ip);
    s_seen_us = esp_timer_get_time();
    s_beacon_count++;
    if (changed) {
        s_host_changed_us = s_seen_us;
    }
    portEXIT_CRITICAL(&s_lock);

    if (changed) {
        /* Logged because a device that silently switched servers would be very
         * hard to explain from the other end: the strip would follow a PC that
         * nobody configured. */
        ESP_LOGI(TAG, "server is %s (beacon: %.*s)", from_ip, len, payload);
    }
    s_logged_fallback = false;
}

/*
 * The reply. One packet in, at most one out.
 *
 * Why reply at all: without it the PC can only learn the board's address by scanning the
 * subnet or trusting a cache, and the audit found three consumers doing exactly that, one of
 * them forever. With it, the PC learns the address the same way the board learns the PC's -
 * from a packet that arrived - and it learns *which* device sent it.
 *
 * Loop prevention, in order: a packet carrying " REPLY" is never treated as a request, so a
 * reply can never trigger a reply; the reply goes to the packet's source address and port, so
 * it cannot land in the broadcast domain and be picked up by another device; and the rate
 * limit bounds the work even if someone floods us.
 */
#define REPLY_MIN_INTERVAL_US (1000 * 1000)   /* at most one reply per second */
#define REPLY_MAX_BYTES 320

void discovery_device_id(char *out, size_t size)
{
    if (out == NULL || size == 0) {
        return;
    }
    uint8_t mac[6] = {0};
    if (esp_read_mac(mac, ESP_MAC_WIFI_STA) != ESP_OK) {
        snprintf(out, size, "esp32-unknown");
        return;
    }
    snprintf(out, size, "esp32-%02x%02x%02x%02x%02x%02x",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

/* Pull the request id out of a request payload, if it carries one. Bounded and strict: the
 * value is echoed back verbatim, so it must not be able to grow the reply or contain a quote. */
static void copy_request_id(const char *payload, char *out, size_t size)
{
    const char *key = strstr(payload, "\"req\"");
    out[0] = '\0';
    if (key == NULL || size < 2) {
        return;
    }
    const char *colon = strchr(key, ':');
    if (colon == NULL) {
        return;
    }
    const char *p = colon + 1;
    while (*p == ' ') {
        p++;
    }
    if (*p != '"') {
        return;
    }
    p++;
    size_t n = 0;
    while (*p != '\0' && *p != '"' && n < size - 1) {
        char c = *p;
        /* Only characters a request id is made of; anything else is a malformed request and
         * is dropped rather than echoed. */
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              c == '-' || c == '_' || c == '.')) {
            out[0] = '\0';
            return;
        }
        out[n++] = c;
        p++;
    }
    if (*p != '"') {
        out[0] = '\0';
        return;
    }
    out[n] = '\0';
}

static void send_reply(int sock, const struct sockaddr_in *to, const char *request_id)
{
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    bool allowed = (s_last_reply_us == 0) || (now - s_last_reply_us >= REPLY_MIN_INTERVAL_US);
    if (allowed) {
        s_last_reply_us = now;
        s_reply_count++;
    } else {
        s_reply_suppressed++;
    }
    portEXIT_CRITICAL(&s_lock);

    if (!allowed) {
        return;
    }

    char id[32];
    char ip[INET_ADDRSTRLEN] = "";
    discovery_device_id(id, sizeof(id));
    snprintf(ip, sizeof(ip), "%s", wifi_ip_string());

    char body[REPLY_MAX_BYTES];
    int n = snprintf(body, sizeof(body),
                     "%s" DISCOVERY_REPLY_TAG
                     " {\"device_id\":\"%s\",\"proto\":%d,\"type\":\"camera\","
                     "\"firmware\":\"%s\",\"ip\":\"%s\",\"req\":\"%s\"}",
                     MAGIC, id, DISCOVERY_PROTO, ota_running_version(), ip,
                     request_id ? request_id : "");
    if (n <= 0 || n >= (int)sizeof(body)) {
        return;                               /* never send half a reply */
    }
    sendto(sock, body, (size_t)n, 0, (const struct sockaddr *)to, sizeof(*to));
}

static void discovery_task(void *arg)
{
    (void)arg;

    for (;;) {
        int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (sock < 0) {
            ESP_LOGW(TAG, "no socket for discovery (%d), retrying", errno);
            vTaskDelay(pdMS_TO_TICKS(5000));
            continue;
        }

        struct sockaddr_in addr = {
            .sin_family = AF_INET,
            .sin_addr.s_addr = htonl(INADDR_ANY),
            .sin_port = htons(CONFIG_DISCOVERY_PORT),
        };
        if (bind(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
            ESP_LOGW(TAG, "could not bind UDP %d (%d), retrying", CONFIG_DISCOVERY_PORT, errno);
            close(sock);
            vTaskDelay(pdMS_TO_TICKS(5000));
            continue;
        }

        /* A read timeout so the task can notice when the beacon stops, and say so
         * once, rather than sitting silently on a stale host forever. */
        struct timeval tv = { .tv_sec = 2, .tv_usec = 0 };
        setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

        ESP_LOGI(TAG, "listening for a beacon on UDP %d", CONFIG_DISCOVERY_PORT);

        for (;;) {
            char buf[256];
            struct sockaddr_in from;
            socklen_t from_len = sizeof(from);

            int n = recvfrom(sock, buf, sizeof(buf) - 1, 0, (struct sockaddr *)&from, &from_len);
            if (n < 0) {
                /* Timeout: no beacon for a while. Say it once, and keep the socket
                 * open - the PC may simply be restarting. */
                char current[64];
                discovery_host(current, sizeof(current));
                if (current[0] == '\0' && !s_logged_fallback) {
                    s_logged_fallback = true;
                    ESP_LOGW(TAG, "no beacon heard; using the configured addresses");
                }
                continue;
            }
            buf[n] = '\0';

            if (n < (int)sizeof(MAGIC) - 1 || strncmp(buf, MAGIC, sizeof(MAGIC) - 1) != 0) {
                continue;                  /* someone else's broadcast */
            }
            /* A reply is not a request. Without this, two of these devices on one network
             * would answer each other's answers. */
            if (strstr(buf, DISCOVERY_REPLY_TAG) != NULL) {
                continue;
            }

            char ip[INET_ADDRSTRLEN] = "";
            inet_ntoa_r(from.sin_addr, ip, sizeof(ip));
            note_beacon(ip, buf, n);
            /* Echo the request id. The PC uses it to tell a reply to *its* request from a
             * packet that merely looks like one - correlation, not authentication. */
            char request_id[40];
            copy_request_id(buf + sizeof(MAGIC) - 1, request_id, sizeof(request_id));
            send_reply(sock, &from, request_id);
        }
    }
}

bool discovery_start(void)
{
    if (xTaskCreate(discovery_task, "discovery", 3584, NULL, 3, NULL) != pdPASS) {
        ESP_LOGE(TAG, "could not start the discovery task; addresses stay as configured");
        return false;
    }
    return true;
}

void discovery_diag(discovery_diag_t *out)
{
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    out->last_age_ms = -1;
    out->last_changed_age_ms = -1;

    portENTER_CRITICAL(&s_lock);
    unsigned count = s_beacon_count;
    int64_t seen = s_seen_us;
    int64_t changed = s_host_changed_us;
    snprintf(out->last_from, sizeof(out->last_from), "%s", s_last_from);
    portEXIT_CRITICAL(&s_lock);

    int64_t now = esp_timer_get_time();
    out->count = count;
    portENTER_CRITICAL(&s_lock);
    unsigned replies = s_reply_count;
    unsigned suppressed = s_reply_suppressed;
    int64_t replied = s_last_reply_us;
    portEXIT_CRITICAL(&s_lock);
    out->replies_sent = replies;
    out->replies_suppressed = suppressed;
    out->last_reply_age_ms = (replied > 0) ? (now - replied) / 1000 : -1;
    if (seen > 0) {
        out->last_age_ms = (now - seen) / 1000;
    }
    if (changed > 0) {
        out->last_changed_age_ms = (now - changed) / 1000;
    }
    /* Same rule discovery_host() uses, so the two cannot disagree about what is "live". */
    out->live = seen != 0 && (now - seen) / 1000 <= DISCOVERY_STALE_MS;
}
