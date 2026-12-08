"""Geometry-only core of Dental Scan to Model Builder: load/clean, orient, curvature, margin field, base build."""
import numpy as np, trimesh, igl, scipy.sparse as sp
from scipy.sparse.linalg import splu


def load_clean(path):
    m = trimesh.load(path, process=False)
    m.merge_vertices()
    m.update_faces(m.nondegenerate_faces())
    m.update_faces(m.unique_faces())
    m.remove_unreferenced_vertices()
    # keep largest component
    comps = m.split(only_watertight=False)
    comps.sort(key=lambda c: -len(c.faces))
    m = comps[0]
    trimesh.repair.fix_normals(m)
    return m


import collections as _collections
import hashlib as _hashlib

_CACHE = _collections.OrderedDict()
_CACHE_MAX = 2


def _mesh_key(V, F):
    h = _hashlib.blake2b(digest_size=16)
    h.update(np.ascontiguousarray(V, dtype=np.float64).view(np.uint8))
    h.update(np.ascontiguousarray(F, dtype=np.int64).view(np.uint8))
    return h.digest()


def _cached(V, F, name, build):
    """Memoise an expensive per-mesh object (solver, factorization, matrix) for the exact same V and F. Results are the
    same objects/numbers as building them again; only the repeated work is skipped. Keeps the last few entries."""
    k = (_mesh_key(V, F), name)
    if k in _CACHE:
        _CACHE.move_to_end(k)
        return _CACHE[k]
    val = build()
    _CACHE[k] = val
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return val


def clear_cache():
    _CACHE.clear()


def vertex_normals(m):
    return np.asarray(m.vertex_normals)


def cot_laplacian(V, F):
    def build():
        L = -igl.cotmatrix(V, F)      # positive semi-definite
        M = igl.massmatrix(V, F, igl.MASSMATRIX_TYPE_VORONOI)
        return L.tocsc(), M.tocsc()
    L, M = _cached(V, F, 'cot', build)
    return L.copy(), M.copy()


def smooth_scalar(V, F, f, t):
    """Implicit heat-flow smoothing of a per-vertex scalar, diffusion time t (mm^2)."""
    L, M = cot_laplacian(V, F)

    lu = splu((M + t * L).tocsc())          # (not cached: the factors are by far the largest objects)
    return lu.solve(M @ f)


def mean_curvature(V, F, N, t=0.15):
    """Signed mean curvature (positive = convex w.r.t. outward normal) on a heat-smoothed surface."""
    L, M = cot_laplacian(V, F)
    A = (M + t * L).tocsc()
    lu = splu(A)
    Vs = np.column_stack([lu.solve(M @ V[:, i]) for i in range(3)])
    if not np.isfinite(Vs).all():
        Vs = np.where(np.isfinite(Vs), Vs, V)
    Ls, Ms = cot_laplacian(Vs, F)
    Hn = -(Ls @ Vs)                      # = 2 * H * n * area  (mean curvature normal * mass)
    area = np.asarray(Ms.sum(axis=1)).ravel()
    Hn = Hn / np.maximum(area, 1e-12)[:, None]
    # sign: mean curvature vector points inward for convex surface (with outward normal)
    Ns = igl.per_vertex_normals(Vs, F)
    H = -0.5 * np.einsum('ij,ij->i', Hn, Ns)
    # sliver triangles can give inf/NaN curvature on some machines: keep every value finite (finite input is unchanged)
    H = np.nan_to_num(H, nan=0.0, posinf=1e6, neginf=-1e6)
    return H, Vs


def _principal_axes(X):
    """Principal axes of the points X (n,3), as columns ordered by increasing variance (like np.linalg.eigh of the covariance).
    Fail-safe: drops non-finite rows and, if the eigen-solver does not converge (it can on some Windows math libraries, even
    for valid input), falls back to an SVD. Returns None if no axes can be computed (fewer than 4 usable points)."""
    X = np.asarray(X, float)
    X = X[np.isfinite(X).all(axis=1)]
    if len(X) < 4:
        return None
    Xc = X - X.mean(0)
    try:
        w, U = np.linalg.eigh(np.cov(Xc.T))
        if np.isfinite(U).all():
            return U
    except np.linalg.LinAlgError:
        pass
    for driver in ('gesdd', 'gesvd'):
        try:
            import scipy.linalg as sl
            _, _, vt = sl.svd(Xc / max(np.abs(Xc).max(), 1e-12), full_matrices=False, lapack_driver=driver)
            return vt[::-1].T
        except Exception:
            continue
    return None


def estimate_up(V, N, H, iters=3):
    """Occlusal-plane normal (pointing from gingiva toward the crowns) from geometry only."""
    c = V.mean(0)
    # initial: smallest PCA axis, sign from mean outward normal
    U = _principal_axes(V)
    if U is None:
        raise ValueError('the scan has too few valid points to find the bite plane')
    up = U[:, 0]
    Nm = np.nanmean(np.where(np.isfinite(N), N, np.nan), axis=0)
    if np.dot(up, Nm) < 0:
        up = -up
    H = np.nan_to_num(H, nan=0.0, posinf=1e6, neginf=-1e6)
    for _ in range(iters):
        h = (V - c) @ up
        # cusp tips / incisal edges: strongly convex AND high
        sel = (H > np.percentile(H, 92)) & (h > np.percentile(h, 55))
        P = V[sel]
        # plane fit to those points (least squares) -> normal = smallest axis
        Uc = _principal_axes(P)
        if Uc is None:                       # no usable cusp points: keep the current estimate
            break
        n = Uc[:, 0]
        if np.dot(n, up) < 0:
            n = -n
        up = n / np.linalg.norm(n)
    return up


def arch_slices(V, n_slices=120):
    """Index (0..n_slices-1) of the cross-section of the arch each vertex belongs to: angular slices around the arch
    centroid in plan view, numbered from the open side of the horseshoe."""
    c = V[:, :2].mean(0)
    ang = np.arctan2(V[:, 1] - c[1], V[:, 0] - c[0])
    srt = np.sort(ang); gaps = np.diff(np.r_[srt, srt[0] + 2 * np.pi])
    start = srt[np.argmax(gaps)] + gaps.max()
    return np.minimum((np.mod(ang - start, 2 * np.pi) / (2 * np.pi) * n_slices).astype(int), n_slices - 1)


def height_above_gum(V, n_slices=120, pct=10.0, min_pts=50):
    """Height of every vertex above the local gum level (V in the working frame, Z = occlusal normal).

    The arch is cut into thin cross-sections (angular slices around its centroid, started at the open side of the
    horseshoe). Each cross-section is split into an inner (tongue side) and an outer (cheek side) half; the gum level of a
    half is the `pct`-th percentile of its heights (smoothed along the arch), because the gum is the low part on each side
    of the crown. Teeth, and anything else that stands up from the gum (e.g. an implant scan body), come out several mm
    high; gum comes out low. Independent of curvature."""
    from scipy.ndimage import median_filter, uniform_filter1d
    h = V[:, 2]
    c = V[:, :2].mean(0)
    dx, dy = V[:, 0] - c[0], V[:, 1] - c[1]
    ang = np.arctan2(dy, dx); rad = np.hypot(dx, dy)
    srt = np.sort(ang); gaps = np.diff(np.r_[srt, srt[0] + 2 * np.pi])
    start = srt[np.argmax(gaps)] + gaps.max()
    b = np.minimum((np.mod(ang - start, 2 * np.pi) / (2 * np.pi) * n_slices).astype(int), n_slices - 1)
    side = np.zeros(len(V), int)
    fl = np.full((n_slices, 2), np.nan)
    for k in range(n_slices):
        ik = np.where(b == k)[0]
        if len(ik) < 2 * min_pts:
            continue
        r = rad[ik]
        mid = 0.5 * (np.percentile(r, 2) + np.percentile(r, 98))
        out = r >= mid
        side[ik[out]] = 1
        for s_ in (0, 1):
            q = h[ik[out == bool(s_)]]
            if len(q) >= min_pts:
                fl[k, s_] = np.percentile(q, pct)
    if (np.isfinite(fl).all(1)).sum() < 8:
        return np.zeros(len(V))
    for s_ in (0, 1):
        ok = np.isfinite(fl[:, s_])
        col = np.interp(np.arange(n_slices), np.where(ok)[0], fl[ok, s_])
        fl[:, s_] = uniform_filter1d(median_filter(col, 5, mode='nearest'), 3, mode='nearest')
    return h - fl[b, side]


