"""Missing-keymap prompt: bundled defaults, choices offered, copy/calibrate/skip,
and the daemon logging a missing keymap once rather than every tick."""
import io
import logging
import os
import sys
import tempfile
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from razerdash import keymap_setup
from razerdash.backend import MockBackend
from razerdash.config import parse_config
from razerdash.daemon import Daemon
from razerdash.keygroup import KeyMap

NAMED = {"name": "digits", "metric": "up",
         "key_group": {"type": "keys", "keys": ["1", "2", "3"]},
         "lighting": {"method": "fill_fixed", "color": "#00ff00"}}
ROW = {"name": "pad-row", "metric": "up", "device": "mousepad",
       "key_group": {"type": "row", "index": 0},
       "lighting": {"method": "fill_fixed", "color": "#ff00ff"}}


def make_cfg(tmp):
    return parse_config({
        "devices": {
            "keyboard": {"match": "BlackWidow V4",
                         "keymap": os.path.join(tmp, "keymap.yaml")},
            "mousepad": {"match": "Firefly V2",
                         "keymap": os.path.join(tmp, "mousepad.yaml")},
        },
        "bindings": [NAMED, ROW]})


def run_offer(cfg, answers, backend=None, calibrate=None):
    prompts, it = [], iter(answers)

    def ask(prompt):
        prompts.append(prompt)
        return next(it)

    buf = io.StringIO()
    with redirect_stdout(buf):
        n = keymap_setup.offer(cfg, backend, ask=ask, calibrate=calibrate)
    return n, prompts, buf.getvalue()


# --- 1. bundled keymaps ship and resolve by device match --------------------
for match in ("BlackWidow V4", "Razer BlackWidow V4", "Firefly V2"):
    src = keymap_setup.bundled_keymap(match)
    assert src is not None and src.is_file(), match
assert keymap_setup.bundled_keymap("Basilisk V3") is None
kb = KeyMap.load(str(keymap_setup.bundled_keymap("BlackWidow V4")))
for key in ("1", "0", "f1", "q", "m1", "m5"):
    kb.resolve_name(key)
print("1. bundled keymaps present and resolvable: OK")

# --- 2. detection: missing files and the bindings they'd skip ---------------
tmp = tempfile.mkdtemp(prefix="razerdash-test-")
cfg = make_cfg(tmp)
assert [n for n, _ in keymap_setup.missing_keymaps(cfg)] == ["keyboard", "mousepad"]
assert keymap_setup.named_key_bindings(cfg, "keyboard") == ["digits"]
assert keymap_setup.named_key_bindings(cfg, "mousepad") == []
print("2. missing keymaps + affected bindings: OK")

# --- 3. default answer copies the bundled keymap; skip leaves no file -------
n, prompts, out = run_offer(cfg, ["", "s"])
assert n == 1, n
assert prompts[0] == "  choice [c]: ", prompts
assert "digits" in out, out                    # names the skipped binding
assert "[k]" not in out                        # no device attached -> no calibrate
assert os.path.isfile(os.path.join(tmp, "keymap.yaml"))
assert not os.path.exists(os.path.join(tmp, "mousepad.yaml"))
assert keymap_setup.missing_keymaps(cfg)[0][0] == "mousepad"
print("3. copy default / skip: OK")

# --- 4. an existing keymap is never offered, so never overwritten -----------
with open(os.path.join(tmp, "keymap.yaml"), "w") as f:
    f.write("cells: [[0, 1]]\nnames: {esc: [0, 1]}\n")
n, prompts, _ = run_offer(cfg, ["s"])
assert n == 0 and len(prompts) == 1            # only the mousepad is asked about
assert KeyMap.load(os.path.join(tmp, "keymap.yaml")).names == {"esc": (0, 1)}
print("4. existing keymap untouched: OK")

# --- 5. calibrate is offered when attached; bad answers re-ask ---------------
tmp2 = tempfile.mkdtemp(prefix="razerdash-test-")
cfg2 = make_cfg(tmp2)
calls = []


def fake_calibrate(args):
    calls.append((args.match, args.output))
    with open(args.output, "w") as f:
        f.write("cells: [[0, 0]]\nnames: {}\n")
    return 0


n, prompts, out = run_offer(cfg2, ["x", "k", "s"], backend=MockBackend(),
                            calibrate=fake_calibrate)
assert "[k]" in out and "please answer one of" in out, out
assert len(prompts) == 3                       # 'x' re-asked, then 'k', then 's'
assert calls == [("BlackWidow V4", os.path.join(tmp2, "keymap.yaml"))], calls
assert n == 1
print("5. calibrate choice + re-prompt on bad answer: OK")

# --- 6. EOF on stdin means skip -----------------------------------------------
tmp3 = tempfile.mkdtemp(prefix="razerdash-test-")


def eof(_prompt):
    raise EOFError


with redirect_stdout(io.StringIO()):
    assert keymap_setup.offer(make_cfg(tmp3), None, ask=eof) == 0
assert not os.listdir(tmp3)
print("6. EOF skips: OK")

# --- 7. daemon logs a missing keymap once, re-arms after a good load ---------
records = []


class _H(logging.Handler):
    def emit(self, r):
        records.append(r.getMessage())


logging.getLogger("razerdash").addHandler(_H())
d = Daemon.__new__(Daemon)
d._keymap_warned = set()
path = os.path.join(tmp3, "late.yaml")
for _ in range(3):
    assert d._keymap(path) is None
assert sum("does not exist" in m for m in records) == 1, records
with open(path, "w") as f:
    f.write("cells: [[0, 0]]\nnames: {}\n")
assert d._keymap(path) is not None
os.remove(path)
d._keymap(path)
assert sum("does not exist" in m for m in records) == 2, records
print("7. daemon warns once per missing keymap: OK")

print("\nall keymap_setup checks passed")
