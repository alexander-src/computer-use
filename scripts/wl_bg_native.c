/* Native Wayland multi-seat + ext_image_copy_capture bridge for zero-interference Linux background UI automation.
 *
 * Protocols used:
 * - ext_transient_seat_v1: creates an isolated AI wl_seat with its own focus and pointer.
 * - zwlr_virtual_pointer_v1: sends absolute pointer motion, clicks, drags, and discrete scroll bound to AI seat + output.
 * - zwp_virtual_keyboard_v1 + libxkbcommon: sends layout-aware keys and key combos bound to AI seat.
 * - ext_image_copy_capture_v1 + ext_image_capture_source_v1: zero-CLI wl_shm frame capture (~1.5-3 ms).
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>

#include "ext-foreign-toplevel-list-v1-client-protocol.h"
#include "ext-image-capture-source-v1-client-protocol.h"
#include "ext-image-copy-capture-v1-client-protocol.h"
#include "ext-transient-seat-v1-client-protocol.h"
#include "virtual-keyboard-v1-client-protocol.h"
#include "wlr-virtual-pointer-v1-client-protocol.h"

#define MAX_OUTPUTS 16
#define MAX_TOPLEVELS 256

static uint32_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000u + ts.tv_nsec / 1000000u);
}

struct OutputEntry {
    uint32_t global_name;
    struct wl_output *output;
    char name[64];
    int32_t x, y, w, h, scale;
};

struct ToplevelEntry {
    struct ext_foreign_toplevel_handle_v1 *handle;
    char identifier[64];
    char title[256];
    char app_id[128];
    int closed;
};

struct CapSession {
    struct ext_image_capture_source_v1 *source;
    struct ext_image_copy_capture_session_v1 *session;
    uint32_t width, height, shm_fmt;
    int has_fmt, constraints_done, stopped;
    int shm_fd;
    size_t shm_size;
    uint8_t *shm_mem;
    struct wl_shm_pool *pool;
    struct wl_buffer *buffer;
    uint32_t buf_w, buf_h, buf_fmt;
    int frame_ready, frame_failed;
};

struct AgcuWlCtx {
    struct wl_display *dpy;
    struct wl_registry *reg;
    struct wl_registry *reg2;
    struct wl_shm *shm;

    struct ext_transient_seat_manager_v1 *ts_mgr;
    struct zwlr_virtual_pointer_manager_v1 *vp_mgr;
    uint32_t vp_ver;
    struct zwp_virtual_keyboard_manager_v1 *vk_mgr;
    struct ext_foreign_toplevel_list_v1 *tl_list;
    struct ext_foreign_toplevel_image_capture_source_manager_v1 *tl_src_mgr;
    struct ext_output_image_capture_source_manager_v1 *out_src_mgr;
    struct ext_image_copy_capture_manager_v1 *icc_mgr;

    struct ext_transient_seat_v1 *transient_seat;
    uint32_t target_seat_global;
    int seat_ready, seat_denied;
    struct wl_seat *ai_seat;
    char ai_seat_name[64];

    struct zwlr_virtual_pointer_v1 *vp;
    struct zwp_virtual_keyboard_v1 *vk;

    struct xkb_context *xkb_ctx;
    struct xkb_keymap *xkb_km;
    struct xkb_state *xkb_st;

    struct OutputEntry outputs[MAX_OUTPUTS];
    int n_outputs;
    struct OutputEntry *target_output;

    struct ToplevelEntry toplevels[MAX_TOPLEVELS];
    int n_toplevels;

    struct CapSession cap;
    char target_output_name[64];
    char target_toplevel_ident[64];
    int prefer_toplevel;
};

/* --- wl_output listener --- */
static void out_geom(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw, int32_t ph, int32_t sub, const char *make, const char *mod, int32_t tr) {
    struct OutputEntry *e = (struct OutputEntry *)d;
    e->x = x;
    e->y = y;
}
static void out_mode(void *d, struct wl_output *o, uint32_t fl, int32_t w, int32_t h, int32_t ref) {
    struct OutputEntry *e = (struct OutputEntry *)d;
    if (fl & WL_OUTPUT_MODE_CURRENT) {
        e->w = w;
        e->h = h;
    }
}
static void out_done(void *d, struct wl_output *o) {}
static void out_scale(void *d, struct wl_output *o, int32_t f) { ((struct OutputEntry *)d)->scale = f; }
static void out_name(void *d, struct wl_output *o, const char *n) { snprintf(((struct OutputEntry *)d)->name, 64, "%s", n ? n : ""); }
static void out_desc(void *d, struct wl_output *o, const char *desc) {}
static const struct wl_output_listener out_l = { out_geom, out_mode, out_done, out_scale, out_name, out_desc };

