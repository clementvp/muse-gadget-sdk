# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Compile the Core2 v1.1 build's PMU identity check against a fake I2C bus.

The Core2 v1.0 (AXP192) and v1.1 (AXP2101) answer at the same I2C address, so the v1.1 firmware on a
v1.0 would write the wrong registers. The v1.1 build's init() reads the chip ID (register 0x03) before
any write and refuses to go on if it isn't the AXP2101's. The v1.0 build has no check: it is as it was."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "components/muse/boards/board_m5stack_core2.c"


def function(source, name):
    match = re.search(r"static (?:unsigned|int|void|esp_err_t) ?" + name + r"\([^)]*\)\n\{", source)
    start = match.start()
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


HARNESS = r'''
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_NOT_SUPPORTED 0x106
#define ESP_RETURN_ON_ERROR(x, tag, msg) do { esp_err_t e_ = (x); if (e_ != ESP_OK) return e_; } while (0)
#define ESP_LOGE(tag, ...) ((void)(tag), ++logged_errors)
#define pdMS_TO_TICKS(ms) (ms)
static void vTaskDelay(int ticks) { (void)ticks; }
static const char *TAG = "board";
static int logged_errors;
%(ids)s
static void *s_axp;

/* The bus: register 0x03 answers `chip_id` after `nacks` failed transfers. It has no write call at all: the
 * check must not need one. */
static int nacks, reads;
static uint8_t chip_id;
static int i2c_master_transmit_receive(void *dev, const uint8_t *w, size_t wn, uint8_t *out, size_t len, int timeout) {
    (void)dev; (void)timeout;
    assert(wn == 1 && w[0] == 0x03 && len == 1);
    ++reads;
    if (nacks > 0) { --nacks; return -1; }
    *out = chip_id;
    return ESP_OK;
}
%(functions)s
static void reset(uint8_t id, int n) { chip_id = id; nacks = n; reads = logged_errors = 0; }
int main(void) {
    const uint8_t other = AXP_ID == 0x4A ? 0x03 : 0x4A;
    reset(AXP_ID, 0);                                   /* the PMU this firmware is for */
    assert(pmu_identity_check() == ESP_OK && reads == 1 && logged_errors == 0);
    reset(other, 0);                                    /* the other generation: refuse, say why, read it once */
    assert(pmu_identity_check() == ESP_ERR_NOT_SUPPORTED && reads == 1 && logged_errors == 1);
    reset(0xFF, 0);                                     /* neither */
    assert(pmu_identity_check() == ESP_ERR_NOT_SUPPORTED);
    reset(AXP_ID, 1);                                   /* one NACK is no wrong chip */
    assert(pmu_identity_check() == ESP_OK && reads == 2);
    reset(AXP_ID, 2);
    assert(pmu_identity_check() == ESP_OK && reads == 3);
    reset(AXP_ID, 3);                                   /* three NACKs: the read failed, the chip isn't judged */
    assert(pmu_identity_check() == -1 && reads == 3 && logged_errors == 0);
    puts("ok");
    return 0;
}
'''


class Core2PmuIdentity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        board = BOARD.read_text()
        ids = re.search(r"^#define AXP_ID_REG .*?(?=^#endif)", board, re.M | re.S)[0]
        ids = "\n".join(line for line in ids.splitlines() if not line.startswith("#define PMU_KEY_EVERY"))
        ids = re.search(r"^#define AXP_TIMEOUT_MS .*", board, re.M)[0] + "\n" + ids
        source = HARNESS % {
            "ids": ids,
            "functions": "\n".join(function(board, name) for name in ("axp_read", "pmu_identity_check")),
        }
        cls.source = Path(cls.tmp.name) / "identity.c"
        cls.source.write_text(source)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_axp2101_build_wants_id_0x4a(self):
        cc = shlex.split(os.environ.get("CC", "cc"))
        binary = self.source.with_suffix(".2101")
        subprocess.run([*cc, "-std=c11", "-Wall", "-Wextra", "-Werror", str(self.source), "-o", str(binary)], check=True)
        done = subprocess.run([str(binary)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("ok", done.stdout)

    def test_the_id_is_the_one_m5unified_checks(self):
        self.assertRegex(BOARD.read_text(), r"#define AXP_ID 0x4A")

    def test_the_axp192_build_is_left_as_it_was(self):
        # Nothing of the check, or of the AXP2101's helper, is compiled into the v1.0 build.
        board = BOARD.read_text()
        for name in ("init", "safe_display_off"):
            v10 = function(board, name).split("\n#else\n", 1)[1]
            for word in ("pmu_identity_check", "muse_pmu", "AXP_ID"):
                self.assertNotIn(word, v10, f"{word} in the v1.0 branch of {name}()")
        self.assertRegex(board, r"#if CONFIG_BSP_PMU_AXP2101\n/\*\n \* Both generations")
        self.assertRegex(board, r"#if CONFIG_BSP_PMU_AXP2101\n#include \"muse_pmu.h\"\n#endif")

    def test_the_check_runs_before_any_other_pmu_write_in_init(self):
        board = BOARD.read_text()
        init = function(board, "init")
        check = init.index("pmu_identity_check()")
        for write in ("muse_pmu_init(", "pmu_setup_axp2101(", "0x82", "axp_write_masked("):
            self.assertGreater(init.index(write), check, write)

    def test_safe_mode_checks_the_chip_before_it_writes(self):
        # SAFE mode calls safe_display_off() before init(), so a firmware for the other PMU, which init() refuses,
        # reaches it too: it must not write to the wrong chip.
        board = BOARD.read_text()
        off = function(board, "safe_display_off")
        check = off.index("pmu_identity_check()")
        for write in ("bsp_display_backlight_off(", "axp_write_masked("):
            self.assertGreater(off.index(write), check, write)


if __name__ == "__main__":
    unittest.main()
