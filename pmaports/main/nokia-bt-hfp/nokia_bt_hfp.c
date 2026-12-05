#define _GNU_SOURCE
#include "alsa_bridge.h"

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <gio/gio.h>
#include <gio/gunixfdlist.h>
#include <glib-unix.h>
#include <linux/input.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#ifndef AF_BLUETOOTH
#define AF_BLUETOOTH 31
#endif
#ifndef BTPROTO_SCO
#define BTPROTO_SCO 2
#endif

struct bt_sockaddr_sco {
	sa_family_t sco_family;
	uint8_t sco_bdaddr[6];
};

#define HFP_HF_UUID "0000111e-0000-1000-8000-00805f9b34fb"
#define PROFILE_OBJ_PATH "/org/nokia/BtHfpProfile"
#define AT_QUEUE_SIZE 24
#define BRIDGE_MAX_RESTARTS 3
#define RING_EXPIRE_SECONDS 8

/* HFP 1.7 +BRSF / AT+BRSF and SDP feature bitmasks */
#define AG_FEAT_3WAY		(1U << 0)
#define AG_FEAT_CODEC_NEG	(1U << 9)
#define HF_BRSF_FEATURES	183 /* EC/NR | 3-way | CLIP | Vol | EnhCallStat | CodecNeg */
#define HF_SDP_FEATURES		0x0017 /* EC/NR | 3-way | CLIP | Vol (CVSD-only, no WBS) */

#define LOG(fmt, ...) fprintf(stderr, fmt "\n", ##__VA_ARGS__)

static const char *const output_names[] = {
	[OUTPUT_EARPIECE] = "earpiece",
	[OUTPUT_SPEAKER] = "speaker",
	[OUTPUT_HEADPHONES] = "headphones",
};

static const char *const mic_names[] = {
	[MIC_AMIC1] = "amic1",
	[MIC_AMIC3] = "amic3",
	[MIC_DUAL] = "dual",
};

static const char profile_xml[] =
	"<node>"
	"  <interface name='org.bluez.Profile1'>"
	"    <method name='Release'/>"
	"    <method name='NewConnection'>"
	"      <arg type='o' name='device' direction='in'/>"
	"      <arg type='h' name='fd' direction='in'/>"
	"      <arg type='a{sv}' name='fd_properties' direction='in'/>"
	"    </method>"
	"    <method name='RequestDisconnection'>"
	"      <arg type='o' name='device' direction='in'/>"
	"    </method>"
	"  </interface>"
	"</node>";

enum hfp_call_state {
	HFP_CALL_IDLE = 0,
	HFP_CALL_ACTIVE = 1,
};

enum hfp_callsetup_state {
	HFP_CALLSETUP_IDLE = 0,
	HFP_CALLSETUP_INCOMING = 1,
	HFP_CALLSETUP_DIALING = 2,
	HFP_CALLSETUP_ALERTING = 3,
};

enum hfp_callheld_state {
	HFP_CALLHELD_NONE = 0,
	HFP_CALLHELD_ACTIVE = 1,
	HFP_CALLHELD_HELD = 2,
};

struct cind_map {
	int call;
	int callsetup;
	int callheld;
};

struct hfp_app {
	GMainLoop *loop;
	GDBusConnection *sys_bus;
	guint reg_id;
	guint bluez_watch_id;
	char bluez_owner[256]; /* unique bus name of org.bluez */

	struct alsa_bridge *bridge;
	guint bridge_watch_id;
	int bridge_restarts;
	char ctl_sock_path[256];

	int ctl_listen_fd;
	guint ctl_watch_id;

	int sco_listen_fd;
	guint sco_listen_watch_id;
	int sco_fd;
	guint sco_watch_id;

	int rfcomm_fd;
	guint rfcomm_watch_id;
	guint rfcomm_tx_watch_id;
	char device_path[256];
	char peer_addr[32];
	char rx_buf[2048];
	size_t rx_len;

	char at_queue[AT_QUEUE_SIZE][128];
	int at_head;
	int at_tail;
	bool at_inflight;
	char at_current[128];
	char at_wire[140];
	size_t at_tx_len;
	size_t at_tx_off;
	guint at_timeout_id;
	gint64 at_timeout_us;
	guint ring_timeout_id;

	unsigned int ag_features;
	bool slc_ready;
	struct cind_map cind;
	enum hfp_call_state val_call;
	enum hfp_callsetup_state val_callsetup;
	enum hfp_callheld_state val_callheld;
	char caller_id[64];

	int jack_fd;
	guint jack_watch_id;
	enum hfp_output_mode saved_output_mode;
	bool ring_routed_to_speaker;
};

static void pump_at_queue(struct hfp_app *app);
static void queue_at(struct hfp_app *app, const char *cmd);

static int lookup_name(const char *const *tbl, size_t n, const char *s)
{
	for (size_t i = 0; i < n; i++) {
		if (strcmp(tbl[i], s) == 0)
			return (int)i;
	}
	return -1;
}

static bool parse_hfp_volume(const char *text, int *volume)
{
	char *end;
	long value;

	errno = 0;
	value = strtol(text, &end, 10);
	if (end == text)
		return false;
	while (isspace((unsigned char)*end))
		end++;
	if (*end)
		return false;

	if (errno == ERANGE)
		*volume = value < 0 ? 0 : 15;
	else if (value < 0)
		*volume = 0;
	else if (value > 15)
		*volume = 15;
	else
		*volume = (int)value;
	return true;
}

static int get_ctl_sock_path(char *out, size_t sz)
{
	const char *xdg = getenv("XDG_RUNTIME_DIR");
	struct sockaddr_un addr;
	int n;

	out[0] = '\0';
	if (!xdg || !xdg[0])
		return -1;
	n = snprintf(out, sz, "%s/nokia-bt-hfp.sock", xdg);
	if (n < 0 || (size_t)n >= sz || (size_t)n >= sizeof(addr.sun_path)) {
		out[0] = '\0';
		return -1;
	}
	return 0;
}

static void emit_hfp_state(struct hfp_app *app)
{
	const char *state = "idle";

	if (!app->sys_bus)
		return;
	if (app->val_call == HFP_CALL_ACTIVE)
		state = "active";
	else if (app->val_callsetup == HFP_CALLSETUP_INCOMING)
		state = "incoming";
	else if (app->val_callsetup >= HFP_CALLSETUP_DIALING)
		state = "outgoing";
	g_dbus_connection_emit_signal(
		app->sys_bus, NULL, PROFILE_OBJ_PATH,
		"org.nokia.BtHfp", "CallState",
		g_variant_new("(bss)", app->rfcomm_fd >= 0, state,
			      app->caller_id),
		NULL);
}

static void emit_audio_state(struct hfp_app *app)
{
	struct alsa_bridge_cfg cfg;

	if (!app->sys_bus || !app->bridge)
		return;
	alsa_bridge_get_cfg(app->bridge, &cfg);
	g_dbus_connection_emit_signal(
		app->sys_bus, NULL, PROFILE_OBJ_PATH,
		"org.nokia.BtHfp", "AudioState",
		g_variant_new("(siib)", output_names[cfg.output_mode],
			      cfg.vgs_level, cfg.vgm_level, cfg.muted),
		NULL);
}

static void route_ring_to_speaker(struct hfp_app *app)
{
	struct alsa_bridge_cfg cfg;

	alsa_bridge_get_cfg(app->bridge, &cfg);
	if (cfg.output_mode == OUTPUT_EARPIECE) {
		app->ring_routed_to_speaker = true;
		alsa_bridge_set_output_mode(app->bridge, OUTPUT_SPEAKER);
		emit_audio_state(app);
		LOG("[audio] incoming ring -> output=speaker");
	}
}

