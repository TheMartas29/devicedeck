// simcap: live screen of one booted iOS simulator as JPEG frames, for the devicedeck page. View only.
//
// side_panels.py builds this with `xcrun swiftc -O` on first use and runs one per watched simulator:
//   simcap <udid> <developer dir> <max fps> <longest side px> <jpeg quality>
// stdout: frames, each a 4-byte big-endian length and a JPEG. A frame goes out only when the screen
// changed, at most <max fps> per second, always the newest one. stderr: errors. The process ends
// when stdin closes (phoned went away) or the simulator stops answering.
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
guard args.count == 6, let udid = NSUUID(uuidString: args[1]), let maxFps = Double(args[3]),
      let longest = Double(args[4]), let quality = Double(args[5]), maxFps > 0, longest > 0 else {
    fail("usage: simcap <udid> <developer dir> <max fps> <longest side px> <jpeg quality>", 64)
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

// The main display is the largest framebuffer.
var screen: AnyObject?
var bestArea = 0
for port in ports {
    guard let descriptor = call(port, "descriptor"),
          descriptor.responds(to: NSSelectorFromString("framebufferSurface")),
          let surface = call(descriptor, "framebufferSurface") else { continue }
    let ref = unsafeBitCast(surface, to: IOSurfaceRef.self)
    let area = IOSurfaceGetWidth(ref) * IOSurfaceGetHeight(ref)
    if area > bestArea { bestArea = area; screen = descriptor }
}
guard let screen, let firstSurface = call(screen, "framebufferSurface") else {
    fail("no framebuffer display port")
}

signal(SIGPIPE, SIG_IGN)
let state = DispatchQueue(label: "simcap.state")    // owns every var below
let encoder = DispatchQueue(label: "simcap.encode")
var surface = unsafeBitCast(firstSurface, to: IOSurfaceRef.self)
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
    guard let small = CGContext(data: nil, width: outW, height: outH, bitsPerComponent: 8, bytesPerRow: 0,
                                space: srgb, bitmapInfo: bgra) else { return nil }
    small.interpolationQuality = .medium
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
    let ref = surface
    encoder.async {
        let data = jpeg(ref)
        if let data {
            var length = UInt32(data.count).bigEndian
            writeAll(Data(bytes: &length, count: 4) + data)
        }
        state.async { busy = false; pump() }
    }
}

let onFrame: @convention(block) () -> Void = { dirty = true; pump() }
let onSurfaces: @convention(block) (AnyObject?, AnyObject?) -> Void = { unmasked, _ in
    if let unmasked { surface = unsafeBitCast(unmasked, to: IOSurfaceRef.self) }
    dirty = true
    pump()
}
let onProperties: @convention(block) (AnyObject?) -> Void = { _ in }
let token = NSUUID()
let register = NSSelectorFromString(
    "registerScreenCallbacksWithUUID:callbackQueue:frameCallback:surfacesChangedCallback:propertiesChangedCallback:")
guard screen.responds(to: register) else { fail("this Xcode has no registerScreenCallbacks") }
unsafeBitCast(msgSend, to: SendRegister.self)(screen, register, token, state, onFrame, onSurfaces, onProperties)
state.async { pump() }  // the current screen right away, also when it never changes

// stdin closing means phoned is gone. Blocks this thread; callbacks run on their queues.
var byte: UInt8 = 0
while read(0, &byte, 1) > 0 {}
unsafeBitCast(msgSend, to: SendUUID.self)(screen, NSSelectorFromString("unregisterScreenCallbacksWithUUID:"), token)
exit(0)
