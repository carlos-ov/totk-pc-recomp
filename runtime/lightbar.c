// The DualSense lightbar as a health warning (runtime/input.c input_led). Red blinks at one heart or less; above that the
// color follows the fraction of MaxLife: orange up to two thirds, green above it. The red rule is absolute so it means
// the same at any MaxLife; the other two are relative, so a small and a large heart count both use all three colors.
//
// Health is read from the game-data entries the HUD uses, not from a save file. The player actor named "Player" (the
// walk is frame_rate.c player_pos without its position check) points at +0x228 to the component that owns the HUD, whose
// +0x308 is the HUD object. The HUD node at object - 0x20 holds its data block at +8; the player's entries start at
// +0x88 and entries [4] and [5] are Life and MaxLife. Each entry is {u64 vtable, u32 value, u32 hash} and the hashes
// below identify the keys. Life counts quarter-hearts: 4 is one heart, the save's Life 19 with MaxLife 20 shows five
// hearts, the last at three quarters. The offsets and hashes were measured on 1.4.3; a mismatch leaves the lightbar alone.
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "cfg.h"
#include "host.h"
#include "input.h"
#include "layout.h"
#include "lightbar.h"
#include "platform/platform.h"

#define LIFE_HASH 0x31ab5580u       // game-data key "Life"
#define MAX_LIFE_HASH 0xfbe01da1u   // game-data key "MaxLife"
#define LIFE_ENTRY 4
#define MAX_LIFE_ENTRY 5
#define QUARTERS_PER_HEART 4
#define WARN_QUARTERS QUARTERS_PER_HEART
// The 1.4.3 low-health flash measured from the screen: red for about 0.58 s in a 2.03 s cycle (a 30 s capture of
// 23 transitions; the 3.3 s and 5.4 s gaps were missed pulses, not longer normal periods). The lightbar and the
// haptic pulse follow the same cycle, starting when health enters the red level.
#define WARN_PERIOD_NS 2030000000ull
#define WARN_RED_NS 580000000ull
#define WARN_STRONG_NS 120000000ull   // a short stronger thump at the start of the red flash
#define WARN_RELEASE_NS 420000000ull  // the tail of the pulse fades before the flash ends
#define WARN_RUMBLE 0.14f             // shares of the heavy motor, before rumble_strength and rumble_curve
#define WARN_RUMBLE_HEAD 0.10f
#define WARN_RUMBLE_TAIL 0.06f
#define MAX_LIFE_LIMIT (100 * QUARTERS_PER_HEART)   // a sane MaxLife; more is a wrong chain

enum { LED_UNKNOWN = -1, LED_OFF, LED_RED, LED_ORANGE, LED_GREEN };
static int led = LED_UNKNOWN;
static int shown = LED_UNKNOWN;   // the level logged last, -1 before the first health read
static uint64_t red_started;      // when the red level began; the warning cycle is measured from here

static int read_i32(uint64_t a, int32_t *v) { return a && plat_mem_read(a, v, sizeof *v); }
static int read_u64(uint64_t a, uint64_t *v) { return a && plat_mem_read(a, v, sizeof *v); }

// 1.4.3: [main+0x3add238] is the scene module, its +0x1e8 the scene, +0x50 the component count and +0x58 the components;
// component 13 lists the resident actors (+0x20 the count, +0x28 the links, stride 0x70, the actor at link data +0x40,
// its name at +0x218). Same slots as frame_rate.c player_pos.
static uint64_t player_actor(void) {
    uint64_t module, scene, comps, resident, links;
    int32_t count;
    if (!read_u64(MOD_MAIN_BASE + (RT_V143 ? 0x3add238 : RT_V110 ? 0x4630a68 : 0x4728538), &module) || !module ||
        (RT_V110 && !read_u64(module, &module)) ||   // 1.1.0's slot is a GOT entry (frame_rate.c player_pos)
        !read_u64(module + 0x1e8, &scene) || !scene || !read_i32(scene + 0x50, &count) || count < 14 || count > 256 ||
        !read_u64(scene + 0x58, &comps) || !comps || !read_u64(comps + 13 * 8, &resident) || !resident ||
        !read_i32(resident + 0x20, &count) || count < 1 || count > 64 || !read_u64(resident + 0x28, &links))
        return 0;
    for (int i = 0; links && i < count; i++) {
        uint64_t data, actor, name;
        char text[7];
        if (!read_u64(links + (uint64_t)i * 0x70 + 8, &data) || !data || !read_u64(data + 0x40, &actor) || !actor ||
            !read_u64(actor + 0x218, &name) || !name || !plat_mem_read(name, text, sizeof text))
            continue;
        if (!memcmp(text, "Player", sizeof text)) return actor;
    }
    return 0;
}