static void restore_ring_output(struct hfp_app *app)
{
	struct alsa_bridge_cfg cfg;

	if (!app->ring_routed_to_speaker)
		return;
	app->ring_routed_to_speaker = false;
	alsa_bridge_get_cfg(app->bridge, &cfg);
	if (cfg.output_mode == OUTPUT_SPEAKER) {
		alsa_bridge_set_output_mode(app->bridge, app->saved_output_mode);
		emit_audio_state(app);
		LOG("[audio] ring ended -> output=%s",
		    output_names[app->saved_output_mode]);
	}
}

static void run_call_hook(struct hfp_app *app, const char *event)
{
	const char *home = getenv("HOME");
	char hook[256];
	struct stat st;

	emit_hfp_state(app);

	if (home && home[0]) {
		snprintf(hook, sizeof(hook), "%s/.config/nokia-bt-hfp/hook", home);
		if (stat(hook, &st) == 0 && (st.st_mode & S_IXUSR)) {
			GError *err = NULL;
			char *argv[] = { hook, (char *)event, app->peer_addr,
					 app->caller_id, NULL };
			if (!g_spawn_async(NULL, argv, NULL,
					   G_SPAWN_DEFAULT, NULL, NULL, NULL,
					   &err)) {
				LOG("[hook] spawn %s failed: %s", hook,
				    err ? err->message : "unknown");
				g_clear_error(&err);
			}
		}
	}
}

static void close_rfcomm(struct hfp_app *app);
static guint watch_fd(int fd, GIOCondition cond, GIOFunc cb, gpointer data);
static gboolean on_rfcomm_tx_ready(GIOChannel *src, GIOCondition cond,
				   gpointer user_data);

static void cancel_ring_timeout(struct hfp_app *app)
{
	if (app->ring_timeout_id) {
		g_source_remove(app->ring_timeout_id);
		app->ring_timeout_id = 0;
	}
}

static gboolean on_ring_timeout(gpointer user_data)
{
	struct hfp_app *app = user_data;

	app->ring_timeout_id = 0;
	if (app->val_call == HFP_CALL_IDLE &&
	    app->val_callsetup == HFP_CALLSETUP_INCOMING) {
		app->val_callsetup = HFP_CALLSETUP_IDLE;
		app->caller_id[0] = '\0';
		restore_ring_output(app);
		run_call_hook(app, "ended");
	}
	return G_SOURCE_REMOVE;
}

static gboolean on_at_timeout(gpointer user_data)
{
	struct hfp_app *app = user_data;

	app->at_timeout_id = 0;
	if (app->rfcomm_tx_watch_id) {
		g_source_remove(app->rfcomm_tx_watch_id);
		app->rfcomm_tx_watch_id = 0;
	}
	app->at_tx_len = 0;
	app->at_tx_off = 0;
	if (app->at_inflight) {
		LOG("[hfp] AT timeout waiting for response to: %s", app->at_current);
		app->at_inflight = false;
		if (!app->slc_ready) {
			LOG("[hfp] SLC timed out, dropping RFCOMM");
			close_rfcomm(app);
			return G_SOURCE_REMOVE;
		}
		app->at_timeout_us = g_get_monotonic_time();
		pump_at_queue(app);
	}
	return G_SOURCE_REMOVE;
}

static void flush_at_tx(struct hfp_app *app)
{
	while (app->at_tx_off < app->at_tx_len && app->rfcomm_fd >= 0) {
		ssize_t w = write(app->rfcomm_fd,
				  app->at_wire + app->at_tx_off,
				  app->at_tx_len - app->at_tx_off);
		if (w > 0) {
			app->at_tx_off += (size_t)w;
			continue;
		}
		if (w < 0 && errno == EINTR)
			continue;
		if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
			if (!app->rfcomm_tx_watch_id)
				app->rfcomm_tx_watch_id = watch_fd(
					app->rfcomm_fd,
					G_IO_OUT | G_IO_ERR | G_IO_HUP | G_IO_NVAL,
					on_rfcomm_tx_ready, app);
			return;
		}
		LOG("[hfp] RFCOMM write '%s' failed: %s", app->at_current,
		    w < 0 ? strerror(errno) : "zero write");
		app->at_tx_len = 0;
		app->at_tx_off = 0;
		break;
	}
	if (app->rfcomm_tx_watch_id) {
		g_source_remove(app->rfcomm_tx_watch_id);
		app->rfcomm_tx_watch_id = 0;
	}
}

static gboolean on_rfcomm_tx_ready(GIOChannel *src, GIOCondition cond,
				   gpointer user_data)
{
	struct hfp_app *app = user_data;
	(void)src;

	app->rfcomm_tx_watch_id = 0;
	if (cond & (G_IO_ERR | G_IO_HUP | G_IO_NVAL))
		return G_SOURCE_REMOVE;
	flush_at_tx(app);
	return G_SOURCE_REMOVE;
}

static void pump_at_queue(struct hfp_app *app)
{
	if (app->rfcomm_fd < 0 || app->at_inflight || app->at_head == app->at_tail)
		return;

	snprintf(app->at_current, sizeof(app->at_current), "%s",
		 app->at_queue[app->at_head]);
	app->at_head = (app->at_head + 1) % AT_QUEUE_SIZE;

	app->at_tx_len = (size_t)snprintf(app->at_wire, sizeof(app->at_wire),
					  "%s\r", app->at_current);
	if (app->at_tx_len >= sizeof(app->at_wire))
		app->at_tx_len = sizeof(app->at_wire) - 1;
	app->at_tx_off = 0;

	/* Arm the timeout before flushing so stalled TX still recovers */
	app->at_inflight = true;
	if (app->at_timeout_id)
		g_source_remove(app->at_timeout_id);
	app->at_timeout_id = g_timeout_add_seconds(3, on_at_timeout, app);
	LOG("[hfp TX] %s", app->at_current);
	flush_at_tx(app);
}

static void queue_at(struct hfp_app *app, const char *cmd)
{
	int next = (app->at_tail + 1) % AT_QUEUE_SIZE;

	if (next == app->at_head) {
		LOG("[hfp] AT queue full, dropping '%s'", cmd);
		return;
	}
	snprintf(app->at_queue[app->at_tail],
		 sizeof(app->at_queue[app->at_tail]), "%s", cmd);
	app->at_tail = next;
	pump_at_queue(app);
}

static void parse_cind_map(struct hfp_app *app, const char *line)
{
	static const struct {
		const char *name;
		size_t off;
	} names[] = {
		{ "call", offsetof(struct cind_map, call) },
		{ "callsetup", offsetof(struct cind_map, callsetup) },
		{ "call_setup", offsetof(struct cind_map, callsetup) },
		{ "callheld", offsetof(struct cind_map, callheld) },
	};
	const char *p = line;
	int idx = 1;

	memset(&app->cind, 0, sizeof(app->cind));
	while ((p = strchr(p, '"')) != NULL) {
		const char *q1 = p + 1;
		const char *q2 = strchr(q1, '"');
		size_t len;

		if (!q2)
			break;
		len = (size_t)(q2 - q1);
		for (size_t i = 0; i < G_N_ELEMENTS(names); i++) {
			if (strlen(names[i].name) == len &&
			    strncmp(q1, names[i].name, len) == 0)
				*(int *)((char *)&app->cind + names[i].off) = idx;
		}
		idx++;
		p = q2 + 1;
	}
	LOG("[hfp] CIND map: call=%d callsetup=%d callheld=%d",
	    app->cind.call, app->cind.callsetup, app->cind.callheld);
}

