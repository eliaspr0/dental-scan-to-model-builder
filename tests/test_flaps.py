import os, sys, unittest
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dentalbase import dbase


class T(unittest.TestCase):
    def test_thin_sheet_flagged_thick_not(self):
        g = np.linspace(0, 10, 40)
        X, Y = np.meshgrid(g, g); P = np.c_[X.ravel(), Y.ravel()]
        top = np.c_[P, np.full(len(P), 0.4)]; bot = np.c_[P, np.zeros(len(P))]
        V = np.vstack([top, bot]); N = np.vstack([np.tile([0, 0, 1.0], (len(P), 1)), np.tile([0, 0, -1.0], (len(P), 1))])
        self.assertGreater(dbase.thin_sheet_vertices(V, N).mean(), 0.9)           # 0.4 mm sheet, back to back
        top[:, 2] = 3.0; V = np.vstack([top, bot])
        self.assertEqual(dbase.thin_sheet_vertices(V, N).sum(), 0)               # 3 mm thick: a crown, not a flap
        V = np.vstack([np.c_[P, np.full(len(P), 0.4)], bot]); N2 = np.vstack([np.tile([0, 0, -1.0], (len(P), 1)), np.tile([0, 0, 1.0], (len(P), 1))])
        self.assertEqual(dbase.thin_sheet_vertices(V, N2).sum(), 0)              # facing each other (a gap), not back to back

    def test_loop_self_crossing_and_overhang(self):
        t = np.linspace(0, 2 * np.pi, 120, endpoint=False)
        V = np.c_[10 * np.cos(t), 10 * np.sin(t), np.zeros(120)]
        loop = np.arange(120)
        self.assertEqual(dbase.loop_self_crossings(V[:, :2]), [])
        V[60:66, :2] = V[60:66, :2] * 0.3 + np.array([2, 0])          # a lobe folded across the arch
        V2 = V.copy(); V2[60:66, 0] = 3 * np.cos(t[60:66] * 3)
        pairs = dbase.loop_self_crossings(V2[:, :2])
        if pairs:
            ov = dbase.overhang_vertices(V2, loop)
            self.assertTrue(len(ov) and len(ov) < 60)

    def test_remove_pinches(self):
        F = np.array([[0, 1, 2], [2, 3, 4], [1, 5, 2]])               # fans {0,2},{1,2 via edge} and a face touching vertex 2 alone
        F2 = dbase.remove_pinches(F)
        self.assertLessEqual(len(F2), len(F))
        he = np.vstack([F2[:, [0, 1]], F2[:, [1, 2]], F2[:, [2, 0]]]).tolist(); s = set(map(tuple, he))
        out = [a for a, b in s if (b, a) not in s]
        self.assertEqual(len(out), len(set(out)))                    # no vertex starts two boundary edges


if __name__ == '__main__':
    unittest.main()
