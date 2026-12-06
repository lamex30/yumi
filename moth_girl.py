"""Yumi: a sleepy moth-girl desktop assistant (GTK4 + gtk4-layer-shell, or X11).

One transparent layer-shell overlay covers the screen; only what is really drawn catches the
pointer (the input region follows her, the moth, the file pile, menus and bubbles). All the
behaviour lives in yumi/brain.py; this file draws its ops with cairo and wires GTK, the
file monitors, the job queue and the system watchers to it.

  yumi                 start (or do nothing if she is already running)
  yumi --toggle        pop out / hide / wake up (bind it to a key, e.g. Super+Z)
  yumi --pipette       pick a color from the screen
  yumi --home          send her back to the bottom-right corner
  yumi --recent        open the pile of recent files
  yumi --sleep         Do Not Disturb on / off
  yumi --monitor       move her to the next screen
  yumi --quit          let her go
Env: YUMI_SCALE (integer pixel scale, overrides settings).
"""
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# gtk4-layer-shell is already loaded; the tools she starts must not inherit it (see bin/yumi)
os.environ['LD_PRELOAD'] = ':'.join(p for p in os.environ.get('LD_PRELOAD', '').split(':')
                                    if 'gtk4-layer-shell' not in p)

import gi  # noqa: E402
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('GdkPixbuf', '2.0')
gi.require_version('Gsk', '4.0')
gi.require_version('Graphene', '1.0')
gi.require_foreign('cairo')
import cairo  # noqa: E402
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Graphene, Gsk, Gtk  # noqa: E402
try:
    gi.require_version('Gtk4LayerShell', '1.0')
    from gi.repository import Gtk4LayerShell as LayerShell
except (ValueError, ImportError):                # an X11-only system may not have it
    LayerShell = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yumi import config, files, jobs, pixfont, pixui, system, voice  # noqa: E402
try:
    from yumi import x11  # noqa: E402
except (ValueError, ImportError, OSError):       # no GdkX11 or libX11: Wayland only
    x11 = None
from yumi.brain import UI_PX, Brain  # noqa: E402
from yumi.phrases import Speech  # noqa: E402
from yumi.sprites import Meta, palette_delta, palette_from_hue, recolor_bgra, ui_colors  # noqa: E402

APP_ID = 'io.github.lamex30.Yumi'
ACTIONS = ('toggle', 'pipette', 'home', 'recent', 'sleep', 'monitor', 'quit')
FADE = 0.6          # s of crossfade when the wallpaper palette changes


# ---------------------------------------------------------------------------------------------
# sprites as GPU-ready Gdk.MemoryTexture frames, recolored to the wallpaper

CAIRO_FMT = (Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED if sys.byteorder == 'little'
             else Gdk.MemoryFormat.A8R8G8B8_PREMULTIPLIED)


def _surface_to_texture(s):
    s.flush()
    return Gdk.MemoryTexture.new(s.get_width(), s.get_height(), CAIRO_FMT,
                                 GLib.Bytes.new(bytes(s.get_data())), s.get_stride())