static void apply_indicator(struct hfp_app *app, int idx, int val)
{
	if (idx <= 0)
		return;
	if (idx == app->cind.call) {
		enum hfp_call_state prev = app->val_call;

		if (val < HFP_CALL_IDLE || val > HFP_CALL_ACTIVE)
			return;
		app->val_call = (enum hfp_call_state)val;
		if (val == HFP_CALL_ACTIVE && prev == HFP_CALL_IDLE) {
			cancel_ring_timeout(app);
			app->val_callsetup = HFP_CALLSETUP_IDLE;
			restore_ring_output(app);
			run_call_hook(app, "active");
		} else if (val == HFP_CALL_IDLE && prev == HFP_CALL_ACTIVE) {
			app->caller_id[0] = '\0';
			run_call_hook(app, "ended");
		}
	} else if (idx == app->cind.callsetup) {
		enum hfp_callsetup_state prev = app->val_callsetup;

		if (val < HFP_CALLSETUP_IDLE || val > HFP_CALLSETUP_ALERTING)
			return;
		cancel_ring_timeout(app);
		app->val_callsetup = (enum hfp_callsetup_state)val;
		if (val == HFP_CALLSETUP_INCOMING && prev != HFP_CALLSETUP_INCOMING) {
			if (app->val_call == HFP_CALL_IDLE)
				route_ring_to_speaker(app);
			run_call_hook(app, "incoming");
		} else if (val == HFP_CALLSETUP_IDLE && prev != HFP_CALLSETUP_IDLE &&
			   app->val_call == HFP_CALL_IDLE) {
			app->caller_id[0] = '\0';
			restore_ring_output(app);
			run_call_hook(app, "ended");
		} else if (val >= HFP_CALLSETUP_DIALING &&
			   prev < HFP_CALLSETUP_DIALING) {
			emit_hfp_state(app); /* "outgoing" */
		}
	} else if (idx == app->cind.callheld) {
		if (val < HFP_CALLHELD_NONE || val > HFP_CALLHELD_HELD)
			return;
		app->val_callheld = (enum hfp_callheld_state)val;
	}
}

static bool parse_ciev_pair(const char *s, int *idx, int *val)
{
	char *end;
	long a, b;

	errno = 0;
	a = strtol(s, &end, 10);
	if (end == s || errno == ERANGE || a < 0 || a > 255)
		return false;
	while (*end == ' ')
		end++;
	if (*end != ',')
		return false;
	s = end + 1;
	errno = 0;
	b = strtol(s, &end, 10);
	if (end == s || errno == ERANGE || b < 0 || b > 255)
		return false;
	*idx = (int)a;
	*val = (int)b;
	return true;
}

static void handle_at_line(struct hfp_app *app, const char *line)
{
	if (!line[0])
		return;
	LOG("[hfp RX] %s", line);

	if (strncmp(line, "+BRSF:", 6) == 0) {
		app->ag_features = (unsigned int)strtoul(line + 6, NULL, 10);
		LOG("[hfp] AG features=0x%x (codec_neg=%d)",
		    app->ag_features,
		    (app->ag_features & AG_FEAT_CODEC_NEG) ? 1 : 0);
	} else if (strncmp(line, "+CIND:", 6) == 0) {
		const char *rest = line + 6;

		while (*rest == ' ')
			rest++;
		if (strchr(rest, '(')) {
			parse_cind_map(app, rest);
		} else {
			int idx = 1;
			const char *p = rest;
			char *end;

			while (*p) {
				long v = strtol(p, &end, 10);

				if (end == p)
					break;
				if (v >= 0 && v <= 255)
					apply_indicator(app, idx, (int)v);
				idx++;
				p = end;
				while (*p == ',' || *p == ' ')
					p++;
			}
		}
	} else if (strncmp(line, "+CIEV:", 6) == 0) {
		int idx, val;

		if (parse_ciev_pair(line + 6, &idx, &val))
			apply_indicator(app, idx, val);
	} else if (strncmp(line, "+BCS:", 5) == 0) {
		char *end;
		long codec;

		errno = 0;
		codec = strtol(line + 5, &end, 10);
		/* Only CVSD (1) is usable over INT_BT_SCO 8 kHz; re-advertise otherwise */
		queue_at(app, (end != line + 5 && errno == 0 && codec == 1)
				      ? "AT+BCS=1" : "AT+BAC=1");
	} else if (strncmp(line, "+CLIP:", 6) == 0) {
		const char *q1 = strchr(line + 6, '"');
		const char *q2 = q1 ? strchr(q1 + 1, '"') : NULL;

		if (q1 && q2 && q2 > q1 + 1) {
			const char *src = q1 + 1;
			size_t n = (size_t)(q2 - q1 - 1);
			size_t i, j = 0;

			if (n >= sizeof(app->caller_id))
				n = sizeof(app->caller_id) - 1;
			for (i = 0; i < n && j < sizeof(app->caller_id) - 1; i++) {
				char c = src[i];

				if ((c >= '0' && c <= '9') || c == '+' ||
				    c == '*' || c == '#')
					app->caller_id[j++] = c;
			}
			app->caller_id[j] = '\0';
			emit_hfp_state(app);
		}
	} else if (strncmp(line, "+VGS:", 5) == 0) {
		int volume;

		if (parse_hfp_volume(line + 5, &volume)) {
			alsa_bridge_set_vgs(app->bridge, volume);
			emit_audio_state(app);
		}
	} else if (strncmp(line, "+VGM:", 5) == 0) {
		int volume;

		if (parse_hfp_volume(line + 5, &volume)) {
			alsa_bridge_set_vgm(app->bridge, volume);
			emit_audio_state(app);
		}
	} else if (strcmp(line, "RING") == 0) {
		if (app->val_call == HFP_CALL_IDLE) {
			if (app->val_callsetup == HFP_CALLSETUP_IDLE) {
				app->val_callsetup = HFP_CALLSETUP_INCOMING;
				route_ring_to_speaker(app);
			}
			/* Expire RING state if the AG omits +CIEV callsetup */
			if (app->cind.callsetup == 0) {
				cancel_ring_timeout(app);
				app->ring_timeout_id = g_timeout_add_seconds(
					RING_EXPIRE_SECONDS, on_ring_timeout, app);
			}
		}
		run_call_hook(app, "ring");
	} else if (strcmp(line, "OK") == 0 || strcmp(line, "ERROR") == 0 ||
		   strncmp(line, "+CME ERROR:", 11) == 0) {
		bool ok = (strcmp(line, "OK") == 0);

		if (app->at_timeout_id) {
			g_source_remove(app->at_timeout_id);
			app->at_timeout_id = 0;
		}
		if (app->at_inflight) {
			app->at_timeout_us = 0;
			if (strncmp(app->at_current, "AT+BRSF=", 8) == 0) {
				struct alsa_bridge_cfg cfg;
				char at[32];

				if (!ok) {
					LOG("[hfp] AT+BRSF rejected (%s), dropping RFCOMM",
					    line);
					app->at_inflight = false;
					close_rfcomm(app);
					return;
				}
				alsa_bridge_get_cfg(app->bridge, &cfg);
				if (app->ag_features & AG_FEAT_CODEC_NEG)
					queue_at(app, "AT+BAC=1");
				queue_at(app, "AT+CIND=?");
				queue_at(app, "AT+CIND?");
				queue_at(app, "AT+CMER=3,0,0,1");
				if (app->ag_features & AG_FEAT_3WAY)
					queue_at(app, "AT+CHLD=?");
				queue_at(app, "AT+CLIP=1");
				queue_at(app, "AT+CMEE=1");
				snprintf(at, sizeof(at), "AT+VGS=%d", cfg.vgs_level);
				queue_at(app, at);
				snprintf(at, sizeof(at), "AT+VGM=%d", cfg.vgm_level);
				queue_at(app, at);
			} else if (strncmp(app->at_current, "AT+CMER=", 8) == 0) {
				if (!ok) {
					LOG("[hfp] AT+CMER rejected (%s), dropping RFCOMM",
					    line);
					app->at_inflight = false;
					close_rfcomm(app);
					return;
				}
				if (!(app->ag_features & AG_FEAT_3WAY)) {
					app->slc_ready = true;
					LOG("[hfp] SLC established");
					emit_hfp_state(app);
				}
			} else if (strcmp(app->at_current, "AT+CHLD=?") == 0 &&
				   !app->slc_ready) {
				if (!ok)
					LOG("[hfp] AT+CHLD=? returned %s, continuing",
					    line);
				app->slc_ready = true;
				LOG("[hfp] SLC established");
				emit_hfp_state(app);
			}
			app->at_inflight = false;
			pump_at_queue(app);
		} else if (app->at_timeout_us > 0 &&
			   g_get_monotonic_time() - app->at_timeout_us <
				   2 * G_USEC_PER_SEC) {
			LOG("[hfp] ignoring late %s after timeout", line);
			app->at_timeout_us = 0;
		}
	}
}

