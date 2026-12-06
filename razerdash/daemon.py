"""The main render loop."""
from __future__ import annotations

import logging
import os
import signal
import time

from .config import ConfigWatcher
from .context import metric_context
from .keygroup import KeyMap, KeyMapError
from .prometheus import Prometheus
from .render import build_frame
from .sleep import SleepController

log = logging.getLogger("razerdash")

DEFAULT_KEYMAP = os.path.expanduser("~/.config/razerdash/keymap.yaml")
ERROR_COLOR = (255, 0, 0)
# `razerdash calibrate` drops this marker (holding its PID) to make the daemon
# stop drawing so the two don't fight over the keyboard.
PAUSE_FILE = os.path.expanduser("~/.config/razerdash/.calibrating")


class Daemon:
    def __init__(self, watcher: ConfigWatcher, backend, once=False):
        self.watcher = watcher
        self.backend = backend
        self.once = once
        self._stop = False
        self._paused_state = False
        self._sleepctl = None
        self._night_reason = None
        self._sessions = {}  # binding name -> SessionTracker, kept across polls
        self._attached = set()  # config device names seen last tick, for logging
        self._mode_warned = set()  # devices already warned about driver mode
        # Per device: the metric frame last written to it, and the one last
        # reported at INFO -- "drew" is INFO only when they differ, so an
        # animated background or an unchanged bar doesn't log every poll.
        self._sent = {}
        self._logged = {}
        self._keymap_warned = set()  # paths whose load failure is logged

    def stop(self, *_):
        self._stop = True

    def _keymap(self, path):
        """Load a device's keymap, re-read every tick so a newly created or
        edited file is picked up. A failure is logged once per path and
        error, not every tick; a successful load re-arms the warning."""
        if not path:
            return None
        try:
            km = KeyMap.load(path)
        except FileNotFoundError:
            msg = (f"keymap {path} does not exist; named-key bindings are "
                   "skipped and row/column bars span the full matrix. Run "
                   "`razerdash explain` in a terminal to create it")
        except (OSError, KeyMapError) as e:
            msg = f"keymap load failed ({e}); using full rows/columns"
        else:
            self._keymap_warned.discard(path)
            return km
        if path not in self._keymap_warned:
            self._keymap_warned.add(path)
            log.warning("%s", msg)
        return None

    def _find_devices(self, config):
        """Probe every configured device; returns name -> handle for those
        attached, logging the set changes (KVM switches, hot-plug)."""
        handles = {}
        for name, dcfg in config.devices.items():
            h = self.backend.find_device(dcfg.match)
            if h is not None:
                h.pace(dcfg.write_gap, dcfg.min_interval)
                handles[name] = h
        attached = set(handles)
        for name in sorted(attached - self._attached):
            h = handles[name]
            log.info("device %r attached: %s (%dx%d)", name, h.name, h.rows, h.cols)
        for name in sorted(self._attached - attached):
            log.info("device %r detached", name)
            self._mode_warned.discard(name)
            self._sent.pop(name, None)
            self._logged.pop(name, None)
        self._attached = attached
        for name, h in handles.items():
            self._ensure_driver_mode(name, h)
        return handles

    def _ensure_driver_mode(self, name, handle):
        """Blank-keyboard-after-KVM-switch guard: openrazer's move into driver
        mode sometimes doesn't stick on re-attach, and in device mode the
        keyboard ignores custom frames while reporting success. Checked every
        probe (not just on attach transitions) because openrazer can also
        re-init a device without us ever seeing it detach."""
        try:
            got = handle.ensure_driver_mode()
        except OSError as e:
            if name not in self._mode_warned:
                self._mode_warned.add(name)
                log.warning("cannot check driver mode on %r (%s); a KVM "
                            "switch may leave its LEDs dark", name, e)
            return
        if got == "fixed":
            handle.forget()  # the last frame never showed; send it again
            log.info("device %r was in device mode (draws silently ignored -- "
                     "the KVM-switch blackout); re-asserted driver mode", name)
        elif got == "stuck" and name not in self._mode_warned:
            self._mode_warned.add(name)
            log.warning("device %r is stuck in device mode; it needs its "
                        "physical reset (unplug, hold Ctrl+CapsLock+Space, "
                        "plug back in while holding)", name)

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        config = self.watcher.load()
        prom = Prometheus(config.prometheus.url, config.prometheus.timeout)
        ctx = metric_context()
        log.info("started on host %r; polling %s every %.1fs", ctx["host"],
                 config.prometheus.url, config.refresh_interval)

        while not self._stop:
            config = self.watcher.maybe_reload(log)
            prom.base = config.prometheus.url.rstrip("/")
            prom.timeout = config.prometheus.timeout

            handles = self._find_devices(config)
            if not handles:
                # Nothing attached to this machine (KVM elsewhere).
                log.debug("no configured device attached; idling")
                self._sleep(config.idle_interval)
                if self.once:
                    break
                continue

            paused = self._paused()
            if paused != self._paused_state:
                self._paused_state = paused
                log.info("calibration in progress; pausing rendering" if paused
                         else "calibration finished; resuming rendering")
            if paused:
                for device in handles.values():
                    device.forget()  # calibrate drew over it; redraw on resume
                self._sleep(config.idle_interval)
                if self.once:
                    break
                continue

            night = self._night(config)
            if night != self._night_reason:
                if night:
                    log.info("going dark (%s)", night)
                else:
                    log.info("waking (%s over); resuming rendering",
                             self._night_reason)
                self._night_reason = night
            if night:
                for device in handles.values():
                    try:
                        # Written once (identical clears are skipped); a KVM
                        # switch-in is a fresh handle, so it gets cleared too.
                        device.clear()
                    except Exception:
                        pass  # device went away; re-probed next cycle
                # Re-check faster than idle_interval: waking should feel
                # instant when a keypress turns the monitors back on.
                self._sleep(min(config.idle_interval, 2.0))
                if self.once:
                    break
                continue

            frames, summary = {}, []
            for name, device in handles.items():
                keymap = self._keymap(config.devices[name].keymap)
                frames[name], s = build_frame(config, device.rows, device.cols,
                                              prom, keymap, log, ctx,
                                              sessions=self._sessions,
                                              device=name)
                summary += s
            # One background colour per tick, shared by every draw: cells no
            # binding painted (unused keys, unprogrammed mousepad zones) show
            # the same colour on every device, so animated backgrounds stay
            # in lockstep across the keyboard and the mousepad.
            bgc = config.background.color_at(time.monotonic())
            for name in list(handles):
                try:
                    self._draw(name, handles[name], frames[name], bgc)
                except Exception as e:
                    # Device vanished between find_device() and here (KVM switch).
                    log.warning("draw failed on %r (%s); re-probing next cycle",
                                name, e)
                    del handles[name]
            if handles:
                names = "+".join(h.name for h in handles.values())
                changed = [n for n in handles
                           if n in self._sent and self._sent[n] != self._logged.get(n)]
                for n in changed:
                    self._logged[n] = self._sent[n]
                if self.watcher.error:
                    log.warning("drew %s: %s  [CONFIG ERROR: %s]", names,
                                self._fmt(summary), self.watcher.error)
                elif changed:
                    log.info("drew %s: %s",
                             "+".join(handles[n].name for n in changed),
                             self._fmt(summary))
                else:
                    log.debug("unchanged on %s: %s", names, self._fmt(summary))
            if self.once:
                break
            if not handles:
                self._sleep(config.idle_interval)
                continue
            if self.watcher.error:
                # A reload failed and we're on the last-good config; flash one key
                # red so the broken edit is visible without watching the journal.
                self._flash_error(handles, frames, config, config.refresh_interval)
            else:
                self._animate(handles, frames, config, config.refresh_interval)

        # Only hand the keyboard back when actually stopped (SIGINT/SIGTERM);
        # a `--once` render is meant to persist for inspection.
        if self._stop:
            self._cleanup()

    def _draw(self, name, handle, frame, bgc):
        """Draw one device's metric frame; remembers it when it was actually
        written (False means skipped: identical, or inside min_interval)."""
        if handle.draw(frame, bgc) is not False:
            self._sent[name] = frame

    @staticmethod
    def _fmt(summary):
        parts = []
        for name, value, status in summary:
            parts.append(f"{name}={value:.1f}({status})" if value is not None
                         else f"{name}=--({status})")
        return ", ".join(parts) if parts else "(nothing)"

    def _paused(self):
        """True while `razerdash calibrate` holds the keyboard. The marker carries
        the calibrator's PID; a stale marker from a crashed calibrate (PID no
        longer alive) is cleared so rendering can't get stuck off."""
        try:
            with open(PAUSE_FILE) as f:
                pid = int(f.read().strip() or "0")
        except (OSError, ValueError):
            return False
        if pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                try:
                    os.remove(PAUSE_FILE)
                except OSError:
                    pass
                return False
            except PermissionError:
                pass  # exists and owned by someone else; treat as alive
        return True

    def _night(self, config):
        """Reason string while the LEDs should be dark (monitors off / input
        idle), else None. The controller holds open sockets/fds, so it is
        rebuilt only when the sleep config actually changes."""
        if self._sleepctl is None or self._sleepctl.cfg != config.sleep:
            if self._sleepctl is not None:
                self._sleepctl.close()
            self._sleepctl = SleepController(config.sleep)
        return self._sleepctl.status()

    def _error_cell(self, config):
        """Resolve config.error_key to a (row, col). A coordinate is used as-is;
        a name (default 'mute') is looked up in the keymap -- config.keymap if
        set, else the default keymap file, so it works even when the (broken)
        config never referenced one."""
        ek = config.error_key
        if isinstance(ek, tuple):
            return ek
        try:
            km = KeyMap.load(config.keymap or DEFAULT_KEYMAP)
            return km.resolve_name(str(ek))
        except (OSError, KeyError, KeyMapError):
            log.warning("error_key %r not resolvable (needs a keymap); "
                        "config error is logged but not flashed", ek)
            return None

    def _animate(self, handles, frames, config, duration):
        """Hold the current metric frames for `duration`. A static background
        just sleeps until the next Prometheus poll; an animated one keeps
        redrawing the same frames with the effect's colour behind them, at
        `background.fps`. Hue is a function of wall time, so the cycle stays
        smooth across polls regardless of frame rate, and every device gets
        the same colour each tick (keyboard and mousepad cycle together)."""
        bg = config.background
        if not bg.animated:
            self._sleep(duration)
            return
        tick = 1.0 / bg.fps
        end = time.monotonic() + duration
        settled = 0.0
        while not self._stop and handles:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            # A paced device's settle gaps (the Firefly's) already spent part
            # of this tick; count them, so pacing doesn't lower the frame rate.
            self._sleep(min(max(0.0, tick - settled), remaining))
            if self._stop:
                break
            if self._paused() or self._night(config):
                # calibrate/webedit took the keyboard, or the monitors went
                # off mid-window; stop drawing NOW, not at the next poll.
                break
            bgc = bg.color_at(time.monotonic())
            before = sum(h.waited for h in handles.values())
            for name in list(handles):
                try:
                    self._draw(name, handles[name], frames[name], bgc)
                except Exception:
                    del handles[name]  # went away (KVM); re-probed next cycle
            settled = max(0.0, sum(h.waited for h in handles.values()) - before)

    def _flash_error(self, handles, frames, config, duration):
        """Blink the error key on the primary device; other devices keep
        their frames redrawn so an animated background doesn't freeze."""
        cell = self._error_cell(config) if config.primary in handles else None
        if cell is None:
            self._animate(handles, frames, config, duration)
            return
        end = time.monotonic() + duration
        on = True
        while not self._stop and handles and time.monotonic() < end:
            if self._paused() or self._night(config):
                break  # hand the keyboard over / go dark without delay
            bgc = config.background.color_at(time.monotonic())
            for name in list(handles):
                frame = frames[name]
                if name == config.primary:
                    frame = dict(frame)
                    frame[cell] = ERROR_COLOR if on else bgc
                try:
                    handles[name].draw(frame, bgc)
                except Exception:
                    del handles[name]  # went away (KVM); re-probed next cycle
            on = not on
            self._sleep(0.4)

    def _cleanup(self):
        try:
            cfg = self.watcher.config
            if cfg is None:
                return
            for dcfg in cfg.devices.values():
                device = self.backend.find_device(dcfg.match)
                if device is not None:
                    device.forget()  # write the clear despite min_interval
                    device.clear()
                    device.restore()
        except Exception:
            pass

    def _sleep(self, dur: float):
        end = time.monotonic() + dur
        while not self._stop:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