def tip_plane_normal(V, mask, n_bins=36, tip_pct=95.0, min_bins=10):
    """Plane through the tooth tips (incisal edges / cusp tips) of the crowns, as a unit normal in V's frame.

    V is in the working frame (Z ~ occlusal normal) and `mask` marks crown vertices. The arch is cut into angular
    slices around its centroid (plan view) so that every part of the arch counts equally, the highest crown points of
    each slice give one tip point, and a robust (outlier-trimmed) plane is fitted through those points.
    Returns (normal, info) or (None, reason). The normal points the same way as +Z."""
    P = V[mask]
    P = P[np.isfinite(P).all(1)]
    if len(P) < 500:
        return None, 'too few crown points'
    c = P[:, :2].mean(0)
    ang = np.arctan2(P[:, 1] - c[1], P[:, 0] - c[0])
    # start the slicing at the biggest angular gap (the open side of the horseshoe), so the slices follow the arch
    srt = np.sort(ang); gaps = np.diff(np.r_[srt, srt[0] + 2 * np.pi])
    start = srt[np.argmax(gaps)] + gaps.max()
    a = np.mod(ang - start, 2 * np.pi)
    b = np.minimum((a / (2 * np.pi) * n_bins).astype(int), n_bins - 1)
    tips = []
    for k in range(n_bins):
        q = P[b == k]
        if len(q) < 30:
            continue
        top = q[q[:, 2] >= np.percentile(q[:, 2], tip_pct)]
        tips.append(np.median(top, axis=0))
    tips = np.array(tips)
    if len(tips) < min_bins:
        return None, f'only {len(tips)} usable arch slices'
    keep = np.ones(len(tips), bool)
    for _ in range(3):                                   # least squares z = ax+by+c, trimming outlying tips
        A = np.c_[tips[keep, 0], tips[keep, 1], np.ones(keep.sum())]
        coef, *_ = np.linalg.lstsq(A, tips[keep, 2], rcond=None)
        res = tips[:, 2] - np.c_[tips[:, :2], np.ones(len(tips))] @ coef
        mad = np.median(np.abs(res[keep] - np.median(res[keep]))) * 1.4826 + 1e-6
        nk = np.abs(res - np.median(res[keep])) < 2.5 * mad
        if nk.sum() < min_bins or (nk == keep).all():
            break
        keep = nk
    nrm = np.array([-coef[0], -coef[1], 1.0]); nrm /= np.linalg.norm(nrm)
    return nrm, dict(tips=int(keep.sum()), tips_total=int(len(tips)), rms_mm=float(np.sqrt(np.mean(res[keep] ** 2))))


def gum_plane_normal(V, F, n_samples=600):
    """Normal (oriented like +Z) of the plane that best fits the trimline, the lower edge of the kept gum, so a flat base parallel
    to it gives the most even wall height (wall + base) around the arch. V, F: the trimmed mesh (largest open boundary loop is used).
    Returns (normal or None, info). Points are resampled by arc length so dense and sparse parts of the loop count equally; one
    trimmed refit drops stray points (loop tails)."""
    loops = boundary_loops(F)
    if not loops:
        return None, 'no open boundary'
    P = V[max(loops, key=len)]
    Q = np.vstack([P, P[:1]]); seg = np.linalg.norm(np.diff(Q, axis=0), axis=1)
    cum = np.r_[0, np.cumsum(seg)]
    u = np.linspace(0, cum[-1], n_samples, endpoint=False)
    S = np.c_[[np.interp(u, cum, Q[:, k]) for k in range(3)]].T
    keep = np.ones(len(S), bool)
    for _ in range(2):
        c = S[keep].mean(0); n = np.linalg.svd(S[keep] - c)[2][2]
        r = (S - c) @ n
        keep = np.abs(r) <= max(2.0 * np.sqrt(np.mean(r[keep] ** 2)), 0.3)
    n = n if n[2] > 0 else -n
    r = (S[keep] - S[keep].mean(0)) @ n
    return n, dict(rms_mm=float(np.sqrt(np.mean(r ** 2))), spread_mm=float(np.ptp(r)), used=int(keep.sum()), total=int(len(S)))


def tilt_rotation(n):
    """Rotation matrix R2 with R2 @ n = (0, 0, 1) (shortest rotation)."""
    n = np.asarray(n, float) / np.linalg.norm(n)
    z = np.array([0.0, 0.0, 1.0])
    v = np.cross(n, z); s = np.linalg.norm(v); cth = float(n @ z)
    if s < 1e-12:
        return np.eye(3)
    vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
    return np.eye(3) + vx + vx @ vx * ((1 - cth) / s ** 2)


def orientation_frame(V, up):
    """Rotation R (rows = new axes) so that up -> +Z, arch long axis -> X, centered at arch centroid."""
    up = up / np.linalg.norm(up)
    c = V.mean(0)
    P = V - c
    P2 = P - np.outer(P @ up, up)
    U = _principal_axes(P2)
    if U is None:
        raise ValueError('the scan has too few valid points to find its orientation')
    # two largest in-plane axes: those orthogonal to up
    cand = [U[:, i] for i in range(3)]
    cand.sort(key=lambda a: -abs(np.dot(a, up)))  # last two are in-plane-ish
    a1 = cand[2] - np.dot(cand[2], up) * up
    a1 /= np.linalg.norm(a1)
    a2 = np.cross(up, a1)
    R = np.vstack([a1, a2, up])
    return R, c


# ---------------------------------------------------------------- margin field
import scipy.sparse.csgraph as csg
from scipy.sparse.linalg import spsolve


def mesh_adjacency(V, F, weights='len'):
    def build():
        he = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
        he = np.sort(he, axis=1)
        he = np.unique(he, axis=0)
        l = np.linalg.norm(V[he[:, 0]] - V[he[:, 1]], axis=1)
        n = len(V)
        A = sp.coo_matrix((l, (he[:, 0], he[:, 1])), shape=(n, n))
        return (A + A.T).tocsr()
    return _cached(V, F, 'adj', build).copy()


def boundary_vertices(F, n):
    he = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
    s = np.sort(he, axis=1)
    key = s[:, 0].astype(np.int64) * n + s[:, 1]
    u, inv, cnt = np.unique(key, return_inverse=True, return_counts=True)
    b = he[cnt[inv] == 1]
    return np.unique(b.ravel())


def geodesic_from(V, F, src_mask):
    """Approximate geodesic distance (mm) from a vertex set (Dijkstra on edge graph + heat-method fallback)."""
    import potpourri3d as pp3d
    solver = _cached(V, F, 'heat', lambda: pp3d.MeshHeatMethodDistanceSolver(V, F))
    return solver.compute_distance_multisource(np.where(src_mask)[0])


def random_walker(V, F, H, tooth_seeds, gingiva_seeds, beta=6.0, tau=0.15):
    """Edge weights suppressed across concave creases (H < -tau). Returns P(tooth) per vertex."""
    n = len(V)
    he = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
    he = np.unique(np.sort(he, axis=1), axis=0)
    i, j = he[:, 0], he[:, 1]
    l = np.linalg.norm(V[i] - V[j], axis=1)
    Hc = np.clip(H, -4.0, 4.0)
    conc = np.clip(-(0.5 * (Hc[i] + Hc[j])) - tau, 0.0, 3.0)
    w = (np.exp(-beta * conc) + 1e-6) / np.maximum(l, 0.05)
    W = sp.coo_matrix((w, (i, j)), shape=(n, n))
    W = (W + W.T).tocsr()
    d = np.asarray(W.sum(1)).ravel()
    Lm = (sp.diags(d) - W).tocsr()
    seeds = np.zeros(n, bool); seeds[tooth_seeds] = True; seeds[gingiva_seeds] = True
    u = np.where(~seeds)[0]
    s = np.where(seeds)[0]
    xs = np.zeros(n); xs[tooth_seeds] = 1.0
    Luu = Lm[u][:, u].tocsc()
    rhs = -Lm[u][:, s] @ xs[s]
    xu = splu(Luu).solve(rhs)
    p = xs.copy(); p[u] = xu
    return p


# ---------------------------------------------------------------- isolines
def isoline_segments(V, F, f, level):
    """Return list of segments (2x3 arrays) where scalar f crosses level, as (edge_key pairs, points)."""
    g = f - level
    s = g[F] > 0                         # (nf,3) sign
    cross = (s.sum(1) == 1) | (s.sum(1) == 2)
    Fi = F[cross]; gi = g[Fi]; si = s[cross]
    pts, keys = [], []
    for k in range(3):
        a = Fi[:, k]; b = Fi[:, (k + 1) % 3]
        ga = g[a]; gb = g[b]
        m = (ga > 0) != (gb > 0)
        t = np.where(m, ga / (ga - gb + 1e-300), 0.0)
        P = V[a] + (V[b] - V[a]) * t[:, None]
        pts.append((P, m, np.minimum(a, b), np.maximum(a, b)))
    segs = []
    for r in range(len(Fi)):
        e = [(pts[k][0][r], pts[k][2][r], pts[k][3][r]) for k in range(3) if pts[k][1][r]]
        if len(e) == 2:
            segs.append(e)
    return segs