static guint watch_fd(int fd, GIOCondition cond, GIOFunc cb, gpointer data)
{
	GIOChannel *ch = g_io_channel_unix_new(fd);
	guint id;

	g_io_channel_set_close_on_unref(ch, FALSE);
	id = g_io_add_watch(ch, cond, cb, data);
	g_io_channel_unref(ch);
	return id;
}

static void close_sco(struct hfp_app *app)
{
	if (app->bridge_watch_id) {
		g_source_remove(app->bridge_watch_id);
		app->bridge_watch_id = 0;
	}
	if (app->sco_watch_id) {
		g_source_remove(app->sco_watch_id);
		app->sco_watch_id = 0;
	}
	if (app->sco_fd >= 0) {
		close(app->sco_fd);
		app->sco_fd = -1;
	}
	alsa_bridge_stop(app->bridge);
}

static void close_rfcomm(struct hfp_app *app)
{
	close_sco(app);
	cancel_ring_timeout(app);
	if (app->at_timeout_id) {
		g_source_remove(app->at_timeout_id);
		app->at_timeout_id = 0;
	}
	if (app->rfcomm_tx_watch_id) {
		g_source_remove(app->rfcomm_tx_watch_id);
		app->rfcomm_tx_watch_id = 0;
	}
	if (app->rfcomm_watch_id) {
		g_source_remove(app->rfcomm_watch_id);
		app->rfcomm_watch_id = 0;
	}
	if (app->rfcomm_fd >= 0) {
		close(app->rfcomm_fd);
		app->rfcomm_fd = -1;
	}
	app->rx_len = 0;
	app->at_head = app->at_tail = 0;
	app->at_inflight = false;
	app->at_current[0] = '\0';
	app->at_tx_len = 0;
	app->at_tx_off = 0;
	app->at_timeout_us = 0;
	app->ag_features = 0;
	app->slc_ready = false;
	memset(&app->cind, 0, sizeof(app->cind));
	if (app->val_call == HFP_CALL_ACTIVE ||
	    app->val_callsetup != HFP_CALLSETUP_IDLE) {
		app->caller_id[0] = '\0';
		restore_ring_output(app);
		run_call_hook(app, "ended");
	}
	app->val_call = HFP_CALL_IDLE;
	app->val_callsetup = HFP_CALLSETUP_IDLE;
	app->val_callheld = HFP_CALLHELD_NONE;
	app->device_path[0] = app->peer_addr[0] = app->caller_id[0] = '\0';
	emit_hfp_state(app);
}

static gboolean on_rfcomm_io(GIOChannel *src, GIOCondition cond, gpointer user_data)
{
	struct hfp_app *app = user_data;
	int fd = g_io_channel_unix_get_fd(src);

	if (cond & G_IO_IN) {
		size_t start = 0;
		ssize_t n;

		n = read(fd, app->rx_buf + app->rx_len,
			 sizeof(app->rx_buf) - 1 - app->rx_len);
		if (n <= 0) {
			if (n < 0 && (errno == EAGAIN || errno == EINTR))
				goto check_hup;
			LOG("[hfp] RFCOMM EOF/read err: %s",
			    n == 0 ? "EOF" : strerror(errno));
			close_rfcomm(app);
			return G_SOURCE_REMOVE;
		}
		app->rx_len += (size_t)n;
		app->rx_buf[app->rx_len] = '\0';

		for (size_t i = 0; i < app->rx_len; i++) {
			if (app->rx_buf[i] == '\r' || app->rx_buf[i] == '\n') {
				app->rx_buf[i] = '\0';
				if (i > start)
					handle_at_line(app, app->rx_buf + start);
				/* A handler (e.g. AT+BRSF error) may have closed RFCOMM */
				if (app->rfcomm_fd < 0)
					return G_SOURCE_REMOVE;
				start = i + 1;
			}
		}
		if (start > 0) {
			size_t rem = app->rx_len - start;

			memmove(app->rx_buf, app->rx_buf + start, rem);
			app->rx_len = rem;
		} else if (app->rx_len >= sizeof(app->rx_buf) - 1) {
			app->rx_len = 0;
		}
	}

check_hup:
	if (cond & (G_IO_HUP | G_IO_ERR | G_IO_NVAL)) {
		LOG("[hfp] RFCOMM disconnected");
		close_rfcomm(app);
		return G_SOURCE_REMOVE;
	}
	return G_SOURCE_CONTINUE;
}

static gboolean on_sco_conn_io(GIOChannel *src, GIOCondition cond, gpointer user_data)
{
	struct hfp_app *app = user_data;
	int fd = g_io_channel_unix_get_fd(src);

	if (cond & G_IO_IN) {
		uint8_t discard[256];
		ssize_t n = recv(fd, discard, sizeof(discard), MSG_DONTWAIT);
		if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK)) {
			LOG("[sco] connection closed");
			close_sco(app);
			return G_SOURCE_REMOVE;
		}
	}
	if (cond & (G_IO_HUP | G_IO_ERR | G_IO_NVAL)) {
		LOG("[sco] connection HUP/ERR");
		close_sco(app);
		return G_SOURCE_REMOVE;
	}
	return G_SOURCE_CONTINUE;
}

/* Restart the audio bridge if a worker died or the initial start failed */
static gboolean on_bridge_watchdog(gpointer user_data)
{
	struct hfp_app *app = user_data;
	bool failed = alsa_bridge_failed(app->bridge);

	if (alsa_bridge_is_running(app->bridge) && !failed)
		return G_SOURCE_CONTINUE;
	if (app->bridge_restarts >= BRIDGE_MAX_RESTARTS) {
		LOG("[sco] audio bridge still down after %d restarts, giving up",
		    BRIDGE_MAX_RESTARTS);
		app->bridge_watch_id = 0;
		return G_SOURCE_REMOVE;
	}
	app->bridge_restarts++;
	LOG("[sco] audio bridge %s, restarting (%d/%d)",
	    failed ? "failed" : "not running", app->bridge_restarts,
	    BRIDGE_MAX_RESTARTS);
	alsa_bridge_stop(app->bridge);
	if (alsa_bridge_start(app->bridge) < 0)
		LOG("[sco] audio bridge restart failed");
	return G_SOURCE_CONTINUE;
}

