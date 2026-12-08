/*!
 * @file pico_wifi_trace.cpp
 *
 * DO NOT MERGE: WiFi connect / DHCP timing trace for Pico W / Pico 2 W
 * (adafruit/Adafruit_Wippersnapper_Arduino#1122). See pico_wifi_trace.h.
 *
 * MIT license, all text here must be included in any redistribution.
 */
#include "pico_wifi_trace.h"

#if defined(WS_PICO_WIFI_TRACE) && defined(PICO_CYW43_SUPPORTED)
#include "wippersnapper.h"
#include <WiFi.h>
#include <lwip/dhcp.h>
#include <lwip/netif.h>
#include <lwip/pbuf.h>
extern "C" {
#include <cyw43.h>
}

/*! @brief One DHCP packet seen on the WiFi interface. */
struct WsTraceEvent {
  uint32_t ms;     ///< millis() when seen
  char dir;        ///< '>' sent, '<' received
  uint8_t type;    ///< DHCP message type (option 53)
  uint32_t xid;    ///< Transaction ID
  uint32_t yiaddr; ///< "Your" IP address
};
static WsTraceEvent ws_trace_ring[32];               ///< Not yet printed
static volatile uint8_t ws_trace_head = 0;           ///< Next slot to write
static volatile uint8_t ws_trace_tail = 0;           ///< Next slot to print
static netif_input_fn ws_trace_orig_input = nullptr; ///< Wrapped input
static volatile uint32_t ws_trace_tx_frames = 0;     ///< Frames sent
static volatile uint32_t ws_trace_connect_start = 0; ///< _connect() start

/*!
    @brief  Records the frame if it is a DHCP packet.
    @param  f    Ethernet frame.
    @param  len  Frame length.
    @param  dir  '>' sent, '<' received.
*/
static void wsTraceRecord(const uint8_t *f, size_t len, char dir) {
  if (f == nullptr || len < 14 + 20 + 8 + 244)
    return;
  if (f[12] != 0x08 || f[13] != 0x00) // IPv4
    return;
  const uint8_t *ip = f + 14;
  uint16_t ihl = (ip[0] & 0x0f) * 4;
  if (ip[9] != 17 || len < 14u + ihl + 8 + 244) // UDP
    return;
  const uint8_t *udp = ip + ihl;
  uint16_t sp = (udp[0] << 8) | udp[1];
  uint16_t dp = (udp[2] << 8) | udp[3];
  if (!((sp == 67 && dp == 68) || (sp == 68 && dp == 67)))
    return;
  const uint8_t *b = udp + 8;
  size_t blen = len - (14 + ihl + 8);
  uint8_t type = 0;
  for (size_t i = 240; i + 1 < blen;) {
    uint8_t code = b[i];
    if (code == 255)
      break;
    if (code == 0) {
      i++;
      continue;
    }
    uint8_t olen = b[i + 1];
    if (code == 53 && olen >= 1 && i + 2 < blen) {
      type = b[i + 2];
      break;
    }
    i += 2 + olen;
  }
  uint8_t next = (ws_trace_head + 1) & 31;
  if (next == ws_trace_tail)
    return; // full, drop
  WsTraceEvent &e = ws_trace_ring[ws_trace_head];
  e.ms = millis();
  e.dir = dir;
  e.type = type;
  e.xid = ((uint32_t)b[4] << 24) | ((uint32_t)b[5] << 16) |
          ((uint32_t)b[6] << 8) | b[7];
  e.yiaddr = ((uint32_t)b[16] << 24) | ((uint32_t)b[17] << 16) |
             ((uint32_t)b[18] << 8) | b[19];
  ws_trace_head = next;
}

extern "C" int __real_cyw43_send_ethernet(cyw43_t *self, int itf, size_t len,
                                          const void *buf, bool is_pbuf);