def _slice_frames(s, fw):
    s.flush()
    w, h, stride = s.get_width(), s.get_height(), s.get_stride()
    if fw <= 0 or fw >= w:
        return [Gdk.MemoryTexture.new(w, h, CAIRO_FMT,
                                      GLib.Bytes.new(bytes(s.get_data())), stride)]
    mv = memoryview(s.get_data()).cast('B')
    row_bytes = fw * 4
    frames = []
    for fr in range(w // fw):
        off = fr * row_bytes
        buf = bytearray(row_bytes * h)
        for y in range(h):
            src = y * stride + off
            dst = y * row_bytes
            buf[dst:dst + row_bytes] = mv[src:src + row_bytes]
        frames.append(Gdk.MemoryTexture.new(fw, h, CAIRO_FMT,
                                            GLib.Bytes.new(bytes(buf)), row_bytes))
    return frames


def load_surfaces(meta, delta):
    fw_map = {n: p['w'] for n, p in meta.rig['parts'].items()}
    fw_map['moth'] = meta.moth['w']
    fw_map.update(meta.fw)
    out = {}
    for key in meta.names:
        try:
            s = cairo.ImageSurface.create_from_png(str(meta.paths[key]))
        except (cairo.Error, MemoryError, OSError):
            continue
        if delta is not None:
            s.flush()
            recolor_bgra(s.get_data(), delta, keep=meta.keep)
            s.mark_dirty()
        out[key] = _slice_frames(s, fw_map.get(key, s.get_width()))
    return out


class Painter:
    """draws Brain ops with Gtk.Snapshot (GPU GSK scene graph); the interface is pixel art:
    rectangles from yumi.pixui and text from the built-in pixel font (yumi.pixfont), scaled
    up by whole interface pixels with nearest-neighbor filtering"""

    LINE = 11            # text line height in interface pixels

    def __init__(self, meta, scale):
        self.meta = meta
        self.S = scale
        self.P = UI_PX * scale
        self.surf = {}
        self.old = None
        self.old_meta = None
        self.fade_from = 0.0
        self._rgba_cache = {}
        self._hex_cache = {}
        self._rect = Graphene.Rect()
        self._pt = Graphene.Point()
        self._has_scaled = hasattr(Gtk.Snapshot, 'append_scaled_texture')
        self.set_palette(None)
        self.set_meta(meta)
        self.msize = {}
        self.texts = {}
        self.pieces = {}
        self.thumbs = {}

    def set_meta(self, meta):
        self.meta = meta
        self.fw = {n: p['w'] for n, p in meta.rig['parts'].items()}
        self.fw['moth'] = meta.moth['w']
        self.fw.update(meta.fw)

    def measure(self, text, bold=False):
        return (pixfont.width(text) + 1) * self.P, self.LINE * self.P

    def set_palette(self, pal):
        self.col = ui_colors(pal)
        self.sh = pixui.shades(self.col)
        self._rgba_cache = {}
        self.texts = {}
        self.pieces = {}

    def rgba(self, key, a=1.0):
        if key == 'ink':
            key = 'line'
        r, g, b = self.sh.get(key) or self.col.get(key, (1, 0, 1))
        return r, g, b, a

    def gdk_rgba(self, key, a=1.0):
        ckey = (key, a)
        c = self._rgba_cache.get(ckey)
        if c is None:
            r, g, b, al = self.rgba(key, a)
            c = Gdk.RGBA()
            c.red, c.green, c.blue, c.alpha = r, g, b, al
            self._rgba_cache[ckey] = c
        return c

    def hex_rgba(self, hexc):
        c = self._hex_cache.get(hexc)
        if c is None:
            c = Gdk.RGBA()
            c.parse(hexc)
            self._hex_cache[hexc] = c
            if len(self._hex_cache) > 128:
                self._hex_cache.pop(next(iter(self._hex_cache)))
        return c

    def swap(self, surfaces, now, old_meta=None):
        if self.surf:
            self.old = self.surf
            self.old_meta = old_meta or self.meta
            self.fade_from = now
        self.surf = surfaces

    def old_ops(self, ops):
        """the sprite ops for the fading-out layer: an earlier outfit's hat sat elsewhere"""
        new = self.meta.fx.get('hat') or {}
        old = (self.old_meta or self.meta).fx.get('hat') or {}
        dx = (old.get('x', 0) - new.get('x', 0)) * self.S
        dy = (old.get('y', 0) - new.get('y', 0)) * self.S
        out = []
        for o in ops:
            if o[0] != 'spr':
                continue
            if o[1] in ('hat', 'hat:front') and (dx or dy):
                o = (o[0], o[1], o[2], o[3] + dx, o[4] + dy) + tuple(o[5:])
            out.append(o)
        return out

    def snapshot(self, snap, ops, now):
        fade = None
        if self.old is not None:
            t = (now - self.fade_from) / FADE
            if t >= 1:
                self.old = None
            else:
                fade = t
        self.draw_ops(snap, ops, self.surf)
        if fade is not None:
            snap.push_opacity(1 - fade)
            self.draw_ops(snap, self.old_ops(ops), self.old)
            snap.pop()

    def text_texture(self, text, color):
        """the text at 1 font pixel per pixel (built from the pixel font), cached as a texture"""
        key = (text, color)
        tex = self.texts.get(key)
        if tex is None:
            s = cairo.ImageSurface(cairo.FORMAT_ARGB32, pixfont.width(text) + 1, self.LINE)
            c = cairo.Context(s)
            c.set_source_rgba(*self.rgba(color))
            for x, y, w in pixfont.runs(text):
                c.rectangle(x, y + 1, w, 1)
            c.fill()
            tex = _surface_to_texture(s)
            self.texts[key] = tex
            if len(self.texts) > 600:
                self.texts.pop(next(iter(self.texts)))
        return tex

    def piece_texture(self, key, w, h, make_rects):
        """tiny 1-UI-pixel-per-pixel texture for repeated pixel shapes (circles, icons), cached"""
        tex = self.pieces.get(key)
        if tex is None:
            s = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            c = cairo.Context(s)
            for rx, ry, rw, rh, col, a in make_rects():
                if rw > 0 and rh > 0:
                    c.set_source_rgba(*self.rgba(col, a))
                    c.rectangle(rx, ry, rw, rh)
                    c.fill()
            tex = _surface_to_texture(s)
            self.pieces[key] = tex
            if len(self.pieces) > 256:
                self.pieces.pop(next(iter(self.pieces)))
        return tex

    def rects(self, snap, rects):
        rect = self._rect
        for x, y, w, h, col, a in rects:
            if w > 0 and h > 0:
                snap.append_color(self.gdk_rgba(col, a), rect.init(x, y, w, h))

    def _append_pixel_tex(self, snap, tex, x, y, w, h):
        rect = self._rect.init(x, y, w, h)
        if self._has_scaled:
            snap.append_scaled_texture(tex, Gsk.ScalingFilter.NEAREST, rect)
        else:
            snap.append_texture(tex, rect)

    def draw_ops(self, snap, ops, surf):
        S, P = self.S, self.P
        rect = self._rect
        pt = self._pt
        for op in ops:
            k = op[0]
            if k == 'spr':
                _, key, fr, x, y, alpha, angle, px, py = op
                frames = surf.get(key)
                if not frames or fr < 0 or fr >= len(frames):
                    continue
                tex = frames[fr]
                w, h = tex.get_width() * S, tex.get_height() * S
                rx, ry = round(x), round(y)
                if alpha < 1:
                    snap.push_opacity(alpha)
                if angle:
                    snap.save()
                    snap.translate(pt.init(rx + px * S, ry + py * S))
                    snap.rotate(math.degrees(angle))
                    snap.translate(pt.init(-px * S, -py * S))
                    self._append_pixel_tex(snap, tex, 0, 0, w, h)
                    snap.restore()
                else:
                    self._append_pixel_tex(snap, tex, rx, ry, w, h)
                if alpha < 1:
                    snap.pop()
            elif k == 'group':                         # drawn whole, then see-through as one
                snap.push_opacity(op[1])
                self.draw_ops(snap, op[2], surf)
                snap.pop()
            elif k == 'circle':
                _, x, y, d = op[:4]
                hot = op[4] if len(op) > 4 else False
                n = max(5, int(round(d / P)))
                tex = self.piece_texture(('circle', n, hot), n, n, lambda: pixui.circle(0, 0, n, 1, hot))
                self._append_pixel_tex(snap, tex, int(round(x / P)) * P, int(round(y / P)) * P, n * P, n * P)
            elif k == 'hollow':
                _, x, y, d = op
                n = max(5, int(round(d / P)))
                tex = self.piece_texture(('hollow', n), n, n, lambda: pixui.hollow(0, 0, n, 1))
                self._append_pixel_tex(snap, tex, int(round(x / P)) * P, int(round(y / P)) * P, n * P, n * P)
            elif k == 'icon':
                _, name, x, y, color = op[:5]
                mult = op[5] if len(op) > 5 else 1
                step = P * mult
                g = pixui.ICONS.get(name)
                if g:
                    tex = self.piece_texture(('icon', name, color), len(g[0]), len(g),
                                             lambda: pixui.icon(name, 0, 0, 1, color))
                    self._append_pixel_tex(snap, tex, int(round(x / step)) * step,
                                           int(round(y / step)) * step,
                                           tex.get_width() * step, tex.get_height() * step)
            elif k in ('panel', 'tail', 'switch', 'bar'):
                self.rects(snap, pixui.expand(op, P))
            elif k == 'rect':
                _, x, y, w, h, fill, a = op
                rw, rh = round(w), round(h)
                if rw > 0 and rh > 0:
                    snap.append_color(self.gdk_rgba(fill, a), rect.init(round(x), round(y), rw, rh))
            elif k == 'text':
                _, x, y, text, color = op[:5]
                mult = op[5] if len(op) > 5 else 1
                tex = self.text_texture(text, color)
                scale = P * mult
                self._append_pixel_tex(snap, tex, int(round(x / P)) * P, int(round(y / P)) * P,
                                       tex.get_width() * scale, tex.get_height() * scale)
            elif k == 'chip':
                _, x, y, w, h, hexc = op
                cw, ch = round(w) - 2 * P, round(h) - 2 * P
                if cw > 0 and ch > 0:
                    snap.append_color(self.hex_rgba(hexc), rect.init(round(x) + P, round(y) + P, cw, ch))
                self.rects(snap, pixui.chip(x, y, w, h, P))
            elif k == 'thumb':
                _, path, x, y, w, h = op
                self.thumb(snap, path, x, y, w, h)

    def thumb(self, snap, path, x, y, w, h):
        key = (path, int(w), int(h))
        tex = self.thumbs.get(key)
        if tex is None and key not in self.thumbs:
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, int(w), int(h), True)
                tex = Gdk.Texture.new_for_pixbuf(pb)
            except GLib.Error:
                tex = None
            self.thumbs[key] = tex
            if len(self.thumbs) > 64:
                self.thumbs.pop(next(iter(self.thumbs)))
        if tex is None:
            return
        tw, th = tex.get_width(), tex.get_height()
        tx = round(x + (w - tw) / 2)
        ty = round(y + (h - th) / 2)
        snap.append_texture(tex, self._rect.init(tx, ty, tw, th))


