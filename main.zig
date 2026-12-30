const std = @import("std");
const oriel = @import("oriel");
const app = @import("oriel_app");

const Allocator = std.mem.Allocator;
const Pid = std.posix.pid_t;
const Selection = struct { monitor: []const u8, camera: []const u8 };
const Sources = struct {
    monitors: []const u8,
    cameras: []const u8,
    microphones: []const u8,
    folder: []const u8,
};
const Status = struct {
    state: State = .ready,
    camera_visible: bool = false,
    path: []const u8 = "",
    message: []const u8 = "",
    bubble: Bubble,
};
const Bubble = struct { x: f64, y: f64 };
const State = enum { ready, recording, saving, processing, saved, failed };
const AudioOptions = struct {
    gain_db: i8 = 0,
    /// Most to cut from the background: 0 is off, 100 is no limit.
    noise_limit_db: u8 = 0,
};
const RecordingRequest = struct {
    monitor: []const u8,
    microphone: []const u8,
    with_camera: bool,
    gain_db: i8 = 0,
    /// Most to cut from the background: 0 is off, 100 is no limit.
    noise_limit_db: u8 = 0,
};
const gpa = oriel.gpa;

var io: std.Io = undefined;
var folder: []const u8 = "";
var position_path: []const u8 = "";
/// Fractions of the free space on the monitor. Starts in the bottom-right corner.
var bubble: Bubble = .{ .x = 0.985, .y = 0.975 };
var overlay_path: ?[]const u8 = null;
var camera_pid: ?Pid = null;
var recorder_pid: ?Pid = null;
var audio_pid: ?Pid = null;
var audio_options: AudioOptions = .{};
var output: ?[]const u8 = null;
var state: State = .ready;
var message: []const u8 = "";
var lock: std.Io.Mutex = .init;
var tray: ?*oriel.tray.Tray = null;
var host_watch: ?*oriel.tray.HostWatch = null;

fn inProgress(current: State) bool {
    return current == .recording or current == .saving or current == .processing;
}

fn trayMenu(current: State) [4]oriel.tray.MenuItem {
    return .{
        .{ .item = .{ .id = "show", .label = "Show controls" } },
        .{ .item = .{ .id = "stop", .label = "Stop recording", .enabled = current == .recording } },
        .separator,
        .{ .item = .{ .id = "quit", .label = "Quit", .enabled = !inProgress(current) } },
    };
}

fn showControls() void {
    const window = oriel.App.getWindow("main") orelse return;
    window.show();
    window.focus();
}

fn trayHostChanged(available: bool) void {
    const window = oriel.App.getWindow("main") orelse return;
    const active = inProgress(state);
    window.setHideOnClose(available and active);
    if (!available and active) showControls();
}

fn setState(next: State) void {
    state = next;
    const item = tray orelse return;
    const menu = trayMenu(next);
    item.setMenu(&menu) catch |err| std.log.warn("Updating tray menu: {s}", .{@errorName(err)});
    item.setTooltip(switch (next) {
        .recording => "Oriel Recorder is recording",
        .saving => "Oriel Recorder is saving the MP4",
        .processing => "Oriel Recorder is processing microphone audio",
        else => "Oriel Recorder",
    }) catch |err| std.log.warn("Updating tray tooltip: {s}", .{@errorName(err)});
    if (next == .failed or next == .saved) {
        showControls();
        trayHostChanged(false);
    }
}

fn onTrayMenu(id: []const u8, _: ?bool) void {
    if (std.mem.eql(u8, id, "show")) {
        showControls();
    } else if (std.mem.eql(u8, id, "stop")) {
        showControls();
        stopRecording() catch |err| {
            message = "Could not stop the recorder. Try stopping it from the controls.";
            std.log.err("Stopping recording from the tray: {s}", .{@errorName(err)});
        };
    } else if (std.mem.eql(u8, id, "quit") and !inProgress(state)) {
        oriel.App.quit(0);
    }
}

fn setup() !void {
    const menu = trayMenu(state);
    tray = oriel.tray.Tray.create(gpa, .{
        .id = "dev.oriel.Recorder",
        .title = "Oriel Recorder",
        .icon = .{ .png = @embedFile("assets/tray.png") },
        .menu = &menu,
        .on_menu = onTrayMenu,
        .on_activate = showControls,
    }) catch |err| {
        std.log.warn("System tray unavailable: {s}", .{@errorName(err)});
        return;
    };
    host_watch = oriel.tray.HostWatch.create(gpa, trayHostChanged) catch |err| blk: {
        std.log.warn("System tray host unavailable: {s}", .{@errorName(err)});
        break :blk null;
    };
}

fn destroyTray() void {
    if (host_watch) |watch| watch.deinit();
    host_watch = null;
    if (tray) |item| item.deinit();
    tray = null;
}

