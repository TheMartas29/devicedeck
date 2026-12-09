// simcap: live screen of one booted iOS simulator as JPEG frames, for the devicedeck page. View only.
//
// side_panels.py builds this with `xcrun swiftc -O` on first use and runs one per watched simulator:
//   simcap <udid> <developer dir> <max fps> <longest side px> <jpeg quality>
// stdout: frames, each a 4-byte big-endian JPEG length, the shown display's width and height in
// pixels as shown (after any turn below) (2 bytes each, big-endian) and the JPEG. A frame goes out only when the screen changed,
// at most <max fps> per second, always the newest one. stderr: errors. The process ends when stdin
// closes (phoned went away) or the simulator stops answering.
//
// A foldable (iPhone Duo) has two displays, folded and open, each with its own framebuffer. The
// shown one is the display that last drew a frame; at start, the larger one that is not black.
//
// It reads the simulator's framebuffer IOSurface through Apple's private CoreSimulator and
// SimulatorKit frameworks, the way facebook/idb (FBSimulatorControl/Framebuffer) and
// EvanBacon/serve-sim (SimNative/FrameCapture.swift) do: SimServiceContext -> device set ->
// SimDevice -> io.ioPorts -> the descriptor with framebufferSurface -> registerScreenCallbacks.
// The ports are XPC proxies, so every call goes through objc_msgSend (KVC throws on them).
// Private API can change with any Xcode: when this fails, side_panels.py falls back to
// `simctl io screenshot`.
import CoreGraphics
import Foundation
import ImageIO
import IOSurface
import ObjectiveC
import UniformTypeIdentifiers

func fail(_ message: String, _ code: Int32 = 2) -> Never {
    FileHandle.standardError.write(("simcap: " + message + "\n").data(using: .utf8)!)
    exit(code)
}

let args = CommandLine.arguments
guard args.count == 6 || args.count == 7, let udid = NSUUID(uuidString: args[1]), let maxFps = Double(args[3]),
      let longest = Double(args[4]), let quality = Double(args[5]), maxFps > 0, longest > 0 else {
    fail("usage: simcap <udid> <developer dir> <max fps> <longest side px> <jpeg quality> [WxH:deg,...]", 64)
}
// Displays whose panel is mounted turned (iPhone Duo's inner display: a portrait framebuffer on a
// landscape panel): framebuffer size -> degrees to turn the image clockwise, so it shows upright.
var rotations: [String: Int] = [:]
if args.count == 7 {
    for item in args[6].split(separator: ",") {
        let parts = item.split(separator: ":")
        if parts.count == 2, let degrees = Int(parts[1]), [90, 180, 270].contains(degrees) {
            rotations[String(parts[0])] = degrees
        }
    }
}
let developerDir = args[2]
let simulatorKit = URL(fileURLWithPath: developerDir).deletingLastPathComponent()
    .appendingPathComponent("SharedFrameworks/SimulatorKit.framework/SimulatorKit").path
guard dlopen("/Library/Developer/PrivateFrameworks/CoreSimulator.framework/CoreSimulator", RTLD_NOW) != nil,
      dlopen(simulatorKit, RTLD_NOW) != nil else {
    fail("cannot load CoreSimulator or SimulatorKit (\(simulatorKit))", 3)
}

let msgSend = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "objc_msgSend")!
typealias Send0 = @convention(c) (AnyObject, Selector) -> Unmanaged<AnyObject>?
typealias SendErr = @convention(c) (AnyObject, Selector, AnyObject?, UnsafeMutablePointer<NSError?>?) -> Unmanaged<AnyObject>?
typealias SendRegister = @convention(c) (AnyObject, Selector, NSUUID, DispatchQueue,
                                         @convention(block) () -> Void,
                                         @convention(block) (AnyObject?, AnyObject?) -> Void,
                                         @convention(block) (AnyObject?) -> Void) -> Void
typealias SendUUID = @convention(c) (AnyObject, Selector, NSUUID) -> Void

func call(_ object: AnyObject, _ selector: String) -> AnyObject? {
    unsafeBitCast(msgSend, to: Send0.self)(object, NSSelectorFromString(selector))?.takeUnretainedValue()
}