/* --- wl_seat listener --- */
static void seat_caps(void *d, struct wl_seat *s, uint32_t c) {}
static void seat_name_cb(void *d, struct wl_seat *s, const char *n) {
    struct AgcuWlCtx *ctx = (struct AgcuWlCtx *)d;
    snprintf(ctx->ai_seat_name, sizeof(ctx->ai_seat_name), "%s", n ? n : "");
}
static const struct wl_seat_listener seat_l = { seat_caps, seat_name_cb };

/* --- foreign toplevel listeners --- */
static void tl_closed(void *d, struct ext_foreign_toplevel_handle_v1 *h) { ((struct ToplevelEntry *)d)->closed = 1; }
static void tl_done(void *d, struct ext_foreign_toplevel_handle_v1 *h) {}
static void tl_title(void *d, struct ext_foreign_toplevel_handle_v1 *h, const char *t) { snprintf(((struct ToplevelEntry *)d)->title, 256, "%s", t ? t : ""); }
static void tl_appid(void *d, struct ext_foreign_toplevel_handle_v1 *h, const char *a) { snprintf(((struct ToplevelEntry *)d)->app_id, 128, "%s", a ? a : ""); }
static void tl_ident(void *d, struct ext_foreign_toplevel_handle_v1 *h, const char *id) { snprintf(((struct ToplevelEntry *)d)->identifier, 64, "%s", id ? id : ""); }
static const struct ext_foreign_toplevel_handle_v1_listener tl_h_l = { tl_closed, tl_done, tl_title, tl_appid, tl_ident };

static void tl_list_toplevel(void *d, struct ext_foreign_toplevel_list_v1 *l, struct ext_foreign_toplevel_handle_v1 *h) {
    struct AgcuWlCtx *ctx = (struct AgcuWlCtx *)d;
    if (ctx->n_toplevels < MAX_TOPLEVELS) {
        struct ToplevelEntry *te = &ctx->toplevels[ctx->n_toplevels++];
        memset(te, 0, sizeof(*te));
        te->handle = h;
        ext_foreign_toplevel_handle_v1_add_listener(h, &tl_h_l, te);
    }
}
static void tl_list_finished(void *d, struct ext_foreign_toplevel_list_v1 *l) {}
static const struct ext_foreign_toplevel_list_v1_listener tl_l = { tl_list_toplevel, tl_list_finished };