fn onLifecycle(event: oriel.lifecycle.Event) void {
    if (event == .terminating) destroyTray();
}

fn spawn(argv: []const []const u8) !Pid {
    const child = try std.process.spawn(io, .{
        .argv = argv,
        .stdin = .ignore,
        .stdout = .ignore,
    });
    return child.id.?;
}

fn finished(pid: *?Pid) ?c_int {
    const active = pid.* orelse return null;
    var status: c_int = 0;
    const result = std.c.waitpid(active, &status, std.c.W.NOHANG);
    if (result == 0) return null;
    if (result == -1 and std.posix.errno(result) == .INTR) return null;
    pid.* = null;
    return if (result == -1) -1 else status;
}

fn update() void {
    if (finished(&camera_pid)) |status| {
        if (status != 0) message = "Camera preview closed unexpectedly. Check that the camera feed is running.";
    }
    if (finished(&recorder_pid)) |status| {
        if (status == 0 and state == .saving) {
            const file = std.Io.Dir.cwd().statFile(io, output.?, .{}) catch null;
            if (file != null and file.?.size > 0) {
                finalizeAudio();
                return;
            }
        }
        setState(.failed);
        message = "The recorder stopped without confirming a saved MP4. Check the launch terminal for details.";
    }
    if (finished(&audio_pid)) |status| {
        if (status == 10 << 8) {
            message = "Saved without noise reduction because it could not run. Run install-local again to repair it.";
        } else if (status != 0) {
            message = "Audio processing failed. The original recording was saved.";
        }
        setState(.saved);
    }
}

fn finalizeAudio() void {
    if (audio_options.gain_db == 0 and audio_options.noise_limit_db == 0) {
        setState(.saved);
        return;
    }
    var gain_buffer: [8]u8 = undefined;
    const gain = std.fmt.bufPrint(&gain_buffer, "{d}", .{audio_options.gain_db}) catch unreachable;
    var limit_buffer: [3]u8 = undefined;
    const limit = std.fmt.bufPrint(&limit_buffer, "{d}", .{audio_options.noise_limit_db}) catch unreachable;
    audio_pid = spawn(&.{
        "python3",          "-c",  @embedFile("audio-post.py"), output.?, "--gain-db", gain,
        "--noise-limit-db", limit,
    }) catch {
        message = "Audio processing could not start. The original recording was saved.";
        setState(.saved);
        return;
    };
    setState(.processing);
}

fn stopCamera() void {
    if (camera_pid) |pid| {
        _ = std.c.kill(pid, .TERM);
        while (std.c.waitpid(pid, null, 0) == -1 and std.posix.errno(-1) == .INTR) {}
        camera_pid = null;
    }
}

fn snapshot(allocator: Allocator) !Status {
    return .{
        .state = state,
        .camera_visible = camera_pid != null,
        .path = try allocator.dupe(u8, output orelse ""),
        .message = message,
        .bubble = bubble,
    };
}

fn parseBubble(text: []const u8) ?Bubble {
    var parts = std.mem.tokenizeAny(u8, text, " \n");
    const x = std.fmt.parseFloat(f64, parts.next() orelse return null) catch return null;
    const y = std.fmt.parseFloat(f64, parts.next() orelse return null) catch return null;
    const position: Bubble = .{ .x = x, .y = y };
    return if (validBubble(position)) position else null;
}

fn validBubble(position: Bubble) bool {
    return position.x >= 0 and position.x <= 1 and position.y >= 0 and position.y <= 1;
}

/// The overlay saves here when the bubble itself is dragged.
fn readBubble() void {
    var buffer: [64]u8 = undefined;
    const text = std.Io.Dir.cwd().readFile(io, position_path, &buffer) catch return;
    if (parseBubble(text)) |position| bubble = position;
}

fn list(allocator: Allocator, argv: []const []const u8) ![]const u8 {
    const result = try std.process.run(allocator, io, .{
        .argv = argv,
        .timeout = .{ .duration = .{ .clock = .awake, .raw = .fromSeconds(5) } },
        .stdout_limit = .limited(65536),
        .stderr_limit = .limited(65536),
    });
    defer allocator.free(result.stderr);
    if (result.term != .exited or result.term.exited != 0) {
        allocator.free(result.stdout);
        return error.SourceListFailed;
    }
    if (!std.unicode.utf8ValidateSlice(result.stdout)) {
        allocator.free(result.stdout);
        return error.InvalidSourceList;
    }
    return result.stdout;
}

