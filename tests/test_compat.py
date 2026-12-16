"""Cross-module compatibility checks, run after every upstream merge.

Upstream and our fork edit the same modules, and a merge that keeps one side
of a file can leave the other side calling something that no longer exists.
Each of those has crashed the printer at boot before. These checks catch the
mismatch statically, with the standard library only (no Klipper needed):

    python -m unittest discover -s tests -v
"""

import ast
import dataclasses
import subprocess
import math
import types
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTRAS = ROOT / "extras"
sys.path.insert(0, str(EXTRAS))

import box_protocol  # noqa: E402


def parse(name):
    path = EXTRAS / name
    return ast.parse(path.read_text(), filename=str(path))


def chain(node):
    """Dotted name of an attribute chain, e.g. self.change_engine.change."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def accessed(tree, prefix):
    """Attribute names read on `prefix` (a dotted name such as self.box)."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and chain(node.value) == prefix:
            found.add(node.attr)
    return found


def class_members(tree, class_name):
    """Methods, class attributes and self.<x> assignments of a class."""
    for cls in ast.walk(tree):
        if isinstance(cls, ast.ClassDef) and cls.name == class_name:
            break
    else:
        raise AssertionError("class %s not found" % class_name)
    members = set()
    for node in ast.walk(cls):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            members.add(node.name)
        elif isinstance(node, ast.Attribute) and chain(node.value) == "self":
            if isinstance(node.ctx, ast.Store):
                members.add(node.attr)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            members.add(node.id)
    for base in cls.bases:
        base_name = getattr(base, "id", getattr(base, "attr", None))
        if base_name:
            for extra_file in EXTRAS.glob("*.py"):
                sub_tree = parse(extra_file.name)
                for sub in ast.walk(sub_tree):
                    if isinstance(sub, ast.ClassDef) and sub.name == base_name:
                        for node in ast.walk(sub):
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                members.add(node.name)
                            elif isinstance(node, ast.Attribute) and chain(node.value) == "self":
                                if isinstance(node.ctx, ast.Store):
                                    members.add(node.attr)
    return members