# ---------------------------------------------------------------------------------------------

class Canvas(Gtk.Widget):
    """lightweight GPU-backed canvas: draws ops via Gtk.Snapshot (no fullscreen Cairo surface)"""

    def __init__(self, overlay):
        super().__init__()
        self.overlay = overlay
        self._size = (0, 0)
        self.set_hexpand(True)
        self.set_vexpand(True)

    def do_size_allocate(self, width, height, baseline):
        Gtk.Widget.do_size_allocate(self, width, height, baseline)
        if (width, height) != self._size:
            self._size = (width, height)
            self.overlay.on_resize(self, width, height)

    def do_snapshot(self, snapshot):
        self.overlay.draw(snapshot)


class Overlay(Gtk.ApplicationWindow):
    """one transparent layer-shell (or X11 override-redirect) window per screen; she lives on one of them (app.active), the
    others only show her while she is carried across their edge"""

    def __init__(self, app, monitor=None):
        super().__init__(application=app)
        self.app = app
        self.monitor = monitor
        geo = monitor.get_geometry() if monitor is not None else None
        self.ox, self.oy = (geo.x, geo.y) if geo is not None else (0, 0)
        self.mw, self.mh = (geo.width, geo.height) if geo is not None else (1920, 1080)
        self.name = (monitor.get_connector() if monitor is not None else None) or 'default'
        self.drew = False
        self.add_css_class('moth-girl')
        if app.x11:
            self.scale = monitor.get_scale_factor() if monitor is not None else 1
            self.set_decorated(False)
            self.set_default_size(self.mw, self.mh)
            self.connect('realize', lambda _w: x11.unmanage(self))
            self.connect('map', lambda _w: x11.place(self, self.ox * self.scale, self.oy * self.scale,
                                                     self.mw * self.scale, self.mh * self.scale))
        else:
            self.init_layer(monitor)
        self.keyboard = 'none'

        self.area = Canvas(self)
        self.set_child(self.area)
        self.last_region = None

        motion = Gtk.EventControllerMotion()
        motion.connect('motion', lambda _c, x, y: self.app.ev_coalesced(lambda b: b.motion(x, y)))
        motion.connect('enter', lambda _c, x, y: self.app.ev_coalesced(lambda b: b.motion(x, y)))
        motion.connect('leave', lambda _c: self.app.ev(lambda b: b.leave()))
        self.area.add_controller(motion)

        click = Gtk.GestureClick()
        click.set_button(0)
        click.connect('pressed', self.on_pressed)
        click.connect('released', self.on_released)
        click.connect('cancel', lambda _g, _s: self.app.ev(self.cancel_press))
        self.area.add_controller(click)

        drag = Gtk.DragSource()
        drag.set_actions(Gdk.DragAction.COPY)
        drag.connect('prepare', self.on_drag_prepare)
        drag.connect('drag-begin', self.on_drag_begin)
        drag.connect('drag-end', self.on_drag_end)
        self.area.add_controller(drag)

        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL |
                                              Gtk.EventControllerScrollFlags.DISCRETE)
        wheel.connect('scroll', self.on_scroll)
        self.area.add_controller(wheel)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)   # before GTK takes Tab for its own focus moves
        keys.connect('key-pressed', self.on_key)
        self.add_controller(keys)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect('enter', self.on_dnd_motion)
        drop.connect('motion', self.on_dnd_motion)
        drop.connect('leave', lambda _t: self.app.ev(lambda b: b.dnd_leave()))
        drop.connect('drop', self.on_drop)
        self.area.add_controller(drop)
        self.connect('realize', lambda _w: self.update_input())

    def init_layer(self, monitor):
        LayerShell.init_for_window(self)
        if monitor is not None:
            LayerShell.set_monitor(self, monitor)
        LayerShell.set_namespace(self, 'yumi')
        LayerShell.set_layer(self, LayerShell.Layer.TOP)          # under fullscreen windows
        for edge in (LayerShell.Edge.TOP, LayerShell.Edge.BOTTOM, LayerShell.Edge.LEFT,
                     LayerShell.Edge.RIGHT):
            LayerShell.set_anchor(self, edge, True)
        LayerShell.set_exclusive_zone(self, -1)
        LayerShell.set_keyboard_mode(self, LayerShell.KeyboardMode.NONE)


    # ---- input
    @staticmethod
    def cancel_press(b):
        b.press = None
        b.click_at = None
        b.ring_drag = None

    def on_pressed(self, g, n, x, y):
        button = g.get_current_button()
        if self.app.x11 and self.keyboard == 'on_demand':
            x11.focus(self, True)                   # what the compositor does on a click under Wayland
        self.app.ev(lambda b: b.press_at(button, x, y, n))

    def on_released(self, g, _n, x, y):
        button = g.get_current_button()
        if self.app.brain.mode == 'held':
            # carried to another screen? the pointer coordinates run on past this window's edge
            target = self.app.monitor_at(self.ox + x, self.oy + y)
            if target is not None and target is not self:
                gx, gy = self.ox + x, self.oy + y
                self.app.switch_to(target)
                self.app.ev(lambda b: b.release_at(button, gx - target.ox, gy - target.oy))
                return
        self.app.ev(lambda b: b.release_at(button, x, y))

    def on_scroll(self, _c, _dx, dy):
        used = self.app.brain.scroll(dy)
        self.app.kick()
        return used

    def on_key(self, _c, keyval, _code, state):
        name = Gdk.keyval_name(keyval) or ''
        command = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK)
        if self.app.brain.form and command and name in ('v', 'V', 'Cyrillic_em', 'Cyrillic_EM'):
            self.app.form_paste()
            return True
        # shortcut: letters come straight from the layout, no input method (CJK, compose); add Gtk.IMContext if asked
        u = Gdk.keyval_to_unicode(keyval)
        used = self.app.brain.key(name, chr(u) if u >= 32 and u != 127 and not command else '')
        self.app.kick()
        return used

    def set_keyboard(self, mode):
        """the keyboard comes to her only while the pointer is over the timer or a button form is open"""
        if mode != self.keyboard:
            self.keyboard = mode
            if self.app.x11:
                x11.focus(self, mode == 'exclusive')
            else:
                LayerShell.set_keyboard_mode(self, getattr(LayerShell.KeyboardMode, mode.upper()))

    def on_drag_prepare(self, src, x, y):
        b = self.app.brain
        if b.mode == 'held':
            return None
        path = b.card_path_at(x, y)
        if not path:
            return None
        gfile = Gio.File.new_for_path(path)
        providers = []
        try:
            fl = Gdk.FileList.new_from_list([gfile])
            providers.append(Gdk.ContentProvider.new_for_value(GObject.Value(Gdk.FileList, fl)))
        except (AttributeError, TypeError):
            pass
        uri = (gfile.get_uri() + '\r\n').encode()
        providers.append(Gdk.ContentProvider.new_for_bytes('text/uri-list', GLib.Bytes.new(uri)))
        providers.append(Gdk.ContentProvider.new_for_bytes('text/plain;charset=utf-8',
                                                           GLib.Bytes.new(path.encode())))
        if jobs.kind_of(path) == 'image':
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 96, 96, True)
                src.set_icon(Gdk.Texture.new_for_pixbuf(pb), 8, 8)
            except (GLib.Error, AttributeError, TypeError):
                pass
        self.dragging = path
        return Gdk.ContentProvider.new_union(providers)

    def on_drag_begin(self, _src, _drag):
        self.app.ev(lambda b: (setattr(b, 'file_drag', True), self.cancel_press(b)))

    def on_drag_end(self, _src, _drag, _delete):
        def done(b):
            b.file_drag = False
            b.say('drag_out')
        self.app.ev(done)

    def on_dnd_motion(self, _t, x, y):
        ok = self.app.brain.dnd_motion(x, y)
        self.app.schedule_frame()
        return Gdk.DragAction.COPY if ok else Gdk.DragAction(0)

    def on_drop(self, _t, value, x, y):
        try:
            paths = [f.get_path() for f in value.get_files()]
        except AttributeError:
            paths = []
        paths = [p for p in paths if p]
        ok = self.app.brain.dnd_drop(paths, x, y)
        self.app.kick()
        return ok

    def on_resize(self, _a, w, h):
        if self.app.active is self:
            self.app.brain.resize(w, h)
            self.app.schedule_frame(force=True)

    def update_input(self):
        surface = self.get_surface()
        if surface is None:
            return
        rects = self.app.brain.input_rects() if self.app.active is self else []
        key = tuple(sorted(rects))
        if key == self.last_region:
            return
        self.last_region = key
        region = cairo.Region()
        for x, y, w, h in rects:
            if w > 0 and h > 0:
                region.union(cairo.RectangleInt(x, y, w, h))
        surface.set_input_region(region)

    def draw(self, snap):
        app = self.app
        act = app.active
        translated = False
        if act is self:
            ops = app.ops
        elif act is not None and app.brain.mode == 'held':
            ops = app.ops                          # being carried over: show her on this screen too
            snap.save()
            pt = Graphene.Point()
            pt.init(act.ox - self.ox, act.oy - self.oy)
            snap.translate(pt)
            translated = True
        else:
            ops = []
        self.drew = bool(ops)
        app.painter.snapshot(snap, ops, app.brain.now)
        if translated:
            snap.restore()


