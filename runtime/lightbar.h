// The DualSense lightbar as a health warning (runtime/lightbar.c): red blinking at one heart or less, then orange and
// green by the fraction of MaxLife.
#pragma once
#include <stdint.h>

// Once per present (boot.c rt_frame_presented): reads the player's live Life and MaxLife and sets the lightbar. One
// heart or less blinks red; above that the color is orange up to two thirds of MaxLife and green beyond. now_ns is a
// monotonic host time.
void lightbar_present(uint64_t now_ns);
