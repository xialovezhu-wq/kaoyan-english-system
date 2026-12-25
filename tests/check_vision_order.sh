#!/bin/bash
# Opt in with ./tests/check_vision_order.sh. Only synthetic rectangles are used.
set -euo pipefail
if ! command -v swift >/dev/null 2>&1; then
    echo "Swift is required for the OCR geometry checks." >&2
    exit 127
fi
cd "$(dirname "$0")/.."
{
    cat scripts/vision_ocr.swift
    cat <<'SWIFT'
func box(_ x: Double, _ y: Double, _ height: Double = 1.0 / 128) -> CGRect {
    CGRect(x: x, y: y - height / 2, width: 0.01, height: height)
}

func check(_ condition: Bool, _ message: @autoclosure () -> String) {
    if !condition {
        FileHandle.standardError.write(Data((message() + "\n").utf8))
        exit(1)
    }
}

func order(_ page: [CGRect], _ ids: [Int], _ mask: Int) -> [Int] {
    var calls: [Int] = []
    let lines = orderedLines(ids) { i in
        calls.append(i)
        return mask & (1 << i) == 0 ? nil : (page[i], String(i), 0.75)
    }
    check(calls == ids, "Candidate lookup count or order changed")
    return lines.map { line in
        let i = Int(line.text)!
        let b = page[i]
        check(line.confidence == 0.75 && line.x == b.minX && line.y == b.minY
              && line.width == b.width && line.height == b.height, "Altered payload for \(i)")
        return i
    }
}

let cycle = [box(0, 0.500), box(0.3, 0.506), box(0.6, 0.512)]
for ids in [[0,1,2], [0,2,1], [1,0,2], [1,2,0], [2,0,1], [2,1,0]] {
    check(order(cycle, ids, 7) == [1,2,0], "Inconsistent cycle resolution for \(ids)")
    check(order(cycle, ids, 3) == [0,1], "Discarded box affected visible order for \(ids)")
}
let boundary = 0.016
for high in [boundary.nextDown, boundary, boundary.nextUp] {
    let pair = [box(0, 0.008), box(0.6, high)]
    check(order(pair, [0,1], 3) == (high > 0.016 ? [1,0] : [0,1]), "Wrong threshold at \(high)")
}
let varied = [box(0, 0.5, 1/32), box(0.3, 0.5), box(0.6, 0.5, 1/16)]
check(order(varied, [2,1,0], 7) == [0,1,2], "Use vertical centres across differing heights")
let strings = ["", "   ", "kept"]
let untrimmed = orderedLines(strings) { (box(0, 0.5), $0, 1) }
check(untrimmed.map(\.text) == strings, "Empty and whitespace candidate strings must be retained")

// Independent oracle: remove the earliest input with no remaining strict predecessor.
func precedes(_ a: CGRect, _ b: CGRect) -> Bool {
    let delta = a.midY - b.midY
    return abs(delta) > 0.008 ? delta > 0 : a.minX < b.minX
}
var checked = 0
var acyclic = 0
func verify(_ page: [CGRect], _ mask: Int) {
    let ids = Array(page.indices)
    let visible = ids.filter { mask & (1 << $0) != 0 }
    let actual = order(page, ids, mask)
    let witness = "boxes=\(page), mask=\(mask), order=\(actual)"
    check(actual.sorted() == visible, witness)
    check(order(page, visible, mask) == actual, witness)
    check(order(page, actual, mask) == actual, witness)
    for (k, i) in actual.enumerated() {
        for j in actual.dropFirst(k + 1) {
            check(page[j].midY - page[i].midY <= 0.008, witness)
        }
    }
    checked += 1
    var remaining = visible
    for i in actual {
        guard let next = remaining.firstIndex(where: { j in
            !remaining.contains { precedes(page[$0], page[j]) }
        }) else { return } // A strict cycle has no compatible permutation.
        check(remaining.remove(at: next) == i, witness)
    }
    acyclic += 1
}
let grid = [0.0, 0.3, 0.6].flatMap { x in [0.500, 0.506, 0.512, 0.518].map { box(x, $0) } }
func enumerate(_ page: [CGRect]) {
    let all = (1 << page.count) - 1
    if page.count == 4 {
        verify(page, all)
        return
    }
    for mask in 0...all { verify(page, mask) }
    for point in grid { enumerate(page + [point]) }
}
enumerate([])
check(checked == 35161 && acyclic == 34645, "Unexpected counts: \(checked) pages, \(acyclic) acyclic")
print("Passed \(checked) synthetic pages, \(acyclic) acyclic. No image recognition requested.")
SWIFT
} | swift -D OCR_ORDER_TESTING -