/* --- registry listener --- */
static void reg_global(void *d, struct wl_registry *r, uint32_t name, const char *iface, uint32_t ver) {
    struct AgcuWlCtx *ctx = (struct AgcuWlCtx *)d;
    if (strcmp(iface, wl_shm_interface.name) == 0 && !ctx->shm) {
        ctx->shm = wl_registry_bind(r, name, &wl_shm_interface, 1);
    } else if (strcmp(iface, ext_transient_seat_manager_v1_interface.name) == 0 && !ctx->ts_mgr) {
        ctx->ts_mgr = wl_registry_bind(r, name, &ext_transient_seat_manager_v1_interface, 1);
    } else if (strcmp(iface, zwlr_virtual_pointer_manager_v1_interface.name) == 0 && !ctx->vp_mgr) {
        ctx->vp_ver = ver >= 2 ? 2 : 1;
        ctx->vp_mgr = wl_registry_bind(r, name, &zwlr_virtual_pointer_manager_v1_interface, ctx->vp_ver);
    } else if (strcmp(iface, zwp_virtual_keyboard_manager_v1_interface.name) == 0 && !ctx->vk_mgr) {
        ctx->vk_mgr = wl_registry_bind(r, name, &zwp_virtual_keyboard_manager_v1_interface, 1);
    } else if (strcmp(iface, ext_foreign_toplevel_list_v1_interface.name) == 0 && !ctx->tl_list) {
        ctx->tl_list = wl_registry_bind(r, name, &ext_foreign_toplevel_list_v1_interface, 1);
        ext_foreign_toplevel_list_v1_add_listener(ctx->tl_list, &tl_l, ctx);
    } else if (strcmp(iface, ext_foreign_toplevel_image_capture_source_manager_v1_interface.name) == 0 && !ctx->tl_src_mgr) {
        ctx->tl_src_mgr = wl_registry_bind(r, name, &ext_foreign_toplevel_image_capture_source_manager_v1_interface, 1);
    } else if (strcmp(iface, ext_output_image_capture_source_manager_v1_interface.name) == 0 && !ctx->out_src_mgr) {
        ctx->out_src_mgr = wl_registry_bind(r, name, &ext_output_image_capture_source_manager_v1_interface, 1);
    } else if (strcmp(iface, ext_image_copy_capture_manager_v1_interface.name) == 0 && !ctx->icc_mgr) {
        ctx->icc_mgr = wl_registry_bind(r, name, &ext_image_copy_capture_manager_v1_interface, 1);
    } else if (strcmp(iface, wl_output_interface.name) == 0 && ctx->n_outputs < MAX_OUTPUTS) {
        for (int i = 0; i < ctx->n_outputs; i++) {
            if (ctx->outputs[i].global_name == name) return;
        }
        struct OutputEntry *oi = &ctx->outputs[ctx->n_outputs++];
        memset(oi, 0, sizeof(*oi));
        oi->global_name = name;
        oi->scale = 1;
        oi->output = wl_registry_bind(r, name, &wl_output_interface, ver >= 4 ? 4 : ver);
        wl_output_add_listener(oi->output, &out_l, oi);
    } else if (ctx->target_seat_global && name == ctx->target_seat_global && strcmp(iface, wl_seat_interface.name) == 0 && !ctx->ai_seat) {
        ctx->ai_seat = wl_registry_bind(r, name, &wl_seat_interface, ver >= 5 ? 5 : ver);
        wl_seat_add_listener(ctx->ai_seat, &seat_l, ctx);
    }
}
static void reg_remove(void *d, struct wl_registry *r, uint32_t name) {}
static const struct wl_registry_listener reg_l = { reg_global, reg_remove };

/* --- transient seat listener --- */
static void ts_ready(void *d, struct ext_transient_seat_v1 *ts, uint32_t global_name) {
    struct AgcuWlCtx *ctx = (struct AgcuWlCtx *)d;
    ctx->target_seat_global = global_name;
    ctx->seat_ready = 1;
}
static void ts_denied(void *d, struct ext_transient_seat_v1 *ts) {
    ((struct AgcuWlCtx *)d)->seat_denied = 1;
}
static const struct ext_transient_seat_v1_listener ts_l = { ts_ready, ts_denied };

/* --- capture session & frame listeners --- */
static void sess_size(void *d, struct ext_image_copy_capture_session_v1 *s, uint32_t w, uint32_t h) {
    struct CapSession *cs = (struct CapSession *)d;
    cs->width = w;
    cs->height = h;
}
static void sess_shm(void *d, struct ext_image_copy_capture_session_v1 *s, uint32_t fmt) {
    struct CapSession *cs = (struct CapSession *)d;
    /* Prefer XRGB8888 / ARGB8888 / XBGR8888 / ABGR8888 */
    if (fmt == WL_SHM_FORMAT_XRGB8888 || fmt == WL_SHM_FORMAT_ARGB8888 ||
        fmt == WL_SHM_FORMAT_XBGR8888 || fmt == WL_SHM_FORMAT_ABGR8888) {
        if (!cs->has_fmt || fmt == WL_SHM_FORMAT_XRGB8888) {
            cs->shm_fmt = fmt;
            cs->has_fmt = 1;
        }
    }
}
static void sess_dd(void *d, struct ext_image_copy_capture_session_v1 *s, struct wl_array *a) {}
static void sess_df(void *d, struct ext_image_copy_capture_session_v1 *s, uint32_t f, struct wl_array *m) {}
static void sess_done(void *d, struct ext_image_copy_capture_session_v1 *s) { ((struct CapSession *)d)->constraints_done = 1; }
static void sess_stopped(void *d, struct ext_image_copy_capture_session_v1 *s) { ((struct CapSession *)d)->stopped = 1; }
static const struct ext_image_copy_capture_session_v1_listener sess_l = {
    sess_size, sess_shm, sess_dd, sess_df, sess_done, sess_stopped
};