static void attach_sco_fd(struct hfp_app *app, int fd)
{
	close_sco(app);
	app->sco_fd = fd;
	app->sco_watch_id = watch_fd(
		fd, G_IO_IN | G_IO_HUP | G_IO_ERR | G_IO_NVAL, on_sco_conn_io, app);
	if (alsa_bridge_start(app->bridge) < 0)
		LOG("[sco] failed to start ALSA INT_BT_SCO bridge");
	app->bridge_restarts = 0;
	app->bridge_watch_id = g_timeout_add_seconds(1, on_bridge_watchdog, app);
}

static gboolean on_sco_accept(GIOChannel *src, GIOCondition cond, gpointer user_data)
{
	struct hfp_app *app = user_data;
	struct bt_sockaddr_sco peer;
	socklen_t plen = sizeof(peer);
	char peer_str[18];
	int cfd;

	if (cond & (G_IO_ERR | G_IO_NVAL)) {
		app->sco_listen_watch_id = 0;
		return G_SOURCE_REMOVE;
	}

	cfd = accept4(g_io_channel_unix_get_fd(src), (struct sockaddr *)&peer,
		      &plen, SOCK_CLOEXEC | SOCK_NONBLOCK);
	if (cfd < 0) {
		if (errno != EAGAIN && errno != EINTR)
			LOG("[sco] accept failed: %s", strerror(errno));
		return G_SOURCE_CONTINUE;
	}

	snprintf(peer_str, sizeof(peer_str), "%02X:%02X:%02X:%02X:%02X:%02X",
		 peer.sco_bdaddr[5], peer.sco_bdaddr[4], peer.sco_bdaddr[3],
		 peer.sco_bdaddr[2], peer.sco_bdaddr[1], peer.sco_bdaddr[0]);

	if (!app->slc_ready || app->rfcomm_fd < 0) {
		LOG("[sco] rejected SCO from %s: SLC not up", peer_str);
		close(cfd);
		return G_SOURCE_CONTINUE;
	}

	if (strcmp(peer_str, app->peer_addr) != 0) {
		LOG("[sco] rejected SCO from %s (expected %s)", peer_str,
		    app->peer_addr);
		close(cfd);
		return G_SOURCE_CONTINUE;
	}

	LOG("[sco] accepted incoming eSCO from %s (fd=%d)", peer_str, cfd);
	/* Keep SCO fd open without writing to avoid btqcomsmd -EILSEQ (-84) */
	attach_sco_fd(app, cfd);
	return G_SOURCE_CONTINUE;
}

static int setup_sco_listener(struct hfp_app *app)
{
	struct bt_sockaddr_sco addr = { .sco_family = AF_BLUETOOTH };
	int fd = socket(AF_BLUETOOTH, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC,
			BTPROTO_SCO);

	if (fd < 0) {
		int err = errno;
		LOG("[sco] socket(BTPROTO_SCO) failed: %s", strerror(err));
		return -err;
	}
	if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 ||
	    listen(fd, 4) < 0) {
		int err = errno;
		LOG("[sco] bind/listen failed: %s", strerror(err));
		close(fd);
		return -err;
	}

	app->sco_listen_fd = fd;
	app->sco_listen_watch_id =
		watch_fd(fd, G_IO_IN | G_IO_ERR | G_IO_NVAL, on_sco_accept, app);
	LOG("[sco] listening on BTPROTO_SCO");
	return 0;
}

static void extract_mac_from_dev_path(const char *path, char *out, size_t sz)
{
	const char *p = strstr(path, "dev_");
	size_t i = 0;

	if (!p) {
		snprintf(out, sz, "unknown");
		return;
	}
	p += 4;
	while (*p && *p != '/' && i + 1 < sz) {
		out[i++] = (*p == '_') ? ':' : (char)toupper((unsigned char)*p);
		p++;
	}
	out[i] = '\0';
}

static void handle_profile_method(GDBusConnection *conn, const gchar *sender,
				  const gchar *obj_path, const gchar *iface_name,
				  const gchar *method_name, GVariant *parameters,
				  GDBusMethodInvocation *invocation,
				  gpointer user_data)
{
	struct hfp_app *app = user_data;
	(void)conn;
	(void)obj_path;
	(void)iface_name;

	/* The bus policy lets several groups send Profile1; only BlueZ may */
	if (!sender || !app->bluez_owner[0] ||
	    strcmp(sender, app->bluez_owner) != 0) {
		LOG("[bluez] rejected %s from %s", method_name,
		    sender ? sender : "(null)");
		g_dbus_method_invocation_return_error(
			invocation, G_DBUS_ERROR, G_DBUS_ERROR_ACCESS_DENIED,
			"Only org.bluez may call this method");
		return;
	}

	if (strcmp(method_name, "Release") == 0) {
		LOG("[bluez] Profile1.Release called");
		close_rfcomm(app);
		g_dbus_method_invocation_return_value(invocation, NULL);
	} else if (strcmp(method_name, "RequestDisconnection") == 0) {
		const gchar *dev = NULL;
		g_variant_get(parameters, "(&o)", &dev);
		LOG("[bluez] RequestDisconnection(%s)", dev ? dev : "");
		if (!dev || strcmp(dev, app->device_path) != 0) {
			g_dbus_method_invocation_return_error(
				invocation, G_DBUS_ERROR, G_DBUS_ERROR_INVALID_ARGS,
				"Unknown device");
			return;
		}
		close_rfcomm(app);
		g_dbus_method_invocation_return_value(invocation, NULL);
	} else if (strcmp(method_name, "NewConnection") == 0) {
		const gchar *dev = NULL;
		gint32 fd_idx = -1;
		GVariant *props = NULL;
		GDBusMessage *msg = g_dbus_method_invocation_get_message(invocation);
		GUnixFDList *fd_list = g_dbus_message_get_unix_fd_list(msg);
		GError *err = NULL;
		char brsf[32];
		int fd, flags;

		g_variant_get(parameters, "(&oh@a{sv})", &dev, &fd_idx, &props);
		if (props)
			g_variant_unref(props);

		if (!fd_list) {
			g_dbus_method_invocation_return_error(
				invocation, G_IO_ERROR, G_IO_ERROR_FAILED,
				"Missing FD list");
			return;
		}
		if (fd_idx < 0 || fd_idx >= g_unix_fd_list_get_length(fd_list)) {
			g_dbus_method_invocation_return_error(
				invocation, G_DBUS_ERROR, G_DBUS_ERROR_INVALID_ARGS,
				"Bad fd index");
			return;
		}
		fd = g_unix_fd_list_get(fd_list, fd_idx, &err);
		if (fd < 0) {
			g_dbus_method_invocation_return_error(
				invocation, G_IO_ERROR, G_IO_ERROR_FAILED,
				"Cannot get RFCOMM fd: %s",
				err ? err->message : "unknown");
			g_clear_error(&err);
			return;
		}

		close_rfcomm(app);
		app->rfcomm_fd = fd;
		snprintf(app->device_path, sizeof(app->device_path), "%s",
			 dev ? dev : "");
		extract_mac_from_dev_path(app->device_path, app->peer_addr,
					  sizeof(app->peer_addr));

		flags = fcntl(fd, F_GETFL, 0);
		if (flags >= 0)
			fcntl(fd, F_SETFL, flags | O_NONBLOCK);

		app->rfcomm_watch_id = watch_fd(
			fd, G_IO_IN | G_IO_HUP | G_IO_ERR | G_IO_NVAL,
			on_rfcomm_io, app);

		LOG("[bluez] NewConnection dev=%s peer=%s fd=%d",
		    app->device_path, app->peer_addr, fd);
		g_dbus_method_invocation_return_value(invocation, NULL);

		/*
		 * Initiate HFP 1.7 SLC. Codec negotiation (bit 7) is enabled in
		 * HF_BRSF_FEATURES so we can advertise CVSD-only via AT+BAC=1,
		 * matching HF_SDP_FEATURES (wideband omitted).
		 */
		emit_hfp_state(app);
		emit_audio_state(app);
		snprintf(brsf, sizeof(brsf), "AT+BRSF=%d", HF_BRSF_FEATURES);
		queue_at(app, brsf);
	}
}