func callErr(_ object: AnyObject, _ selector: String, _ arg: AnyObject?) -> AnyObject? {
    var error: NSError?
    let out = unsafeBitCast(msgSend, to: SendErr.self)(object, NSSelectorFromString(selector), arg, &error)
    if let error { fail("\(selector) \(error.localizedDescription)") }
    return out?.takeUnretainedValue()
}

guard let contextClass = NSClassFromString("SimServiceContext"),
      let context = callErr(contextClass, "sharedServiceContextForDeveloperDir:error:", developerDir as NSString),
      let deviceSet = callErr(context, "defaultDeviceSetWithError:", nil),
      let byUDID = call(deviceSet, "devicesByUDID") as? NSDictionary,
      let device = byUDID[udid] as AnyObject? else {
    fail("no simulator \(args[1])")
}
guard let io = call(device, "io"), let ports = call(io, "ioPorts") as? [AnyObject] else {
    fail("the simulator has no IO ports (is it booted?)")
}

// Every display with a framebuffer: one on most models, two on a foldable.
var screens: [AnyObject] = []
var surfaces: [IOSurfaceRef] = []
for port in ports {
    guard let descriptor = call(port, "descriptor"),
          descriptor.responds(to: NSSelectorFromString("framebufferSurface")),
          let surface = call(descriptor, "framebufferSurface") else { continue }
    screens.append(descriptor)
    surfaces.append(unsafeBitCast(surface, to: IOSurfaceRef.self))
}
guard !screens.isEmpty else { fail("no framebuffer display port") }

// Whether a display shows nothing (a foldable's display that is off): a sparse sample is enough.
func isBlack(_ ref: IOSurfaceRef) -> Bool {
    IOSurfaceLock(ref, .readOnly, nil)
    defer { IOSurfaceUnlock(ref, .readOnly, nil) }
    let width = IOSurfaceGetWidth(ref), height = IOSurfaceGetHeight(ref), row = IOSurfaceGetBytesPerRow(ref)
    let base = IOSurfaceGetBaseAddress(ref).assumingMemoryBound(to: UInt8.self)
    for y in stride(from: height / 20, to: height, by: max(1, height / 10)) {
        for x in stride(from: width / 20, to: width, by: max(1, width / 10)) {
            let p = base + y * row + x * 4
            if p[0] > 16 || p[1] > 16 || p[2] > 16 { return false }
        }
    }
    return true
}

let order = surfaces.indices.sorted {
    IOSurfaceGetWidth(surfaces[$0]) * IOSurfaceGetHeight(surfaces[$0]) >
        IOSurfaceGetWidth(surfaces[$1]) * IOSurfaceGetHeight(surfaces[$1])
}
var active = order.first { !isBlack(surfaces[$0]) } ?? order[0]

signal(SIGPIPE, SIG_IGN)
let state = DispatchQueue(label: "simcap.state")    // owns every var below
let encoder = DispatchQueue(label: "simcap.encode")
var dirty = true
var busy = false
var lastSent = DispatchTime(uptimeNanoseconds: 0)
let interval = UInt64(1e9 / maxFps)
let srgb = CGColorSpace(name: CGColorSpace.sRGB)!
let bgra = CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue

