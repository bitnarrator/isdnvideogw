/* One E1, Euro-ISDN CPE, en bloc, no NFAS. The event loop is single threaded. */
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include <libpri.h>

enum { OFFER=1, READY, DATA, END, RESET, LINK, REJECTED };
struct event {
    int kind, key, size;
    char called[256], caller[256];
    unsigned char data[160];
};
struct bearer { int fd; q931_call *call; };
static struct bearer leg[32];
static int dfd = -1, pending, last;
static struct pri *ctrl;

/* Optional per-line diagnostics. Keep the event ABI and all call data private.
 * The callback runs synchronously on the polling thread, never per media frame. */
typedef void (*trace_fn)(const char *, int, int);
static trace_fn trace;
void e1_set_trace(trace_fn fn) { trace = fn; }

static int valid(int n) { return n > 0 && n < 32 && n != 16; }

/* libpri counts two FCS octets in both directions. osmo-e1d checks
 * and removes the FCS on receive, and generates it on transmission. */
static int lapd_in(struct pri *p, void *data, int size) {
    if (size < 3) return 0;
    ssize_t got = recv(pri_fd(p), data, size - 2, MSG_TRUNC);
    if (got <= 0 || got > size - 2) return 0;
    memset((unsigned char *)data + got, 0, 2);
    return (int)got + 2;
}

static int lapd_out(struct pri *p, void *data, int size) {
    if (size <= 2 || size > 266) return 0;
    return send(pri_fd(p), data, size - 2, MSG_NOSIGNAL) == size - 2 ? size : 0;
}

/* v2 SETUP metadata carries presentation, bearer and layer 1. Do not mix
 * this driver with older Python code that treated every offer as H.320. */
int e1_open_v2(int fd) {
    if (fd < 0 || ctrl) return -EINVAL;
    for (int i=1; i<=31; ++i) leg[i].fd = -1;
    dfd = fd;
#ifdef NETWORK_TEST
    int role = PRI_NETWORK;
#else
    int role = PRI_CPE;
#endif
    ctrl = pri_new_cb(dfd, role, PRI_SWITCH_EUROISDN_E1, lapd_in, lapd_out, NULL);
    if (!ctrl) { close(dfd); dfd = -1; return -EIO; }
    pri_set_overlapdial(ctrl, 0);
    pri_hangup_fix_enable(ctrl, 1);
    return 0;
}

static void forget(int n) {
    if (leg[n].fd >= 0) close(leg[n].fd);
    leg[n] = (struct bearer){.fd = -1};
    if (pending == n) pending = 0;
}

void e1_drop(int n, int cause) {
    if (!valid(n) || !leg[n].call) return;
    if (trace) trace("TX HANGUP", n, cause);
    pri_hangup(ctrl, leg[n].call, cause);
    forget(n);
}

int e1_decide(int n, int cause, int fd) {
    if (!valid(n) || !leg[n].call || leg[n].fd >= 0) return -EINVAL;
    if (cause) { e1_drop(n, cause); return 0; }
    if (fd < 0) return -EINVAL;
    leg[n].fd = fd;
    if (pri_proceeding(ctrl, leg[n].call, n, 0) ||
        pri_answer(ctrl, leg[n].call, n, 0)) {
        e1_drop(n, PRI_CAUSE_NORMAL_TEMPORARY_FAILURE);
        return -EIO;
    }
    pending = n;
    if (trace) trace("TX CALL PROCEEDING + CONNECT", n, 0);
    return 0;
}

int e1_send(int n, const unsigned char *data) {
    if (!valid(n) || leg[n].fd < 0) return -ENOTCONN;
    ssize_t rc = send(leg[n].fd, data, 160, MSG_NOSIGNAL);
    return rc == 160 ? 0 : (rc < 0 ? -errno : -EIO);
}

