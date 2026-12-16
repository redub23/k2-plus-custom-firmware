# First-layer Z check: judge the toolhead camera's photos of the test pads.
#
# FIRST_LAYER_CAL and START_PRINT print seven pads of touching lines, each at
# a different Z offset, and photograph them. This module runs the picker
# (config/scripts/first_layer_pick.py, which needs Pillow and so runs under
# the system python3, not klippy's) and waits for it inside the G-code
# command, so the macro that follows can read the result from
# printer.first_layer.last and a print can use it before its first layer.
#
# [first_layer]
# script: /mnt/UDISK/printer_data/config/scripts/first_layer_pick.py
# python: /usr/bin/python3
# timeout: 120
#
# FIRST_LAYER_JUDGE MATERIAL=pla BASE=0.0 STEPS=-0.09,...,0.09 [LAYOUT=row]
#                   [APPLY=1]
#   APPLY=1 sets the picked offset with SET_GCODE_OFFSET for the print that
#   follows. With no pick, the offset is left alone and the reason reported.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json
import logging
import subprocess


class FirstLayer:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.script = config.get(
            "script",
            "/mnt/UDISK/printer_data/config/scripts/first_layer_pick.py")
        self.python = config.get("python", "/usr/bin/python3")
        self.timeout = config.getfloat("timeout", 120.0, minval=10.0)
        self.last = {}
        self.gcode.register_command(
            "FIRST_LAYER_JUDGE", self.cmd_FIRST_LAYER_JUDGE,
            desc=self.cmd_FIRST_LAYER_JUDGE_help)

    def get_status(self, eventtime):
        return {"last": dict(self.last)}

    def _run(self, args):
        proc = subprocess.Popen(
            [self.python, self.script] + args,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        deadline = self.reactor.monotonic() + self.timeout
        while proc.poll() is None:
            now = self.reactor.monotonic()
            if now > deadline:
                proc.kill()
                return None, "the picker took longer than %.0f s" % self.timeout
            self.reactor.pause(now + 0.2)
        output = proc.stdout.read().decode("utf-8", "replace")
        for line in reversed(output.strip().splitlines()):
            try:
                return json.loads(line), None
            except ValueError:
                continue
        logging.info("first_layer: picker output: %s", output)
        return None, "the picker failed: %s" % output.strip()[-200:]

    cmd_FIRST_LAYER_JUDGE_help = (
        "Judge the first-layer test photos and pick a Z offset")

    def cmd_FIRST_LAYER_JUDGE(self, gcmd):
        material = gcmd.get("MATERIAL").lower()
        base = gcmd.get_float("BASE")
        steps = gcmd.get("STEPS")
        layout = gcmd.get("LAYOUT", "row")
        apply = gcmd.get_int("APPLY", 0)
        result, problem = self._run(
            ["judge", material, "%.4f" % base, steps, "--layout", layout])
        if result is None:
            result = {"pick": None, "problem": problem, "widths": []}
        result["material"] = material
        result["base"] = base
        self.last = result
        widths = ", ".join(
            "l%d %s" % (i, "?" if w is None else "%.2f" % w)
            for i, w in enumerate(result.get("widths", [])))
        if widths:
            gcmd.respond_info("First-layer pad widths (mm): %s" % widths)
        if result.get("pick") is None:
            gcmd.respond_info(
                "First-layer check: no pick (%s); keeping Z offset %.3f"
                % (result.get("problem"), base))
            return
        gcmd.respond_info(
            "First-layer check: pad l%d, Z offset %.3f (was %.3f)"
            % (result["pick"], result["value"], base))
        if apply:
            self.gcode.run_script_from_command(
                "SET_GCODE_OFFSET Z=%.3f MOVE=0" % result["value"])


def load_config(config):
    return FirstLayer(config)
