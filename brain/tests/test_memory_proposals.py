"""Unit tests for brain/memory_proposals.py (harness P5, pure detectors; memory-builder's contract).

Run: python3 -m unittest discover -s brain/tests -p 'test_memory_proposals.py'
"""

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import memory_proposals as MP  # noqa: E402

KINDS = {"merge", "split", "stale"}


class F:
    def __init__(self, fid, frm):
        self.fid, self.frm, self.text, self.past = fid, frm, "사실", False


class N:
    def __init__(self, nid, title, ntype="topic", facts=(), aliases=(), imp=0.5, valid_from="2025-01-01"):
        self.id, self.title, self.aliases = nid, title, list(aliases)
        self.meta = {"type": ntype, "title": title, "valid_from": valid_from, "last_used": ""}
        self.valid = list(facts)
        self._imp = imp

    def importance(self):
        return self._imp


def sample_notes():
    many = [F(f"m{i}", "2026-11-01") for i in range(MP.SPLIT_FACTS + 5)]
    return [N("예시기업", "예시기업", "topic", [F("a1", "2026-12-01")], valid_from="2026-01-01"),
            N("예시기업-2", "예시기업", "org", [F("a2", "2026-12-07")], valid_from="2026-12-07"),
            N("big", "연구 메모", "topic", many),
            N("old", "옛 장소", "place", [F("o1", "2024-01-01")], imp=0.1, valid_from="2024-01-01")]


class Contract(unittest.TestCase):
    def test_merge_keep_is_first_and_older_wins_on_tie(self):
        m = [p for p in MP.propose(sample_notes(), {}, "2026-12-07") if p["kind"] == "merge"]
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0]["note_ids"], ["예시기업", "예시기업-2"])
        self.assertEqual(m[0]["keep"], m[0]["note_ids"][0])
        self.assertEqual(m[0]["fact_ids"], [])

    def test_more_facts_wins_keep(self):
        a = N("a", "부산 출장", "project", [F("1", "2026-01-01")], valid_from="2026-06-01")
        b = N("b", "부산 출장", "project", [F("2", "2026-01-01"), F("3", "2026-01-02")], valid_from="2026-12-01")
        m = [p for p in MP.propose([a, b], {}, "2026-12-07") if p["kind"] == "merge"][0]
        self.assertEqual(m["keep"], "b")

    def test_scores_clamped_and_sorted(self):
        ps = MP.propose(sample_notes(), {}, "2026-12-07")
        self.assertTrue(ps)
        self.assertTrue(all(0.0 <= p["score"] <= 1.0 for p in ps), [p["score"] for p in ps])
        self.assertEqual([p["score"] for p in ps], sorted((p["score"] for p in ps), reverse=True))

    def test_only_known_kinds_and_shapes(self):
        ps = MP.propose(sample_notes(), {}, dt.date(2026, 12, 7))
        self.assertTrue(ps)
        for p in ps:
            self.assertIn(p["kind"], KINDS)
            if p["kind"] == "merge":
                self.assertGreaterEqual(len(set(p["note_ids"])), 2)
            else:
                self.assertEqual(len(p["note_ids"]), 1)
            if p["kind"] == "stale":
                self.assertTrue(p["fact_ids"])
        self.assertEqual({p["kind"] for p in ps}, KINDS)

    def test_ids_exist_in_input(self):
        notes = sample_notes()
        ids = {n.id for n in notes}
        facts = {n.id: {f.fid for f in n.valid} for n in notes}
        for p in MP.propose(notes, {}, "2026-12-07"):
            self.assertTrue(set(p["note_ids"]) <= ids)
            self.assertTrue(set(p["fact_ids"]) <= facts[p["note_ids"][0]])

    def test_empty_and_cap(self):
        self.assertEqual(MP.propose([], {}, "2026-12-07"), [])
        notes = [N(f"n{i}", f"장소{i}", "place", [F(f"f{i}", "2024-01-01")], imp=0.1, valid_from="2024-01-01")
                 for i in range(30)]
        self.assertLessEqual(len(MP.propose(notes, {}, "2026-12-07")), MP.MAX_PROPOSALS)

    def test_passes_memory_graph_validator(self):
        import memory_graph as MG
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            saved = MG.configure(workspace=t / "ws", state_dir=t / "state", oj_dir=t / "oj",
                                 embed=lambda texts, timeout: [])
            try:
                (t / "ws" / "memory" / "notes").mkdir(parents=True)
                MG.commit("예시기업 사실 하나", attrs={"about": "예시기업"})
                n2 = MG.new_note(t / "ws" / "memory" / "notes", "예시기업 ", "org", "global", "2026-12-07")
                n2.body += MG.fact_line("2026-12-07", "(대화)", "예시기업 사실 둘") + "\n"
                MG.save_note(n2)
                ps = MP.propose(MG.all_notes(), {}, MG.today())
                g = MG.build_graph()
                self.assertTrue(ps and all(MG.valid_proposal(p, g) for p in ps))
                bad = dict(ps[0], kind="delete_everything")
                self.assertFalse(MG.valid_proposal(bad, g))           # unknown kinds are dropped downstream
            finally:
                MG.configure(*saved)


if __name__ == "__main__":
    unittest.main()
