// Prints one line per CoreAudio client process: "<pid>\t<isRunningInput 0|1>\t<bundleID>".
// Needs macOS 14.2+ (process objects). No permissions required.
import CoreAudio
import Foundation

func address(_ sel: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
}

func scalar<T: FixedWidthInteger>(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector, _ zero: T) -> T {
    var a = address(sel), v = zero, size = UInt32(MemoryLayout<T>.size)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v) == noErr ? v : zero
}

func bundleID(_ obj: AudioObjectID) -> String {
    var a = address(kAudioProcessPropertyBundleID)
    var ref: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    guard AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &ref) == noErr, let s = ref else { return "" }
    return s.takeRetainedValue() as String
}

let system = AudioObjectID(kAudioObjectSystemObject)
var a = address(kAudioHardwarePropertyProcessObjectList)
var size: UInt32 = 0
guard AudioObjectGetPropertyDataSize(system, &a, 0, nil, &size) == noErr else { exit(1) }
var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
guard AudioObjectGetPropertyData(system, &a, 0, nil, &size, &ids) == noErr else { exit(1) }
for id in ids {
    let pid = scalar(id, kAudioProcessPropertyPID, pid_t(0))
    let input = scalar(id, kAudioProcessPropertyIsRunningInput, UInt32(0))
    print("\(pid)\t\(input)\t\(bundleID(id))")
}