static void register_bluez_profile(struct hfp_app *app)
{
	GVariantBuilder b;
	GVariant *res;
	GError *err = NULL;

	g_variant_builder_init(&b, G_VARIANT_TYPE("a{sv}"));
	g_variant_builder_add(&b, "{sv}", "Name", g_variant_new_string("Handsfree"));
	g_variant_builder_add(&b, "{sv}", "AutoConnect", g_variant_new_boolean(TRUE));
	g_variant_builder_add(&b, "{sv}", "RequireAuthentication", g_variant_new_boolean(TRUE));
	g_variant_builder_add(&b, "{sv}", "RequireAuthorization", g_variant_new_boolean(FALSE));
	g_variant_builder_add(&b, "{sv}", "Version", g_variant_new_uint16(0x0107));
	g_variant_builder_add(&b, "{sv}", "Features", g_variant_new_uint16(HF_SDP_FEATURES));

	res = g_dbus_connection_call_sync(
		app->sys_bus, "org.bluez", "/org/bluez",
		"org.bluez.ProfileManager1", "RegisterProfile",
		g_variant_new("(os@a{sv})", PROFILE_OBJ_PATH, HFP_HF_UUID,
			      g_variant_builder_end(&b)),
		NULL, G_DBUS_CALL_FLAGS_NONE, 5000, NULL, &err);
	if (!res) {
		LOG("[bluez] RegisterProfile failed (is WirePlumber hfp_hf disabled?): %s",
		    err ? err->message : "unknown");
		g_clear_error(&err);
	} else {
		g_variant_unref(res);
		LOG("[bluez] Registered HFP-HF profile (%s)", HFP_HF_UUID);
	}
}

static void on_bluez_appeared(GDBusConnection *conn, const gchar *name,
			      const gchar *owner, gpointer user_data)
{
	struct hfp_app *app = user_data;
	(void)conn;
	(void)name;
	g_strlcpy(app->bluez_owner, owner ? owner : "", sizeof(app->bluez_owner));
	register_bluez_profile(app);
}

static void on_bluez_vanished(GDBusConnection *conn, const gchar *name,
			      gpointer user_data)
{
	struct hfp_app *app = user_data;
	(void)conn;
	(void)name;
	app->bluez_owner[0] = '\0';
	close_rfcomm(app);
}

static void handle_ctl_cmd(struct hfp_app *app, const char *cmdline, char *reply,
			   size_t reply_sz)
{
	static const struct {
		const char *cmd;
		const char *at;
	} at_cmds[] = {
		{ "answer", "ATA" },
		{ "hangup", "AT+CHUP" },
		{ "redial", "AT+BLDN" },
		{ "sco-open", "AT+BCC" },
	};
	char cmd[256];
	size_t cmd_len;
	char *arg;
	int idx;

	snprintf(cmd, sizeof(cmd), "%s", cmdline);
	cmd[strcspn(cmd, "\r\n")] = '\0';
	cmd_len = strlen(cmd);
	while (cmd_len > 0 && (cmd[cmd_len - 1] == ' ' || cmd[cmd_len - 1] == '\t'))
		cmd[--cmd_len] = '\0';
	arg = strchr(cmd, ' ');
	if (arg) {
		*arg++ = '\0';
		while (*arg == ' ' || *arg == '\t')
			arg++;
	}

	if (strcmp(cmd, "status") == 0) {
		struct alsa_bridge_cfg cfg;
		alsa_bridge_get_cfg(app->bridge, &cfg);
		snprintf(reply, reply_sz,
			 "connected=%d slc=%d sco=%d bridge=%d bridge_failed=%d peer=%s call=%d callsetup=%d callheld=%d caller=%s output=%s mic=%s vgs=%d vgm=%d mute=%d aec=%d ns=%d\n",
			 app->rfcomm_fd >= 0, app->slc_ready,
			 app->sco_fd >= 0, alsa_bridge_is_running(app->bridge),
			 alsa_bridge_failed(app->bridge),
			 app->peer_addr[0] ? app->peer_addr : "-",
			 app->val_call, app->val_callsetup, app->val_callheld,
			 app->caller_id[0] ? app->caller_id : "-",
			 output_names[cfg.output_mode],
			 mic_names[cfg.mic_source], cfg.vgs_level,
			 cfg.vgm_level, cfg.muted, cfg.enable_aec,
			 cfg.enable_ns);
		return;
	}

	for (size_t i = 0; i < G_N_ELEMENTS(at_cmds); i++) {
		if (strcmp(cmd, at_cmds[i].cmd) == 0) {
			if (app->rfcomm_fd < 0) {
				snprintf(reply, reply_sz, "ERR not connected\n");
			} else {
				queue_at(app, at_cmds[i].at);
				snprintf(reply, reply_sz, "OK %s\n", at_cmds[i].at);
			}
			return;
		}
	}

	idx = lookup_name(output_names, G_N_ELEMENTS(output_names), cmd);
	if (idx >= 0) {
		enum hfp_output_mode mode = (enum hfp_output_mode)idx;

		if (mode != OUTPUT_HEADPHONES)
			app->saved_output_mode = mode;
		alsa_bridge_set_output_mode(app->bridge, mode);
		emit_audio_state(app);
		snprintf(reply, reply_sz, "OK %s\n", output_names[idx]);
	} else if (strcmp(cmd, "dial") == 0 && arg && arg[0]) {
		if (app->rfcomm_fd < 0) {
			snprintf(reply, reply_sz, "ERR not connected\n");
		} else if (arg[strspn(arg, "0123456789*#+")] != '\0' ||
			   strlen(arg) > 32) {
			snprintf(reply, reply_sz, "ERR invalid number\n");
		} else {
			char at[64];

			snprintf(at, sizeof(at), "ATD%s;", arg);
			queue_at(app, at);
			snprintf(reply, reply_sz, "OK %s\n", at);
		}
	} else if (strcmp(cmd, "mic") == 0 && arg) {
		idx = lookup_name(mic_names, G_N_ELEMENTS(mic_names), arg);
		if (idx < 0) {
			snprintf(reply, reply_sz, "ERR invalid mic source\n");
			return;
		}
		alsa_bridge_set_mic_source(app->bridge, (enum hfp_mic_source)idx);
		snprintf(reply, reply_sz, "OK mic %s\n", mic_names[idx]);
	} else if (strcmp(cmd, "mute") == 0 || strcmp(cmd, "unmute") == 0) {
		bool m = (cmd[0] == 'm');
		alsa_bridge_set_mute(app->bridge, m);
		emit_audio_state(app);
		snprintf(reply, reply_sz, "OK %s\n", m ? "muted" : "unmuted");
	} else if ((strcmp(cmd, "vgs") == 0 || strcmp(cmd, "vgm") == 0) && arg) {
		bool is_vgs = (cmd[2] == 's');
		int v;
		if (!parse_hfp_volume(arg, &v)) {
			snprintf(reply, reply_sz, "ERR invalid volume\n");
			return;
		}
		if (is_vgs)
			alsa_bridge_set_vgs(app->bridge, v);
		else
			alsa_bridge_set_vgm(app->bridge, v);
		emit_audio_state(app);
		if (app->rfcomm_fd >= 0) {
			char at[32];
			snprintf(at, sizeof(at), "AT+VG%c=%d", is_vgs ? 'S' : 'M', v);
			queue_at(app, at);
		}
		snprintf(reply, reply_sz, "OK %s=%d\n", cmd, v);
	} else if (strcmp(cmd, "dsp") == 0 && arg) {
		bool aec = strstr(arg, "noaec") == NULL;
		bool ns = strstr(arg, "nons") == NULL;
		alsa_bridge_set_dsp(app->bridge, aec, ns);
		snprintf(reply, reply_sz, "OK aec=%d ns=%d\n", aec, ns);
	} else {
		snprintf(reply, reply_sz, "ERR unknown command\n");
	}
}