def chain_segments(segs):
    """Link segments into polylines/loops by shared edge keys. Returns list of (points Nx3, closed bool)."""
    from collections import defaultdict
    adj = defaultdict(list)
    P = {}
    for si, (a, b) in enumerate(segs):
        ka = (int(a[1]), int(a[2])); kb = (int(b[1]), int(b[2]))
        P[ka] = a[0]; P[kb] = b[0]
        adj[ka].append((kb, si)); adj[kb].append((ka, si))
    used = set(); out = []
    for start in list(adj):
        if len(adj[start]) != 1:
            continue
        # open chain start
        chain = [start]; cur = start; prev_s = None
        while True:
            nxt = [x for x in adj[cur] if x[1] != prev_s and x[1] not in used]
            if not nxt: break
            k, si = nxt[0]; used.add(si); chain.append(k); prev_s = si; cur = k
        out.append((np.array([P[k] for k in chain]), False))
    for start in list(adj):
        if all(si in used for _, si in adj[start]):
            continue
        chain = [start]; cur = start; prev_s = None
        while True:
            nxt = [x for x in adj[cur] if x[1] != prev_s and x[1] not in used]
            if not nxt: break
            k, si = nxt[0]; used.add(si); chain.append(k); prev_s = si; cur = k
            if k == start: break
        out.append((np.array([P[k] for k in chain]), chain[0] == chain[-1] and len(chain) > 2))
    return out


# ---------------------------------------------------------------- trimline field + cutting
def vertex_areas(V, F):
    return _cached(V, F, 'areas', lambda: np.asarray(igl.massmatrix(V, F, igl.MASSMATRIX_TYPE_VORONOI).diagonal())).copy()


def clean_tooth_mask(V, F, p, thresh=0.5, min_area=4.0):
    """Tooth mask from P(tooth): drop tiny islands (mm^2), fill small gingiva holes inside crowns."""
    n = len(V)
    A = mesh_adjacency(V, F)
    area = vertex_areas(V, F)
    mask = p > thresh
    for flag in (True, False):               # remove tooth islands, then fill gingiva islands
        sel = mask if flag else ~mask
        sub = A[sel][:, sel]
        nc, lab = csg.connected_components(sub, directed=False)
        idx = np.where(sel)[0]
        comp_area = np.bincount(lab, weights=area[idx])
        small = comp_area < (min_area if flag else min_area * 2)
        bad = idx[small[lab]]
        mask[bad] = not flag
    return mask


def arch_side(V, tooth_mask, bins=72, width_mm=1.5):
    """Per-vertex side of the arch in the working frame (Z = occlusal normal): +1 outside the tooth row (labial / buccal),
    -1 inside it (lingual / palatal), blended smoothly over ~width_mm across the row. The row's centre line is the mean tooth
    position in each angular bin around the arch centre; a vertex takes the side of its nearest centre-line point, measured along
    that point's outward normal (so it also works at the open end of the horseshoe)."""
    T = V[tooth_mask][:, :2]
    c = T.mean(0)
    ang = np.arctan2(T[:, 1] - c[1], T[:, 0] - c[0])
    b = ((ang + np.pi) / (2 * np.pi) * bins).astype(int) % bins
    P = np.full((bins, 2), np.nan)
    for k in range(bins):
        sel = T[b == k]
        if len(sel) >= 20:
            P[k] = sel.mean(0)
    good = ~np.isnan(P[:, 0])
    if good.sum() < 3:
        return np.ones(len(V))
    ids = np.where(good)[0]
    Q = P[ids]
    # tangent from neighbours along the row (open arch: do not wrap across the biggest angular gap)
    gaps = np.diff(np.r_[ids, ids[0] + bins])
    cut = int(np.argmax(gaps)); order = np.r_[np.arange(cut + 1, len(ids)), np.arange(0, cut + 1)]
    Q = Q[order]
    tang = np.gradient(Q, axis=0)
    tang /= np.maximum(np.linalg.norm(tang, axis=1, keepdims=True), 1e-9)
    nrm = np.c_[tang[:, 1], -tang[:, 0]]
    flip = ((Q - c) * nrm).sum(1) < 0
    nrm[flip] *= -1                                    # outward normal
    # densify the centre line so "nearest point" is smooth
    t = np.arange(len(Q)); tt = np.linspace(0, len(Q) - 1, 8 * len(Q))
    Qd = np.c_[np.interp(tt, t, Q[:, 0]), np.interp(tt, t, Q[:, 1])]
    Nd = np.c_[np.interp(tt, t, nrm[:, 0]), np.interp(tt, t, nrm[:, 1])]
    Nd /= np.maximum(np.linalg.norm(Nd, axis=1, keepdims=True), 1e-9)
    from scipy.spatial import cKDTree
    _, j = cKDTree(Qd).query(V[:, :2])
    return np.tanh(((V[:, :2] - Qd[j]) * Nd[j]).sum(1) / width_mm)


def trim_field(V, F, tooth_mask, bv_mask, offset, border_keepout=2.5, smooth_t=3.0, border_smooth_t=6.0, final_t=0.5, protect_mm=None):
    """Scalar g (mm): g<0 inside the kept region = within `offset` of the teeth (geodesic) and >= keepout from scan border.
    The offset field and the keep-out field are smoothed separately, then combined (smoothing the max() lets the
    border term leak across the scan edge)."""
    d_tooth = geodesic_from(V, F, tooth_mask)
    d_border = geodesic_from(V, F, bv_mask)
    g_off = d_tooth - offset            # offset: one number, or one value per vertex (different labial / lingual margin)
    if smooth_t > 0:
        g_off = smooth_scalar(V, F, g_off, smooth_t)
    db = smooth_scalar(V, F, d_border, border_smooth_t) if border_smooth_t > 0 else d_border
    db = np.maximum(db, 0.0)
    g = np.maximum(g_off, border_keepout - db)
    # make sure nothing on/near the raw border can end up inside
    g = np.where(d_border < 0.75 * border_keepout, np.maximum(g, 1e-3 + 0 * g), g)
    if final_t > 0:
        g2 = smooth_scalar(V, F, g, final_t)
        g = np.where(d_border < 0.75 * border_keepout, np.maximum(g2, 1e-3), g2)
    if protect_mm is not None and protect_mm >= 0:
        # tooth guarantee: crowns (+ a small margin ring) are ALWAYS kept, whatever smoothing / border keep-out say.
        # (cut_mesh treats |g|<0.01 as outside, so use a clearly negative value)
        # (the heat-method distance of a source vertex is not always exactly 0, so the crown vertices themselves are
        # protected explicitly as well)
        g = np.where((d_tooth <= protect_mm) | tooth_mask, np.minimum(g, -0.05), g)
    return g, d_tooth, d_border


def cut_mesh(V, F, g):
    """Keep the part with g<0, inserting vertices on g=0 crossings. Returns (V2, F2, boundary_chain (ordered loops of vertex ids))."""
    g = np.where(np.abs(g) < 0.01, 0.01, g)     # avoid sliver triangles when the isoline grazes a vertex
    neg = g < 0
    nneg = neg[F].sum(1)
    keep_full = F[nneg == 3]
    mixed = F[(nneg == 1) | (nneg == 2)]
    newV = [V]; edge_id = {}; cnt = len(V)
    def cross(a, b):
        nonlocal cnt
        key = (a, b) if a < b else (b, a)
        v = edge_id.get(key)
        if v is None:
            ga, gb = g[a], g[b]
            t = ga / (ga - gb)
            newV.append((V[a] + (V[b] - V[a]) * t)[None, :])
            v = cnt; cnt += 1; edge_id[key] = v
        return v
    tris = [keep_full]
    out = []
    for f in mixed:
        s = neg[f]
        if s.sum() == 1:
            k = int(np.where(s)[0][0]); a, b, c = f[k], f[(k + 1) % 3], f[(k + 2) % 3]
            out.append([a, cross(a, b), cross(a, c)])
        else:
            k = int(np.where(~s)[0][0]); a, b, c = f[k], f[(k + 1) % 3], f[(k + 2) % 3]   # a is positive
            ab = cross(a, b); ac = cross(a, c)
            out.append([b, c, ac]); out.append([b, ac, ab])
    if out:
        tris.append(np.array(out, dtype=np.int64))
    F2 = np.vstack(tris)
    V2 = np.vstack(newV)
    # compact
    used = np.unique(F2); remap = -np.ones(len(V2), np.int64); remap[used] = np.arange(len(used))
    oid = np.where(used < len(V), used, -1)          # id in the ORIGINAL mesh, or -1 for vertices inserted on the cut
    V2 = V2[used]; F2 = remap[F2]
    return V2, F2, oid


