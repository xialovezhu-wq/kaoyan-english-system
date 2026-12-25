#!/usr/bin/env swift

import Foundation
#if canImport(CoreGraphics)
import CoreGraphics
#endif

struct OCRLine: Codable {
    let text: String
    let confidence: Float
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

// Leaves follow (minX, input index). Each subtree stores the highest
// remaining midY, so a band search or removal takes O(log n).
private struct RemainingHeights {
    private let base: Int
    private var maxima: [CGFloat]

    init(_ heights: [CGFloat]) {
        var size = 1
        while size < heights.count { size *= 2 }
        base = size
        maxima = Array(repeating: -.infinity, count: size * 2)
        for i in heights.indices { maxima[size + i] = heights[i] }
        for node in (1..<size).reversed() {
            maxima[node] = max(maxima[node * 2], maxima[node * 2 + 1])
        }
    }

    var highest: CGFloat { maxima[1] }

    // The predicate must hold at the root and stay true as height increases.
    func first(where matches: (CGFloat) -> Bool) -> Int {
        var node = 1
        while node < base {
            node *= 2
            if !matches(maxima[node]) { node += 1 }
        }
        return node - base
    }

    func highest(before position: Int) -> CGFloat {
        var node = base + position
        var result: CGFloat = -.infinity
        while node > 1 {
            if node % 2 == 1 { result = max(result, maxima[node - 1]) }
            node /= 2
        }
        return result
    }

    mutating func remove(_ position: Int) {
        var node = base + position
        maxima[node] = -.infinity
        while node > 1 {
            node /= 2
            maxima[node] = max(maxima[node * 2], maxima[node * 2 + 1])
        }
    }
}

func orderedLines<Observation>(
    _ observations: [Observation],
    extract: (Observation) -> (box: CGRect, text: String, confidence: Float)?
) -> [OCRLine] {
    // A missing candidate must have no influence on the visible reading order.
    let visible = observations.compactMap(extract)
    let positions = visible.indices.sorted {
        (visible[$0].box.minX, $0) < (visible[$1].box.minX, $1)
    }
    var columnStart = Array(positions.indices)
    for i in positions.indices.dropFirst()
        where visible[positions[i]].box.minX == visible[positions[i - 1]].box.minX {
        columnStart[i] = columnStart[i - 1]
    }
    var heights = RemainingHeights(positions.map { visible[$0].box.midY })
    let tolerance: CGFloat = 0.008
    var lines: [OCRLine] = []
    for _ in positions {
        // Pairwise tolerance is not transitive. Pick one leftmost line from
        // the highest remaining band, then recompute the band after removal.
        let top = heights.highest
        var next = heights.first { top - $0 <= tolerance }
        let left = heights.highest(before: columnStart[next])
        if visible[positions[next]].box.midY - left <= tolerance {
            // A lower box farther left can precede only some equal-x lines.
            // Prefer the first unblocked tie. If all are blocked, break the
            // cycle at the original leftmost choice, preserving vertical order.
            let free = heights.first { $0 - left > tolerance }
            if columnStart[free] == columnStart[next] { next = free }
        }
        let (box, text, confidence) = visible[positions[next]]
        lines.append(OCRLine(text: text, confidence: confidence, x: box.minX, y: box.minY,
                             width: box.width, height: box.height))
        heights.remove(next)
    }
    return lines
}

#if !OCR_ORDER_TESTING
import AppKit
import Vision

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

guard CommandLine.arguments.count >= 2 else {
    fail("usage: vision_ocr.swift IMAGE [--text]")
}

let imagePath = CommandLine.arguments[1]
let textOnly = CommandLine.arguments.contains("--text")
guard let nsImage = NSImage(contentsOfFile: imagePath) else {
    fail("cannot open image: \(imagePath)")
}

var rect = NSRect(origin: .zero, size: nsImage.size)
guard let cgImage = nsImage.cgImage(forProposedRect: &rect, context: nil, hints: nil) else {
    fail("cannot create CGImage: \(imagePath)")
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.minimumTextHeight = 0.006

let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
} catch {
    fail("Vision OCR failed: \(error)")
}

let lines = orderedLines(request.results ?? []) { observation in
    guard let candidate = observation.topCandidates(1).first else { return nil }
    return (observation.boundingBox, candidate.string, candidate.confidence)
}

if textOnly {
    for line in lines {
        print(line.text)
    }
} else {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let data = try encoder.encode(lines)
    print(String(data: data, encoding: .utf8)!)
}
#endif