static gboolean on_ctl_accept(GIOChannel *src, GIOCondition cond, gpointer user_data)
{
	struct hfp_app *app = user_data;
	struct timeval tv = { .tv_sec = 0, .tv_usec = 50000 };
	char buf[256] = { 0 }, reply[512];
	int cfd;
	ssize_t n;

	if (cond & (G_IO_ERR | G_IO_NVAL)) {
		app->ctl_watch_id = 0;
		return G_SOURCE_REMOVE;
	}

	cfd = accept4(g_io_channel_unix_get_fd(src), NULL, NULL, SOCK_CLOEXEC);
	if (cfd < 0)
		return G_SOURCE_CONTINUE;

	/* Never let a silent client block the main loop */
	setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
	setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

	n = read(cfd, buf, sizeof(buf) - 1);
	if (n > 0) {
		buf[n] = '\0';
		handle_ctl_cmd(app, buf, reply, sizeof(reply));
		(void)write(cfd, reply, strlen(reply));
	}
	close(cfd);
	return G_SOURCE_CONTINUE;
}

static int setup_ctl_socket(struct hfp_app *app)
{
	struct sockaddr_un addr = { .sun_family = AF_UNIX };
	mode_t old_umask;
	int fd;

	unlink(app->ctl_sock_path);
	fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
	if (fd < 0)
		return -errno;

	snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", app->ctl_sock_path);
	old_umask = umask(0007);
	if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 ||
	    listen(fd, 8) < 0) {
		int err = errno;
		umask(old_umask);
		close(fd);
		return -err;
	}
	umask(old_umask);
	chmod(app->ctl_sock_path, 0660);

	app->ctl_listen_fd = fd;
	app->ctl_watch_id =
		watch_fd(fd, G_IO_IN | G_IO_ERR | G_IO_NVAL, on_ctl_accept, app);
	return 0;
}

#define JACK_EVDEV_PATH "/dev/input/by-path/platform-7702000.sound-event"

static void apply_jack_state(struct hfp_app *app, bool inserted)
{
	struct alsa_bridge_cfg cfg;

	alsa_bridge_get_cfg(app->bridge, &cfg);
	if (inserted) {
		if (cfg.output_mode != OUTPUT_HEADPHONES)
			app->saved_output_mode = cfg.output_mode;
		alsa_bridge_set_output_mode(app->bridge, OUTPUT_HEADPHONES);
		emit_audio_state(app);
		LOG("[jack] wired headset plugged in -> output=headphones");
	} else if (cfg.output_mode == OUTPUT_HEADPHONES) {
		alsa_bridge_set_output_mode(app->bridge, app->saved_output_mode);
		emit_audio_state(app);
		LOG("[jack] wired headset unplugged -> output=%s",
		    output_names[app->saved_output_mode]);
	}
}

static void sync_jack_switch(struct hfp_app *app, int fd, bool only_if_inserted)
{
	unsigned long sw_bits[(SW_MAX + 8 * sizeof(unsigned long)) /
			      (8 * sizeof(unsigned long))] = { 0 };

	if (ioctl(fd, EVIOCGSW(sizeof(sw_bits)), sw_bits) >= 0) {
		bool inserted = (sw_bits[SW_HEADPHONE_INSERT /
					 (8 * sizeof(unsigned long))] >>
				 (SW_HEADPHONE_INSERT %
				  (8 * sizeof(unsigned long)))) & 1UL;
		if (!only_if_inserted || inserted)
			apply_jack_state(app, inserted);
	}
}

static gboolean on_jack_io(GIOChannel *src, GIOCondition cond, gpointer user_data)
{
	struct hfp_app *app = user_data;
	int fd = g_io_channel_unix_get_fd(src);
	struct input_event ev;

	if (cond & (G_IO_HUP | G_IO_ERR | G_IO_NVAL)) {
		app->jack_watch_id = 0;
		return G_SOURCE_REMOVE;
	}

	while (read(fd, &ev, sizeof(ev)) == (ssize_t)sizeof(ev)) {
		if (ev.type == EV_SYN && ev.code == SYN_DROPPED) {
			sync_jack_switch(app, fd, false);
		} else if (ev.type == EV_SW && ev.code == SW_HEADPHONE_INSERT) {
			apply_jack_state(app, ev.value != 0);
		} else if (ev.type == EV_KEY && ev.code == KEY_MEDIA && ev.value == 1) {
			if (app->rfcomm_fd >= 0) {
				if (app->val_callsetup == HFP_CALLSETUP_INCOMING)
					queue_at(app, "ATA");
				else if (app->val_call == HFP_CALL_ACTIVE ||
					 app->val_callsetup > HFP_CALLSETUP_INCOMING)
					queue_at(app, "AT+CHUP");
			}
		}
	}
	return G_SOURCE_CONTINUE;
}

static void setup_jack_listener(struct hfp_app *app)
{
	int fd = open(JACK_EVDEV_PATH, O_RDONLY | O_NONBLOCK | O_CLOEXEC);

	if (fd < 0) {
		LOG("[jack] open %s failed: %s", JACK_EVDEV_PATH, strerror(errno));
		return;
	}
	app->jack_fd = fd;
	app->jack_watch_id =
		watch_fd(fd, G_IO_IN | G_IO_HUP | G_IO_ERR | G_IO_NVAL, on_jack_io, app);

	sync_jack_switch(app, fd, true);
	LOG("[jack] monitoring wired headset jack on %s", JACK_EVDEV_PATH);
}

static int send_ctl_cli(const char *sock_path, int argc, char **argv, int start)
{
	struct sockaddr_un addr = { .sun_family = AF_UNIX };
	struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
	char cmd[256], buf[512];
	size_t cmd_len = 0, sent = 0;
	int fd;
	ssize_t n;

	if (!sock_path[0]) {
		LOG("XDG_RUNTIME_DIR unset or too long, cannot reach nokia-bt-hfp");
		return 1;
	}

	for (int i = start; i < argc; i++) {
		int w = snprintf(cmd + cmd_len, sizeof(cmd) - cmd_len, "%s%s",
				 i > start ? " " : "", argv[i]);
		if (w < 0 || (size_t)w >= sizeof(cmd) - cmd_len) {
			LOG("Command too long (max %zu bytes)", sizeof(cmd) - 2);
			return 1;
		}
		cmd_len += (size_t)w;
	}
	if (cmd_len + 2 > sizeof(cmd)) {
		LOG("Command too long (max %zu bytes)", sizeof(cmd) - 2);
		return 1;
	}
	cmd[cmd_len++] = '\n';
	cmd[cmd_len] = '\0';

	fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0) {
		perror("socket");
		return 1;
	}
	setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
	setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
	snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", sock_path);
	if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
		perror("connect nokia-bt-hfp");
		close(fd);
		return 1;
	}
	while (sent < cmd_len) {
		ssize_t w = write(fd, cmd + sent, cmd_len - sent);
		if (w < 0) {
			if (errno == EINTR)
				continue;
			perror("write nokia-bt-hfp");
			close(fd);
			return 1;
		}
		sent += (size_t)w;
	}
	while ((n = read(fd, buf, sizeof(buf) - 1)) > 0) {
		buf[n] = '\0';
		fputs(buf, stdout);
	}
	if (n < 0)
		perror("read nokia-bt-hfp");
	close(fd);
	return n < 0 ? 1 : 0;
}

