"""Fixtures for the components HIL tests: the components.Add messages the
broker sends after checkin, while the DUT runs its app loop. They add the
same components as the checkin componentAdds tests, with the same helpers
(../component_adds.py), which need the i2c, pixels and uart tests'
helpers on sys.path, and the i2c tests' fixtures (sensor_types,
component_definition, from i2c/conftest.py), which pytest only gives to
tests under i2c/.
"""

import importlib.util
import sys
from pathlib import Path

FIRMWARE_DIR = Path(__file__).resolve().parent.parent
I2C_DIR = FIRMWARE_DIR / "i2c"
for helpers_dir in (I2C_DIR, FIRMWARE_DIR / "pixels", FIRMWARE_DIR / "uart"):
    if str(helpers_dir) not in sys.path:
        sys.path.insert(0, str(helpers_dir))

# i2c/conftest.py under its own name, so it doesn't clash with the
# conftest modules pytest loads
_spec = importlib.util.spec_from_file_location("i2c_conftest",
                                               I2C_DIR / "conftest.py")
_i2c_conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_i2c_conftest)

sensor_types = _i2c_conftest.sensor_types
component_definition = _i2c_conftest.component_definition
