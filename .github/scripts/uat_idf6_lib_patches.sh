#!/usr/bin/env bash
# UAT ONLY (arduino-esp32 4.0.0 / ESP-IDF 6.1). No stand-in patches any more:
# - Arduino_GFX: upstream 1.7.0 from the Library Manager (installed by
#   ci-arduino) has the ESP-IDF 6 SPI, i80 (LCD8) and RGB panel fixes.
# - Adafruit SPIFlash: 5.1.3 from the Library Manager (installed by ci-arduino).
# - Adafruit TinyUSB: master, cloned by the workflow, unpatched (has the
#   ESP-IDF 6 device gate fix, db3913d3 / 27422100).
# This step only records what was installed before the build.
set -euo pipefail
LIBS=/home/runner/Arduino/libraries
if [ -d "$LIBS/Adafruit_TinyUSB_Arduino" ]; then
  echo "UAT libs: TinyUSB master $(git -C "$LIBS/Adafruit_TinyUSB_Arduino" rev-parse --short HEAD) ($(grep ^version= "$LIBS/Adafruit_TinyUSB_Arduino/library.properties")), unpatched"
fi
echo "UAT libs: OneWireNg $(git -C "$LIBS/OneWireNg" rev-parse --short HEAD 2>/dev/null || echo none)"
for d in GFX_Library_for_Arduino Adafruit_SPIFlash; do
  [ -d "$LIBS/$d" ] && echo "UAT libs: WARNING $d already present before ci-arduino's lib install"
done
true