static gboolean on_quit_signal(gpointer user_data)
{
	g_main_loop_quit(user_data);
	return G_SOURCE_CONTINUE;
}

int main(int argc, char **argv)
{
	struct hfp_app app = {
		.rfcomm_fd = -1,
		.sco_fd = -1,
		.sco_listen_fd = -1,
		.ctl_listen_fd = -1,
		.jack_fd = -1,
	};
	struct alsa_bridge_cfg bcfg = {
		.output_mode = OUTPUT_EARPIECE,
		.mic_source = MIC_DUAL,
		.vgs_level = 12,
		.vgm_level = 12,
		.enable_aec = true,
		.enable_ns = true,
	};
	const GDBusInterfaceVTable vtable = { .method_call = handle_profile_method };
	GDBusNodeInfo *introspection = NULL;
	GError *err = NULL;
	guint sigint_id = 0, sigterm_id = 0;
	int ret = 1;

	get_ctl_sock_path(app.ctl_sock_path, sizeof(app.ctl_sock_path));
	if (app.ctl_sock_path[0] == '\0')
		LOG("XDG_RUNTIME_DIR unset or too long, control socket disabled");

	for (int i = 1; i < argc; i++) {
		int idx;
		if (strcmp(argv[i], "--ctl") == 0 && i + 1 < argc) {
			return send_ctl_cli(app.ctl_sock_path, argc, argv, i + 1);
		} else if (strncmp(argv[i], "--", 2) == 0 &&
			   (idx = lookup_name(output_names, G_N_ELEMENTS(output_names),
					      argv[i] + 2)) >= 0) {
			bcfg.output_mode = (enum hfp_output_mode)idx;
		} else if (strcmp(argv[i], "--mic") == 0 && i + 1 < argc) {
			idx = lookup_name(mic_names, G_N_ELEMENTS(mic_names), argv[++i]);
			if (idx < 0) {
				LOG("Invalid mic source: %s (expected dual|amic1|amic3)",
				    argv[i]);
				return 1;
			}
			bcfg.mic_source = (enum hfp_mic_source)idx;
		} else if (strcmp(argv[i], "--no-aec") == 0) {
			bcfg.enable_aec = false;
		} else if (strcmp(argv[i], "--no-ns") == 0) {
			bcfg.enable_ns = false;
		} else if (strcmp(argv[i], "--verbose") == 0) {
			bcfg.verbose = true;
		} else {
			LOG("Usage: %s [--earpiece|--speaker|--headphones] [--mic dual|amic1|amic3] [--no-aec] [--no-ns] [--verbose]",
			    argv[0]);
			LOG("       %s --ctl status|answer|hangup|redial|dial <num>|sco-open|earpiece|speaker|headphones|mic dual|amic1|amic3|mute|unmute|vgs <0-15>|vgm <0-15>",
			    argv[0]);
			return 1;
		}
	}

	app.saved_output_mode =
		(bcfg.output_mode == OUTPUT_HEADPHONES) ? OUTPUT_EARPIECE : bcfg.output_mode;
	app.bridge = alsa_bridge_create(&bcfg);
	if (!app.bridge) {
		LOG("Failed to initialize msm8916 ALSA bridge");
		return 1;
	}
	setup_jack_listener(&app);

	app.sys_bus = g_bus_get_sync(G_BUS_TYPE_SYSTEM, NULL, &err);
	if (!app.sys_bus) {
		LOG("Failed to connect to system D-Bus: %s",
		    err ? err->message : "unknown");
		goto out;
	}

	introspection = g_dbus_node_info_new_for_xml(profile_xml, &err);
	if (!introspection) {
		LOG("XML error: %s", err ? err->message : "unknown");
		goto out;
	}

	app.reg_id = g_dbus_connection_register_object(
		app.sys_bus, PROFILE_OBJ_PATH, introspection->interfaces[0],
		&vtable, &app, NULL, &err);
	g_dbus_node_info_unref(introspection);
	if (app.reg_id == 0) {
		LOG("Register object failed: %s", err ? err->message : "unknown");
		goto out;
	}

	if (setup_sco_listener(&app) < 0)
		goto out;
	/* An empty path would bind a world-reachable abstract socket */
	if (app.ctl_sock_path[0] && setup_ctl_socket(&app) < 0)
		LOG("[ctl] failed to bind %s", app.ctl_sock_path);

	app.loop = g_main_loop_new(NULL, FALSE);
	sigint_id = g_unix_signal_add(SIGINT, on_quit_signal, app.loop);
	sigterm_id = g_unix_signal_add(SIGTERM, on_quit_signal, app.loop);
	signal(SIGPIPE, SIG_IGN);

	app.bluez_watch_id = g_bus_watch_name_on_connection(
		app.sys_bus, "org.bluez", G_BUS_NAME_WATCHER_FLAGS_NONE,
		on_bluez_appeared, on_bluez_vanished, &app, NULL);

	LOG("[main] nokia-bt-hfp started (ctl=%s)",
	    app.ctl_sock_path[0] ? app.ctl_sock_path : "disabled");
	g_main_loop_run(app.loop);
	LOG("[main] shutting down");
	ret = 0;

out:
	g_clear_error(&err);
	close_rfcomm(&app);
	if (app.sys_bus && app.bluez_owner[0]) {
		GVariant *unreg = g_dbus_connection_call_sync(
			app.sys_bus, "org.bluez", "/org/bluez",
			"org.bluez.ProfileManager1", "UnregisterProfile",
			g_variant_new("(o)", PROFILE_OBJ_PATH),
			NULL, G_DBUS_CALL_FLAGS_NONE, 1000, NULL, NULL);
		if (unreg)
			g_variant_unref(unreg);
	}
	if (sigint_id)
		g_source_remove(sigint_id);
	if (sigterm_id)
		g_source_remove(sigterm_id);
	if (app.sco_listen_watch_id)
		g_source_remove(app.sco_listen_watch_id);
	if (app.sco_listen_fd >= 0)
		close(app.sco_listen_fd);
	if (app.ctl_watch_id)
		g_source_remove(app.ctl_watch_id);
	if (app.ctl_listen_fd >= 0) {
		close(app.ctl_listen_fd);
		unlink(app.ctl_sock_path);
	}
	if (app.jack_watch_id)
		g_source_remove(app.jack_watch_id);
	if (app.jack_fd >= 0)
		close(app.jack_fd);
	if (app.bluez_watch_id)
		g_bus_unwatch_name(app.bluez_watch_id);
	if (app.reg_id)
		g_dbus_connection_unregister_object(app.sys_bus, app.reg_id);
	if (app.sys_bus)
		g_object_unref(app.sys_bus);
	if (app.loop)
		g_main_loop_unref(app.loop);
	alsa_bridge_destroy(app.bridge);
	return ret;
}
