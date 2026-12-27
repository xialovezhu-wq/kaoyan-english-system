"""Generate the two native writing pages for the offline, Linux-only browser exercise."""
import json

from english_pipeline.article_figures import read_figure
from english_pipeline.errors import ValidationError
from scripts.english_writing_review import assets
from scripts.writing_review_pair import render_pair
from tests.english_pipeline import test_gap_wstudio as studio
from tests.english_pipeline.test_display_correction_binding import fake_owner


def offline_pair():
    fixture = studio.WritingStudio()
    fixture.setUp()
    try:
        fixture.start()
        first = studio.correction()
        long = dict(title="A longer sentence", body="检查主语和补语之间的关系。", diagram={
            "sentence": "The university’s long-term environmental education programme encourages neighbours to share their observations.",
            "translation": "大学的长期环境教育项目鼓励邻居们分享观察结果。",
            "rows": [
                [["subject", "The university’s long-term environmental education programme", "大学的长期环境教育项目", "主语"],
                 ["verb", "encourages", "鼓励", "谓语"]],
                [["object", "neighbours", "邻居们", "宾语"],
                 ["action", "to share their observations", "分享观察结果", "宾语补足语"]],
            ],
            "edges": [["subject", "verb", "backbone", "主谓"], ["verb", "object", "content", "动作对象"],
                      ["object", "action", "modifier", "动作内容"]],
        })
        long["original_text"] = long["diagram"]["sentence"]
        last = dict(studio.sentence("Third line", "Students", "share their observations"),
                    original_text="Students shares their observations.", corrections=[
                        dict(label="Agreement", original="shares", replacement="share", reason="复数主语用动词原形。")])
        rewrite = dict(studio.sentence("Revised line", "We", "make progress"), draft_id="rewrite")
        # The entire draft is visible, while only the four approved sentences receive figures.
        paragraphs = [first["original_text"], long["original_text"],
                      *[f"Observation {i} was recorded during the afternoon walk." for i in range(1, 16)],
                      last["original_text"]]
        fixture.change(notes=[first, long, last, rewrite], review_drafts=[
            dict(id="first", text="\n\n".join(paragraphs)), dict(id="rewrite", text=rewrite["original_text"])])
        current = fixture.projection()
        native = lambda digest: read_figure(fixture.root, digest)
        pair = render_pair(current, native, assets())
        display = fake_owner()
        display.check_binding(pair["binding"], current, pair["review"])
        fixture.change("attempt", practice=dict(phase="transfer", prompt="Independent task"))
        protected = fixture.projection()
        try:
            render_pair(protected, native, assets())
        except ValidationError:
            pass
        else:
            raise AssertionError("The independent task unexpectedly released review pages")
        return {"overview": pair["pages"]["/overview"].decode(), "detail": pair["pages"]["/detail"].decode(),
                "inspect": display.INSPECT, "right": display.RIGHT_STATE, "protected": protected}
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    print(json.dumps(offline_pair(), ensure_ascii=False))
