const std = @import("std");
const oriel = @import("oriel");

pub fn build(b: *std.Build) void {
    const target = oriel.resolveTarget(b, b.standardTargetOptions(.{}));
    const dep = b.dependency("oriel", .{
        .target = target,
        .optimize = b.standardOptimizeOption(.{}),
        .checked_heap = true,
        .heap_leak_check = b.option(bool, "heap_leak_check", "Check for Zigward leaks on clean shutdown") orelse false,
    });
    const recorder = oriel.addApp(b, dep, .{
        .name = "oriel-recorder",
        .root_source_file = b.path("main.zig"),
        .icon = b.path("assets/icon.png"),
        .frontend = .{
            .dir = "web",
            .dist = ".",
            .build_command = null,
            .install_command = null,
            .dev = null,
            .types_path = null,
        },
        .package = .{
            .id = "dev.oriel.Recorder",
            .name = "Oriel Recorder",
            .summary = "Record your screen, voice, and camera",
            .version = "0.1.0",
        },
    });
    const tests = b.addTest(.{ .root_module = recorder.exe.root_module, .use_llvm = true });
    b.step("test", "Test recorder allocations and child process cleanup").dependOn(&b.addRunArtifact(tests).step);
    if (b.lazyImport(@This(), "zigatlas")) |atlas| {
        _ = atlas.addAtlasStep(b, .{
            .name = "oriel-recorder",
            .roots = &.{ "build.zig", "main.zig" },
        });
    }
}