def function_source(tree, source, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError("function %s not found" % name)


class AutoAddressContract(unittest.TestCase):
    """box_addr.py consumes what box_protocol.py decodes (the `mode` crash)."""

    def test_reply_fields_cover_what_box_addr_reads(self):
        read = accessed(parse("box_addr.py"), "reply")
        fields = {f.name for f in dataclasses.fields(
            box_protocol.AutoAddressReply)}
        self.assertLessEqual(
            read, fields,
            "box_addr.py reads AutoAddressReply attributes that "
            "box_protocol.py does not define: %s" % sorted(read - fields))

    def test_client_methods_cover_what_box_addr_calls(self):
        called = accessed(parse("box_addr.py"), "client")
        methods = class_members(parse("box_protocol.py"), "AutoAddressClient")
        self.assertLessEqual(called, methods, sorted(called - methods))


class BoxInterfaces(unittest.TestCase):
    """box.py and box_change.py call into each other."""

    def test_box_uses_only_existing_change_engine_members(self):
        used = accessed(parse("box.py"), "self.change_engine")
        members = class_members(parse("box_change.py"), "BoxChangeEngine")
        self.assertLessEqual(used, members, sorted(used - members))

    def test_change_engine_uses_only_existing_box_members(self):
        used = accessed(parse("box_change.py"), "self.box")
        members = class_members(parse("box.py"), "Box")
        self.assertLessEqual(used, members, sorted(used - members))

    def test_tool_commands_go_through_select_tool(self):
        """T<n> must use select_tool or BOX_PRINT_START maps are ignored."""
        source_box = (EXTRAS / "box.py").read_text()
        tree_box = ast.parse(source_box)
        body = function_source(tree_box, source_box, "_register_tools")
        self.assertIn("select_tool", body)
        self.assertNotIn("change_engine.change(", body)

        routing_path = EXTRAS / "box_routing.py"
        source_routing = (routing_path if routing_path.exists() else EXTRAS / "box.py").read_text()
        tree_routing = ast.parse(source_routing)
        body = function_source(tree_routing, source_routing, "cmd_set_routing")
        self.assertIn("select_tool", body)
        self.assertNotIn("change_engine.change(", body)


class CommandRegistration(unittest.TestCase):
    """Runs the real registration code, which static checks cannot cover."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        import extras.box as box_module
        self.box_module = box_module

        class FakeGcode:
            def __init__(self):
                self.handlers = {}

            def register_command(self, name, handler, desc=None):
                self.handlers[name] = handler

        engine = type("Engine", (), {
            "parse_flush_volumes": lambda *a: None,
            "capture_pause": lambda *a: None,
            "prepare_resume": lambda *a: None,
            "complete_pause_resume": lambda *a: None})()
        box = object.__new__(box_module.Box)
        box.gcode = FakeGcode()
        box.change_engine = engine
        box._register_commands()
        self.handlers = box.gcode.handlers

    def test_mixin_commands_are_registered(self):
        for name in ("BOX_SET_ROUTING", "BOX_CLEAR_ROUTING",
                     "BOX_SET_DRY_MODE", "BOX_GET_DRY_MODE", "BOX_PAUSE_DRY",
                     "CONTINUE_PAUSE_DRY", "BOX_SET_AUTO_DRY_MODE",
                     "BOX_SET_AUTO_HUMIDITY_MODE", "BOX_CUT_OFFSET",
                     "BOX_PRIME"):
            self.assertIn(name, self.handlers)

    def test_widget_commands_are_guarded(self):
        for name in self.box_module.SAFE_WIDGET_COMMANDS:
            self.assertIn(name, self.handlers, name)
            self.assertEqual(self.handlers[name].__name__, "guarded", name)


class SelfAttributes(unittest.TestCase):
    """Every self.<attr> a class reads must be assigned or defined somewhere
    in it or its in-repo bases. Mixins are checked against their host
    classes elsewhere; classes with Klipper bases are skipped."""

    def test_attributes_read_are_defined(self):
        trees = {p.name: ast.parse(p.read_text()) for p in EXTRAS.glob("*.py")}
        classes = {}
        for tree in trees.values():
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    classes[node.name] = node

        def members(name, seen):
            if name in seen:
                return set(), False
            seen.add(name)
            if name not in classes:
                return set(), True
            node, out, external = classes[name], set(), False
            for sub in ast.walk(node):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.add(sub.name)
                elif (isinstance(sub, ast.Attribute) and chain(sub.value) == "self"
                      and isinstance(sub.ctx, ast.Store)):
                    out.add(sub.attr)
                elif (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                      and sub.func.id == "setattr"):
                    external = True
            for stmt in node.body:
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    out.update(t.id for t in targets if isinstance(t, ast.Name))
            for base in node.bases:
                base_name = getattr(base, "id", getattr(base, "attr", None))
                if base_name in (None, "object"):
                    continue
                sub_members, sub_external = members(base_name, seen)
                out |= sub_members
                external |= sub_external
            return out, external

        problems = []
        for name, node in classes.items():
            if name.endswith("Mixin"):
                continue
            defined, external = members(name, set())
            if external:
                continue
            read = {sub.attr for sub in ast.walk(node)
                    if isinstance(sub, ast.Attribute) and chain(sub.value) == "self"
                    and isinstance(sub.ctx, ast.Load)}
            missing = sorted(a for a in read - defined if not a.startswith("__"))
            if missing:
                problems.append("%s: %s" % (name, ", ".join(missing)))
        self.assertEqual(problems, [])


class CutOffset(unittest.TestCase):
    """BOX_CUT_OFFSET stores a clamped trim and the cut uses it."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        import extras.box as box_module

        class Store:
            def __init__(self):
                self.data = {"runtime": {}}

            def setting(self, name, default=None):
                return self.data["runtime"].get(name, default)

            def set_setting(self, name, value):
                self.data["runtime"][name] = value

            def clear_settings(self, *names):
                for name in names:
                    self.data["runtime"].pop(name, None)

        class Gcode:
            def __init__(self):
                self.lines = []

            def respond_info(self, msg, log=True):
                self.lines.append(msg)

        class Error(Exception):
            pass

        class Cmd:
            def __init__(self, gcode, **params):
                self.params = {k.upper(): str(v) for k, v in params.items()}
                self.gcode = gcode

            def get_command_parameters(self):
                return dict(self.params)

            def get_int(self, name, default=None):
                return int(self.params.get(name, default))

            def get_float(self, name, default=None):
                return float(self.params.get(name, default))

            def error(self, msg):
                return Error(msg)

            def respond_info(self, msg, log=True):
                self.gcode.respond_info(msg)

        self.Cmd, self.Error = Cmd, Error
        box = object.__new__(box_module.Box)
        box.store = Store()
        box.gcode = Gcode()
        box.cut_x = -8.0
        self.box = box

    def run_cmd(self, **params):
        self.box.cmd_cut_offset(self.Cmd(self.box.gcode, **params))

    def test_adjust_set_reset(self):
        self.run_cmd(ADJUST=-0.1)
        self.run_cmd(ADJUST=-0.1)
        self.assertAlmostEqual(self.box.get_cut_offset(), -0.2)
        self.assertAlmostEqual(self.box.effective_cut_x(), -8.2)
        self.run_cmd(OFFSET=0.5)
        self.assertAlmostEqual(self.box.effective_cut_x(), -7.5)
        self.run_cmd(RESET=1)
        self.assertEqual(self.box.get_cut_offset(), 0.0)
        self.assertNotIn("cut_offset_x", self.box.store.data["runtime"])

    def test_out_of_range_rejected(self):
        with self.assertRaises(self.Error):
            self.run_cmd(OFFSET=2.0)
        self.assertEqual(self.box.get_cut_offset(), 0.0)

    def test_bare_call_opens_prompt(self):
        self.box.gcode.lines.clear()
        self.run_cmd()
        self.assertIn("action:prompt_show", self.box.gcode.lines)
        self.run_cmd(CLOSE=1)
        self.assertEqual(self.box.gcode.lines[-1], "action:prompt_end")

    def test_cut_filament_moves_to_trimmed_x(self):
        source = (EXTRAS / "box.py").read_text()
        body = function_source(ast.parse(source), source, "cut_filament")
        self.assertIn("effective_cut_x()", body)
        self.assertNotIn("x=self.cut_x", body)


class ReleaseFiles(unittest.TestCase):
    def test_every_module_compiles(self):
        for path in sorted(EXTRAS.glob("*.py")):
            compile(path.read_text(), str(path), "exec")

    def test_standalone_modules_import(self):
        """Compiling is not enough: module-level code (dataclass defaults,
        constants) runs on import, and a NameError there halts Klipper."""
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        import importlib
        for name in ("motor_control", "box", "box_change", "box_cut_offset",
                     "box_routing", "box_dryer", "box_protocol", "serial_485",
                     "motion_limits"):
            importlib.import_module("extras." + name)

    def test_release_index_is_current(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "release_index.py"),
             "--check"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class BoxErrorStatus(unittest.TestCase):
    """box.errors lists latched faults and hides transient replies."""

    def test_errors_status(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        import importlib
        box = importlib.import_module("extras.box")
        proto = importlib.import_module("extras.box_protocol")
        fake = types.SimpleNamespace(
            fault_episodes={
                1: (proto.STATUS_FEED_TIMEOUT, 3, 0.0, "fatal"),
                2: (proto.STATUS_BUSY, 3, 0.0, "advisory"),
                3: (proto.STATUS_RUNOUT, 3, 0.0, "runout"),
            },
            address_errors=("bus wedged",))
        errors = box.Box._errors_status(fake)
        self.assertEqual([e["box"] for e in errors], [1, None])
        self.assertEqual(errors[0]["status"], "FEED_TIMEOUT")
        self.assertEqual(errors[0]["severity"], "fatal")
        self.assertEqual(errors[1]["detail"], "bus wedged")


class ExternalUnloadWait(unittest.TestCase):
    """An external unload never holds the printer forever on the user."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        import importlib
        self.change = importlib.import_module("extras.box_change")

    def engine(self, detected_after):
        clock = {"t": 0.0}

        def pause(until):
            clock["t"] = until

        reactor = types.SimpleNamespace(
            monotonic=lambda: clock["t"], pause=pause)
        box = types.SimpleNamespace(
            filament_detected=lambda: clock["t"] < detected_after)
        lines = []
        fake = types.SimpleNamespace(
            printer=types.SimpleNamespace(get_reactor=lambda: reactor),
            box=box,
            _info=lambda gcmd, msg: lines.append(msg),
            _check_abort=lambda generation: None)
        return fake, clock

    def test_wait_ends_when_pulled(self):
        fake, clock = self.engine(detected_after=12.0)
        self.change.BoxChangeEngine._wait_for_sensor(
            fake, None, False, self.change.EXTERNAL_REMOVE_WAIT, 0)
        self.assertGreaterEqual(clock["t"], 12.0)

    def test_wait_gives_up(self):
        fake, clock = self.engine(detected_after=float("inf"))
        with self.assertRaisesRegex(RuntimeError, "not pulled out"):
            self.change.BoxChangeEngine._wait_for_sensor(
                fake, None, False, self.change.EXTERNAL_REMOVE_WAIT, 0)
        self.assertLessEqual(
            clock["t"], self.change.EXTERNAL_REMOVE_WAIT + 1.0)

    def test_remove_prompt_closes_itself(self):
        timers, lines, state = [], [], {"detected": True}
        reactor = types.SimpleNamespace(
            monotonic=lambda: 0.0, NEVER=float("inf"),
            register_timer=lambda cb, when: timers.append(cb))
        fake = types.SimpleNamespace(
            printer=types.SimpleNamespace(get_reactor=lambda: reactor),
            gcode=types.SimpleNamespace(
                respond_info=lambda line, log=True: lines.append(line)),
            box=types.SimpleNamespace(
                get_filament_sensor_state=lambda: (state["detected"], None)))
        fake._end_prompt = lambda: self.change.BoxChangeEngine._end_prompt(fake)
        self.change.BoxChangeEngine._show_remove_prompt(fake)
        self.assertTrue(any("prompt_footer_button Done" in l for l in lines))
        self.assertEqual(timers[0](1.0), 1.5)
        state["detected"] = False
        self.assertEqual(timers[0](2.0), float("inf"))
        self.assertEqual(lines[-1], "action:prompt_end")

    def test_unload_waits_with_a_deadline(self):
        source = (EXTRAS / "box_change.py").read_text()
        self.assertNotIn("timeout=None", source)
        # The long extruder pull runs only for an uncut strand.
        pull = source.index('"box_external_pull"')
        self.assertIn("if not cut:", source[pull - 400:pull])


class FirstLayerJudge(unittest.TestCase):
    """FIRST_LAYER_JUDGE waits for the picker and applies its pick."""

    def run_judge(self, picker_output, apply):
        import importlib, tempfile, time
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        mod = importlib.import_module("extras.first_layer")
        script = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
        script.write("print(%r)\n" % picker_output)
        script.close()
        scripts, infos, commands = [], [], {}
        gcode = types.SimpleNamespace(
            register_command=lambda name, fn, desc=None: commands.update({name: fn}),
            run_script_from_command=scripts.append)
        reactor = types.SimpleNamespace(
            monotonic=time.monotonic, pause=lambda until: time.sleep(0.01))
        printer = types.SimpleNamespace(
            get_reactor=lambda: reactor, lookup_object=lambda name: gcode)
        values = {"script": script.name, "python": sys.executable}
        config = types.SimpleNamespace(
            get_printer=lambda: printer,
            get=lambda key, default=None: values.get(key, default),
            getfloat=lambda key, default=None, minval=None: default)
        fl = mod.load_config(config)
        params = {"MATERIAL": "PETG", "STEPS": "-0.03,0,0.03", "BASE": 0.06,
                  "APPLY": apply}
        gcmd = types.SimpleNamespace(
            get=lambda k, default=None: params.get(k, default),
            get_float=lambda k, default=None: float(params.get(k, default)),
            get_int=lambda k, default=None: int(params.get(k, default)),
            respond_info=infos.append)
        commands["FIRST_LAYER_JUDGE"](gcmd)
        return fl, scripts, infos

    def test_applies_the_pick(self):
        fl, scripts, infos = self.run_judge(
            '{"widths": [2.9, 2.8, 2.6], "pick": 2, "problem": null, "value": 0.09}', 1)
        self.assertEqual(scripts, ["SET_GCODE_OFFSET Z=0.090 MOVE=0"])
        self.assertEqual(fl.get_status(0)["last"]["material"], "petg")

    def test_no_pick_keeps_offset(self):
        fl, scripts, infos = self.run_judge(
            '{"widths": [], "pick": null, "problem": "too few pads measured"}', 1)
        self.assertEqual(scripts, [])
        self.assertTrue(any("no pick" in line for line in infos))


class FlowCaptureQuality(unittest.TestCase):
    """The load-cell flow test must refuse to score a garbage capture."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        import importlib
        self.flow = importlib.import_module("extras.prtouch_flow")

    @staticmethod
    def rows(times, values):
        return [(t, v, 0, 0.0, t) for t, v in zip(times, values)]

    def test_clean_capture_passes(self):
        mixin = self.flow.PRTouchFlowMixin
        times = [i / 640.0 for i in range(400)]
        values = [-1097000 + (i % 7) * 100 for i in range(400)]
        rows = self.rows(times, values)
        self.assertGreater(mixin.cadence_fraction(rows, 640), 0.9)
        _flagged, rejected = mixin.reject_outliers(rows)
        self.assertEqual(rejected, 0)

    def test_isolated_spike_is_rejected(self):
        mixin = self.flow.PRTouchFlowMixin
        values = [-1097000] * 50
        values[25] = 4192263
        flagged, rejected = mixin.reject_outliers(
            self.rows([i / 640.0 for i in range(50)], values))
        self.assertEqual(rejected, 1)
        self.assertFalse(flagged[25][5])

    def test_cfs_activity_per_phase(self):
        cfs = [(0.1 * i, 1 if i < 15 else 2, 0.5 * i) for i in range(30)]
        act = self.flow.PRTouchFlowMixin.cfs_activity(
            cfs, [(0.0, 1.0, 2.0), (1.0, 2.0, 12.0), (2.0, 3.0, 2.0)])
        self.assertEqual([a[1] for a in act], [0, 1, 0])
        self.assertAlmostEqual(act[1][2], 4.5)

    @staticmethod
    def square_wave(tau):
        """First-order pressure response to a 2/12/2/12/2 rate schedule."""
        schedule = [(1.0 + k, 2.0 + k, 2.0 if k % 2 == 0 else 12.0)
                    for k in range(5)]
        rows, level, t = [], 0.0, 0.0
        while t < 6.0:
            target = 0.0
            for start, end, rate in schedule:
                if start <= t < end:
                    target = rate * 10000.0
            level += (target - level) * (1.0 - math.exp(-0.0015625 / tau))
            rows.append((t, level, 0, 0.0, t, True))
            t += 0.0015625
        return rows, schedule

    def test_step_lag_shrinks_with_faster_response(self):
        mixin = self.flow.PRTouchFlowMixin
        slow_rise, slow_fall, _ = mixin.step_lag(*self.square_wave(0.08))
        fast_rise, fast_fall, _ = mixin.step_lag(*self.square_wave(0.02))
        self.assertGreater(slow_rise, fast_rise)
        self.assertGreater(slow_fall, fast_fall)
        self.assertGreater(fast_rise, 0.0)

    def test_average_lags(self):
        avg = self.flow.PRTouchFlowMixin.average_lags(
            [(0.02, 0.2), (0.04, 0.1), (0.02, 0.4), (0.04, None)])
        self.assertEqual([p for p, _ in avg], [0.02, 0.04])
        self.assertAlmostEqual(avg[0][1], 0.3)
        self.assertAlmostEqual(avg[1][1], 0.1)

    def test_pa_from_lags(self):
        pick = self.flow.PRTouchFlowMixin.pa_from_lags
        pa, how = pick([(0.02, 0.2), (0.04, 0.1), (0.06, -0.1)])
        self.assertEqual(how, "interpolated")
        self.assertAlmostEqual(pa, 0.05)
        pa, how = pick([(0.02, 0.24), (0.04, 0.15), (0.06, 0.11),
                        (0.08, 0.04)])
        self.assertEqual(how, "extrapolated")
        self.assertTrue(0.08 < pa < 0.11)
        self.assertIsNone(pick([(0.02, 0.1), (0.04, 0.2), (0.06, 0.3)])[0])

    def test_wrong_cadence_is_detected(self):
        # Torn reads: a page of values 5 ms then 0.08 ms apart.
        times, t = [], 0.0
        for i in range(200):
            t += 0.005 if i % 2 else 0.00008
            times.append(t)
        rows = self.rows(times, [-1097000] * 200)
        self.assertLess(
            self.flow.PRTouchFlowMixin.cadence_fraction(rows, 640),
            self.flow.MIN_CADENCE_FRACTION)


if __name__ == "__main__":
    unittest.main()
