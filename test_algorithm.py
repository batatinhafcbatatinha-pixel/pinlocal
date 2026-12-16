"""Regressões do ranking; banco temporário, sem rede nem inferência do modelo."""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

_data = tempfile.TemporaryDirectory(prefix="pinlocal-tests-")
with patch.dict(os.environ, {"PINLOCAL_DATA": _data.name}):
    import server
import visual

np = visual.np


class RankingTests(unittest.TestCase):
    def test_ties_receive_same_rank(self):
        self.assertEqual(server.rank01([2, 1, 2, 3]), [0.5, 0.0, 0.5, 1.0])

    def test_uninformative_scores_are_neutral(self):
        self.assertEqual(server.rank01([0, 0, 0]), [0.5] * 3)
        self.assertEqual(server.rank01([7]), [0.5])
        self.assertEqual(server.rank01([]), [])

    def test_distinct_initial_interests_stay_separate(self):
        for n in (2, 3):
            x = np.eye(n, visual.DIM, dtype=np.float32)
            clusters = visual.cluster_interests(x, np.ones(n, np.float32))
            self.assertEqual(len(clusters), n)
            scores, _, _, _, assignments = visual.multi_visual_scores(
                x, x, np.ones(n, np.float32), clusters)
            self.assertEqual(len(set(assignments)), n)
            self.assertTrue((scores > 0.9).all())

    def test_similar_initial_interests_still_merge(self):
        x = np.zeros((3, visual.DIM), np.float32)
        x[:, 0] = 1
        clusters = visual.cluster_interests(x, np.ones(3, np.float32))
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["size"], 3)

    def test_cluster_limit_is_respected(self):
        x = np.eye(3, visual.DIM, dtype=np.float32)
        self.assertEqual(len(visual.cluster_interests(x, np.ones(3), max_clusters=1)), 1)


class VisualRuntimeTests(unittest.TestCase):
    def test_model_runtime_is_not_imported_at_startup(self):
        import sys
        self.assertNotIn("onnxruntime", sys.modules)

    def test_failed_runtime_import_falls_back_to_tags(self):
        import sys
        with patch.dict(sys.modules, {"onnxruntime": None}), \
                patch.object(visual, "ENABLED", True), patch.object(visual, "ERROR", None), \
                patch.object(visual, "_sess", None):
            with self.assertRaises(ImportError):
                visual._session()
            self.assertFalse(visual.ENABLED)
            self.assertIn("onnxruntime", visual.ERROR)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.c = server.db()
        self.addCleanup(self.c.close)
        for table in ("pins", "saves", "focus", "probes"):
            self.c.execute(f"DELETE FROM {table}")
        server.taste_changed()

    def add_pin(self, status, saved=False):
        now = time.time()
        emb = visual.to_blob(np.eye(1, visual.DIM, dtype=np.float32)[0])
        self.c.execute(
            "INSERT INTO pins(sig,data,status,status_at,added,dwell,opens,opened_at,emb) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("pin", json.dumps({"annotations": ["beach"]}), status, now, now, 20, 1, now, emb))
        if saved:
            self.c.execute("INSERT INTO saves(sig,collection_id,saved_at) VALUES('pin',1,?)", (now,))

    def test_dislike_overrides_saved_positive_feedback(self):
        self.add_pin("disliked", saved=True)
        _, positive, negative = server.taste_rows(self.c)[0]
        self.assertEqual(positive, 0)
        self.assertLess(negative, 0)

    def test_dislike_is_not_a_session_interest(self):
        self.add_pin("disliked", saved=True)
        vecs, _, terms = server.session_profile(self.c)
        self.assertIsNone(vecs)
        self.assertEqual(terms, {})

    def test_disliked_saved_pin_becomes_visual_negative(self):
        self.add_pin("disliked", saved=True)
        with patch.object(visual, "ENABLED", True):
            profile = server.visual_profile(self.c)
        self.assertEqual(len(profile["pos"]), 0)
        self.assertEqual(len(profile["neg"]), 1)

    def test_clearing_dislike_restores_saved_interest(self):
        self.add_pin("", saved=True)
        _, positive, negative = server.taste_rows(self.c)[0]
        self.assertGreater(positive, 0)
        self.assertEqual(negative, 0)
        self.assertGreater(server.session_profile(self.c)[2]["p:beach"], 0)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        server._c.close()
        _data.cleanup()