func jpeg(_ ref: IOSurfaceRef) -> Data? {
    IOSurfaceLock(ref, .readOnly, nil)
    defer { IOSurfaceUnlock(ref, .readOnly, nil) }
    let width = IOSurfaceGetWidth(ref), height = IOSurfaceGetHeight(ref)
    guard width > 0, height > 0,
          let source = CGContext(data: IOSurfaceGetBaseAddress(ref), width: width, height: height,
                                 bitsPerComponent: 8, bytesPerRow: IOSurfaceGetBytesPerRow(ref),
                                 space: srgb, bitmapInfo: bgra),
          let full = source.makeImage() else { return nil }
    let scale = min(1.0, longest / Double(max(width, height)))
    let outW = max(1, Int(Double(width) * scale)), outH = max(1, Int(Double(height) * scale))
    let turn = rotations["\(width)x\(height)"] ?? 0
    let (canvasW, canvasH) = turn == 90 || turn == 270 ? (outH, outW) : (outW, outH)
    guard let small = CGContext(data: nil, width: canvasW, height: canvasH, bitsPerComponent: 8, bytesPerRow: 0,
                                space: srgb, bitmapInfo: bgra) else { return nil }
    small.interpolationQuality = .medium
    switch turn {  // CoreGraphics: origin bottom left, positive angles turn counterclockwise
    case 90: small.translateBy(x: 0, y: CGFloat(canvasH)); small.rotate(by: -.pi / 2)
    case 180: small.translateBy(x: CGFloat(canvasW), y: CGFloat(canvasH)); small.rotate(by: .pi)
    case 270: small.translateBy(x: CGFloat(canvasW), y: 0); small.rotate(by: .pi / 2)
    default: break
    }
    small.draw(full, in: CGRect(x: 0, y: 0, width: outW, height: outH))
    guard let image = small.makeImage() else { return nil }
    let data = NSMutableData()
    guard let destination = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else {
        return nil
    }
    CGImageDestinationAddImage(destination, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
    return CGImageDestinationFinalize(destination) ? data as Data : nil
}

func writeAll(_ data: Data) {
    data.withUnsafeBytes { (buffer: UnsafeRawBufferPointer) in
        var offset = 0
        while offset < buffer.count {
            let written = write(1, buffer.baseAddress! + offset, buffer.count - offset)
            if written <= 0 {
                if written < 0 && errno == EINTR { continue }
                exit(0)  // the reader went away
            }
            offset += written
        }
    }
}

// Called on `state`. Encodes the newest surface unless an encode runs or the fps cap says wait.
func pump() {
    guard dirty, !busy else { return }
    let now = DispatchTime.now()
    let due = lastSent.uptimeNanoseconds + interval
    if now.uptimeNanoseconds < due {
        busy = true  // one timer at a time
        state.asyncAfter(deadline: DispatchTime(uptimeNanoseconds: due)) { busy = false; pump() }
        return
    }
    dirty = false
    busy = true
    lastSent = now
    let ref = surfaces[active]
    encoder.async {
        let data = jpeg(ref)
        if let data {
            var length = UInt32(data.count).bigEndian
            let w = IOSurfaceGetWidth(ref), h = IOSurfaceGetHeight(ref)
            let turned = [90, 270].contains(rotations["\(w)x\(h)"] ?? 0)
            var width = UInt16(clamping: turned ? h : w).bigEndian
            var height = UInt16(clamping: turned ? w : h).bigEndian
            writeAll(Data(bytes: &length, count: 4) + Data(bytes: &width, count: 2) +
                     Data(bytes: &height, count: 2) + data)
        }
        state.async { busy = false; pump() }
    }
}

let token = NSUUID()
let register = NSSelectorFromString(
    "registerScreenCallbacksWithUUID:callbackQueue:frameCallback:surfacesChangedCallback:propertiesChangedCallback:")
for (index, screen) in screens.enumerated() {
    guard screen.responds(to: register) else { fail("this Xcode has no registerScreenCallbacks") }
    // A display that draws becomes the shown one (folding or unfolding a Duo), unless it only
    // drew black while switching off.
    let onFrame: @convention(block) () -> Void = {
        if index != active && !isBlack(surfaces[index]) { active = index }
        if index == active { dirty = true; pump() }
    }
    let onSurfaces: @convention(block) (AnyObject?, AnyObject?) -> Void = { unmasked, _ in
        if let unmasked { surfaces[index] = unsafeBitCast(unmasked, to: IOSurfaceRef.self) }
        if index == active { dirty = true; pump() }
    }
    let onProperties: @convention(block) (AnyObject?) -> Void = { _ in }
    unsafeBitCast(msgSend, to: SendRegister.self)(screen, register, token, state, onFrame, onSurfaces, onProperties)
}
state.async { pump() }  // the current screen right away, also when it never changes

// stdin closing means phoned is gone. Blocks this thread; callbacks run on their queues.
var byte: UInt8 = 0
while read(0, &byte, 1) > 0 {}
for screen in screens {
    unsafeBitCast(msgSend, to: SendUUID.self)(screen, NSSelectorFromString("unregisterScreenCallbacksWithUUID:"), token)
}
exit(0)