fn launchCamera(selection: Selection) !void {
    const args = [_][]const u8{
        "python3",
        if (overlay_path == null) "-c" else "-u",
        overlay_path orelse @embedFile("camera-overlay.py"),
        "--device",
        selection.camera,
        "--monitor",
        selection.monitor,
        "--signal-ready",
        "--position-file",
        position_path,
    };
    const child = try std.process.spawn(io, .{
        .argv = &args,
        .stdin = .ignore,
        .stdout = .pipe,
    });
    camera_pid = child.id.?;
    errdefer stopCamera();
    const pipe = child.stdout.?;
    defer pipe.close(io);
    var fd = [_]std.c.pollfd{.{ .fd = pipe.handle, .events = std.c.POLL.IN, .revents = 0 }};
    var ready: [1]u8 = undefined;
    if (std.c.poll(&fd, fd.len, 3000) <= 0 or
        (fd[0].revents & std.c.POLL.IN) == 0 or
        std.c.read(pipe.handle, &ready, ready.len) != 1 or ready[0] != '1')
        return error.CameraDidNotDeliverFrames;
}

fn cameraList(allocator: Allocator) ![]const u8 {
    return list(allocator, &.{ "v4l2-ctl", "--list-devices" }) catch |err| switch (err) {
        error.FileNotFound, error.SourceListFailed => list(allocator, &.{ "gpu-screen-recorder", "--list-v4l2-devices" }),
        else => return err,
    };
}

fn validSource(source: []const u8) bool {
    if (source.len == 0 or source.len > 256 or source[0] == '-') return false;
    for (source) |ch| {
        if (!std.ascii.isAlphanumeric(ch) and std.mem.indexOfScalar(u8, "_.-:", ch) == null) return false;
    }
    return true;
}

fn stopRecording() !void {
    update();
    const pid = recorder_pid orelse return;
    if (state != .recording) return;
    if (std.c.kill(pid, .INT) != 0) {
        update();
        if (recorder_pid != null) return error.CannotStopRecording;
        return;
    }
    setState(.saving);
}

pub const Commands = struct {
    pub fn sources(allocator: Allocator) !Sources {
        const monitors = try list(allocator, &.{ "gpu-screen-recorder", "--list-monitors" });
        errdefer allocator.free(monitors);
        const cameras = try cameraList(allocator);
        errdefer allocator.free(cameras);
        return .{
            .monitors = monitors,
            .cameras = cameras,
            .microphones = try list(allocator, &.{ "gpu-screen-recorder", "--list-audio-devices" }),
            .folder = folder,
        };
    }

    pub fn status(allocator: Allocator) !Status {
        try lock.lock(io);
        defer lock.unlock(io);
        update();
        readBubble();
        return snapshot(allocator);
    }

    pub fn camera(allocator: Allocator, selection: Selection) !Status {
        try lock.lock(io);
        defer lock.unlock(io);
        update();
        if (inProgress(state)) return error.RecordingInProgress;
        if (selection.camera.len != 0) {
            if (!validSource(selection.monitor) or !std.mem.startsWith(u8, selection.camera, "/dev/video") or
                !validSource(selection.camera["/dev/".len..]))
                return error.InvalidCamera;
        }
        stopCamera();
        message = "";
        if (selection.camera.len != 0) {
            try launchCamera(selection);
        }
        return snapshot(allocator);
    }

    pub fn start(allocator: Allocator, args: RecordingRequest) !Status {
        try lock.lock(io);
        defer lock.unlock(io);
        update();
        if (inProgress(state)) return error.RecordingInProgress;
        if (args.gain_db < -12 or args.gain_db > 24) return error.InvalidMicGain;
        if (args.noise_limit_db > 100) return error.InvalidNoiseLimit;
        if (!validSource(args.monitor)) return error.InvalidMonitor;
        if (args.microphone.len != 0 and !validSource(args.microphone)) return error.InvalidMicrophone;
        if (args.with_camera and camera_pid == null) return error.CameraNotRunning;

        try std.Io.Dir.cwd().createDirPath(io, folder);
        var suffix: [5]u8 = undefined;
        io.random(&suffix);
        const path = try std.fmt.allocPrint(gpa, "{s}/Recording-{d}-{x}.mp4", .{
            folder, std.Io.Clock.real.now(io).toSeconds(), &suffix,
        });
        errdefer gpa.free(path);
        const response_path = try allocator.dupe(u8, path);
        errdefer allocator.free(response_path);
        const cmd = [_][]const u8{
            "gpu-screen-recorder", "-w",  args.monitor, "-c", "mp4", "-k", "h264",
            "-ac",                 "aac", "-f",         "30", "-o",  path, "-a",
            args.microphone,
        };
        recorder_pid = try spawn(if (args.microphone.len == 0) cmd[0 .. cmd.len - 2] else &cmd);
        if (output) |previous| gpa.free(previous);
        output = path;
        audio_options = if (args.microphone.len == 0) .{} else .{ .gain_db = args.gain_db, .noise_limit_db = args.noise_limit_db };
        message = "";
        setState(.recording);
        if (host_watch) |watch| {
            if (watch.available()) {
                if (oriel.App.getWindow("main")) |window| {
                    window.setHideOnClose(true);
                    window.hide();
                }
            }
        }
        return .{ .state = state, .camera_visible = camera_pid != null, .path = response_path, .bubble = bubble };
    }

    pub fn stop(allocator: Allocator) !Status {
        try lock.lock(io);
        defer lock.unlock(io);
        try stopRecording();
        return snapshot(allocator);
    }

    pub fn moveBubble(position: Bubble) !void {
        try lock.lock(io);
        defer lock.unlock(io);
        if (!validBubble(position)) return error.InvalidBubblePosition;
        var buffer: [64]u8 = undefined;
        const text = try std.fmt.bufPrint(&buffer, "{d:.5} {d:.5}", .{ position.x, position.y });
        try std.Io.Dir.cwd().writeFile(io, .{ .sub_path = position_path, .data = text });
        bubble = position;
        if (camera_pid) |pid| _ = std.c.kill(pid, .USR1);
    }

    pub fn openFolder() !void {
        // gio hands the request to the file manager and exits.
        const result = try std.process.run(gpa, io, .{
            .argv = &.{ "gio", "open", folder },
            .timeout = .{ .duration = .{ .clock = .awake, .raw = .fromSeconds(5) } },
        });
        defer gpa.free(result.stdout);
        defer gpa.free(result.stderr);
        if (result.term != .exited or result.term.exited != 0) return error.CannotOpenFolder;
    }
};

