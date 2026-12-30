#!/usr/bin/env python3
"""Draggable always-on-top circular camera overlay for Hyprland (GTK4 + Gtk4LayerShell + GStreamer)."""

from __future__ import annotations

import argparse
import ctypes
import os
import signal
import sys
import threading

import cairo

# Gtk4LayerShell must be loaded before libwayland-client (via GTK4) so its
# layer-shell interposition hooks are active when LD_PRELOAD is not set.
for _libname in ("libgtk4-layer-shell.so", "libgtk4-layer-shell.so.0"):
    try:
        ctypes.CDLL(_libname)
        break
    except OSError:
        continue

import gi

gi.require_foreign("cairo")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")

from gi.repository import (
    Gdk,
    Gio,
    GLib,
    Graphene,
    Gsk,
    Gst,
    GstVideo,
    Gtk,
    Gtk4LayerShell,
)

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix

    _unix_signal_add = GLibUnix.signal_add
except (ValueError, ImportError, AttributeError):
    _unix_signal_add = GLib.unix_signal_add


DEFAULT_SIZE = 240
DEFAULT_EDGE_PADDING = 32
BORDER_WIDTH = 2.0


class CameraBubbleWidget(Gtk.Widget):
    """Hardware-accelerated circular video bubble rendered via GSK."""

    def __init__(self, size: int, mirror: bool = False) -> None:
        super().__init__()
        self._size = size
        self._mirror = mirror
        self._texture: Gdk.Texture | None = None

        self._placeholder_rgba = Gdk.RGBA()
        self._placeholder_rgba.parse("rgba(24, 24, 30, 0.92)")

        self._border_rgba = Gdk.RGBA()
        self._border_rgba.parse("rgba(255, 255, 255, 0.85)")

        self.set_size_request(size, size)
        self.set_hexpand(False)
        self.set_vexpand(False)
        self.set_overflow(Gtk.Overflow.HIDDEN)

    def set_texture(self, texture: Gdk.Texture) -> None:
        self._texture = texture
        self.queue_draw()

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        w = float(self.get_width())
        h = float(self.get_height())
        if w <= 0.0 or h <= 0.0:
            return

        radius = min(w, h) / 2.0
        bounds = Graphene.Rect().init(0.0, 0.0, w, h)
        clip_rr = Gsk.RoundedRect()
        clip_rr.init_from_rect(bounds, radius)

        snapshot.push_rounded_clip(clip_rr)
        if self._texture is not None:
            tex_w = float(self._texture.get_width())
            tex_h = float(self._texture.get_height())
            if tex_w > 0.0 and tex_h > 0.0:
                scale = max(w / tex_w, h / tex_h)
                draw_w = tex_w * scale
                draw_h = tex_h * scale
                draw_x = (w - draw_w) / 2.0
                draw_y = (h - draw_h) / 2.0

                if self._mirror:
                    snapshot.save()
                    pt = Graphene.Point()
                    pt.init(w, 0.0)
                    snapshot.translate(pt)
                    snapshot.scale(-1.0, 1.0)
                    snapshot.append_texture(
                        self._texture,
                        Graphene.Rect().init(draw_x, draw_y, draw_w, draw_h),
                    )
                    snapshot.restore()
                else:
                    snapshot.append_texture(
                        self._texture,
                        Graphene.Rect().init(draw_x, draw_y, draw_w, draw_h),
                    )
        else:
            snapshot.append_color(self._placeholder_rgba, bounds)
        snapshot.pop()

        inset = BORDER_WIDTH / 2.0
        border_bounds = Graphene.Rect().init(
            inset,
            inset,
            max(0.0, w - BORDER_WIDTH),
            max(0.0, h - BORDER_WIDTH),
        )
        border_rr = Gsk.RoundedRect()
        border_rr.init_from_rect(border_bounds, max(0.0, radius - inset))
        snapshot.append_border(
            border_rr,
            [BORDER_WIDTH, BORDER_WIDTH, BORDER_WIDTH, BORDER_WIDTH],
            [self._border_rgba] * 4,
        )