def boundary_loops(F, V=None):
    """Ordered boundary loops (list of vertex id arrays), following face orientation."""
    he = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
    s = set(map(tuple, he.tolist()))
    nxt = {}
    for a, b in s:
        if (b, a) not in s:
            nxt.setdefault(a, []).append(b)
    loops = []; used = set()
    for a in list(nxt):
        if a in used: continue
        loop = [a]; used.add(a); b = nxt[a][0]
        while b not in used:
            loop.append(b); used.add(b)
            if b not in nxt: break
            b = nxt[b][0]
        loops.append(np.array(loop))
    return loops


def _avoid_existing_chords(T, Q, vid, existing, max_n=40):
    """The hole triangulation T (indices into the loop polygon Q, vertex ids `vid`) must not use a chord between two loop
    vertices that the scan already connects by an edge elsewhere: that edge would then belong to three faces (non-manifold).
    If it does, re-triangulate with a small dynamic programme that forbids such chords. Returns T (possibly replaced)."""
    n = len(Q)

    def key(a, b):
        a, b = int(vid[a]), int(vid[b])
        return (a, b) if a < b else (b, a)

    def chords(Tr):
        out = set()
        for t in Tr:
            for a, b in ((t[0], t[1]), (t[1], t[2]), (t[2], t[0])):
                if (a - b) % n not in (1, n - 1):
                    out.add(key(a, b))
        return out
    if not (chords(T) & existing) or n > max_n:
        return T
    INF = float('inf')

    def tri_ok(i, k, j):
        a, b, c = Q[i], Q[k], Q[j]
        cr = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
        if cr <= 1e-12:
            return False
        for m in range(n):
            if m in (i, k, j):
                continue
            p = Q[m]
            d1 = (b[0] - a[0]) * (p[1] - a[1]) - (p[0] - a[0]) * (b[1] - a[1])
            d2 = (c[0] - b[0]) * (p[1] - b[1]) - (p[0] - b[0]) * (c[1] - b[1])
            d3 = (a[0] - c[0]) * (p[1] - c[1]) - (p[0] - c[0]) * (a[1] - c[1])
            if d1 > 0 and d2 > 0 and d3 > 0:
                return False
        return True

    def chord_ok(i, j):
        return j - i == 1 or (i == 0 and j == n - 1) or key(i, j) not in existing
    cost = np.full((n, n), INF); pick = np.full((n, n), -1)
    for i in range(n - 1):
        cost[i, i + 1] = 0.0
    for span in range(2, n):
        for i in range(0, n - span):
            j = i + span
            if not chord_ok(i, j):
                continue
            for k in range(i + 1, j):
                if cost[i, k] == INF or cost[k, j] == INF or not tri_ok(i, k, j):
                    continue
                w = cost[i, k] + cost[k, j] + float(np.linalg.norm(Q[i] - Q[j]))
                if w < cost[i, j]:
                    cost[i, j] = w; pick[i, j] = k
    if cost[0, n - 1] == INF:
        return T
    out = []; stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        k = pick[i, j]; out.append((i, k, j)); stack += [(i, k), (k, j)]
    return np.array(out, dtype=T.dtype)


def thin_sheet_vertices(V, N, r=1.2, cos_max=-0.5, h=0.3):
    """Vertices on a thin sheet of tissue: another part of the scan runs back to back with them within r mm (opposite normals, each
    vertex lies behind the other's surface). That is what a cheek or tongue flap folded against the gum looks like in a one-sided scan.
    Crowns can trip it only along knife edges, so callers exclude the tooth region. Works on a thinned copy of the vertices (one per
    h-mm cell) so dense scans stay cheap, then hands the flag to every vertex within 1.5 h of a flagged sample."""
    cell = np.floor(V / h).astype(np.int64)
    _, first = np.unique(cell, axis=0, return_index=True)
    Vs, Ns = V[first], N[first]
    t = cKDTree(Vs)
    pr = t.query_pairs(r, output_type='ndarray')
    flag_s = np.zeros(len(Vs), bool)
    if len(pr):
        a, b = pr[:, 0], pr[:, 1]
        d = Vs[b] - Vs[a]
        ok = (np.einsum('ij,ij->i', Ns[a], Ns[b]) < cos_max) & (np.einsum('ij,ij->i', d, Ns[a]) < -0.05 * h / 0.3) & (np.einsum('ij,ij->i', -d, Ns[b]) < -0.05 * h / 0.3)
        flag_s[a[ok]] = True; flag_s[b[ok]] = True
    if not flag_s.any():
        return np.zeros(len(V), bool)
    dist, _ = cKDTree(Vs[flag_s]).query(V, distance_upper_bound=1.5 * h)
    return np.isfinite(dist)


def grow_vertex_set(F, sel, rings):
    """Add `rings` rings of mesh neighbours to a boolean vertex set."""
    sel = sel.copy()
    for _ in range(rings):
        fs = sel[F].any(1)
        sel[np.unique(F[fs])] = True
    return sel


def remove_pinches(F, max_iter=20):
    """Drop faces so that no vertex touches the surface in two separate fans (a pinch makes one edge loop look like several).
    The smaller fan at each pinch vertex is removed; repeats until none is left. Vertices are never moved."""
    for _ in range(max_iter):
        he = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
        K = np.int64(F.max()) + 1
        key = he[:, 0].astype(np.int64) * K + he[:, 1]
        rkey = he[:, 1].astype(np.int64) * K + he[:, 0]
        a = he[~np.isin(key, rkey), 0]
        if not len(a):
            break
        vals, cnt = np.unique(a, return_counts=True)
        pin = vals[cnt > 1]
        if not len(pin):
            break
        kill = np.zeros(len(F), bool)
        pset = set(pin.tolist()); vf = {}
        for fi in np.where(np.isin(F, pin).any(1))[0]:
            for v in F[fi]:
                if int(v) in pset:
                    vf.setdefault(int(v), []).append(fi)
        for v, fl in vf.items():
            par = {f: f for f in fl}
            def find(x):
                while par[x] != x:
                    par[x] = par[par[x]]; x = par[x]
                return x
            seen = {}
            for f in fl:
                for u in F[f]:
                    u = int(u)
                    if u == v: continue
                    if u in seen: par[find(f)] = find(seen[u])
                    else: seen[u] = f
            groups = {}
            for f in fl: groups.setdefault(find(f), []).append(f)
            if len(groups) > 1:
                big = max(groups.values(), key=len)
                for g in groups.values():
                    if g is not big: kill[g] = True
        if not kill.any():
            break
        F = F[~kill]
    return F


def loop_self_crossings(P):
    """Index pairs (i, j), i < j, of non-adjacent segments of the closed polyline P (n x 2) that cross each other."""
    n = len(P)
    A = P; B = np.roll(P, -1, axis=0)
    pairs = []
    ch = 400
    for s0 in range(0, n, ch):
        i = np.arange(s0, min(n, s0 + ch))
        a, b = A[i][:, None, :], B[i][:, None, :]
        c, d = A[None, :, :], B[None, :, :]
        def orient(p, q, r):
            return (q[..., 0] - p[..., 0]) * (r[..., 1] - p[..., 1]) - (q[..., 1] - p[..., 1]) * (r[..., 0] - p[..., 0])
        o1 = orient(a, b, c); o2 = orient(a, b, d); o3 = orient(c, d, a); o4 = orient(c, d, b)
        hit = (o1 * o2 < 0) & (o3 * o4 < 0)
        j = np.arange(n)[None, :]
        gap = np.abs(i[:, None] - j); gap = np.minimum(gap, n - gap)
        hit &= (gap > 1) & (j > i[:, None])
        ii, jj = np.nonzero(hit)
        pairs += list(zip(i[ii].tolist(), jj.tolist()))
    return pairs


