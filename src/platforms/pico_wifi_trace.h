/*!
 * @file pico_wifi_trace.h
 *
 * DO NOT MERGE: WiFi connect / DHCP timing trace for Pico W / Pico 2 W
 * (adafruit/Adafruit_Wippersnapper_Arduino#1122).
 *
 * Built only with -DWS_PICO_WIFI_TRACE (the *_trace PlatformIO envs), which
 * also pass -Wl,--wrap=cyw43_send_ethernet so every frame sent, including
 * the DHCP DISCOVER lwIP sends from inside WiFi.begin*(), is seen. Received
 * frames are seen by wrapping the netif's input once it exists.
 *
 * MIT license, all text here must be included in any redistribution.
 */
#ifndef PICO_WIFI_TRACE_H
#define PICO_WIFI_TRACE_H

#if defined(WS_PICO_WIFI_TRACE) && defined(PICO_CYW43_SUPPORTED)
#include <Arduino.h>

void wsTraceStart(const char *tag);
void wsTraceMark(const char *tag);
void wsTraceDump();

#define WS_TRACE_START(tag) wsTraceStart(tag) ///< Start timing a connect
#define WS_TRACE_MARK(tag) wsTraceMark(tag)   ///< Log a phase
#define WS_TRACE_DUMP() wsTraceDump()         ///< Print DHCP packets
#else
#define WS_TRACE_START(tag) ///< Trace disabled
#define WS_TRACE_MARK(tag)  ///< Trace disabled
#define WS_TRACE_DUMP()     ///< Trace disabled
#endif

#endif // PICO_WIFI_TRACE_H
