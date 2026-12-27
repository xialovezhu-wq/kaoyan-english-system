"""Self-contained, offline English feedback. All untrusted strings are escaped."""

import re
from html import escape
from urllib.parse import quote


def h(value):
    return escape(str(value), quote=True)


STYLE = """
:root{color-scheme:light;--paper:#f8f6ef;--ink:#202f31;--green:#1f5548;--muted:#4e6460;--rule:#c8d6ca;--cream:#fffdf8;--rust:#94422c}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:1rem}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.65 "Hiragino Sans GB","PingFang SC",system-ui,sans-serif}
main{max-width:1080px;margin:auto;padding:30px clamp(18px,5vw,62px) 60px}
header{border-top:5px solid var(--green);border-bottom:1px solid var(--rule);padding:24px 0 18px}
time,.eyebrow,.meta{color:var(--muted);font-size:.86rem}.eyebrow{font-weight:700;letter-spacing:.08em}h1,h2,h3,h4,p{margin:0 0 .55em}
h1{font-family:Georgia,"Songti SC",serif;font-size:clamp(2rem,5vw,3.45rem);line-height:1.16;letter-spacing:-.035em}
h2{font-size:clamp(1.35rem,3vw,2rem);margin-top:.9em}h3{font-size:1.16rem;color:var(--green);margin:1.4em 0 .55em}
a{color:var(--green);text-underline-offset:.22em}a:focus-visible,summary:focus-visible,input:focus-visible{outline:3px solid #965229;outline-offset:3px}
nav,.links{display:flex;flex-wrap:wrap;gap:.45em 1em;margin:10px 0}nav a{font-size:.9rem}section{margin-top:1.5em}article{border-top:1px solid var(--rule);padding:15px 0}
details{border-top:1px solid var(--rule);padding:.48em 0}summary{cursor:pointer;padding:.35em 0;font-weight:650}summary::marker{color:var(--green)}
details[open]>summary{color:var(--green)}.sentence,.example{font-family:Georgia,"Times New Roman",serif;font-size:1.19rem;line-height:1.5;overflow-wrap:anywhere}
.card,.panel{background:var(--cream);border:1px solid var(--rule);border-radius:10px;padding:clamp(13px,2vw,22px);margin:.7em 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,16.5em),1fr));gap:.8em}.grid>.card{margin:0}
.callout{border-left:3px solid var(--rust);background:#f6ede2;padding:10px 14px;margin:12px 0}.label{font-weight:700;color:var(--green)}
.termname{font-family:Georgia,serif;font-size:1.24em}.frequency{display:block;color:var(--muted);font-size:.84em;font-weight:400}.role{display:inline-block;border:1px solid var(--rule);background:#edf3ec;border-radius:5px;padding:0 .35em;margin-right:.4em;font-size:.88em}
blockquote{margin:8px 0;padding-left:12px;border-left:2px solid var(--rule);white-space:pre-line}small{font-size:.82em;color:var(--muted)}.src{overflow-wrap:anywhere}.pills{display:flex;gap:.45em;flex-wrap:wrap}
.pills a{border:1px solid var(--rule);border-radius:20px;padding:2px 10px;text-decoration:none;color:var(--green)}.pills a:hover{background:#e9efe8}
footer{border-top:1px solid var(--rule);margin-top:30px;padding:14px 0;color:var(--muted)}[hidden]{display:none!important}
@media(max-width:540px){main{padding:16px 14px 36px}.card,.panel{border-radius:6px}.grid{grid-template-columns:1fr}.sentence{font-size:1.12rem}}
.review-day header{padding:12px 0}.review-day h1{font-size:clamp(1.55rem,3.6vw,2.25rem)}.review-day h2{font-size:1.2rem}.review-day summary{font-weight:500}.review-day .reading-focus{font-weight:750;color:#174939;background:#e7f0e9;border-radius:.12em}.reading-cue{color:#294e43;border-left:3px solid #609078;padding-left:.65em}.review-day .card{border-radius:6px}.review-day h4{margin-top:.65em}
.review-day{overflow-wrap:anywhere}.review-day details,.review-day article{scroll-margin-block:1rem;min-width:0}
/* A closed native disclosure can retain layout boxes under content-visibility.
   Remove its content from layout as well, leaving the trigger operable. */
.review-day details:not([open])>:not(summary){display:none}
.review-day .grid{align-items:start}.review-day summary{min-height:2.6rem}
.review-day [data-node]{margin-inline-start:min(calc(var(--level)*1.2em),18%)}
.review-day [data-node][open]{border-inline-start:3px solid var(--green);padding-inline-start:.8rem}
.review-day [data-gloss],.review-day [data-gloss]>summary{display:inline;padding:0;border:0}
.review-day [data-gloss]>summary{color:var(--green);text-decoration:underline dotted;text-underline-offset:.2em}
.review-day [data-gloss]>summary::-webkit-details-marker{display:none}
.review-day [data-gloss][open]>summary{background:#e7f0e9}
.review-day [data-gloss]>span{font:1rem/1.65 system-ui,sans-serif;background:#e7f0e9;padding:.15em .4em}
.review-day .example:has([data-gloss]){line-height:1.95}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""


INTERACTIONS = """<script>
(() => {
  const review = document.querySelector('.review-day');
  function reveal(panel, control) {
    control.focus({preventScroll:true});
    requestAnimationFrame(() => {
      if (control !== document.activeElement || (panel.matches('details') && !panel.open)) return;
      const box = panel.getBoundingClientRect();
      if (box.top < 8 || box.bottom > innerHeight - 8) {
        panel.scrollIntoView({block:box.height > innerHeight - 16 ? 'start' : 'nearest', behavior:'instant'});
      }
    });
  }
  review.addEventListener('toggle', ({target}) => {
    if (!target.matches('details') || !target.open) return;
    const control = target.querySelector('summary');
    if (control !== document.activeElement) return;
    if (target.hasAttribute('data-focus')) {
      for (const other of review.querySelectorAll('details[data-focus][open]')) {
        if (!other.contains(target)) other.open = false;
      }
    }
    reveal(target, control);
  }, true);
  review.addEventListener('click', event => {
    const summary = event.target.closest('summary');
    if (summary) summary.focus({preventScroll:true});
    const link = event.target.closest('a[href^="#"]');
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const target = document.getElementById(link.hash.slice(1));
    if (!target || !review.contains(target)) return;
    if (target.matches('details') || target.hasAttribute('data-card')) event.preventDefault();
    for (let p = target; p !== review; p = p.parentElement) {
      if (p.matches('details')) p.open = true;
    }
    if (target.matches('details')) reveal(target, target.querySelector('summary'));
    else if (target.hasAttribute('data-card')) reveal(target, target);
  });
})();
</script>"""


def html_document(title, body, extra=""):
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'
        + h(title)
        + "</title><style>"
        + STYLE
        + "</style><main>"
        + body
        + "</main>"
        + extra
        + "</html>"
    )


def example(row):
    quote = row.get("quote", row.get("example"))
    label = "真题 · " + row["locator"] if row.get("locator") else "教学变式"
    parts = ['<p class="meta" data-origin>' + h(label) + '</p><div class="example" lang="en">']
    cursor = 0
    for gloss in row.get("glosses", []):
        start = gloss["offset"]
        kind = "词典义" if gloss["source"] == "dictionary" else "此处"
        parts += [h(quote[cursor:start]), '<details data-focus data-gloss name="example-word"><summary>',
                  h(gloss["form"]), '</summary><span lang="zh-CN">', kind, " · ", h(gloss["meaning"]),
                  "</span></details>"]
        cursor = start + len(gloss["form"])
    return "".join(parts) + h(quote[cursor:]) + '</div><p>' + h(row["translation"]) + '</p>'


def focused_sentence(row):
    """Emphasize the reviewed spans without changing the original wording or order."""
    text = row["en"]
    spans = row.get("focus")
    if spans is None:
        # Older authors named the key words directly in the Chinese reading cue.
        words = re.findall(r"[A-Za-z]+(?:[-’'][A-Za-z]+)*(?: [A-Za-z]+(?:[-’'][A-Za-z]+)*)*", row["action"])
        spans = []
        for word in words:
            if len(word) <= 1:
                continue
            matches = list(re.finditer(r"(?<![A-Za-z])" + re.escape(word) + r"(?![A-Za-z])", text, re.I))
            if len(matches) == 1 and text.count(matches[0].group()) == 1:
                spans.append(matches[0].group())
        if not spans and row["nodes"]:
            spans = [row["nodes"][0]["en"]]
    result, cursor = [], 0
    for span in sorted(set(spans), key=text.index):
        start = text.index(span)
        if start < cursor or span == text:
            continue
        result.extend((h(text[cursor:start]), '<strong class="reading-focus">' + h(span) + '</strong>'))
        cursor = start + len(span)
    return "".join(result) + h(text[cursor:])


def structure(nodes, anchor):
    by_id = {n.get("id", f"n{i}"): n for i, n in enumerate(nodes)}

    def link(ident):
        return f'<a href="#{anchor}-node-{h(ident)}" lang="en">' + h(by_id[ident]["en"]) + '</a>'

    parts = ['<details data-structure><summary>拆句</summary>']
    for ident, node in by_id.items():
        parent = node.get("parent")
        children = [child for child, n in by_id.items() if n.get("parent") == ident]
        parts.extend([
            f'<details data-focus data-node id="{anchor}-node-{h(ident)}" name="sentence-node" '
            f'style="--level:{int(node.get("depth", 0))}"><summary><span lang="en">{h(node["en"])}</span></summary>',
            '<p><span class="role">' + h(node["role"]) + '</span>' + h(node["zh"]) + '</p>',
            '<p data-parent>上层 → ' + (link(parent) if parent else f'<a href="#{anchor}">原句</a>')
            + ' · ' + h(node["relation"]) + '</p>',
        ])
        if children:
            parts.append('<p data-children>下层 → ' + '、'.join(map(link, children)) + '</p>')
        if node.get("parts"):
            parts.append('<ul data-parts>' + ''.join(
                '<li><span lang="en">' + h(p["en"]) + '</span> · ' + h(p["role"]) + ' · ' + h(p["zh"]) + '</li>'
                for p in node["parts"]) + '</ul>')
        else:
            parts.append('<p data-parts lang="en">' + ' · '.join(map(h, node["en"].split())) + '</p>')
        parts.append('</details>')
    return "".join(parts) + '</details>'


def card(row, anchor):
    translation = h(row["zh"])
    if row.get("translation_focus"):
        before, span, after = row["zh"].partition(row["translation_focus"])
        translation = h(before) + '<strong class="reading-focus">' + h(span) + '</strong>' + h(after)
    parts = [
        f'<article class="card" id="{anchor}" data-card tabindex="-1"><p class="sentence" lang="en">{focused_sentence(row)}</p>',
        '<details open data-translation-toggle><summary>译文</summary><p data-translation>' + translation + '</p></details>',
    ]
    if row["action"] and row["action"] != row["zh"]:
        parts.append('<p class="reading-cue">' + h(row["action"]) + '</p>')
    obs = row.get("observation")
    if obs:
        parts.append('<details data-observation><summary>对照我的原话</summary><blockquote>' + h(obs["quote"]) + '</blockquote>')
        if obs["feedback"] not in (row["action"],row["zh"],obs["quote"]):
            parts.append('<p>' + h(obs["feedback"]) + '</p>')
        if obs.get("later"):
            parts.append('<p>' + h(obs["later"]) + '</p>')
        parts.append('</details>')
    if row["nodes"]:
        parts.append(structure(row["nodes"], anchor))
    return "".join(parts) + '</article>'


def term(row, source_anchor):
    c = row["counts"]
    counts = " · ".join(
        f"英{n} {c[k]['papers']}/17 套，{c[k]['hits']} 次" for k, n in (("I", "一"), ("II", "二"))
    )
    parts = [
        '<details class="panel" data-focus data-term name="review-term"><summary><span class="termname" lang="en">' + h(row["item"])
        + '</span>　' + ('词组整体 · ' if " " in row["item"] else '') + h(row["meaning"]) + '</summary>',
        '<p><span class="role">' + h(row["pos"]) + '</span>原句词形 <span lang="en">'
        + h(row.get("form", row["item"])) + '</span> · ' + h(row["collocation"]) + '</p>',
    ]
    if row.get("user_translation"):
        before, span, after = row["comparison_context"].partition(row["user_translation"])
        parts.append('<p class="callout" data-comparison>原话摘录「' + h(before)
                     + '<mark>' + h(span) + '</mark>' + h(after) + '」 · 本句义「' + h(row["meaning"]) + '」</p>')
    if row.get("parts"):
        parts.append('<ul data-phrase-parts>' + ''.join(
            '<li><span lang="en">' + h(p["form"]) + '</span> · '
            + ('词典义' if p["source"] == "dictionary" else '组内义') + ' · ' + h(p["meaning"]) + '</li>'
            for p in row["parts"]) + '</ul>')
    if source_anchor:
        parts.append('<a href="#' + source_anchor + '">回看本文原句</a>')
    else:
        parts.append('<p class="sentence" lang="en">' + h(row["en"]) + '</p><p>' + h(row["translation"]) + '</p>')
    parts.append('<details><summary>真题词频</summary><p class="frequency">' + h(counts) + '（2010–2026，词条全部语境）</p></details>')
    if row.get("exam_example"):
        parts.append(
            "<details data-exam-example><summary>往年真题用例</summary>" + example(row["exam_example"]) + "</details>"
        )
    if row.get("other_uses"):
        parts.append(
            "<details data-other-uses><summary>换个语境怎样理解</summary>"
            + "".join(
                "<article><b>"
                + h(s["meaning"])
                + '</b>' + example(s) + "</article>"
                for s in row["other_uses"]
            )
            + "</details>"
        )
    if row.get("writing"):
        parts.append(
            "<details data-transfer><summary>写作文时怎么用</summary><p>"
            + h(row["writing"])
            + '</p>' + example(dict(quote=row["example"], translation=row["example_zh"],
                                    glosses=row.get("glosses", []))) + "</details>"
        )
    return "".join(parts) + "</details>"


def pattern(row, source_anchor):
    info = "已核例句覆盖 " + str(row["papers"]) + " 套卷"
    if row.get("counts"):
        counts = row["counts"]
        info = " · ".join(f"英{label} {counts[series]['papers']}/17 套，{counts[series]['hits']} 次"
                          for series,label in (("I","一"),("II","二"))) + "（2010–2026，阅读 A 正文）"
    source = ('<a href="#' + source_anchor + '">回看本文原句</a>' if source_anchor else
              '<p class="sentence" lang="en">' + h(row["en"]) + '</p>')
    return ('<details class="panel" data-focus data-pattern name="review-pattern"><summary>' + h(row["title"]) + '</summary>'
            '<p>' + h(row["relation"]) + '</p>' + source +
            '<details><summary>往年用例与覆盖范围</summary><p class="frequency">' + h(info) + '</p>'
            + ''.join('<article>' + example(e) + '</article>' for e in row["examples"]) + '</details></details>')


def render(day, groups, scope):
    parts = ['<div class="review-day"><header><time>' + h(day) + '</time><h1>英语晚间复盘</h1></header>']
    if plan := scope.get("review_plan"):
        parts.append('<section data-review-plan><h2>' + h(plan["minutes"]) + ' 分钟复盘</h2><ol>' + ''.join(
            '<li>' + h(task["label"]) + ' · ' + h(task["minutes"]) + ' 分钟</li>'
            for task in plan["tasks"]) + '</ol></section>')
    if len(groups) > 1:
        parts.append('<nav aria-label="当日学习目录">' + "".join(
            '<a href="#g' + h(g["id"]) + '">' + h(g["title"]) + '</a>' for g in groups) + '</nav>')
    for g in groups:
        gid = h(g["id"])
        parts.append('<section id="g' + gid + '"><h2>' + h(g["title"]) + '</h2>')
        if g["mode"] == "protected":
            parts.append('<p>指定题号后可回看。</p></section>')
            continue
        anchors = {}
        cards = []
        for i, row in enumerate(g["cards"]):
            anchor = gid + "-s" + str(i)
            anchors.setdefault(row["unit"], anchor)
            cards.append(card(row, anchor))
        if cards:
            parts.append(cards[0])
            if len(cards) > 1:
                parts.append(f'<details data-more-cards><summary>其余 {len(cards)-1} 句</summary>'
                             + ''.join(cards[1:]) + '</details>')
        if g["terms"]:
            parts.append('<details data-terms><summary>单词与搭配</summary>')
            for phrase, label in ((False, "单词"), (True, "词组")):
                subset = [t for t in g["terms"] if (" " in t["item"]) == phrase]
                if subset:
                    parts.append('<h4>' + label + '</h4><div class="grid">' + ''.join(
                        term(t, anchors.get(t["unit"])) for t in subset) + '</div>')
            parts.append('</details>')
        if g["patterns"]:
            parts.append('<details data-patterns><summary>句型与真题用例</summary>' + ''.join(
                pattern(p, anchors.get(p["unit"])) for p in g["patterns"]) + '</details>')
        for row in g["writing"]:
            parts.append('<article><p>' + h(row["feedback"]) + '</p><details><summary>'
                         + h(row["stage"]) + '</summary><blockquote lang="en">' + h(row["quote"])
                         + '</blockquote></details></article>')
        parts.append('</section>')
    if scope["pending"]:
        parts.append('<p class="meta">另有 ' + str(len(scope["pending"])) + ' 个学习包待核。</p>')
    parts.append('<footer><a href="../../../learning/writing-course-2027/'
                 + quote("写作模板流程.html") + '">大小作文模板流程</a>'
                 + ('　<a href="../history/index.html">历史诊断与错题检索</a>' if scope.get("history_available") else "")
                 + '</footer></div>')
    return html_document(day + " 英语晚间复盘", "".join(parts), INTERACTIONS)