// The two game-data entries, after the walk from the player actor; 0 if the actor or a link is not there.
static int health_entries(uint64_t *life, uint64_t *max_life) {
    uint64_t actor = player_actor(), comp, obj, block, entries;
    if (!actor || !read_u64(actor + 0x228, &comp) || !comp || !read_u64(comp + 0x308, &obj) || obj < 0x20 ||
        !read_u64(obj - 0x20 + 8, &block) || !block)
        return 0;
    entries = block + 0x88;
    return read_u64(entries + LIFE_ENTRY * 8, life) && read_u64(entries + MAX_LIFE_ENTRY * 8, max_life);
}

// The live Life and MaxLife in quarter-hearts; 1 when both entries carry their keys.
static int health(uint32_t *life, uint32_t *max_life) {
    struct { uint64_t vtable; uint32_t value, hash; } entry;
    uint64_t l, m;
    if (!health_entries(&l, &m) || !plat_mem_read(l, &entry, sizeof entry) || entry.hash != LIFE_HASH) return 0;
    *life = entry.value;
    if (!plat_mem_read(m, &entry, sizeof entry) || entry.hash != MAX_LIFE_HASH) return 0;
    *max_life = entry.value;
    return *max_life > 0 && *max_life <= MAX_LIFE_LIMIT;
}

// TOTK_HEALTH_PERIOD_MS=<n> and TOTK_HEALTH_PHASE_MS=<n>: test knobs, not ini settings. They set the warning
// cycle and delay its pulse by n ms, so the timing can be matched to a capture without a rebuild (read once).
static uint64_t warn_period_ns(void) {
    static uint64_t ns;
    static int read;
    if (!read) {
        read = 1;
        ns = WARN_PERIOD_NS;
        const char *e = cfg_get("TOTK_HEALTH_PERIOD_MS");
        if (e) {
            long v = strtol(e, NULL, 10);
            if (v >= 1000 && v <= 4000) ns = (uint64_t)v * 1000000ull;
        }
    }
    return ns;
}

static uint64_t warn_offset_ns(void) {
    static uint64_t ns;
    static int read;
    if (!read) {
        read = 1;
        const char *e = cfg_get("TOTK_HEALTH_PHASE_MS");
        if (e) {
            long v = strtol(e, NULL, 10);
            if (v > 0) ns = (uint64_t)v * 1000000ull % warn_period_ns();
        }
    }
    return ns;
}

// Only a change reaches SDL: steady colors change on a threshold, the red warning pulses on WARN_PERIOD_NS.
static void led_set(int want) {
    if (want == led) return;
    switch (want) {
    case LED_RED: input_led(255, 0, 0); break;
    case LED_ORANGE: input_led(255, 128, 0); break;
    case LED_GREEN: input_led(0, 255, 0); break;
    default: input_led(0, 0, 0); break;
    }
    led = want;
}

void lightbar_present(uint64_t now_ns) {
    uint32_t life, max_life;
    if (!health(&life, &max_life)) {
        shown = LED_UNKNOWN;
        red_started = 0;
        input_health_pulse(0);
        led_set(LED_OFF);
        return;
    }
    int level = life <= WARN_QUARTERS ? LED_RED
              : (uint64_t)life * 3 > (uint64_t)max_life * 2 ? LED_GREEN : LED_ORANGE;
    if (level != shown) {
        rt_log("lightbar: %s (life %u/%u quarter-hearts)",
               level == LED_RED ? "one heart, blinking red" : level == LED_GREEN ? "green" : "orange", life, max_life);
        shown = level;
        red_started = level == LED_RED ? now_ns : 0;
    }
    if (level == LED_RED) {
        uint64_t period = warn_period_ns(), off = warn_offset_ns();
        uint64_t elapsed = now_ns - red_started;
        uint64_t phase = elapsed >= off ? (elapsed - off) % period : period - (off - elapsed);
        led_set(phase < WARN_RED_NS ? LED_RED : LED_OFF);
        input_health_pulse(phase >= WARN_RED_NS ? 0
                         : phase < WARN_STRONG_NS ? WARN_RUMBLE
                         : phase < WARN_RELEASE_NS ? WARN_RUMBLE_HEAD : WARN_RUMBLE_TAIL);
    } else {
        input_health_pulse(0);
        led_set(level);
    }
}
