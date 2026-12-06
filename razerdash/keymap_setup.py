"""Offer to create a device's keymap when the config names one that doesn't exist.

The example config points each device at a keymap file next to config.yaml,
but nothing creates those files: without one, bindings that name keys
(`1`, `f1`, `m1`, ...) are silently skipped. When a command runs in a
terminal, `offer()` asks, per missing file, whether to copy the bundled
keymap for that model, calibrate it now, or skip.
"""
from __future__ import annotations

import os
import shutil
import types
from importlib import resources

# Bundled keymaps, keyed by a lower-case substring of the device's `match`.
BUNDLED = {
    "blackwidow v4": "blackwidow-v4.yaml",
    "firefly v2": "firefly-v2.yaml",
}


def bundled_keymap(match):
    """The packaged keymap for a device `match` string, or None."""
    m = match.lower()
    for key, filename in BUNDLED.items():
        if key in m:
            path = resources.files("razerdash") / "keymaps" / filename
            return path if path.is_file() else None
    return None


def missing_keymaps(cfg):
    """[(device name, DeviceConfig)] whose configured keymap file is absent."""
    return [(name, d) for name, d in cfg.devices.items()
            if d.keymap and not os.path.exists(d.keymap)]


def named_key_bindings(cfg, device):
    """Names of the bindings on `device` that reference keys by name, i.e.
    the ones that are skipped outright while the keymap is missing."""
    return [b.name for b in cfg.bindings
            if b.device == device and b.key_group.type == "keys"
            and any(isinstance(k, str) for k in b.key_group.keys or [])]


def _copy(src, dst):
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    # "x": never clobber a keymap that appeared since we checked.
    with src.open("rb") as f, open(dst, "xb") as out:
        shutil.copyfileobj(f, out)


def offer(cfg, backend=None, ask=input, calibrate=None) -> int:
    """Prompt for each missing keymap; returns how many were created.

    `ask` and `calibrate` are injectable for tests; `calibrate` defaults to
    the interactive `razerdash calibrate` flow."""
    if calibrate is None:
        from .calibrate import run as calibrate
    created = 0
    for name, d in missing_keymaps(cfg):
        src = bundled_keymap(d.match)
        dev = backend.find_device(d.match) if backend else None

        print(f"\n{name}: keymap {d.keymap} does not exist.")
        users = named_key_bindings(cfg, name)
        if users:
            print("  These bindings name keys and are skipped without it: "
                  + ", ".join(users))
        else:
            print("  Without it, row/column bars also cover the matrix's "
                  "empty cells.")

        choices = {}
        if src is not None:
            choices["c"] = f"copy the bundled {d.match} keymap"
        if dev is not None:
            choices["k"] = f"calibrate now (lights each cell of {dev.name} in turn)"
        choices["s"] = "skip for now"
        default = next(iter(choices))
        for key, text in choices.items():
            print(f"    [{key}] {text}")
        while True:
            try:
                ans = ask(f"  choice [{default}]: ").strip().lower() or default
            except EOFError:
                ans = "s"
            if ans in choices:
                break
            print(f"  please answer one of: {', '.join(choices)}")

        if ans == "c":
            try:
                _copy(src, d.keymap)
            except OSError as e:
                print(f"  could not write {d.keymap}: {e}")
                continue
            created += 1
            print(f"  wrote {d.keymap}. If a key lights in the wrong place, fix "
                  f"it with: razerdash webedit --match '{d.match}' "
                  f"--output {d.keymap}")
        elif ans == "k":
            rc = calibrate(types.SimpleNamespace(match=d.match, output=d.keymap))
            if rc == 0 and os.path.exists(d.keymap):
                created += 1
        else:
            print(f"  skipped. Later: razerdash calibrate --match '{d.match}' "
                  f"--output {d.keymap}")
    return created