def overhang_vertices(V, loop, fixed=None):
    """Vertices of the cut-edge loop that form an overhang: when the loop crosses itself seen from above (the occlusal axis, Z), the shorter
    of the two arcs between a crossing is a lobe that folds over the rest. Returns those vertex ids (arcs that hold a `fixed` vertex are
    never chosen; if both arcs hold one the crossing is skipped)."""
    loop = np.asarray(loop); n = len(loop)
    pairs = loop_self_crossings(V[loop][:, :2])
    out = set()
    for i, j in pairs:
        arc = list(range(i + 1, j + 1)); comp = [k for k in range(n) if k <= i or k > j]
        cand = sorted((arc, comp), key=len)
        for c in cand:
            if fixed is None or not fixed[loop[c]].any():
                out.update(loop[c].tolist()); break
    return np.array(sorted(out), int)


def even_out_cut(V, F, g, extra, climb_tol=0.4, smooth_iters=60, log=None):
    """Level the cut line by keeping more gum where the scan has it. The standard cut (g < 0) is kept exactly. Starting from it, gum is added
    outward as long as the surface keeps descending (or climbs less than climb_tol mm in total, which carries over small bumps), until the
    height of the lowest point of the standard cut line is reached, the surface turns up into the cheek fold or the scan ends, and never
    more than `extra` mm farther out. Nothing inside the standard cut changes, so the margin you set is never shortened.
    Returns the new cut field (same convention: negative = keep)."""
    import scipy.sparse as sp
    from scipy.sparse.csgraph import dijkstra
    n = len(V)
    Ee = np.unique(np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]]), axis=0)
    gi, gj = g[Ee[:, 0]], g[Ee[:, 1]]
    cr = gi * gj < 0
    if not cr.any():
        return g
    tt = gi[cr] / (gi[cr] - gj[cr])
    zc = V[Ee[cr, 0], 2] + tt * (V[Ee[cr, 1], 2] - V[Ee[cr, 0], 2])
    z_low = float(np.percentile(zc, 1))
    A = mesh_adjacency(V, F).astype(float)
    dg = np.asarray(A.sum(1)).ravel(); dg[dg == 0] = 1
    zs = V[:, 2].copy()
    for _ in range(smooth_iters):
        zs = 0.5 * zs + 0.5 * (A @ zs) / dg
    a = np.r_[Ee[:, 0], Ee[:, 1]]; b = np.r_[Ee[:, 1], Ee[:, 0]]
    w = np.maximum(0.0, zs[b] - zs[a]) + 1e-7                     # climbing costs, going down is free
    G = sp.coo_matrix((w, (a, b)), shape=(n, n)).tocsr()
    src = np.where(g < 0)[0]
    c = dijkstra(G, directed=True, indices=src, min_only=True)
    ok = np.isfinite(c)
    ext = np.maximum(c - climb_tol, np.maximum(z_low - zs, g - extra))
    ext = np.where(ok, np.clip(ext, -extra, extra), np.clip(g, -extra, extra))
    for _ in range(40):                                              # smooth the new edge so it has no spurs or hooks
        ext = 0.5 * ext + 0.5 * (A @ ext) / dg
    g2 = np.minimum(g, ext)
    if log:
        log(f'even cut line: more gum kept down to the lowest cut height (z {z_low:.2f}), up to {extra:g} mm beyond the margin, stopping where the surface turns up')
    return g2


def drop_nonmanifold_faces(F):
    """Remove the faces around every edge that belongs to more than two faces (a defect of the raw scan: a fold or a
    doubled sliver). No vertex is moved or removed; the gap that is left is closed afterwards by fill_small_holes.
    Returns (F_new, number_of_faces_dropped)."""
    e = np.sort(np.r_[F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]], axis=1)
    u, inv, cnt = np.unique(e, axis=0, return_inverse=True, return_counts=True)
    bad_edge = cnt[inv.ravel()] > 2
    nf = len(F)
    bad_face = bad_edge[:nf] | bad_edge[nf:2 * nf] | bad_edge[2 * nf:]
    if not bad_face.any():
        return F, 0
    return F[~bad_face], int(bad_face.sum())


def _min_area_fan(P, existing, ids):
    """Minimum-total-area triangulation of a small closed 3D polygon (O(n^3) DP, vectorised over the split point). Diagonals that
    already exist as mesh edges are forbidden (they would create a non-manifold edge). Returns (n-2, 3) local indices or None."""
    n = len(P)
    INF = 1e30
    cost = np.full((n, n), INF); split = np.zeros((n, n), int)
    for i in range(n - 1):
        cost[i, i + 1] = 0.0
    idl = [int(x) for x in ids]
    for span in range(2, n):
        for i in range(0, n - span):
            j = i + span
            if not (i == 0 and j == n - 1) and tuple(sorted((idl[i], idl[j]))) in existing:
                continue
            k = np.arange(i + 1, j)
            c = cost[i, k] + cost[k, j]
            if c.min() >= INF:
                continue
            ar = 0.5 * np.linalg.norm(np.cross(P[k] - P[i], P[j] - P[i]), axis=1)
            tot = np.where(c >= INF, INF, c + ar)
            m = int(np.argmin(tot))
            cost[i, j] = tot[m]; split[i, j] = k[m]
    if cost[0, n - 1] >= INF:
        return None
    out = []; st = [(0, n - 1)]
    while st:
        i, j = st.pop()
        if j - i < 2:
            continue
        k = split[i, j]; out.append((i, k, j)); st += [(i, k), (k, j)]
    return np.array(out, int)


def fill_small_holes(V, F, max_len_mm=60.0):
    """Close the holes inside a patch (every boundary loop except the longest = the trimline) with triangles that use only the
    loop's own vertices: no vertex is added or moved, so the scan around a hole is untouched. A hole is a tiny gap in the raw
    scan (or a pinhole left by the cut). Holes longer than max_len_mm are left alone. Returns (F_new, info)."""
    import mapbox_earcut as earcut
    loops = boundary_loops(F)
    if len(loops) <= 1:
        return F, dict(filled=0, skipped=0, largest_mm=0.0)
    main = max(loops, key=len)
    add = []; filled = 0; skipped = 0; largest = 0.0
    existing = set(map(tuple, np.sort(np.r_[F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]], axis=1).tolist()))
    for lp in loops:
        if lp is main:
            continue
        P = V[lp]; n = len(lp)
        length = float(np.linalg.norm(P - np.roll(P, -1, 0), axis=1).sum())
        if n < 3 or length > max_len_mm:
            skipped += 1; continue
        c = P.mean(0); _, _, vt = np.linalg.svd(P - c, full_matrices=False)
        a, b = vt[0], vt[1]
        rev = lp[::-1]                                   # new faces run opposite to the boundary half-edges
        Q = np.c_[(V[rev] - c) @ a, (V[rev] - c) @ b]
        area2 = float(np.sum(Q[:, 0] * np.roll(Q[:, 1], -1) - np.roll(Q[:, 0], -1) * Q[:, 1]))
        if abs(area2) < 1e-12:
            skipped += 1; continue
        if area2 < 0:
            Q = Q * np.array([1.0, -1.0])
        T = np.asarray(earcut.triangulate_float64(np.ascontiguousarray(Q, dtype=np.float64), np.array([n], dtype=np.uint32))).reshape(-1, 3)
        if len(T) != n - 2:
            T = _min_area_fan(V[rev], existing, rev) if n <= 600 else None   # degenerate sliver loop: fall back to a 3D min-area triangulation
            if T is None:
                skipped += 1; continue
            add.append(rev[T]); filled += 1; largest = max(largest, length)
            continue
        t0_, t1_, t2_ = Q[T[:, 0]], Q[T[:, 1]], Q[T[:, 2]]
        sgn = (t1_[:, 0] - t0_[:, 0]) * (t2_[:, 1] - t0_[:, 1]) - (t2_[:, 0] - t0_[:, 0]) * (t1_[:, 1] - t0_[:, 1])
        T = np.where((sgn < 0)[:, None], T[:, ::-1], T)
        T = _avoid_existing_chords(T, Q, rev, existing)
        add.append(rev[T]); filled += 1; largest = max(largest, length)
    if not add:
        return F, dict(filled=0, skipped=skipped, largest_mm=0.0)
    Fn = np.vstack([F] + add)
    return Fn, dict(filled=filled, skipped=skipped, largest_mm=round(largest, 2))


# ---------------------------------------------------------------- loop smoothing + base extrusion
from scipy.ndimage import gaussian_filter1d
from scipy.spatial import cKDTree


def main_loop(F):
    loops = boundary_loops(F)
    return max(loops, key=len), loops


