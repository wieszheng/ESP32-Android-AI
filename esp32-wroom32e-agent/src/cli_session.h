#pragma once
// Upstream esp32agent CLI encrypted session (docs/upstream-cli-protocol.md).
// Single BLE peer, no Wi-Fi slot, no video/audio streams.
#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

void cli_session_begin();
void cli_session_on_frame(const uint8_t *p, size_t n);   // a cli_in write
void cli_session_reset();                                // peer disconnected
bool cli_session_authed();
void cli_session_forget_all();
uint32_t cli_session_pair_left_ms();

// Sealed board -> CLI frames over cli_out (kind 'r' reply, 's' status).
bool cli_session_send_ctrl(char kind, const char *text, size_t n);
