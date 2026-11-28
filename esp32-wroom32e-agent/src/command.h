#pragma once
// Command queue + the upstream-compatible HID command DSL.
#include <Arduino.h>
#include <stddef.h>

// A command line is "<decimal-id> <command> [args]". `origin` is 'a' for the
// plain 0000 service and 'c' for the encrypted CLI 0010 service; the reply is
// routed back to whichever link sent it.
struct Command {
  uint32_t id;
  char origin;
  char text[256];
};

// Called from the NimBLE host task (GATT write callback). Never blocks.
bool command_push(char origin, const char *line, size_t n);
// Called from loop(). Returns false if the queue was empty after wait_ms.
bool command_pop(Command &out, uint32_t wait_ms);

// Pops one command, runs it, and sends its reply. Safe to call every loop tick.
void command_process_one(uint32_t wait_ms);

// Timed holds (`press_for MS`) and other deferred work.
void command_poll();

void command_init();

// Exposed for main.cpp's status JSON.
uint32_t command_count();
uint32_t command_error_count();