def smooth_trim_loop(V, F, sigma=1.5, falloff=5.0, h=0.1, protect=None, xy_only=False):
    """Gaussian-smooth the trim loop along arc length (mm); extend the loop displacement into the surface as a
    harmonic field that is zero farther than `falloff` mm from the loop (damps jitter, avoids fold-overs).
    Returns the per-vertex displacement field D and the max loop displacement (mm)."""
    L, _ = main_loop(F)
    P = V[L]
    if sigma <= 0:                                  # no smoothing requested: zero displacement (was a ZeroDivisionError)
        return np.zeros_like(V), 0.0
    seg = np.linalg.norm(np.roll(P, -1, 0) - P, axis=1)
    s = np.concatenate([[0], np.cumsum(seg)])
    total = s[-1]
    m = int(round(total / h))
    su = np.linspace(0, total, m, endpoint=False)
    Pc = np.vstack([P, P[:1]])
    U = np.column_stack([np.interp(su, s, Pc[:, k]) for k in range(3)])
    Us = np.column_stack([gaussian_filter1d(U[:, k], sigma / h, mode='wrap') for k in range(3)])
    Usc = np.vstack([Us, Us[:1]]); suc = np.concatenate([su, [total]])
    Ls = np.column_stack([np.interp(s[:-1], suc, Usc[:, k]) for k in range(3)])
    delta = Ls - P
    if xy_only:                                   # keep every vertex at its own height: wall stays exactly vertical
        delta[:, 2] = 0.0
    n = len(V)
    dist, _ = cKDTree(P).query(V)
    fixed = np.zeros(n, bool); fixed[L] = True; fixed |= dist > falloff
    if protect is not None:                       # tooth zone: displacement is exactly 0 (pinned)
        fixed |= protect
        delta[protect[L]] = 0.0
    val = np.zeros((n, 3)); val[L] = delta
    # positive edge weights (1/length): robust on sliver triangles, tiny edges tie their endpoints together
    he = np.unique(np.sort(np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]]), axis=1), axis=0)
    el = np.linalg.norm(V[he[:, 0]] - V[he[:, 1]], axis=1)
    wgt = 1.0 / np.maximum(el, 0.005)
    W = sp.coo_matrix((wgt, (he[:, 0], he[:, 1])), shape=(n, n)); W = (W + W.T).tocsr()
    Lm = (sp.diags(np.asarray(W.sum(1)).ravel()) - W).tocsr()
    u = np.where(~fixed)[0]; b = np.where(fixed)[0]
    Luu = Lm[u][:, u].tocsc(); Lub = Lm[u][:, b]
    lu = splu(Luu)
    D = val.copy()
    for k in range(3):
        D[u, k] = lu.solve(-(Lub @ val[b, k]))
    D[L] = delta
    return D, np.linalg.norm(delta, axis=1).max()


def adaptive_strip_widths(shift, loop_len_step, strip, ratio=2.0, ref=0.25, floor=0.1, smooth_mm=1.5):
    """Per-loop-vertex fade width (mm). Where the smoothed trimline barely differs from the cut edge nothing needs to move,
    so the strip shrinks toward zero; where the edge shifts by `s` the strip is at least `ratio * s` wide (keeps the
    slope, and so the triangle squeeze, bounded) and at least `strip` once the shift reaches `ref` mm. The result is
    smoothed along the loop so the width varies gently."""
    from scipy.ndimage import gaussian_filter1d
    sm = gaussian_filter1d(shift, max(smooth_mm / max(loop_len_step, 1e-6), 1.0), mode='wrap')
    s = np.maximum(shift, sm)
    w = np.maximum(ratio * s, strip * np.minimum(1.0, s / ref))
    return np.maximum(w, floor)


def fade_trimline(V, F, sigma, strip, protect=None, zmove=True, h=0.1, adaptive=True):
    """Smooth the trim loop in 3D (outline AND height, Gaussian along arc length, `sigma` mm) and spread the resulting
    shift into the scan with a biharmonic fade that reaches exactly zero (with zero slope) at the strip's border, so
    it joins the untouched surface without a crease. The strip is `strip` mm wide where the edge shifts noticeably
    (never narrower than 2x the local shift) and narrows toward zero where it barely moves (`adaptive`).
    Crowns (`protect`) are pinned. Returns (displacement D, max edge shift)."""
    L, Ls = smoothed_loop_positions(V, F, sigma, h)
    if sigma <= 0:
        return np.zeros_like(V), 0.0
    P = V[L]
    delta = Ls - P
    if not zmove:
        delta[:, 2] = 0.0
    n = len(V)
    d, nn = cKDTree(P).query(V)
    if adaptive:
        step = float(np.linalg.norm(np.roll(P, -1, 0) - P, axis=1).mean())
        w = adaptive_strip_widths(np.linalg.norm(delta, axis=1), step, strip)
        fixed = np.zeros(n, bool); fixed[L] = True; fixed |= d > w[nn]
    else:
        fixed = np.zeros(n, bool); fixed[L] = True; fixed |= d > strip
    if protect is not None:
        fixed |= protect
        delta[protect[L]] = 0.0
    val = np.zeros((n, 3)); val[L] = delta
    b = np.where(fixed)[0]
    D = np.zeros((n, 3))
    D[:] = igl.harmonic(np.ascontiguousarray(V, dtype=np.float64), np.ascontiguousarray(F, dtype=np.int64),
                        b.astype(np.int64), np.ascontiguousarray(val[b]), 2)
    D[L] = delta
    if protect is not None:
        D[protect] = 0.0
    return D, float(np.linalg.norm(delta, axis=1).max())


def flipped_faces(V0, V1, F):
    def fn(V):
        n = np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]])
        return n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-18)
    return int((np.einsum('ij,ij->i', fn(V0), fn(V1)) <= 0).sum())


def _polygon_is_simple(P):
    """True if the closed polyline P (n,2) has no crossing segments (tests non-adjacent segment pairs, chunked)."""
    n = len(P); A = P; B = np.roll(P, -1, 0)
    def orient(a, b, c):
        return (b[..., 0] - a[..., 0]) * (c[..., 1] - a[..., 1]) - (b[..., 1] - a[..., 1]) * (c[..., 0] - a[..., 0])
    idx = np.arange(n)
    for s0 in range(0, n, 400):
        i = idx[s0:s0 + 400][:, None]; j = idx[None, :]
        a1, b1 = A[i], B[i]; a2, b2 = A[j], B[j]
        d1 = orient(a1, b1, a2); d2 = orient(a1, b1, b2); d3 = orient(a2, b2, a1); d4 = orient(a2, b2, b1)
        cross = (d1 * d2 < 0) & (d3 * d4 < 0)
        near = (np.abs(i - j) <= 1) | (np.abs(i - j) >= n - 1)
        if (cross & ~near).any():
            return False
    return True


def _is_closed_manifold(F):
    e = np.sort(np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]]), axis=1)
    _, c = np.unique(e, axis=0, return_counts=True)
    return bool((c == 2).all())


def _crossing_pairs(P):
    """Index pairs (i, j), i < j, of crossing non-adjacent segments of the closed polyline P (n,2)."""
    n = len(P); A = P; B = np.roll(P, -1, 0); hits = []
    def orient(a, b, c):
        return (b[..., 0] - a[..., 0]) * (c[..., 1] - a[..., 1]) - (b[..., 1] - a[..., 1]) * (c[..., 0] - a[..., 0])
    j = np.arange(n)
    for i in range(n):
        ok = (np.abs(j - i) > 1) & (np.abs(j - i) < n - 1) & (j > i)
        if not ok.any():
            continue
        d1 = orient(A[i], B[i], A[ok]); d2 = orient(A[i], B[i], B[ok]); d3 = orient(A[ok], B[ok], A[i]); d4 = orient(A[ok], B[ok], B[i])
        for jj in j[ok][(d1 * d2 < 0) & (d3 * d4 < 0)]:
            hits.append((i, int(jj)))
    return hits