pub fn main(init: std.process.Init) !u8 {
    const status = try run(init);
    try oriel.checkHeapLeaks();
    return status;
}

fn run(init: std.process.Init) !u8 {
    io = init.io;
    const home = init.environ_map.get("HOME") orelse return error.HomeNotSet;
    folder = try std.fs.path.join(gpa, &.{ home, "Videos", "Oriel Recorder" });
    defer gpa.free(folder);
    const state_folder = if (init.environ_map.get("XDG_STATE_HOME")) |base|
        try std.fs.path.join(gpa, &.{ base, "oriel-recorder" })
    else
        try std.fs.path.join(gpa, &.{ home, ".local", "state", "oriel-recorder" });
    defer gpa.free(state_folder);
    try std.Io.Dir.cwd().createDirPath(io, state_folder);
    position_path = try std.fs.path.join(gpa, &.{ state_folder, "bubble" });
    defer gpa.free(position_path);
    overlay_path = init.environ_map.get("ORIEL_CAMERA_OVERLAY");
    try oriel.lifecycle.subscribe(onLifecycle);
    defer {
        destroyTray();
        if (recorder_pid) |pid| {
            if (state == .recording) _ = std.c.kill(pid, .INT);
            while (std.c.waitpid(pid, null, 0) == -1 and std.posix.errno(-1) == .INTR) {}
        }
        if (audio_pid) |pid| {
            while (std.c.waitpid(pid, null, 0) == -1 and std.posix.errno(-1) == .INTR) {}
        }
        stopCamera();
        if (output) |path| gpa.free(path);
    }
    return oriel.main(init, .{ .commands = Commands, .events = struct {} }, .{
        .app = app.build,
        .window = .{ .title = "Oriel Recorder", .width = 540, .height = 760, .min_width = 400, .min_height = 480 },
        .setup = setup,
    });
}

test "source enumeration frees process output after success and failure" {
    io = std.testing.io;
    {
        const result = try list(gpa, &.{ "/bin/sh", "-c", "printf HDMI-A-1; printf ignored >&2" });
        defer gpa.free(result);
        try std.testing.expectEqualStrings("HDMI-A-1", result);
    }
    try std.testing.expectError(error.SourceListFailed, list(gpa, &.{ "/bin/sh", "-c", "printf failed; exit 1" }));
    try oriel.checkHeapLeaks();
}

test "tray only offers stop during recording and quit after saving" {
    const ready = trayMenu(.ready);
    const recording = trayMenu(.recording);
    const saving = trayMenu(.saving);
    const saved = trayMenu(.saved);
    try std.testing.expect(!ready[1].item.enabled and ready[3].item.enabled);
    try std.testing.expect(recording[1].item.enabled and !recording[3].item.enabled);
    try std.testing.expect(!saving[1].item.enabled and !saving[3].item.enabled);
    try std.testing.expect(!saved[1].item.enabled and saved[3].item.enabled);
}

test "bubble positions outside the screen are rejected" {
    try std.testing.expectEqual(Bubble{ .x = 0.25, .y = 1 }, parseBubble("0.25 1.00000\n").?);
    for ([_][]const u8{ "", "0.5", "x 1", "-0.1 0", "0 1.1", "nan 0" }) |text| {
        try std.testing.expectEqual(null, parseBubble(text));
    }
}