static void frm_t(void *d, struct ext_image_copy_capture_frame_v1 *f, uint32_t t) {}
static void frm_dmg(void *d, struct ext_image_copy_capture_frame_v1 *f, int32_t x, int32_t y, int32_t w, int32_t h) {}
static void frm_pts(void *d, struct ext_image_copy_capture_frame_v1 *f, uint32_t hi, uint32_t lo, uint32_t ns) {}
static void frm_ready(void *d, struct ext_image_copy_capture_frame_v1 *f) { ((struct CapSession *)d)->frame_ready = 1; }
static void frm_failed(void *d, struct ext_image_copy_capture_frame_v1 *f, uint32_t r) { ((struct CapSession *)d)->frame_failed = 1 + (int)r; }
static const struct ext_image_copy_capture_frame_v1_listener frm_l = { frm_t, frm_dmg, frm_pts, frm_ready, frm_failed };

static void free_cap_buffer(struct CapSession *cs) {
    if (cs->buffer) { wl_buffer_destroy(cs->buffer); cs->buffer = NULL; }
    if (cs->pool) { wl_shm_pool_destroy(cs->pool); cs->pool = NULL; }
    if (cs->shm_mem && cs->shm_size > 0) { munmap(cs->shm_mem, cs->shm_size); cs->shm_mem = NULL; }
    if (cs->shm_fd >= 0) { close(cs->shm_fd); cs->shm_fd = -1; }
    cs->shm_size = 0;
    cs->buf_w = 0;
    cs->buf_h = 0;
    cs->buf_fmt = 0;
}

static void free_cap_session(struct CapSession *cs) {
    free_cap_buffer(cs);
    if (cs->session) { ext_image_copy_capture_session_v1_destroy(cs->session); cs->session = NULL; }
    if (cs->source) { ext_image_capture_source_v1_destroy(cs->source); cs->source = NULL; }
    cs->constraints_done = 0;
    cs->stopped = 0;
    cs->has_fmt = 0;
}

static int ensure_cap_session(struct AgcuWlCtx *ctx) {
    struct CapSession *cs = &ctx->cap;
    if (cs->session && !cs->stopped) {
        return 0;
    }
    free_cap_session(cs);
    if (!ctx->icc_mgr || !ctx->shm) return -1;

    struct ext_image_capture_source_v1 *src = NULL;
    if (ctx->prefer_toplevel && ctx->target_toplevel_ident[0] && ctx->tl_src_mgr) {
        for (int i = 0; i < ctx->n_toplevels; i++) {
            if (!ctx->toplevels[i].closed && strcmp(ctx->toplevels[i].identifier, ctx->target_toplevel_ident) == 0) {
                src = ext_foreign_toplevel_image_capture_source_manager_v1_create_source(ctx->tl_src_mgr, ctx->toplevels[i].handle);
                break;
            }
        }
    }
    if (!src && ctx->target_output && ctx->out_src_mgr) {
        src = ext_output_image_capture_source_manager_v1_create_source(ctx->out_src_mgr, ctx->target_output->output);
    }
    if (!src && ctx->target_toplevel_ident[0] && ctx->tl_src_mgr) {
        for (int i = 0; i < ctx->n_toplevels; i++) {
            if (!ctx->toplevels[i].closed && strcmp(ctx->toplevels[i].identifier, ctx->target_toplevel_ident) == 0) {
                src = ext_foreign_toplevel_image_capture_source_manager_v1_create_source(ctx->tl_src_mgr, ctx->toplevels[i].handle);
                break;
            }
        }
    }
    if (!src) return -2;

    cs->source = src;
    cs->session = ext_image_copy_capture_manager_v1_create_session(ctx->icc_mgr, src, 0);
    ext_image_copy_capture_session_v1_add_listener(cs->session, &sess_l, cs);
    while (!cs->constraints_done && !cs->stopped) {
        if (wl_display_dispatch(ctx->dpy) < 0) return -3;
    }
    if (cs->stopped || cs->width == 0 || cs->height == 0 || !cs->has_fmt) {
        free_cap_session(cs);
        return -4;
    }
    return 0;
}

