/* Lab counterpart built only for the vpair test. */
#define NETWORK_TEST
#include "../e1.c"

static int dial_as(int ts, int fd, char *called, int bearer, int layer1) {
    if (!valid(ts) || leg[ts].call) return -EINVAL;
    q931_call *call = pri_new_call(ctrl);
    if (!call) return -EIO;
    leg[ts] = (struct bearer){.call=call, .fd=fd};
    int result = pri_call(ctrl, call, bearer, ts, 1, 0,
                          "1234", PRI_UNKNOWN, NULL, PRES_ALLOWED_NETWORK_NUMBER,
                          called, PRI_UNKNOWN, layer1);
    return result ? -EIO : 0;
}

int dial(int ts, int fd, char *called) {
    return dial_as(ts, fd, called, PRI_TRANS_CAP_DIGITAL, -1);
}

int dial_phone(int ts, int fd, char *called) {
    return dial_as(ts, fd, called, PRI_TRANS_CAP_SPEECH, PRI_LAYER_1_ALAW);
}