def simple_outline(xy, window_mm=3.0, sigma_mm=1.5, max_iter=6):
    """Return a copy of the closed plan-view outline xy (n,2) without self-crossings. Only the stretches around crossings
    (a tiny hairpin or kink in the trimline) are smoothed, with a strength that doubles until the crossing is gone; the
    rest of the outline is returned unchanged. Raises ValueError if it cannot be made simple."""
    xy = np.array(xy, float); n = len(xy)
    for it in range(max_iter):
        hits = _crossing_pairs(xy)
        if not hits:
            return xy
        seg = np.linalg.norm(np.roll(xy, -1, 0) - xy, axis=1); s = np.r_[0.0, np.cumsum(seg)]; Ptot = s[-1]
        sig = sigma_mm * (2 ** it); win = window_mm * (2 ** it); out = xy.copy()   # stronger smoothing needs a wider window
        for i, j in hits:
            # window = the shorter arc between the crossing segments, padded by window_mm on both sides
            d = s[j] - s[i]
            a, b = (i, j) if d <= Ptot - d else (j, i + n)
            lo = a; hi = b + 1
            while (s[a % n] - s[(lo - 1) % n]) % Ptot < win and lo > a - n // 2: lo -= 1
            while (s[(hi) % n] - s[b % n]) % Ptot < win and hi < b + n // 2: hi += 1
            idx = np.arange(lo, hi + 1) % n
            t = np.cumsum(np.r_[0.0, np.linalg.norm(np.diff(xy[np.r_[idx, idx[-1]]][:len(idx)], axis=0), axis=1)])
            W = np.exp(-0.5 * ((t[:, None] - t[None, :]) / sig) ** 2); W /= W.sum(1, keepdims=True)
            sm = W @ xy[idx]
            ramp = np.clip(np.minimum(t, t[-1] - t) / max(win, 1e-9), 0, 1); ramp = 0.5 - 0.5 * np.cos(np.pi * ramp)
            out[idx] = xy[idx] * (1 - ramp[:, None]) + sm * ramp[:, None]
        xy = out
    if _crossing_pairs(xy):
        raise ValueError('base outline crosses itself and could not be smoothed apart')
    return xy


def _flip_chords_on_patch_edges(T, pts2, vid, F, max_pass=60):
    """A wall triangle edge between two trimline vertices that are not neighbours on the trimline but are joined by an edge of the
    scan patch (a thin neck) would be shared by four faces. Flip such edges in the wall triangulation (T indexes the (s, z)
    points pts2; vid maps them to mesh vertices) so the wall never duplicates a patch edge."""
    pe = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]]); pe = np.sort(pe, axis=1)
    patch_edges = set(map(tuple, pe.tolist()))
    T = T.copy()
    for _ in range(max_pass):
        ed = {}
        for t, (a, b, c) in enumerate(T.tolist()):
            for u, v in ((a, b), (b, c), (c, a)):
                ed.setdefault((min(u, v), max(u, v)), []).append(t)
        bad = []
        for (u, v), ts in ed.items():
            if len(ts) == 2:
                x, y = int(vid[u]), int(vid[v])
                if x != y and (min(x, y), max(x, y)) in patch_edges:
                    bad.append((u, v, ts))
        if not bad:
            break
        flipped = 0; touched = set()
        for u, v, ts in bad:
            t1, t2 = ts
            if t1 in touched or t2 in touched:
                continue
            tri1 = T[t1].tolist(); tri2 = T[t2].tolist()
            c = [w for w in tri1 if w != u and w != v][0]; d = [w for w in tri2 if w != u and w != v][0]
            i1 = tri1.index(u); a, b = (u, v) if tri1[(i1 + 1) % 3] == v else (v, u)   # a->b runs along T1
            nt1 = (a, d, c); nt2 = (d, b, c)
            def area2(t):
                p0, p1, p2 = pts2[t[0]], pts2[t[1]], pts2[t[2]]
                return (p1[0] - p0[0]) * (p2[1] - p0[1]) - (p2[0] - p0[0]) * (p1[1] - p0[1])
            if area2(nt1) <= 1e-12 or area2(nt2) <= 1e-12:
                continue
            x, y = int(vid[c]), int(vid[d])
            if (min(x, y), max(x, y)) in patch_edges or (min(c, d), max(c, d)) in ed:
                continue
            T[t1] = nt1; T[t2] = nt2; touched.update((t1, t2)); flipped += 1
        if not flipped:
            break
    return T


def build_base_graded(V, F, base_thickness=0.5, z_base=None, cap_area=0.3, row_lo=0.12, row_hi=0.7, grow=1.7, first=0.12):
    """Closed solid with an evenly meshed wall and base. The vertical wall is meshed in its unrolled (arc length, height)
    plane from rows that get coarser with depth, so triangles stay well shaped (no long slivers); the flat base is a
    quality triangulation. Geometry is the same vertical wall + flat cap as `build_base`. Returns (V, F, info) or None."""
    import triangle as tr
    L, loops = main_loop(F)
    if len(loops) != 1:
        raise ValueError('trimline is not a single loop')
    nv = len(V); top = V[L]; n = len(L)
    if z_base is None:
        z_base = float(V[:, 2].min() - base_thickness)
    xy = top[:, :2]
    seg = np.linalg.norm(np.roll(xy, -1, 0) - xy, axis=1)
    s_top = np.r_[0.0, np.cumsum(seg)]; P = s_top[-1]
    s_top[1:] = np.maximum.accumulate(s_top[1:] + 1e-7 * np.arange(1, n + 1))   # strictly increasing
    P = s_top[-1]
    xs = np.r_[xy[:, 0], xy[0, 0]]; ys = np.r_[xy[:, 1], xy[0, 1]]; zs = np.r_[top[:, 2], top[0, 2]]
    bxy = simple_outline(xy)                                  # == xy unless the trimline folds over itself in plan view
    bxs = np.r_[bxy[:, 0], bxy[0, 0]]; bys = np.r_[bxy[:, 1], bxy[0, 1]]
    leaning = float(np.abs(bxy - xy).max())
    H = zs - z_base
    if H.min() <= 1e-6:
        raise ValueError('trimline reaches the base plane')
    Href = float(np.percentile(H, 90))
    d = [0.0]; step = first
    while d[-1] < Href:
        d.append(d[-1] + step); step = min(step * grow, 0.7)
    u = np.array(d) / d[-1]; K = len(u) - 1                  # u[0]=0 (top) ... u[K]=1 (bottom)
    Hfun = lambda s: np.interp(s, s_top_ext, H)
    s_top_ext = np.r_[s_top[:-1], P]
    pts2 = []                                                 # 2-D points (s, z)
    seam_end = {}                                             # row -> 2-D index of the s=P point
    nxt = nv; new_xyz = []
    pt_row_start = []
    vid = []                                                  # 3-D index of every 2-D point
    for k in range(K + 1):
        if k == 0:
            ss = s_top[:-1].copy()
        else:
            ss = [0.0]
            while True:
                h = Hfun(ss[-1])
                if k < K:
                    sp = np.clip(1.3 * h * (u[k + 1] - u[k]), row_lo, row_hi)
                else:
                    sp = 0.5
                if ss[-1] + sp >= P - 0.5 * sp:
                    break
                ss.append(ss[-1] + sp)
            ss = np.array(ss)
        start = len(pts2); pt_row_start.append(start)
        for j, sv in enumerate(ss):
            h = float(Hfun(sv)); z = float(np.interp(sv, s_top_ext, zs)) - h * u[k] if k else float(np.interp(sv, s_top_ext, zs))
            pts2.append((sv, z))
            if k == 0:
                vid.append(L[j])
            else:
                w = u[k]
                x = (1 - w) * float(np.interp(sv, s_top_ext, xs)) + w * float(np.interp(sv, s_top_ext, bxs))
                y = (1 - w) * float(np.interp(sv, s_top_ext, ys)) + w * float(np.interp(sv, s_top_ext, bys))
                zz = z if k < K else z_base
                new_xyz.append((x, y, zz)); vid.append(nxt); nxt += 1
        # closing point at s=P (same 3-D vertex as the row's first point)
        pts2.append((P, pts2[start][1])); vid.append(vid[start]); seam_end[k] = len(pts2) - 1
    pts2 = np.array(pts2); vid = np.array(vid)
    segs = []
    for k in (0, K):                                          # top and bottom boundaries
        a = pt_row_start[k]; b = seam_end[k]
        segs += [(i, i + 1) for i in range(a, b)]
    for k in range(K):                                        # the two vertical seams
        segs.append((pt_row_start[k], pt_row_start[k + 1])); segs.append((seam_end[k], seam_end[k + 1]))
    out = tr.triangulate(dict(vertices=pts2, segments=np.array(segs)), 'p')
    if len(out['vertices']) != len(pts2):
        raise ValueError('wall triangulation changed the vertex set')
    T = out['triangles']
    p0, p1, p2 = pts2[T[:, 0]], pts2[T[:, 1]], pts2[T[:, 2]]
    a2 = (p1[:, 0] - p0[:, 0]) * (p2[:, 1] - p0[:, 1]) - (p2[:, 0] - p0[:, 0]) * (p1[:, 1] - p0[:, 1])
    T = np.where((a2 < 0)[:, None], T[:, ::-1], T)           # counter-clockwise in (s, z) = outward normal
    T = _flip_chords_on_patch_edges(T, pts2, vid, F)
    wall = vid[T]
    wall = wall[(wall[:, 0] != wall[:, 1]) & (wall[:, 1] != wall[:, 2]) & (wall[:, 0] != wall[:, 2])]
    # ---- base cap
    bot_idx = vid[pt_row_start[K]:seam_end[K]]                # 3-D indices of the bottom outline
    Vtmp = np.vstack([V, np.array(new_xyz)])
    ring = Vtmp[bot_idx][:, :2]
    if not _polygon_is_simple(ring):
        raise ValueError('base outline crosses itself')
    m = len(ring)
    cap_out = tr.triangulate(dict(vertices=ring, segments=np.column_stack([np.arange(m), (np.arange(m) + 1) % m])), f'pq28a{cap_area}Y')
    cv = cap_out['vertices']; ct = cap_out['triangles']
    extra = cv[m:]
    ex_idx = len(Vtmp) + np.arange(len(extra))
    Vall = np.vstack([Vtmp, np.column_stack([extra, np.full(len(extra), z_base)])])
    cmap = np.r_[bot_idx, ex_idx]
    cap = cmap[ct]
    q0, q1, q2 = cv[ct[:, 0]], cv[ct[:, 1]], cv[ct[:, 2]]
    area2 = (q1[:, 0] - q0[:, 0]) * (q2[:, 1] - q0[:, 1]) - (q2[:, 0] - q0[:, 0]) * (q1[:, 1] - q0[:, 1])
    cap = np.where((area2 > 0)[:, None], cap[:, ::-1], cap)       # normal pointing down
    Fall = np.vstack([F, wall, cap])
    if not _is_closed_manifold(Fall):
        raise ValueError('result is not a closed surface')
    info = dict(z_base=z_base, loop_len=n, wall_faces=len(wall), cap_faces=len(cap), patch_faces=len(F),
                cap_area=float(np.abs(area2).sum() / 2), wall_rows=K, wall_lean_mm=round(leaning, 2))
    return Vall, Fall, info