static int signal_event(pri_event *e, struct event *out) {
    if (!e) return 0;
    switch (e->e) {
    case PRI_EVENT_DCHAN_UP:
        out->kind = LINK;
        return 1;
#ifdef NETWORK_TEST
    case PRI_EVENT_ANSWER:
        out->key = e->answer.channel & 0xff;
        out->kind = READY;
        return 1;
#endif
    case PRI_EVENT_DCHAN_DOWN:
        fprintf(stderr, "D channel inactive\n");
        out->kind = RESET;
        return 1;
    case PRI_EVENT_CONFIG_ERR:
        fprintf(stderr, "libpri: %s\n", e->err.err);
        return -EPROTO;
    case PRI_EVENT_RING: {
        pri_event_ring *r = &e->ring;
        int n = r->channel & 0xff;
        /* SETUP only. No layer 1 IE maps to 0xff. */
        out->size = 3;
        out->data[0] = r->callingpres & PRI_PRES_RESTRICTION;
        out->data[1] = r->ctype;
        out->data[2] = r->layer1;
        snprintf(out->called, sizeof(out->called), "%s", r->callednum);
        snprintf(out->caller, sizeof(out->caller), "%s", r->callingnum);
        out->kind = REJECTED;
        out->key = n;
        if (trace) trace("RX SETUP", n, r->ctype);
        if (r->ctype != PRI_TRANS_CAP_SPEECH && r->ctype != PRI_TRANS_CAP_3_1K_AUDIO &&
            r->ctype != PRI_TRANS_CAP_DIGITAL && r->ctype != PRI_TRANS_CAP_VIDEO &&
            r->ctype != PRI_TRANS_CAP_DIGITAL_W_TONES) {
            if (trace) trace("TX rejected, incompatible service", n, PRI_CAUSE_INCOMPATIBLE_DESTINATION);
            pri_hangup(ctrl, r->call, PRI_CAUSE_INCOMPATIBLE_DESTINATION);
            return 1;
        }
        if (n == 0xff || (r->flexible && (!valid(n) || leg[n].call))) {
            for (n=1; n<=31; n++) if (valid(n) && !leg[n].call) break;
        }
        if (!valid(n) || leg[n].call) {
            if (trace) trace("TX rejected, timeslot unavailable", r->channel & 0xff, PRI_CAUSE_REQUESTED_CHAN_UNAVAIL);
            pri_hangup(ctrl, r->call, PRI_CAUSE_REQUESTED_CHAN_UNAVAIL);
            return 1;
        }
        leg[n].call = r->call;
        out->key = n;
        out->kind = OFFER;
        return 1;
    }
    case PRI_EVENT_HANGUP_REQ:
    case PRI_EVENT_HANGUP:
    case PRI_EVENT_HANGUP_ACK: {
        q931_call *call = e->hangup.call;
        int n;
        for (n=1; n<=31; n++) if (call && leg[n].call == call) break;
        if (trace) trace(e->e == PRI_EVENT_HANGUP_REQ ? "RX HANGUP_REQ" :
                         e->e == PRI_EVENT_HANGUP_ACK ? "RX HANGUP_ACK" : "RX HANGUP",
                         n <= 31 ? n : e->hangup.channel & 0xff, e->hangup.cause);
        if (call && e->e != PRI_EVENT_HANGUP_ACK)
            pri_hangup(ctrl, call, e->hangup.cause > 0 ? e->hangup.cause : 16);
        if (n <= 31) {
            forget(n);
            out->kind = END;
            out->key = n;
            return 1;
        }
        break;
    }
    case PRI_EVENT_RESTART: {
        int n = e->restart.channel & 0xff;
        if (trace) trace("RX RESTART", n, 0);
        if (valid(n)) {
            forget(n);
            out->kind = END;
            out->key = n;
        } else {
            for (n=1; n<=31; n++) forget(n);
            out->kind = RESET;
            out->key = -1; /* global Q.931 restart, Q.921 remains up */
        }
        return 1;
    }
    }
    return 0;
}

int e1_poll(struct event *out) {
    memset(out, 0, sizeof(*out));
    if (pending) {
        out->kind = READY;
        out->key = pending;
        pending = 0;
        return 1;
    }
    struct pollfd fds[32] = {{.fd = dfd, .events = POLLIN}};
    for (int n=1; n<=31; ++n)
        fds[n] = (struct pollfd){.fd = leg[n].fd, .events = POLLIN};
    int rc = signal_event(pri_schedule_run(ctrl), out);
    if (rc) return rc;
    rc = poll(fds, 32, 5);
    if (rc < 0) return errno == EINTR ? 0 : -errno;
    if (!rc) return 0;
    for (int n=0; n<=31; n++) {
        if (fds[n].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            if (!n) return -EIO;
            e1_drop(n, 41);
            out->kind = END; out->key = n;
            return 1;
        }
    }
    if (fds[0].revents & POLLIN) {
        rc = signal_event(pri_check_event(ctrl), out);
        if (rc) return rc;
    }
    for (int k=0; k<31; k++) {
        int n = (last + k) % 31 + 1;
        if (!(fds[n].revents & POLLIN)) continue;
        last = n;
        ssize_t got = read(leg[n].fd, out->data, sizeof(out->data));
        if (got < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (got <= 0) {
            e1_drop(n, 41);
            out->kind = END;
        } else {
            out->kind = DATA; out->size = got;
        }
        out->key = n;
        return 1;
    }
    return 0;
}

void e1_close(void) {
    for (int i=1; i<=31; i++) e1_drop(i, 16);
    if (dfd >= 0) close(dfd);
    dfd = -1;
    trace = NULL;
}
