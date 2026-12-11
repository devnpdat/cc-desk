// apptap: thu tiếng output của 1 app (mặc định Webex) bằng Core Audio Process Tap -> PCM f32le ra stdout.
// Dùng: apptap [chuỗi-bundle-id...]   (stderr in định dạng)
import CoreAudio
import AudioToolbox
import Foundation
setvbuf(stdout, nil, _IOFBF, 1 << 16)
let sys = AudioObjectID(kAudioObjectSystemObject)
func addr(_ s: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
  AudioObjectPropertyAddress(mSelector: s, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain) }
func ids(_ obj: AudioObjectID, _ s: AudioObjectPropertySelector) -> [AudioObjectID] {
  var a = addr(s); var sz: UInt32 = 0; AudioObjectGetPropertyDataSize(obj, &a, 0, nil, &sz)
  var r = [AudioObjectID](repeating: 0, count: Int(sz) / 4); AudioObjectGetPropertyData(obj, &a, 0, nil, &sz, &r); return r }
func str(_ obj: AudioObjectID, _ s: AudioObjectPropertySelector) -> String {
  var a = addr(s); var sz = UInt32(MemoryLayout<CFString?>.size); var v: Unmanaged<CFString>? = nil
  let st = AudioObjectGetPropertyData(obj, &a, 0, nil, &sz, &v); return st == 0 ? (v?.takeRetainedValue() as String? ?? "") : "" }
func log(_ s: String) { FileHandle.standardError.write((s + "\n").data(using: .utf8)!) }
let wants = CommandLine.arguments.count > 1 ? Array(CommandLine.arguments.dropFirst()).map { $0.lowercased() } : ["webex", "cisco"]
let procs = ids(sys, kAudioHardwarePropertyProcessObjectList).filter { p in
  let b = str(p, kAudioProcessPropertyBundleID).lowercased(); return wants.contains { b.contains($0) } }
for p in procs { log("tap process: \(str(p, kAudioProcessPropertyBundleID))") }
if procs.isEmpty { log("ERR: không thấy process khớp \(wants)"); exit(2) }
let desc = ProcessInfo.processInfo.environment["APPTAP_GLOBAL"] == "1" ? CATapDescription(stereoGlobalTapButExcludeProcesses: []) : CATapDescription(stereoMixdownOfProcesses: procs)
desc.uuid = UUID(); desc.isPrivate = true; desc.muteBehavior = .unmuted
var tap = AudioObjectID(kAudioObjectUnknown)
var st = AudioHardwareCreateProcessTap(desc, &tap)
if st != 0 { log("ERR create tap \(st)"); exit(3) }
var fa = addr(kAudioTapPropertyFormat); var asbd = AudioStreamBasicDescription(); var fsz = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
AudioObjectGetPropertyData(tap, &fa, 0, nil, &fsz, &asbd)
log("format: rate=\(asbd.mSampleRate) ch=\(asbd.mChannelsPerFrame) bits=\(asbd.mBitsPerChannel) flags=\(asbd.mFormatFlags)")
var oa = addr(kAudioHardwarePropertyDefaultSystemOutputDevice); var out = AudioObjectID(0); var osz = UInt32(4)
AudioObjectGetPropertyData(sys, &oa, 0, nil, &osz, &out)
let outUID = str(out, kAudioDevicePropertyDeviceUID)
let noSub = ProcessInfo.processInfo.environment["APPTAP_NOSUB"] == "1"
var agg: [String: Any] = [kAudioAggregateDeviceNameKey: "ccd-apptap", kAudioAggregateDeviceUIDKey: UUID().uuidString,
  kAudioAggregateDeviceIsPrivateKey: true, kAudioAggregateDeviceIsStackedKey: false, kAudioAggregateDeviceTapAutoStartKey: true,
  kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true, kAudioSubTapUIDKey: desc.uuid.uuidString]]]
if !noSub { agg[kAudioAggregateDeviceMainSubDeviceKey] = outUID; agg[kAudioAggregateDeviceSubDeviceListKey] = [[kAudioSubDeviceUIDKey: outUID]] }
log("mode: \(noSub ? "tap-only" : "tap+output \(outUID)")")
var aggID = AudioObjectID(0)
st = AudioHardwareCreateAggregateDevice(agg as CFDictionary, &aggID)
if st != 0 { log("ERR create aggregate \(st)"); AudioHardwareDestroyProcessTap(tap); exit(4) }
var procID: AudioDeviceIOProcID?
var sigs: [DispatchSourceSignal] = []
let q = DispatchQueue(label: "io")
var bytes = 0
st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, q) { _, inData, _, _, _ in
  let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inData))
  for b in abl { if let d = b.mData { fwrite(d, 1, Int(b.mDataByteSize), stdout); bytes += Int(b.mDataByteSize) } }
}
if st != 0 { log("ERR ioproc \(st)"); exit(5) }
func cleanup() { AudioDeviceStop(aggID, procID); AudioDeviceDestroyIOProcID(aggID, procID!); AudioHardwareDestroyAggregateDevice(aggID); AudioHardwareDestroyProcessTap(tap); fflush(stdout) }
for s in [SIGINT, SIGTERM, SIGPIPE] { signal(s, SIG_IGN); let src = DispatchSource.makeSignalSource(signal: s, queue: .main); src.setEventHandler { cleanup(); exit(0) }; src.resume(); sigs.append(src) }
st = AudioDeviceStart(aggID, procID)
if st != 0 { log("ERR start \(st)"); cleanup(); exit(6) }
log("recording…")
// Theo dõi: process Webex còn sống & output mặc định không đổi; sai -> thoát để supervisor bám lại
let tapped = Set(procs); let startOut = out
var lastBytes = -1; var stall = 0
let timer = DispatchSource.makeTimerSource(queue: .main)
timer.schedule(deadline: .now() + 3, repeating: 3)
timer.setEventHandler {
  let alive = Set(ids(sys, kAudioHardwarePropertyProcessObjectList))
  var cur = AudioObjectID(0); var sz = UInt32(4); var a = addr(kAudioHardwarePropertyDefaultSystemOutputDevice)
  AudioObjectGetPropertyData(sys, &a, 0, nil, &sz, &cur)
  if !tapped.isSubset(of: alive) { log("process Webex đã thoát -> dừng"); cleanup(); exit(10) }
  let b = q.sync { bytes }
  if b == lastBytes { stall += 1; if stall >= 2 { log("không nhận được âm thanh 6s -> dừng"); cleanup(); exit(12) } } else { stall = 0 }
  lastBytes = b
  if !noSub && cur != startOut { log("output mặc định đổi -> dừng để bám lại"); cleanup(); exit(11) }
}
timer.resume()
dispatchMain()