def build_base(V, F, base_thickness=3.0, z_base=None, bottom_path=None, graded=True):
    """Closed solid: scan patch + vertical wall below the trim loop + flat cap at z_base. Returns (V, F, info).
    graded=True (default): evenly meshed wall and base (see build_base_graded); falls back to the simple stitched wall
    + ear-clipped cap if that is not possible."""
    import mapbox_earcut as earcut
    if graded:
        try:
            r = build_base_graded(V, F, base_thickness=base_thickness, z_base=z_base)
        except Exception as e:
            print(f'  (graded base mesh unavailable: {e}; using the simple base)')
            r = None
        if r is not None:
            return r
    L, loops = main_loop(F)
    assert len(loops) == 1, f'expected 1 boundary loop, got {len(loops)}'
    top = V[L]
    # loop direction follows face orientation: patch lies on the left of the boundary half-edge
    if z_base is None:
        z_base = float(V[:, 2].min() - base_thickness)
    n = len(L)
    nv = len(V)
    if bottom_path is None:
        # vertical wall: bottom vertex directly below each trimline vertex
        bot = top.copy(); bot[:, 2] = z_base
        Vall = np.vstack([V, bot]); bidx = nv + np.arange(n)
        a = L; b = np.roll(L, -1); a2 = bidx; b2 = np.roll(bidx, -1)
        # boundary half-edge a->b exists in patch, wall must contain b->a
        wall = np.vstack([np.column_stack([b, a, a2]), np.column_stack([b, a2, b2])])
    else:
        # lofted wall: the bottom outline has its own (evenly spaced, smooth) vertices; wall strip is stitched between the
        # raw trimline (top) and the smooth outline (bottom) by plan-view arc length, so it cannot fold or twist.
        Q = np.asarray(bottom_path, float)
        m = len(Q)
        bot = np.column_stack([Q, np.full(m, z_base)])
        Vall = np.vstack([V, bot]); bidx = nv + np.arange(m)
        def param(P):
            sg = np.linalg.norm(np.roll(P, -1, 0) - P, axis=1); c = np.r_[0, np.cumsum(sg)]; return c / c[-1]
        t = param(top[:, :2]); u = param(Q)           # t[0]=u[0]=0 ... t[n]=u[m]=1 (closed)
        tris = []; i = j = 0
        while i < n or j < m:
            if i < n and (j >= m or t[i + 1] <= u[j + 1]):
                tris.append([L[(i + 1) % n], L[i], bidx[j % m]]); i += 1          # advance along the top edge a->b
            else:
                tris.append([L[i % n], bidx[j % m], bidx[(j + 1) % m]]); j += 1   # advance along the bottom edge c->d
        wall = np.array(tris)
    xy = Vall[nv:, :2].astype(np.float64)
    tri = earcut.triangulate_float64(xy, np.array([len(xy)], dtype=np.uint32)).reshape(-1, 3)
    cap = nv + tri
    p0, p1, p2 = xy[tri[:, 0]], xy[tri[:, 1]], xy[tri[:, 2]]
    area2 = (p1[:, 0] - p0[:, 0]) * (p2[:, 1] - p0[:, 1]) - (p2[:, 0] - p0[:, 0]) * (p1[:, 1] - p0[:, 1])
    cap = np.where((area2 > 0)[:, None], cap[:, ::-1], cap)
    Fall = np.vstack([F, wall, cap])
    info = dict(z_base=z_base, loop_len=n, wall_faces=len(wall), cap_faces=len(cap), patch_faces=len(F),
                cap_area=float(np.abs(area2).sum() / 2))
    return Vall, Fall, info


def fix_flipped(V0, V1, F, max_iter=60):
    """Relax vertices of triangles whose normal flipped relative to V0 (uniform Laplacian), loop vertices included
    only if needed. Returns repaired V1 and remaining flip count."""
    def fnorm(V):
        n = np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]])
        return n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-18)
    n0 = fnorm(V0)
    A = mesh_adjacency(V1, F)
    A.data[:] = 1.0
    deg = np.asarray(A.sum(1)).ravel()
    V = V1.copy()
    for it in range(max_iter):
        bad = np.einsum('ij,ij->i', n0, fnorm(V)) <= 1e-3
        if not bad.any():
            return V, 0
        vs = np.unique(F[bad])
        # also include one ring so the relaxation has room
        mask = np.zeros(len(V), bool); mask[vs] = True
        mask = mask | ((A @ mask.astype(float)) > 0)
        avg = (A @ V) / np.maximum(deg, 1)[:, None]
        V[mask] = 0.5 * V[mask] + 0.5 * avg[mask]
    bad = np.einsum('ij,ij->i', n0, fnorm(V)) <= 1e-3
    return V, int(bad.sum())


def safe_displace(V, F, D, max_iter=40):
    """V + alpha*D with per-vertex alpha in [0,1], backed off locally wherever a triangle would flip."""
    def fnorm(X):
        n = np.cross(X[F[:, 1]] - X[F[:, 0]], X[F[:, 2]] - X[F[:, 0]])
        return n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-18)
    n0 = fnorm(V)
    A = mesh_adjacency(V, F); A.data[:] = 1.0
    alpha = np.ones(len(V))
    for it in range(max_iter):
        Vn = V + alpha[:, None] * D
        bad = np.einsum('ij,ij->i', n0, fnorm(Vn)) <= 0
        if not bad.any():
            return Vn, alpha, it
        m = np.zeros(len(V), bool); m[np.unique(F[bad])] = True
        m = m | ((A @ m.astype(float)) > 0)
        alpha[m] *= 0.5
    Vn = V + alpha[:, None] * D
    return Vn, alpha, max_iter


def smoothed_loop_positions(V, F, sigma, h=0.1):
    """Arc-length Gaussian smoothing of the boundary loop, evaluated at the loop's own vertices (no surface change).
    Returns (loop vertex ids, smoothed positions)."""
    L, _ = main_loop(F)
    P = V[L]
    if sigma <= 0:
        return L, P.copy()
    seg = np.linalg.norm(np.roll(P, -1, 0) - P, axis=1)
    s = np.concatenate([[0], np.cumsum(seg)]); total = s[-1]
    su = np.linspace(0, total, int(round(total / h)), endpoint=False)
    Pc = np.vstack([P, P[:1]])
    U = np.column_stack([np.interp(su, s, Pc[:, k]) for k in range(3)])
    Us = np.column_stack([gaussian_filter1d(U[:, k], sigma / h, mode='wrap') for k in range(3)])
    Usc = np.vstack([Us, Us[:1]]); suc = np.concatenate([su, [total]])
    return L, np.column_stack([np.interp(s[:-1], suc, Usc[:, k]) for k in range(3)])