/*!
    @brief  Linker wrap (-Wl,--wrap=cyw43_send_ethernet): records DHCP
            packets sent, then sends the frame.
    @param  self     CYW43 state.
    @param  itf      Interface.
    @param  len      Frame length.
    @param  buf      Frame, or a pbuf chain when is_pbuf.
    @param  is_pbuf  True when buf is a pbuf.
    @return The real cyw43_send_ethernet()'s result.
*/
extern "C" int __wrap_cyw43_send_ethernet(cyw43_t *self, int itf, size_t len,
                                          const void *buf, bool is_pbuf) {
  ws_trace_tx_frames++;
  if (is_pbuf) {
    const struct pbuf *p = (const struct pbuf *)buf;
    wsTraceRecord((const uint8_t *)p->payload, p->len, '>');
  } else {
    wsTraceRecord((const uint8_t *)buf, len, '>');
  }
  return __real_cyw43_send_ethernet(self, itf, len, buf, is_pbuf);
}

/*!
    @brief  Netif input wrapper that records DHCP packets received.
    @param  p    Received frame.
    @param  nif  Netif.
    @return The wrapped input's result.
*/
static err_t wsTraceInput(struct pbuf *p, struct netif *nif) {
  if (p != nullptr)
    wsTraceRecord((const uint8_t *)p->payload, p->len, '<');
  return ws_trace_orig_input(p, nif);
}

/*!
    @brief  The WiFi station netif, if it exists.
    @return The netif, or nullptr.
*/
static struct netif *wsTraceNetif() {
  for (struct netif *n = netif_list; n != nullptr; n = n->next) {
    if (n->hwaddr_len == 6)
      return n;
  }
  return nullptr;
}

/*!
    @brief  Prints the recorded DHCP packets.
*/
void wsTraceDump() {
  static const char *names[] = {"?",       "DISCOVER", "OFFER",
                                "REQUEST", "DECLINE",  "ACK",
                                "NAK",     "RELEASE",  "INFORM"};
  while (ws_trace_tail != ws_trace_head) {
    WsTraceEvent e = ws_trace_ring[ws_trace_tail];
    ws_trace_tail = (ws_trace_tail + 1) & 31;
    WS_PRINTER.printf(
        "[dhcp %7lu ms] %c %-8s xid=%08lx yiaddr=%u.%u.%u.%u\n",
        (unsigned long)e.ms, e.dir, e.type <= 8 ? names[e.type] : "?",
        (unsigned long)e.xid, (unsigned)(e.yiaddr >> 24),
        (unsigned)(e.yiaddr >> 16) & 0xff, (unsigned)(e.yiaddr >> 8) & 0xff,
        (unsigned)e.yiaddr & 0xff);
  }
}

/*!
    @brief  Prints a timestamped WiFi/DHCP state line, after any recorded
            DHCP packets, and wraps the netif's input once it exists.
    @param  tag  Phase being logged.
*/
void wsTraceMark(const char *tag) {
  struct netif *n = wsTraceNetif();
  if (n != nullptr && n->input != wsTraceInput) {
    ws_trace_orig_input = n->input;
    n->input = wsTraceInput;
  }
  wsTraceDump();
  int dstate = -1, dtries = -1;
  if (n != nullptr && netif_dhcp_data(n) != nullptr) {
    dstate = netif_dhcp_data(n)->state;
    dtries = netif_dhcp_data(n)->tries;
  }
  uint8_t mac[6] = {0};
  WiFi.macAddress(mac);
  uint32_t now = millis();
  WS_PRINTER.printf(
      "[wifi %7lu ms] %-18s +%6lu status=%d link=%d join=0x%04lx "
      "dhcp=%d/%d tx=%lu mac=%02x%02x%02x%02x%02x%02x ip=%s\n",
      (unsigned long)now, tag,
      (unsigned long)(ws_trace_connect_start ? now - ws_trace_connect_start
                                             : 0),
      (int)WiFi.status(), cyw43_wifi_link_status(&cyw43_state, CYW43_ITF_STA),
      (unsigned long)cyw43_state.wifi_join_state, dstate, dtries,
      (unsigned long)ws_trace_tx_frames, mac[0], mac[1], mac[2], mac[3], mac[4],
      mac[5], WiFi.localIP().toString().c_str());
  WS_PRINTER.flush();
}

/*!
    @brief  Marks the start of a connect, later lines show the time since.
    @param  tag  Phase being logged.
*/
void wsTraceStart(const char *tag) {
  ws_trace_connect_start = millis();
  wsTraceMark(tag);
}

#endif // WS_PICO_WIFI_TRACE && PICO_CYW43_SUPPORTED
