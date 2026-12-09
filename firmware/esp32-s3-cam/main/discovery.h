#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Finding the PC without the PC's address being compiled in.
 *
 * The problem this solves: the firmware's three server URLs and the QR code all
 * name a PC whose address comes from DHCP. Carry the sandbox to another Wi-Fi and
 * every one of them is wrong, and the only way to fix it was to rebuild.
 *
 * How: the PC broadcasts a small UDP packet every couple of seconds (tools/beacon.py).
 * The device listens, and uses the *source address* of that packet as the server.
 *
 * Why UDP broadcast rather than mDNS:
 *
 *   - no extra component: mDNS is a real component with real flash cost, and this
 *     sandbox is a single subnet where a broadcast is enough
 *   - no router configuration, no hostname resolution, no service registration
 *   - nothing to configure at the venue: it works on whatever network it lands on
 *
 * What it costs: broadcasts do not cross a router, so the device and the PC must
 * share a subnet. On a guest network with client isolation neither this nor plain
 * HTTP works, so the limitation is not specific to discovery.
 *
 * What it deliberately does not change: ports. A service on another port is a
 * different service, and that is configuration; only the host is the environment.
 * See urlhost.c.
 *
 * Fallback: if no beacon has ever been heard, or the last one is stale, every URL
 * is used exactly as configured. The discovery is an improvement, never a
 * requirement.
 *
 * Ordering: start this after wifi_init(), never before. See discovery_start().
 */

/**
 * Start the listener task.
 *
 * MUST be called after wifi_init(). That is not a preference: wifi_init() is what
 * runs esp_netif_init() and therefore tcpip_init(), and socket() before it aborts
 * ("tcpip_send_msg_wait_sem: Invalid mbox"). This doc comment used to say the
 * opposite - "safe to call before Wi-Fi is up" - and that sentence is why the call
 * was placed too early, which panicked every boot of the new image before it could
 * confirm itself to the bootloader and produced an OTA/rollback loop. The order is
 * enforced by the note at the call site in main.c; do not move it back.
 *
 * Returns false only if the task could not be created; the caller carries on with
 * the configured addresses.
 */
bool discovery_start(void);

/**
 * Copy `template_url` to `out`, replacing its host with the discovered one.
 *
 * Falls back to a plain copy whenever there is nothing to replace it with: no
 * beacon heard, a stale one, or a template this cannot rewrite safely. So callers
 * do not need a fallback of their own, which is the point - one place decides.
 */
void discovery_url(const char *template_url, char *out, size_t size);

/**
 * Copy the discovered host into `out`, or "" if there is none (never heard, or
 * stale). Copies rather than returning a pointer on purpose: two tasks can ask at
 * once, and a shared static buffer would be overwritten mid-read.
 */
void discovery_host(char *out, size_t size);

/*
 * The device's own stable identity, for the reply the PC listens for.
 *
 * This is the Wi-Fi interface MAC - stable across reboots, DHCP changes and OTA,
 * and not something anyone can be locked out of by losing a file. It is an
 * identity in the ordinary sense: it answers "is this the same board as before".
 *
 * It is NOT an authentication: a MAC is trivially forgeable and the whole
 * discovery protocol is plain UDP on a trusted LAN. Anything that needs to be sure
 * who it is talking to has to check something else (the OTA manifest HMAC is the
 * only such check in this project, and it only covers firmware).
 */
void discovery_device_id(char *out, size_t size);

/*
 * Reply protocol. The PC broadcasts `PARKINGLOT/1 {json}`; the device answers with a
 * unicast `PARKINGLOT/1 REPLY {json}` back to the packet's source. One packet in, at
 * most one out, rate limited - see discovery.c.
 */
#define DISCOVERY_REPLY_TAG " REPLY"
#define DISCOVERY_PROTO 2                /* 1 = broadcast only, no reply */

/*
 * What the device actually heard - not what the PC sent.
 *
 * The PC side cannot answer this question and keeps being tempted to: tools/beacon.py
 * reports "N beacons sent", which says nothing about reception, and on a network that
 * filters broadcast the two numbers can differ by everything. These are the device's own
 * counts, on the device's own clock (monotonic since boot, never compared with the PC's).
 *
 * Read-only.
 */
typedef struct {
    unsigned count;              /* packets accepted since boot */
    int64_t last_age_ms;         /* -1 = never heard one */
    int64_t last_changed_age_ms; /* age of the last host change, -1 = never changed */
    char last_from[64];          /* source address of the most recent packet, "" = none */
    bool live;                   /* the last one is recent enough to be in use */
    unsigned replies_sent;       /* unicast replies to PC beacons since boot */
    int64_t last_reply_age_ms;   /* -1 = never replied */
    unsigned replies_suppressed; /* rate-limited (a beacon arrived while we were inside
                                  * the window); visible so the limit is not mistaken for
                                  * "the PC is not broadcasting" */
} discovery_diag_t;

void discovery_diag(discovery_diag_t *out);

#ifdef __cplusplus
}
#endif