static int ensure_cap_buffer(struct AgcuWlCtx *ctx) {
    struct CapSession *cs = &ctx->cap;
    if (cs->buffer && cs->buf_w == cs->width && cs->buf_h == cs->height && cs->buf_fmt == cs->shm_fmt) {
        return 0;
    }
    free_cap_buffer(cs);
    size_t sz = (size_t)cs->width * (size_t)cs->height * 4u;
    int fd = memfd_create("agcu_wl_cap", MFD_CLOEXEC);
    if (fd < 0) return -1;
    if (ftruncate(fd, (off_t)sz) < 0) { close(fd); return -1; }
    uint8_t *mem = mmap(NULL, sz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (mem == MAP_FAILED) { close(fd); return -1; }
    struct wl_shm_pool *pool = wl_shm_create_pool(ctx->shm, fd, (int32_t)sz);
    struct wl_buffer *buf = wl_shm_pool_create_buffer(pool, 0, (int32_t)cs->width, (int32_t)cs->height, (int32_t)(cs->width * 4u), cs->shm_fmt);
    cs->shm_fd = fd;
    cs->shm_size = sz;
    cs->shm_mem = mem;
    cs->pool = pool;
    cs->buffer = buf;
    cs->buf_w = cs->width;
    cs->buf_h = cs->height;
    cs->buf_fmt = cs->shm_fmt;
    return 0;
}

void agcu_wl_close(struct AgcuWlCtx *ctx);

struct AgcuWlCtx *agcu_wl_open(const char *layout, const char *output_name, const char *toplevel_ident, int prefer_toplevel) {
    struct AgcuWlCtx *ctx = calloc(1, sizeof(*ctx));
    if (!ctx) return NULL;
    ctx->cap.shm_fd = -1;
    ctx->prefer_toplevel = prefer_toplevel ? 1 : 0;
    if (output_name) snprintf(ctx->target_output_name, sizeof(ctx->target_output_name), "%s", output_name);
    if (toplevel_ident) snprintf(ctx->target_toplevel_ident, sizeof(ctx->target_toplevel_ident), "%s", toplevel_ident);

    ctx->dpy = wl_display_connect(NULL);
    if (!ctx->dpy) { free(ctx); return NULL; }

    ctx->reg = wl_display_get_registry(ctx->dpy);
    wl_registry_add_listener(ctx->reg, &reg_l, ctx);
    wl_display_roundtrip(ctx->dpy);
    wl_display_roundtrip(ctx->dpy);

    if (!ctx->ts_mgr || !ctx->vp_mgr || !ctx->vk_mgr) {
        agcu_wl_close(ctx);
        return NULL;
    }

    if (ctx->target_output_name[0]) {
        for (int i = 0; i < ctx->n_outputs; i++) {
            if (strcmp(ctx->outputs[i].name, ctx->target_output_name) == 0) {
                ctx->target_output = &ctx->outputs[i];
                break;
            }
        }
    }

    ctx->transient_seat = ext_transient_seat_manager_v1_create(ctx->ts_mgr);
    ext_transient_seat_v1_add_listener(ctx->transient_seat, &ts_l, ctx);
    wl_display_roundtrip(ctx->dpy);
    if (ctx->seat_denied || !ctx->seat_ready) {
        agcu_wl_close(ctx);
        return NULL;
    }

    ctx->reg2 = wl_display_get_registry(ctx->dpy);
    wl_registry_add_listener(ctx->reg2, &reg_l, ctx);
    wl_display_roundtrip(ctx->dpy);
    wl_display_roundtrip(ctx->dpy);
    if (!ctx->ai_seat) {
        agcu_wl_close(ctx);
        return NULL;
    }

    if (ctx->target_output && ctx->vp_ver >= 2) {
        ctx->vp = zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(
            ctx->vp_mgr, ctx->ai_seat, ctx->target_output->output);
    } else {
        ctx->vp = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(ctx->vp_mgr, ctx->ai_seat);
    }
    ctx->vk = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(ctx->vk_mgr, ctx->ai_seat);

    ctx->xkb_ctx = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    struct xkb_rule_names names = {
        .rules = "evdev",
        .model = "pc105",
        .layout = (layout && layout[0]) ? layout : "us",
    };
    ctx->xkb_km = xkb_keymap_new_from_names(ctx->xkb_ctx, &names, XKB_KEYMAP_COMPILE_NO_FLAGS);
    if (!ctx->xkb_km) {
        names.layout = "us";
        ctx->xkb_km = xkb_keymap_new_from_names(ctx->xkb_ctx, &names, XKB_KEYMAP_COMPILE_NO_FLAGS);
    }
    if (ctx->xkb_km) {
        ctx->xkb_st = xkb_state_new(ctx->xkb_km);
        char *km_str = xkb_keymap_get_as_string(ctx->xkb_km, XKB_KEYMAP_FORMAT_TEXT_V1);
        if (km_str) {
            size_t km_len = strlen(km_str) + 1;
            int kfd = memfd_create("agcu_km", MFD_CLOEXEC);
            if (kfd >= 0) {
                ssize_t wr = write(kfd, km_str, km_len);
                (void)wr;
                lseek(kfd, 0, SEEK_SET);
                zwp_virtual_keyboard_v1_keymap(ctx->vk, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, kfd, (uint32_t)km_len);
                close(kfd);
            }
            free(km_str);
        }
    }
    wl_display_roundtrip(ctx->dpy);
    return ctx;
}

const char *agcu_wl_seat_name(struct AgcuWlCtx *ctx) {
    return ctx ? ctx->ai_seat_name : "";
}

int agcu_wl_has_capture(struct AgcuWlCtx *ctx) {
    if (!ctx || !ctx->icc_mgr || !ctx->shm) return 0;
    if (ctx->target_output && ctx->out_src_mgr) return 1;
    if (ctx->target_toplevel_ident[0] && ctx->tl_src_mgr) return 1;
    return 0;
}

int agcu_wl_capture_size(struct AgcuWlCtx *ctx, uint32_t *out_w, uint32_t *out_h) {
    if (!ctx) return -1;
    if (ensure_cap_session(ctx) < 0) return -1;
    if (out_w) *out_w = ctx->cap.width;
    if (out_h) *out_h = ctx->cap.height;
    return 0;
}

int agcu_wl_capture(struct AgcuWlCtx *ctx, uint8_t *dst_rgba, size_t dst_bytes, uint32_t *out_w, uint32_t *out_h) {
    if (!ctx || !dst_rgba) return -1;
    for (int attempt = 0; attempt < 2; attempt++) {
        if (ensure_cap_session(ctx) < 0) return -2;
        if (ensure_cap_buffer(ctx) < 0) return -3;
        struct CapSession *cs = &ctx->cap;
        size_t need = (size_t)cs->width * (size_t)cs->height * 4u;
        if (dst_bytes < need) return -4;

        cs->frame_ready = 0;
        cs->frame_failed = 0;
        struct ext_image_copy_capture_frame_v1 *frm = ext_image_copy_capture_session_v1_create_frame(cs->session);
        ext_image_copy_capture_frame_v1_add_listener(frm, &frm_l, cs);
        ext_image_copy_capture_frame_v1_attach_buffer(frm, cs->buffer);
        ext_image_copy_capture_frame_v1_damage_buffer(frm, 0, 0, (int32_t)cs->width, (int32_t)cs->height);
        ext_image_copy_capture_frame_v1_capture(frm);
        while (!cs->frame_ready && !cs->frame_failed && !cs->stopped) {
            if (wl_display_dispatch(ctx->dpy) < 0) {
                ext_image_copy_capture_frame_v1_destroy(frm);
                return -5;
            }
        }
        ext_image_copy_capture_frame_v1_destroy(frm);
        if (cs->stopped || cs->frame_failed == 2 /* buffer_constraints */) {
            free_cap_session(cs);
            continue;
        }
        if (!cs->frame_ready) return -6;

        const uint8_t *src = cs->shm_mem;
        size_t npx = (size_t)cs->width * (size_t)cs->height;
        if (cs->shm_fmt == WL_SHM_FORMAT_XBGR8888 || cs->shm_fmt == WL_SHM_FORMAT_ABGR8888) {
            for (size_t i = 0; i < npx; i++) {
                dst_rgba[i * 4 + 0] = src[i * 4 + 0];
                dst_rgba[i * 4 + 1] = src[i * 4 + 1];
                dst_rgba[i * 4 + 2] = src[i * 4 + 2];
                dst_rgba[i * 4 + 3] = 255;
            }
        } else {
            /* Little-endian XRGB8888 / ARGB8888 -> [B, G, R, X] -> RGBA */
            for (size_t i = 0; i < npx; i++) {
                dst_rgba[i * 4 + 0] = src[i * 4 + 2];
                dst_rgba[i * 4 + 1] = src[i * 4 + 1];
                dst_rgba[i * 4 + 2] = src[i * 4 + 0];
                dst_rgba[i * 4 + 3] = 255;
            }
        }
        if (out_w) *out_w = cs->width;
        if (out_h) *out_h = cs->height;
        return 0;
    }
    return -7;
}

void agcu_wl_move(struct AgcuWlCtx *ctx, uint32_t x, uint32_t y, uint32_t extent_w, uint32_t extent_h) {
    if (!ctx || !ctx->vp) return;
    zwlr_virtual_pointer_v1_motion_absolute(ctx->vp, now_ms(), x, y, extent_w ? extent_w : 1, extent_h ? extent_h : 1);
    zwlr_virtual_pointer_v1_frame(ctx->vp);
    wl_display_roundtrip(ctx->dpy);
}

void agcu_wl_button(struct AgcuWlCtx *ctx, uint32_t btn_code, uint32_t pressed) {
    if (!ctx || !ctx->vp) return;
    zwlr_virtual_pointer_v1_button(ctx->vp, now_ms(), btn_code, pressed ? 1 : 0);
    zwlr_virtual_pointer_v1_frame(ctx->vp);
    wl_display_roundtrip(ctx->dpy);
}

void agcu_wl_scroll(struct AgcuWlCtx *ctx, uint32_t axis, int32_t discrete) {
    if (!ctx || !ctx->vp || discrete == 0) return;
    int step = discrete > 0 ? 1 : -1;
    int n = discrete > 0 ? discrete : -discrete;
    for (int i = 0; i < n; i++) {
        zwlr_virtual_pointer_v1_axis_discrete(ctx->vp, now_ms(), axis, wl_fixed_from_int(step * 15), step);
        zwlr_virtual_pointer_v1_frame(ctx->vp);
        wl_display_flush(ctx->dpy);
        usleep(4000);
    }
    wl_display_roundtrip(ctx->dpy);
}

void agcu_wl_key(struct AgcuWlCtx *ctx, uint32_t evdev_code, uint32_t pressed) {
    if (!ctx || !ctx->vk || !ctx->xkb_st) return;
    uint32_t st = pressed ? 1u : 0u;
    xkb_state_update_key(ctx->xkb_st, evdev_code + 8u, pressed ? XKB_KEY_DOWN : XKB_KEY_UP);
    uint32_t dep = xkb_state_serialize_mods(ctx->xkb_st, XKB_STATE_MODS_DEPRESSED);
    uint32_t lat = xkb_state_serialize_mods(ctx->xkb_st, XKB_STATE_MODS_LATCHED);
    uint32_t lck = xkb_state_serialize_mods(ctx->xkb_st, XKB_STATE_MODS_LOCKED);
    uint32_t grp = xkb_state_serialize_layout(ctx->xkb_st, XKB_STATE_LAYOUT_EFFECTIVE);
    zwp_virtual_keyboard_v1_key(ctx->vk, now_ms(), evdev_code, st);
    zwp_virtual_keyboard_v1_modifiers(ctx->vk, dep, lat, lck, grp);
    wl_display_roundtrip(ctx->dpy);
}

static int find_keysym_in_keymap(struct xkb_keymap *km, xkb_keysym_t target, uint32_t *out_evdev, uint32_t *out_mod_evdev) {
    xkb_keycode_t lo = xkb_keymap_min_keycode(km);
    xkb_keycode_t hi = xkb_keymap_max_keycode(km);
    /* Pass 0: main typewriter block (evdev <= 58 or 86 for ISO 102nd, avoids KP/media keys like KPLEFTPAREN=179) */
    /* Pass 1: all remaining keycodes */
    for (int pass = 0; pass < 2; pass++) {
        for (xkb_level_index_t lvl = 0; lvl < 3; lvl++) {
            for (xkb_keycode_t kc = lo; kc <= hi; kc++) {
                if (kc < 8) continue;
                uint32_t ev = (uint32_t)(kc - 8);
                if (pass == 0 && !(ev <= 58 || ev == 86 || (ev >= 59 && ev <= 68) || ev == 87 || ev == 88 || (ev >= 97 && ev <= 111))) {
                    continue;
                }
                const xkb_keysym_t *syms = NULL;
                int n = xkb_keymap_key_get_syms_by_level(km, kc, 0, lvl, &syms);
                for (int i = 0; i < n; i++) {
                    if (syms[i] == target) {
                        *out_evdev = ev;
                        *out_mod_evdev = (lvl == 1) ? 42u /* KEY_LEFTSHIFT */ : ((lvl == 2) ? 100u /* KEY_RIGHTALT */ : 0u);
                        return 0;
                    }
                }
            }
        }
    }
    return -1;
}

int agcu_wl_type_char(struct AgcuWlCtx *ctx, uint32_t utf32, uint32_t delay_us) {
    if (!ctx || !ctx->vk || !ctx->xkb_km) return -1;
    uint32_t ev = 0, mod = 0;
    if (utf32 == '\n' || utf32 == '\r') {
        ev = 28;
    } else if (utf32 == '\t') {
        ev = 15;
    } else if (utf32 == '\b') {
        ev = 14;
    } else {
        xkb_keysym_t sym = xkb_utf32_to_keysym(utf32);
        if (sym == XKB_KEY_NoSymbol) return -1;
        if (find_keysym_in_keymap(ctx->xkb_km, sym, &ev, &mod) < 0) return -1;
    }
    uint32_t d = delay_us > 0 ? delay_us : 3000;
    if (mod) {
        agcu_wl_key(ctx, mod, 1);
        usleep(d);
    }
    agcu_wl_key(ctx, ev, 1);
    usleep(d);
    agcu_wl_key(ctx, ev, 0);
    if (mod) {
        usleep(d);
        agcu_wl_key(ctx, mod, 0);
    }
    usleep(d);
    return 0;
}

int agcu_wl_lookup_keysym(struct AgcuWlCtx *ctx, const char *name, uint32_t *out_evdev, uint32_t *out_mod_evdev) {
    if (!ctx || !ctx->xkb_km || !name) return -1;
    xkb_keysym_t sym = xkb_keysym_from_name(name, XKB_KEYSYM_CASE_INSENSITIVE);
    if (sym == XKB_KEY_NoSymbol) return -1;
    return find_keysym_in_keymap(ctx->xkb_km, sym, out_evdev, out_mod_evdev);
}

void agcu_wl_close(struct AgcuWlCtx *ctx) {
    if (!ctx) return;
    free_cap_session(&ctx->cap);
    if (ctx->vp) zwlr_virtual_pointer_v1_destroy(ctx->vp);
    if (ctx->vk) zwp_virtual_keyboard_v1_destroy(ctx->vk);
    if (ctx->ai_seat) wl_seat_destroy(ctx->ai_seat);
    if (ctx->transient_seat) ext_transient_seat_v1_destroy(ctx->transient_seat);
    for (int i = 0; i < ctx->n_toplevels; i++) {
        if (ctx->toplevels[i].handle) ext_foreign_toplevel_handle_v1_destroy(ctx->toplevels[i].handle);
    }
    for (int i = 0; i < ctx->n_outputs; i++) {
        if (ctx->outputs[i].output) wl_output_destroy(ctx->outputs[i].output);
    }
    if (ctx->tl_list) ext_foreign_toplevel_list_v1_destroy(ctx->tl_list);
    if (ctx->tl_src_mgr) ext_foreign_toplevel_image_capture_source_manager_v1_destroy(ctx->tl_src_mgr);
    if (ctx->out_src_mgr) ext_output_image_capture_source_manager_v1_destroy(ctx->out_src_mgr);
    if (ctx->icc_mgr) ext_image_copy_capture_manager_v1_destroy(ctx->icc_mgr);
    if (ctx->vp_mgr) zwlr_virtual_pointer_manager_v1_destroy(ctx->vp_mgr);
    if (ctx->ts_mgr) ext_transient_seat_manager_v1_destroy(ctx->ts_mgr);
    if (ctx->shm) wl_shm_destroy(ctx->shm);
    if (ctx->reg2) wl_registry_destroy(ctx->reg2);
    if (ctx->reg) wl_registry_destroy(ctx->reg);
    if (ctx->xkb_st) xkb_state_unref(ctx->xkb_st);
    if (ctx->xkb_km) xkb_keymap_unref(ctx->xkb_km);
    if (ctx->xkb_ctx) xkb_context_unref(ctx->xkb_ctx);
    if (ctx->dpy) {
        wl_display_roundtrip(ctx->dpy);
        wl_display_disconnect(ctx->dpy);
    }
    free(ctx);
}