# GTK paints every window with the theme (USER priority); ours goes one above it.
# Not fully transparent (alpha 0.004 is invisible): GTK gives a fully transparent window
# no pointer input.
CSS = '''
window.moth-girl, window.moth-girl.background, window.moth-girl.csd {
    background: rgba(0, 0, 0, 0.004);
    background-image: none;
    box-shadow: none;
    border: none;
    border-radius: 0;
    outline: none;
}
window.moth-girl drawingarea { background: none; }
'''

class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.windows = []
        self.active = None
        self.sound_src = None
        self.voice_proc = None          # the player saying her current line
        self.failed = False             # this desktop cannot show her
        self.x11 = False                # an X11 session: yumi/x11.py stands in for layer-shell
        self.x11_raising = 0
        self.voice_id = None            # which bubble it belongs to
        self.load_gen = 0               # sprite reloads: only the newest one is used
        self.outfit_want = None         # the outfit she wears or is changing into
        self.sound_procs = []
        self.pending = []
        self.form_picking = False       # the file dialog of the button form is open
        for name in ACTIONS:
            a = Gio.SimpleAction.new(name, None)
            a.connect('activate', self.on_action, name)
            self.add_action(a)

    def do_startup(self):
        Gtk.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
        self.settings = config.load_settings()
        self.state = config.load_state()
        scale = int(os.environ.get('YUMI_SCALE') or self.settings.get('scale') or 1)
        self.world = system.World({
            'charger': lambda on: self.ev(lambda b: b.world('charger_on' if on else 'charger_off')),
            'battery_low': lambda pct: self.ev(lambda b: b.world('battery_low', pct=pct)),
            'wifi': lambda ssid: self.ev(lambda b: b.world('wifi_on', ssid=ssid) if ssid else b.world('wifi_off')),
            'dnd': lambda on: self.ev(lambda b: b.set_sleep(on)),
            'music': lambda on: self.ev(lambda b: b.world('music', playing=on)),
            'beat': self.on_beat,
            'idle': lambda kind: self.ev(lambda b: b.idle_event(kind)),
            'palette': self.on_palette,
            'caps': self.on_caps,
        })
        self.meta = Meta(config.SPRITES, self.pick_outfit())
        self.outfit_want = self.meta.outfit
        self.painter = Painter(self.meta, scale)
        self.palette = self.effective_palette()
        self.painter.set_palette(self.palette)
        self.painter.surf = load_surfaces(self.meta, palette_delta(self.palette))
        self.speech = Speech(self.settings)
        self.recent = files.Recent(changed=self.kick,
                                   download=lambda p: self.ev(lambda b: b.world('download', file=p.name)),
                                   screenshot=lambda p: self.ev(lambda b: b.world('screenshot', file=p.name)))
        self.brain = Brain(self.meta, self.settings, self.state, self.speech, self.painter.measure,
                           scale=scale, now=time.monotonic(), recent=self.recent.list)
        self.brain.outfit_names = Meta.outfits(config.SPRITES)
        self.on_caps(initial=True)
        GLib.timeout_add_seconds(3600, lambda: self.apply_outfit() or True)    # the calendar moves on
        self.queue = jobs.Queue(self.job_progress, self.job_done, self.job_start)
        self.ops = []
        self.timer = None
        self.tick = None
        self.pending_frame = 0
        self._force_draw = True
        self.hold()                                  # keep running without a mapped window too
        GLib.timeout_add(1500, lambda: self.ev(lambda b: b.say('hello')) and False)

    def pick_outfit(self):
        """the outfit folder to wear now: by the calendar, or the one chosen in the settings"""
        want = self.settings.get('outfit', 'auto')
        name = config.outfit_for() if want == 'auto' else None if want == 'off' else want
        return name if name in Meta.outfits(config.SPRITES) else None

    def apply_outfit(self):
        name = self.pick_outfit()
        if name == self.outfit_want:
            return
        self.outfit_want = name
        self.apply_palette(self.effective_palette(), Meta(config.SPRITES, name))
        self.ev(lambda b: b.set_face('happy', 2.5))

    def do_activate(self):
        display = Gdk.Display.get_default()
        self.x11 = x11 is not None and x11.is_x11(display)
        if self.x11 and not display.is_composited():
            sys.stderr.write('yumi: X11 without a compositor cannot show a see-through window. '
                             'Turn compositing on (or run picom) and start her again.\n')
            self.failed = True
        elif not self.x11 and not (LayerShell and LayerShell.is_supported()):
            sys.stderr.write('yumi: this desktop has no wlr-layer-shell (GNOME is not '
                             'supported yet). She lives on sway, Hyprland, niri, river, Wayfire, '
                             'labwc, KDE Plasma, COSMIC and X11...\n')
            self.failed = True
        if self.failed:
            self.quit()
            return
        if self.x11 and not self.x11_raising:
            self.x11_raising = GLib.timeout_add_seconds(1, self.x11_raise)
        if not self.windows:
            self.sync_windows()
            self.kick()

    def x11_raise(self):
        """no layers on X11: back on top of the other windows, but not over a fullscreen one"""
        if not x11.fullscreen_active():
            for w in self.windows:
                x11.raise_(w)
        return True

    # ---- screens
    @staticmethod
    def list_monitors():
        try:
            model = Gdk.Display.get_default().get_monitors()
            return [model.get_item(i) for i in range(model.get_n_items())]
        except Exception:
            return []

    def sync_windows(self):
        """a window per screen (kept in step when screens come and go)"""
        mons = self.list_monitors()
        names = [(m.get_connector() or str(i)) for i, m in enumerate(mons)]
        old = {w.name: w for w in self.windows}
        wins = []
        if not mons:
            wins = self.windows[:1] or [Overlay(self)]
        else:
            for name, mon in zip(names, mons):
                w = old.pop(name, None)
                if w is None:
                    w = Overlay(self, mon)
                wins.append(w)
        for w in old.values():                      # screens that went away
            w.destroy()
        self.windows = wins
        want = self.state.get('monitor')
        target = next((w for w in wins if w.name == want), None) or wins[0]
        if self.active not in wins:
            self.active = None
        if self.active is None:
            self.switch_to(target, remember=False)
        self.brain.monitors = len(wins)
        for w in wins:
            w.present()
        if not getattr(self, '_mon_watch', False) and mons:
            self._mon_watch = True
            try:
                Gdk.Display.get_default().get_monitors().connect(
                    'items-changed', lambda *_a: GLib.idle_add(lambda: self.sync_windows() and False))
            except Exception:
                pass

    def monitor_at(self, gx, gy):
        for w in self.windows:
            if w.ox <= gx < w.ox + w.mw and w.oy <= gy < w.oy + w.mh:
                return w
        return None

    def switch_to(self, win, remember=True):
        """she lives on this screen from now on"""
        if win is self.active:
            return
        self._clear_tick()
        self.active = win
        self._force_draw = True
        if remember:
            self.state['monitor'] = win.name
            self.state.save()
        w, h = win.area.get_width(), win.area.get_height()
        ok = isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0
        self.brain.resize(w if ok else win.mw, h if ok else win.mh)
        for other in self.windows:
            other.last_region = None
            other.update_input()
            other.area.queue_draw()

    def cycle_monitor(self):
        if len(self.windows) < 2:
            return
        i = self.windows.index(self.active) if self.active in self.windows else -1
        self.switch_to(self.windows[(i + 1) % len(self.windows)])
        self.ev(lambda b: b.go_home())

    def on_action(self, _a, _p, name):
        self.do_activate()
        b = self.brain
        if name == 'toggle':
            self.ev(lambda b: b.toggle())
        elif name == 'pipette':
            self.ev(lambda b: (b.pop(True) if b.mode == 'docked' and not b.sleeping else None,
                               b.start_pipette()))
        elif name == 'home':
            self.ev(lambda b: b.go_home())
        elif name == 'monitor':
            self.cycle_monitor()
        elif name == 'recent':
            self.ev(lambda b: b.toggle_pile('recent'))
        elif name == 'sleep':
            self.ev(lambda b: b.requests.append(('dnd', not b.sleeping)))
        elif name == 'quit':
            self.quit()

    # ---- the loop: every event and every frame goes through here
    def _clear_timer(self):
        if self.timer:
            GLib.source_remove(self.timer[0])
            self.timer = None

    def _clear_tick(self):
        if self.tick:
            win, tid = self.tick
            self.tick = None
            try:
                win.remove_tick_callback(tid)
            except Exception:
                pass

    def ev(self, fn=None):
        if fn:
            fn(self.brain)
        self.kick()

    def ev_coalesced(self, fn=None):
        if fn:
            fn(self.brain)
        self.schedule_frame()

    def on_beat(self, level):
        b = self.brain
        was = b.beat
        b.world('beat', level=level)
        if b.mode == 'docked' and not b.sleeping and b.visible() and (b.beat > 0.05 or was > 0.05):
            self.schedule_frame()

    def schedule_frame(self, force=False):
        if force:
            self._force_draw = True
        if self.tick is not None:
            return
        if not self.pending_frame:
            self.pending_frame = GLib.idle_add(self._on_idle_frame)

    def _on_idle_frame(self):
        self.pending_frame = 0
        self.frame()
        return False

    def kick(self):
        """run a frame now and make sure the timer keeps running at the brain's pace"""
        if self.pending_frame:
            GLib.source_remove(self.pending_frame)
            self.pending_frame = 0
        self.frame()

    def frame(self):
        b = self.brain
        b.update(time.monotonic())
        self.handle_requests()
        if self.voice_proc and (not b.bubble or b.bubble.get('id') != self.voice_id):
            self.hush()                              # the bubble went away: so does her voice
        prev_ops = self.ops
        new_ops = b.scene()
        self.ops = new_ops
        dirty = self._force_draw or self.painter.old is not None or new_ops != prev_ops
        self._force_draw = False
        for w in self.windows:
            if w is self.active:
                if dirty:
                    w.area.queue_draw()
                w.update_input()
                w.set_keyboard('exclusive' if b.form and not self.form_picking else
                               'on_demand' if b.kb_hover else 'none')
            elif b.mode == 'held' or w.drew:
                if dirty or w.drew:
                    w.area.queue_draw()             # carried across / one last clear
        fps = b.fps()
        if self.painter.old is not None:
            fps = 60
        if fps >= 60 and self.active is not None:
            self._clear_timer()
            if self.tick is None or self.tick[0] is not self.active:
                self._clear_tick()
                self.tick = (self.active, self.active.add_tick_callback(self.on_tick))
        else:
            self._clear_tick()
            interval = int(1000 / fps)
            if self.timer is None or self.timer[1] != interval:
                self._clear_timer()
                self.timer = (GLib.timeout_add(interval, self.on_timer), interval)
        return False

    def on_tick(self, win, _clock):
        if self.tick is None or self.tick[0] is not win:
            return GLib.SOURCE_REMOVE
        self.frame()
        return GLib.SOURCE_CONTINUE if (self.tick is not None and self.tick[0] is win) else GLib.SOURCE_REMOVE

    def on_timer(self):
        self.timer_fired = True
        old = self.timer
        self.frame()
        # frame() may have replaced the timer; keep this one only if it is still current
        return self.timer is old

    # ---- requests from the brain
    def handle_requests(self):
        b = self.brain
        while b.requests:
            r = b.requests.pop(0)
            kind = r[0]
            if kind == 'open':
                files.open_path(r[1])
            elif kind == 'job':
                self.queue.add(r[1], r[2], r[3])
            elif kind == 'pipette':
                system.pick_color(lambda hexc: self.ev(lambda b: b.pipette_done(hexc)),
                                  (self.effective_palette() or {}).get('accent'))
            elif kind == 'dnd':
                if not r[1]:
                    b.nap = False          # you asked her to wake: the nap guard must not ignore it
                self.world.set_dnd(r[1])
                b.set_sleep(r[1])          # the notification daemon will confirm; act now
            elif kind == 'copy':
                if not system.copy_text(r[1]):
                    Gdk.Display.get_default().get_clipboard().set(r[1])
            elif kind == 'run':
                system.spawn('sh', '-c', r[1])
            elif kind == 'monitor_next':
                self.cycle_monitor()
            elif kind == 'outfit':
                self.apply_outfit()
            elif kind == 'sound':
                self.play_timer_sound()
            elif kind == 'sound_stop':
                self.stop_timer_sound()
            elif kind == 'voice':
                self.speak(r[1], r[2], r[3], r[4] if len(r) > 4 else 0.5)
            elif kind == 'pick_sound':
                self.pick_sound()
            elif kind == 'form_pick':
                self.form_pick()
            elif kind == 'save_actions':
                config.save_actions(b.custom)
            elif kind == 'save':
                self.state.save()
            elif kind == 'save_settings':
                self.settings.save()
            elif kind == 'recolor':
                self.apply_palette(self.effective_palette())
            elif kind == 'quit':
                self.state.save()
                self.quit()
            elif kind == 'restart':
                self.state.save()
                self.restart()

    def restart(self):
        """start a fresh Yumi a moment from now (the app id is single-instance, so after we are gone)"""
        here = Path(__file__).resolve().parent
        exe = next((str(p) for p in (here / 'bin' / 'yumi', here.parent.parent / 'bin' / 'yumi')
                    if p.exists()), shutil.which('yumi'))
        if exe:
            subprocess.Popen(['sh', '-c', 'while kill -0 "$1" 2>/dev/null; do sleep 0.2; done; exec "$0"',
                              exe, str(os.getpid())], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.quit()

    # ---- timer sound: her 8-bit chime, or a file chosen in the settings
    def play_timer_sound(self):
        self.stop_timer_sound()
        own = self.settings.get('timer_sound')
        path = own if own and Path(own).exists() else config.SOUNDS / 'timer.wav'
        self.sound_procs = [system.play_file(path)]
        # twice, so it is hard to miss: the second one starts when the first has ended
        gap = 2.0
        try:
            import wave
            with wave.open(str(path)) as w:
                gap = w.getnframes() / w.getframerate() + 0.35
        except Exception:
            pass

        def again():
            self.sound_src = None
            self.sound_procs.append(system.play_file(path))
            return False
        self.sound_src = GLib.timeout_add(int(min(gap, 8.0) * 1000), again)

    # ---- her voice: 8-bit blips while the words type out
    def speak(self, blips, bid, end_pitch, volume=0.5):
        self.hush()
        self.voice_id = bid
        if not blips:
            return
        path = config.CACHE_DIR / f'voice{bid % 3}.wav'

        def work():
            try:
                config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
                voice.render(blips, path, seed=bid, end_pitch=end_pitch, volume=volume)
            except OSError:
                return
            GLib.idle_add(lambda: self.voice_start(path, bid) and False)
        threading.Thread(target=work, daemon=True).start()

    def voice_start(self, path, bid):
        b = self.brain
        if bid == self.voice_id and b.bubble and b.bubble.get('id') == bid:
            self.voice_proc = system.play_file(path)

    def hush(self):
        p, self.voice_proc = self.voice_proc, None
        try:
            if p:
                p.terminate()
        except (OSError, AttributeError):
            pass

    def stop_timer_sound(self):
        """Stop pressed: no second chime, and the one playing is cut off"""
        src = getattr(self, 'sound_src', None)
        if src:
            GLib.source_remove(src)
            self.sound_src = None
        for p in getattr(self, 'sound_procs', []):
            try:
                if p:
                    p.terminate()
            except (OSError, AttributeError):
                pass
        self.sound_procs = []

    def pick_sound(self):
        dialog = Gtk.FileDialog()
        dialog.set_title(config.tr(self.settings, 'timer_sound'))
        flt = Gtk.FileFilter()
        flt.set_name(config.tr(self.settings, 'audio_files'))
        flt.add_mime_type('audio/*')
        for ext in ('wav', 'ogg', 'oga', 'mp3', 'flac', 'opus'):
            flt.add_suffix(ext)
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(flt)
        dialog.set_filters(store)
        dialog.set_default_filter(flt)

        def done(dlg, res):
            try:
                f = dlg.open_finish(res)
            except GLib.Error:
                return                                   # cancelled
            if f and f.get_path():
                self.settings['timer_sound'] = f.get_path()
                self.settings.save()
                self.play_timer_sound()
                self.ev(lambda b: b.open_menu('set_sound', None) if b.menu else None)
        dialog.open(None, None, done)

    # ---- a picture for a button: the system's file dialog, like the timer sound
    def form_pick(self):
        self.form_picking = True               # the dialog needs the keyboard she holds
        flt = Gtk.FileFilter()
        flt.set_name(config.tr(self.settings, 'images'))
        flt.add_pixbuf_formats()
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(flt)

        def done(dlg, res):
            self.form_picking = False
            try:
                path = dlg.open_finish(res).get_path()
                GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 32, 32, True)
            except GLib.Error as e:            # cancelled, or not a picture she can read
                bad = not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED)
                self.ev(lambda b: b.set_face('worried', 1.5) if bad else None)
                return
            except TypeError:                  # not a local file
                self.ev(lambda b: b.set_face('worried', 1.5))
                return
            icon = config.keep_icon(path)
            self.ev(lambda b: b.form.update(icon=icon) if b.form else None)
        Gtk.FileDialog(title=config.tr(self.settings, 'ring_icon'), filters=store, default_filter=flt).open(None, None, done)

    def form_paste(self):
        def done(cb, res):
            try:
                text = cb.read_text_finish(res)
            except GLib.Error:
                return
            if text:
                self.ev(lambda b: b.form_text(text) if b.form else None)
        Gdk.Display.get_default().get_clipboard().read_text_async(None, done)

    # ---- jobs
    def job_label(self):
        return config.tr(self.settings, 'working')

    def job_start(self, job):
        self.ev(lambda b: b.job_progress(0.0, self.job_label()))

    def job_progress(self, job):
        self.ev(lambda b: b.job_progress(job.fraction, self.job_label()))

    def job_done(self, job, ok, msg):
        saved = None
        out = job.out
        if ok and out and out.exists():
            after = out.stat().st_size
            if job.op == 'compress':
                saved = jobs.human_saved(job.size_before, after)
                if not saved:                      # bigger or equal: not worth keeping
                    try:
                        out.unlink()
                    except OSError:
                        pass
                    out = None
            if out:
                self.recent.add(out)
        elif ok and msg == 'nogain':
            saved = None
        last = not self.queue.jobs
        if not ok or last:
            self.ev(lambda b: b.job_done(ok, job.op, out=out, saved=saved, fmt=job.arg, msg=msg))
        if not last:
            self.ev(lambda b: b.job_progress(0.0, self.job_label()))

    # ---- colors: the wallpaper's, or one picked by hand in the settings
    def effective_palette(self):
        if self.settings.get('recolor', True):
            if self.world.wall_palette:
                return self.world.wall_palette
        return palette_from_hue(self.settings.get('hue'))

    def on_palette(self, pal):
        if self.settings.get('recolor', True):
            self.apply_palette(pal)

    def on_caps(self, initial=False):
        """what this desktop lets her do; the settings show the rest as not available yet"""
        off = set()
        if self.world.wall is None:
            off.add('recolor')
        if not self.world.can_idle:
            off.add('idle_nap')
        changed = off != self.brain.unavailable
        self.brain.unavailable = off
        if changed and not initial:
            self.apply_palette(self.effective_palette())
            self.kick()

    def apply_palette(self, pal, meta=None):
        """reload every sprite (recolored to `pal`) in the background; with `meta` (another
        outfit) she changes into it only once its sprites are ready, so nothing jumps"""
        self.palette = pal
        delta = palette_delta(pal)
        meta = meta or self.meta
        self.load_gen += 1
        gen = self.load_gen

        def done(surfaces):
            if gen != self.load_gen:          # a newer load is on its way
                return False
            old_meta = self.meta
            if meta is not self.meta:
                self.meta = meta
                self.brain.meta = meta
                self.painter.set_meta(meta)
            self.painter.set_palette(pal)
            self.painter.swap(surfaces, time.monotonic(), old_meta)
            self._force_draw = True
            self.kick()
            return False

        def work():
            surfaces = load_surfaces(meta, delta)
            GLib.idle_add(lambda: done(surfaces))
        threading.Thread(target=work, daemon=True).start()


def main(argv):
    app = App()
    action = next((a[2:] for a in argv[1:] if a.startswith('--') and a[2:] in ACTIONS), None)
    try:
        app.register(None)
    except GLib.Error:
        pass
    if app.get_is_remote():
        if action:
            app.activate_action(action, None)
        else:
            app.activate()
        return 0
    if action:
        GLib.idle_add(lambda: app.activate_action(action, None) and False)
    rc = app.run([argv[0]])
    return 1 if app.failed else rc


if __name__ == '__main__':
    random.seed()
    sys.exit(main(sys.argv))