class CameraPipeline:
    """GStreamer V4L2 (or synthetic test) pipeline feeding RGBA frames to a callback."""

    def __init__(
        self,
        device: str | None,
        on_frame,
        on_error=None,
        test_pattern: bool = False,
    ) -> None:
        self._device = device
        self._on_frame = on_frame
        self._on_error = on_error
        self._test_pattern = test_pattern

        self._lock = threading.Lock()
        self._latest_frame: tuple[int, int, int, GLib.Bytes] | None = None
        self._idle_scheduled = False
        self._stopped = False

        self._pipeline: Gst.Pipeline | None = None
        self._bus: Gst.Bus | None = None

    def start(self) -> None:
        pipeline = Gst.Pipeline.new("camera-overlay-pipeline")
        if pipeline is None:
            raise RuntimeError("Failed to create GStreamer pipeline")

        queue = Gst.ElementFactory.make("queue", "q")
        scale = Gst.ElementFactory.make("videoscale", "scale")
        convert = Gst.ElementFactory.make("videoconvert", "conv")
        capsfilter = Gst.ElementFactory.make("capsfilter", "caps")
        sink = Gst.ElementFactory.make("appsink", "sink")
        if not all((queue, scale, convert, capsfilter, sink)):
            raise RuntimeError(
                "Missing a required GStreamer video conversion element"
            )

        queue.set_property("max-size-buffers", 1)
        queue.set_property("leaky", 2)  # downstream: drop oldest

        capsfilter.set_property(
            "caps",
            Gst.Caps.from_string("video/x-raw,format=RGBA,pixel-aspect-ratio=1/1,width=[1,640],height=[1,640]"),
        )

        sink.set_property("emit-signals", True)
        sink.set_property("max-buffers", 1)
        sink.set_property("drop", True)
        sink.set_property("sync", False)
        sink.connect("new-sample", self._on_new_sample)

        for elem in (queue, scale, convert, capsfilter, sink):
            pipeline.add(elem)

        if not (queue.link(scale) and scale.link(convert) and convert.link(capsfilter) and capsfilter.link(sink)):
            raise RuntimeError("Failed to link GStreamer video conversion/appsink chain")

        if self._test_pattern:
            src = Gst.ElementFactory.make("videotestsrc", "src")
            src_caps = Gst.ElementFactory.make("capsfilter", "src_caps")
            if not src or not src_caps:
                raise RuntimeError("Missing videotestsrc GStreamer element")
            src.set_property("is-live", True)
            src.set_property("pattern", "smpte")
            src_caps.set_property(
                "caps",
                Gst.Caps.from_string("video/x-raw,width=640,height=360,framerate=30/1"),
            )
            pipeline.add(src)
            pipeline.add(src_caps)
            if not (src.link(src_caps) and src_caps.link(queue)):
                raise RuntimeError("Failed to link videotestsrc chain")
        else:
            if not self._device:
                raise RuntimeError("No V4L2 device specified")
            src = Gst.ElementFactory.make("v4l2src", "src")
            decodebin = Gst.ElementFactory.make("decodebin", "dec")
            if not src or not decodebin:
                raise RuntimeError("Missing required GStreamer elements (v4l2src, decodebin)")
            src.set_property("device", self._device)
            src.set_property("do-timestamp", True)

            pipeline.add(src)
            pipeline.add(decodebin)
            if not src.link(decodebin):
                raise RuntimeError("Failed to link v4l2src to decodebin")

            decodebin.connect("pad-added", self._on_decodebin_pad_added, queue)

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error)
        bus.connect("message::eos", self._on_bus_eos)

        self._pipeline = pipeline
        self._bus = bus

        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise RuntimeError(f"Failed to start GStreamer pipeline for {self._device or 'test pattern'}")

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._latest_frame = None
        if self._bus is not None:
            self._bus.remove_signal_watch()
            self._bus = None
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None

    @staticmethod
    def _on_decodebin_pad_added(_decodebin: Gst.Element, pad: Gst.Pad, queue: Gst.Element) -> None:
        sink_pad = queue.get_static_pad("sink")
        if sink_pad is None or sink_pad.is_linked():
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        if caps is None or caps.get_size() == 0:
            return
        name = caps.get_structure(0).get_name()
        if not name.startswith("video/"):
            return
        res = pad.link(sink_pad)
        if res != Gst.PadLinkReturn.OK:
            print(f"[camera-overlay] pad link failed: {res}", file=sys.stderr, flush=True)

    def _on_new_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK

        caps = sample.get_caps()
        buf = sample.get_buffer()
        if caps is None or buf is None:
            return Gst.FlowReturn.OK

        struct = caps.get_structure(0)
        ok_w, width = struct.get_int("width")
        ok_h, height = struct.get_int("height")
        if not (ok_w and ok_h) or width <= 0 or height <= 0:
            return Gst.FlowReturn.OK

        video_meta = GstVideo.buffer_get_video_meta(buf)
        if video_meta is not None and video_meta.stride and video_meta.stride[0] > 0:
            stride = int(video_meta.stride[0])
        else:
            stride = width * 4

        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            if map_info.size < stride * height:
                return Gst.FlowReturn.OK
            gbytes = GLib.Bytes.new(map_info.data)
        finally:
            buf.unmap(map_info)

        schedule_idle = False
        with self._lock:
            if self._stopped:
                return Gst.FlowReturn.OK
            self._latest_frame = (width, height, stride, gbytes)
            if not self._idle_scheduled:
                self._idle_scheduled = True
                schedule_idle = True

        if schedule_idle:
            GLib.idle_add(self._deliver_frame_on_main_thread)

        return Gst.FlowReturn.OK

    def _deliver_frame_on_main_thread(self) -> bool:
        with self._lock:
            self._idle_scheduled = False
            if self._stopped or self._latest_frame is None:
                return GLib.SOURCE_REMOVE
            width, height, stride, gbytes = self._latest_frame
            self._latest_frame = None

        texture = Gdk.MemoryTexture.new(
            width,
            height,
            Gdk.MemoryFormat.R8G8B8A8,
            gbytes,
            stride,
        )
        self._on_frame(texture)
        return GLib.SOURCE_REMOVE

    def _on_bus_error(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        err, debug = msg.parse_error()
        detail = f"{err.message}" + (f" ({debug})" if debug else "")
        print(f"[camera-overlay] GStreamer error: {detail}", file=sys.stderr, flush=True)
        if self._on_error is not None:
            self._on_error(detail)

    def _on_bus_eos(self, _bus: Gst.Bus, _msg: Gst.Message) -> None:
        print("[camera-overlay] GStreamer stream ended (EOS)", file=sys.stderr, flush=True)
        if self._on_error is not None:
            self._on_error("The camera feed ended")


class CameraOverlayApp:
    """GTK4 Layer-Shell application hosting the draggable camera bubble."""

    def __init__(self, args: argparse.Namespace) -> None:
        self._args = args
        self._size: int = max(64, int(args.size))
        self._app = Gtk.Application(
            application_id="io.local.camera_overlay",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self._app.connect("activate", self._on_activate)
        self._app.connect("shutdown", self._on_shutdown)

        self._window: Gtk.ApplicationWindow | None = None
        self._layout: Gtk.Fixed | None = None
        self._bubble: CameraBubbleWidget | None = None
        self._pipeline: CameraPipeline | None = None

        self._mon_w = 1920
        self._mon_h = 1080
        self._margin_x = DEFAULT_EDGE_PADDING
        self._margin_y = DEFAULT_EDGE_PADDING

        self._drag_origin = (0, 0)
        self._cursor_grab: Gdk.Cursor | None = None
        self._cursor_grabbing: Gdk.Cursor | None = None
        self._ready = False
        self._failed = False

    def run(self) -> int:
        _unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, self._on_unix_signal)
        _unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, self._on_unix_signal)
        result = int(self._app.run(None))
        return 1 if self._failed else result

    def _on_frame(self, texture: Gdk.Texture) -> None:
        if self._bubble is None:
            return
        self._bubble.set_texture(texture)
        if not self._ready:
            self._ready = True
            if self._args.signal_ready:
                sys.stdout.write("1")
                sys.stdout.flush()

    def _on_camera_error(self, _detail: str) -> None:
        self._failed = True
        self._app.quit()

    def _on_unix_signal(self) -> bool:
        self._cleanup()
        self._app.quit()
        return GLib.SOURCE_REMOVE

    def _find_monitor(self, display: Gdk.Display, name: str | None) -> Gdk.Monitor | None:
        monitors = display.get_monitors()
        n = monitors.get_n_items()
        if n == 0:
            return None
        if name:
            for i in range(n):
                mon = monitors.get_item(i)
                if mon is not None and mon.get_connector() == name:
                    return mon
            available = [
                monitors.get_item(i).get_connector()
                for i in range(n)
                if monitors.get_item(i) is not None
            ]
            print(f"[camera-overlay] Monitor '{name}' not found (available: {available})", file=sys.stderr)
            return None
        return monitors.get_item(0)

    def _install_css(self, display: Gdk.Display) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_string(
            """
            window.camera-bubble {
                background-color: transparent;
                background-image: none;
                box-shadow: none;
                border: none;
            }
            """
        )
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _on_activate(self, app: Gtk.Application) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            print("[camera-overlay] No GDK display available", file=sys.stderr, flush=True)
            app.quit()
            return

        if not Gtk4LayerShell.is_supported():
            print(
                "[camera-overlay] Gtk4LayerShell is not supported on this display/compositor",
                file=sys.stderr,
                flush=True,
            )
            app.quit()
            return

        self._install_css(display)

        win = Gtk.ApplicationWindow(application=app)
        win.set_title("Camera Overlay")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_default_size(self._size, self._size)
        win.add_css_class("camera-bubble")

        Gtk4LayerShell.init_for_window(win)
        Gtk4LayerShell.set_namespace(win, "camera-overlay")
        Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.NONE)
        Gtk4LayerShell.set_exclusive_zone(win, -1)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.LEFT, True)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.RIGHT, True)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.BOTTOM, True)

        monitor = self._find_monitor(display, self._args.monitor)
        if monitor is None:
            self._on_camera_error("The selected monitor is unavailable")
            return
        Gtk4LayerShell.set_monitor(win, monitor)
        geom = monitor.get_geometry()
        if geom.width > 0 and geom.height > 0:
            self._mon_w = geom.width
            self._mon_h = geom.height

        saved = self._read_position()
        if saved is not None:
            self._margin_x = saved[0]
        elif self._args.x is not None:
            self._margin_x = self._clamp_x(self._args.x)
        else:
            self._margin_x = self._clamp_x(self._mon_w - self._size - DEFAULT_EDGE_PADDING)

        if saved is not None:
            self._margin_y = saved[1]
        elif self._args.y is not None:
            self._margin_y = self._clamp_y(self._args.y)
        else:
            self._margin_y = self._clamp_y(self._mon_h - self._size - DEFAULT_EDGE_PADDING)

        bubble = CameraBubbleWidget(size=self._size, mirror=self._args.mirror)
        self._cursor_grab = Gdk.Cursor.new_from_name("grab")
        self._cursor_grabbing = Gdk.Cursor.new_from_name("grabbing")
        if self._cursor_grab is not None:
            bubble.set_cursor(self._cursor_grab)

        drag = Gtk.GestureDrag.new()
        drag.set_button(Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        layout = Gtk.Fixed()
        layout.put(bubble, self._margin_x, self._margin_y)
        layout.add_controller(drag)
        win.set_child(layout)
        self._layout = layout
        self._window = win
        self._bubble = bubble

        pipeline = CameraPipeline(
            device=self._args.device,
            on_frame=self._on_frame,
            on_error=self._on_camera_error,
            test_pattern=self._args.test_pattern,
        )
        self._pipeline = pipeline
        try:
            pipeline.start()
        except Exception as exc:
            print(f"[camera-overlay] {exc}", file=sys.stderr, flush=True)
            self._cleanup()
            self._on_camera_error(str(exc))
            return

        win.present()
        self._place_bubble(self._margin_x, self._margin_y)
        if self._args.position_file:
            _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self._on_position_signal)

    def _read_position(self) -> tuple[int, int] | None:
        """Read "x y", each a 0..1 fraction of the free space on the monitor."""
        if not self._args.position_file:
            return None
        try:
            with open(self._args.position_file, encoding="utf-8") as file:
                x, y = (float(value) for value in file.read().split())
            return (
                self._clamp_x(round(x * (self._mon_w - self._size))),
                self._clamp_y(round(y * (self._mon_h - self._size))),
            )
        except (OSError, ValueError, OverflowError):
            return None

    def _write_position(self) -> None:
        if not self._args.position_file:
            return
        x = self._margin_x / max(1, self._mon_w - self._size)
        y = self._margin_y / max(1, self._mon_h - self._size)
        temporary = f"{self._args.position_file}.{os.getpid()}"
        try:
            with open(temporary, "w", encoding="utf-8") as file:
                file.write(f"{x:.5f} {y:.5f}")
            os.replace(temporary, self._args.position_file)
        except OSError as exc:
            print(f"[camera-overlay] Could not save the position: {exc}", file=sys.stderr, flush=True)

    def _on_position_signal(self) -> bool:
        position = self._read_position()
        if position is not None:
            self._place_bubble(*position)
        return GLib.SOURCE_CONTINUE

    def _clamp_x(self, x: int) -> int:
        return max(0, min(x, max(0, self._mon_w - self._size)))

    def _clamp_y(self, y: int) -> int:
        return max(0, min(y, max(0, self._mon_h - self._size)))

    def _on_drag_begin(self, _gesture: Gtk.GestureDrag, _start_x: float, _start_y: float) -> None:
        self._drag_origin = (self._margin_x, self._margin_y)
        if self._bubble is not None and self._cursor_grabbing is not None:
            self._bubble.set_cursor(self._cursor_grabbing)

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        self._place_bubble(
            self._clamp_x(self._drag_origin[0] + round(offset_x)),
            self._clamp_y(self._drag_origin[1] + round(offset_y)),
        )

    def _on_drag_end(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        self._on_drag_update(_gesture, offset_x, offset_y)
        self._write_position()
        if self._bubble is not None and self._cursor_grab is not None:
            self._bubble.set_cursor(self._cursor_grab)

    def _place_bubble(self, x: int, y: int) -> None:
        self._margin_x, self._margin_y = x, y
        self._layout.move(self._bubble, x, y)
        # Keep the drag coordinates stable while making the rest of the layer click-through.
        region = cairo.Region(cairo.RectangleInt(x, y, self._size, self._size))
        self._window.get_surface().set_input_region(region)

    def _cleanup(self) -> None:
        if self._pipeline is not None:
            self._pipeline.stop()
            self._pipeline = None

    def _on_shutdown(self, _app: Gtk.Application) -> None:
        self._cleanup()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Draggable always-on-top circular camera overlay for Hyprland."
    )
    parser.add_argument(
        "--device",
        default=None,
        help="V4L2 video device path (e.g. /dev/video1).",
    )
    parser.add_argument(
        "--monitor",
        default=None,
        help="Wayland monitor connector name (e.g. HDMI-A-1).",
    )
    parser.add_argument(
        "--size",
        type=int,
        default=DEFAULT_SIZE,
        help=f"Bubble diameter in pixels (default: {DEFAULT_SIZE}).",
    )
    parser.add_argument(
        "--x",
        type=int,
        default=None,
        help="Initial left margin in pixels (default: bottom-right of monitor).",
    )
    parser.add_argument(
        "--y",
        type=int,
        default=None,
        help="Initial top margin in pixels (default: bottom-right of monitor).",
    )
    parser.add_argument("--position-file", help="Remember the bubble position here; SIGUSR1 rereads it")
    parser.add_argument(
        "--mirror",
        action="store_true",
        help="Mirror the camera preview horizontally.",
    )
    parser.add_argument(
        "--test-pattern",
        action="store_true",
        help="Use GStreamer videotestsrc instead of a V4L2 device.",
    )
    parser.add_argument("--signal-ready", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.test_pattern and not args.device:
        parser.error("--device is required unless --test-pattern is specified")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.test_pattern and not os.path.exists(args.device):
        print(
            f"[camera-overlay] Warning: device '{args.device}' does not exist yet; attempting to open",
            file=sys.stderr,
            flush=True,
        )
    Gst.init(None)
    overlay = CameraOverlayApp(args)
    return overlay.run()


if __name__ == "__main__":
    raise SystemExit(main())
