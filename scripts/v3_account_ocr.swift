// Local-only helper for the optional public-profile reader. Read one normalized PNG from stdin.
// Emit matching account handles only. Do not print the screenshot, its text or Vision errors.
import Foundation
import Vision

func recognize(_ data: Data) throws -> [String] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    request.recognitionLanguages = ["en-US"]
    try VNImageRequestHandler(data: data, options: [:]).perform([request])
    var result = Set<String>()
    let pattern = try NSRegularExpression(pattern: #"(?<![\w.@])@([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])"#)
    for line in request.results ?? [] {
        guard let top = line.topCandidates(1).first else { continue }
        let text = top.string.precomposedStringWithCompatibilityMapping
        let area = NSRange(text.startIndex..<text.endIndex, in: text)
        for m in pattern.matches(in: text, range: area) {
            guard top.confidence >= 0.85, let range = Range(m.range(at: 1), in: text) else { return [] }
            result.insert(text[range].lowercased())
            if result.count > 1 { return [] }
        }
    }
    return Array(result)
}

do {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard data.starts(with: [137,80,78,71,13,10,26,10]), data.count <= 24*1024*1024 else { exit(2) }
    let bytes = try JSONEncoder().encode(recognize(data))
    FileHandle.standardOutput.write(bytes)
} catch {
    exit(1)
}
