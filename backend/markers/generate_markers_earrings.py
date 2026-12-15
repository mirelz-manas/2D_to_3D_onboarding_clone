"""
Generate M__OcclusionMarker and M__AttachPlaneMarker nodes for an earring GLB
that lacks them, by inferring the piercing axis and earlobe position directly
from the mesh.

What the markers mean
---------------------
M__OcclusionMarker is an invisible depth-proxy for the EARLOBE. When the asset
is composited onto a photo of an ear, everything of the asset inside or behind
this volume -- the post, the butterfly clutch, and any part of the ornament
that wraps behind the lobe -- must be hidden. Without it you see the back pin
straight through the person's ear.

M__AttachPlaneMarker is a small thin rectangle marking where the asset meets
the piercing hole, its normal pointing outward from the head. It is the anchor
the frontend positions the asset by.

Approach
--------
1. Find the mirror axis L by reflecting the point cloud about each PCA axis and
   scoring by mean nearest-neighbour distance. Earrings are strongly bilaterally
   symmetric, so this is the most reliable single measurement available.
2. Enumerate the axis-aligned front/up frames perpendicular to L. A continuous
   angular search was tried and rejected: a dangling chain or a hook wire is
   also a long thin run, so a tilted frame scores better than the true one
   (measured 38-130 degree errors on the drop and the hook samples).
3. For each frame, slice along the front axis and look for the "lobe-passable"
   region -- the post. Per-slab clustering (not a global radius) is essential:
   a drop earring hangs far enough that a global radius about the post axis is
   large at every slab and the post vanishes into the profile.
4. The attach point is the FRONT end of the winning run -- but which end of
   the frame axis counts as "front" isn't decidable from the run alone. A
   straight stud's post has an obvious answer (its free tip is the back), but
   a curved hook/French wire is thin and post-like along its whole length, so
   a run taken from its back arc looks just as valid as one from its true
   entry point. What settles it is the earring's own decorative bulk: it must
   physically sit on the outward side of wherever the wire meets the lobe, so
   each candidate is scored by whether the off-axis mass leans outward or
   backward from it (see OUTWARD_* constants, applied in find_attach). A
   canonical-pose prior (world +Z outward, shared by every reference) breaks
   near-ties, which hoops in particular produce.
5. Refine the attach point on full-resolution vertices (refine_attach): the
   run's end is only known to slab resolution, and the post is so sparsely
   tessellated that subsampling alone moved it up to 0.85mm. Re-centre on the
   post's back half, measure its cross-section (height and width separately,
   as the median over slices so thick body at the run's end can't inflate
   it), and walk forward slice by slice with the tube FOLLOWING the post's
   centre. The attach point is the first slice where geometry touching the
   tube leaves it -- a stud's ornament face, a hoop's body widening around
   its top pin (a hoop's pin is itself an arc, hence the tracking), a hook
   wire turning down too steeply. Geometry merely within reach but not
   touching the tube (a charm's bail below the post) is ignored. From the
   exit it backs off to where the body first starts flaring out of the
   post, then leaves a small gap, so the box front never clips that flare.
6. Build the occlusion box flush with the attach point. Two regimes:
   - Stud (post + clutch): a LOBE-shaped box, with r-based floors on depth
     and cross-section, since the clutch hardware sits wider than the post.
   - Bare wire / hoop (rear geometry falls well short of the depth floor):
     the box covers the post region only. Its footprint is the wire's own
     measured reach, its depth runs exactly to the rearmost geometry in that
     footprint (the back of a hoop) plus a small pad, and if any non-post
     geometry sits inside the footprint -- a hook's front loop, say -- the
     front face is pulled back to just behind it.
   - Hoop (detected by hoop_radius: the ring wraps evenly in front of and
     behind the post, with its front-most and back-most points level, about
     one radius below the pin): the box stands in for the lower earlobe in
     front of the hoop's back half, so it reaches one hoop radius below the
     pin, and the pull-back above is skipped -- what sits in a hoop's
     footprint is its own ring, which the box is meant to cover.
   Any separate hanging mass below the post (a charm) is cut off by a
   point-density valley test (hang_cutoff) so it never inflates the box.
   And a stud's lobe box never slices through a part below it (a drop's
   chain link): if its bottom face would cut through geometry, it moves up
   into the nearest clear gap (clear_bottom).
7. The attach plane is a small post-scale square (ATTACH_HALF_SIZE r),
   matching the references, rather than one sized from the ornament.

Output hierarchy
----------------
Both markers are added as children of the asset's root node (the reference
files' layout), each with its pivot -- its node origin -- at its own surface
centre of mass, and a local transform that keeps the world placement exact
whatever transform the root carries. If an input has several top-level
parts, they are first wrapped under one new "earring" node.

Scale invariance
----------------
Nothing here depends on absolute millimetres. Input is AI-generated, so the
units and overall size are unpredictable, and the frontend uniformly rescales
the asset (markers included) onto the ear -- only proportions matter.

The ruler is the POST RADIUS r. It is the one feature human anatomy constrains,
since the post must pass through a standard piercing. Measured across the four
hand-authored reference assets, expressing the occlusion depth in units of r
gives a 2.8x spread (1.4x across the three studs), versus 5.3x against the bbox
diagonal and 5.0x against the lateral extent.

r is found with an adaptive ladder: candidate thin-thresholds are swept
geometrically across a wide band of the bbox diagonal and the rung whose
winning run scores best is kept. The references land at 0.89-2.3% of the
diagonal, comfortably inside the band.

Usage
-----
    python3 generate_markers_earrings.py INPUT.glb OUTPUT.glb
    python3 generate_markers_earrings.py INPUT_DIR/ OUTPUT_DIR/   # batch
"""
import os
import sys
from typing import Any, cast
import numpy as np
import trimesh
from scipy.spatial import KDTree  # same C implementation as cKDTree, but typed

MARKER_NAMES = {"M__OcclusionMarker", "M__OcclusionMarker_Back",
                "M__OcclusionMarker_back", "M__AttachPlaneMarker"}
MARKER_PREFIX = "M__"    # any such top-level node is never the asset's root
ROOT_NAME = "earring"    # wrapper parent, only if the asset has several roots

# --- bootstrap ladder (the only constants tied to the bbox, used solely to
# --- find r; everything downstream is in units of r) --------------------------
LADDER_LO = 0.003        # 0.3% of the bbox diagonal
LADDER_HI = 0.08         # 8%; the references sit at 0.89-2.3%
LADDER_N = 16

# --- detection geometry, in units of the trial threshold rho ------------------
SLAB_FRAC = 0.8          # slab thickness; resolves the post along its length
MIRROR_WINDOW = 6.0      # half-width of the band kept around the mirror plane
CLUSTER_GAP = 2.5        # 1-D gap that separates the post from nearby ornament
CLUTCH_GAP_MAX = 8.0     # the clutch sits mid-post and splits the run in two;
                         # measured clutch thickness / post radius = 6.9, 4.3, 7.4
MIN_RUN_SLABS = 4

# --- post plausibility, in units of the measured post radius r ---------------
POST_LEN_MIN = 5.0       # measured post length / r = 28, 19, 29, 7.8
POST_LEN_MAX = 60.0      # a dangling chain runs past 100
POST_LEN_TARGET = 20.0   # length at which a run counts as a full post
THICK_AHEAD = 3.0        # the ornament the post disappears into
OUTWARD_MASS_RADIUS = 3.0    # off-axis distance (x r) beyond which mass counts as
                              # "the earring's own bulk" rather than the post itself
OUTWARD_FREE_MARGIN = 3.0    # no penalty until the bulk sits this far (x r) behind
                              # the attach point -- some backward spread is normal
OUTWARD_PENALTY_WEIGHT = 0.1 # per r of bulk sitting behind that margin
CANONICAL_FRONT = np.array([0., 0., 1.])  # world +Z outward, +Y up: every one of
                              # the 8 hand-authored references now available (4
                              # original + 4 hoops) uses this exact pose -- 8/8,
                              # no exceptions
CANONICAL_BIAS = 1.5         # bonus for F matching CANONICAL_FRONT. Needed:
                              # >0.25 (031873), >0.04 (527635), >1.27 (777269,
                              # where an internal hoop wire otherwise outscores
                              # the true post entirely -- not just a sign flip).
                              # A prior, not a hard override: real geometric
                              # evidence can still outweigh it if strong enough.

# --- marker sizing, in units of r --------------------------------------------
LOBE_DEPTH = 24.0        # measured 28, 20.6, 29, 10.5
LOBE_NEAR_RADIUS = 11.0  # how far off-axis rear geometry still counts as lobe
LOBE_MIN_HALF_EXT = 7.0  # measured 7.1, 7.6, 8.4, 3.3
LOBE_PAD = 2.0
SHORT_DEPTH_FRAC = 0.7        # real rear extent below this fraction of the floor
                               # marks a bare-wire case (no clutch to fill it) --
                               # the hook reference measured 11.5r real vs 24r floor
                               # (0.48x), the drops/stud measured 0.78-1.24x (untouched)
SHORT_DEPTH_FLOOR_SCALE = 0.8  # shrink the floor by 20% in that case
SHORT_L_HALF_MIN = 2.0   # degenerate-case-only floor for a bare-wire lateral width
TUBE_K = 2.0             # a vertex more than this many local wire radii off the
                         # post's axis is "not the post"
FACE_WINDOW = 4.0        # how far behind the run's detected front end the
                         # attach search may start
FACE_R_MAX = 8.0         # lateral reach of the attach (ornament face) search
FACE_ADJ = 2.0           # ...and it must lie within this of the post's tube
TUBE_MIN = 0.3           # floor on the tube's measured half-height/width
TUBE_STEP = 0.5          # slice length when walking the tube forward
FLARE_K = 1.5            # where a body starts flaring out of the post
CUT_PROBE = 0.5          # bottom face: look this far either side for a cut
CUT_GAP = 0.6            # ...and move it into the first clear band this tall
CUT_POST_CLEAR = 1.5     # ...but never closer than this below the post axis
HOOP_STRIP = 2.0         # half-width of the mirror-plane strip a hoop is tested on
HOOP_SYM = 0.75          # hoop: front/back reach about the post's midpoint must
                         # agree to this ratio (hoops 1.0, the hook 0.65)
HOOP_LEVEL = 0.35        # hoop: front-most and back-most points level within this * R
FRONT_GAP = 0.25         # clearance between the occlusion front face and the
                         # first non-post geometry inside its footprint
FACE_SHELL = 0.5         # ignore this thin slice just behind the attach plane
BACK_PAD = 1.0           # bare wire / hoop: extend just past the rear-most
                         # geometry in the footprint (GT: 0.3-1.2r)
ATTACH_THICKNESS = 0.7
ATTACH_HALF_SIZE = 2.5   # GT plane half-widths: median 2.3r (0.7-7.4r)

FALLBACK_R_FRAC = 0.012  # r as a fraction of the bbox diagonal when no post is
                         # found at all (references: 0.0089-0.023)
MAX_POINTS = 80000
SNAP_TOL_DEG = 20.0


# ---------------------------------------------------------------- mesh loading

def world_vertices(scene, exclude_names=MARKER_NAMES):
    """Merge every mesh node's geometry into one world-space point cloud,
    skipping any pre-existing marker nodes."""
    pts = []
    for node_name in scene.graph.nodes_geometry:
        if node_name in exclude_names:
            continue
        transform, geom_name = scene.graph.get(node_name)
        geom = scene.geometry[geom_name]
        pts.append(trimesh.transform_points(geom.vertices, transform))
    if not pts:
        raise ValueError("no non-marker geometry in scene")
    return np.vstack(pts)


def subsample(points, n=MAX_POINTS, seed=0):
    if len(points) <= n:
        return points
    idx = np.random.default_rng(seed).choice(len(points), n, replace=False)
    return points[idx]


# ----------------------------------------------------------------- the frame

def mirror_axis(points, snap_tol_deg=SNAP_TOL_DEG):
    """Find the bilateral mirror axis by reflecting the cloud about a plane
    through the centroid for each PCA axis and scoring by mean nearest-neighbour
    distance. Returns (L, err, margin) where margin is the gap to the runner-up
    -- a small margin means the asset is symmetric about more than one axis and
    the choice is not meaningful."""
    c = points.mean(axis=0)
    scale = np.linalg.norm(points.max(axis=0) - points.min(axis=0))
    cov = (points - c).T @ (points - c) / len(points)
    _, V = np.linalg.eigh(cov)
    tree = KDTree(points)

    errs = []
    for i in range(3):
        ax = V[:, i]
        reflected = points - 2.0 * np.outer((points - c) @ ax, ax)
        d, _ = tree.query(reflected)
        errs.append(d.mean() / scale)
    errs = np.array(errs)

    order = np.argsort(errs)
    L = V[:, order[0]]
    margin = errs[order[1]] - errs[order[0]]

    # snap to the nearest global axis; production assets are axis-posed and an
    # exactly-axial frame keeps the emitted boxes axis-aligned like the
    # hand-authored ones
    dots = np.abs(L @ np.eye(3))
    k = int(np.argmax(dots))
    if np.degrees(np.arccos(np.clip(dots[k], 0, 1))) <= snap_tol_deg:
        L = np.eye(3)[k] * np.sign(L[k] if L[k] != 0 else 1.0)
    return L, float(errs[order[0]]), float(margin)


def frame_candidates(L):
    """Axis-aligned (F, U) pairs perpendicular to L. Both signs of each are
    enumerated because which end of F points away from the head, and which end
    of U points up, are decided later by the post's own geometry."""
    out = []
    ax = int(np.argmax(np.abs(L)))
    for k in range(3):
        if k == ax:
            continue
        for sf in (1.0, -1.0):
            F = np.eye(3)[k] * sf
            base = np.cross(F, L)
            n = np.linalg.norm(base)
            if n < 1e-9:
                continue
            base = base / n
            for su in (1.0, -1.0):
                out.append((F, base * su))
    return out


# ------------------------------------------------- lobe-passable region (post)

def thin_clusters(t, u, l, rho):
    """Slice along the front axis and, within each slab, cluster points 1-D
    along u. Keep clusters small enough in BOTH u and l to pass through a
    piercing. Returns arrays (slab_index, u_centre, l_centre, radius).

    The clustering is what makes this work on drop earrings: a global per-slab
    radius about the post axis is dominated by the hanging ornament and the post
    disappears, but the post remains its own tiny cluster.
    """
    slab = SLAB_FRAC * rho
    keep = np.abs(l - np.median(l)) < MIRROR_WINDOW * rho
    if keep.sum() < MIN_RUN_SLABS * 4:
        return None
    tk, uk, lk = t[keep], u[keep], l[keep]

    b = np.floor((tk - tk.min()) / slab).astype(np.int64)
    order = np.lexsort((uk, b))
    bs, us, ls = b[order], uk[order], lk[order]

    brk = (np.diff(bs) != 0) | (np.diff(us) > CLUSTER_GAP * rho)
    starts = np.r_[0, np.flatnonzero(brk) + 1]
    ends = np.r_[np.flatnonzero(brk), len(bs) - 1]

    umin, umax = us[starts], us[ends]
    lmin = np.minimum.reduceat(ls, starts)
    lmax = np.maximum.reduceat(ls, starts)
    count = ends - starts + 1

    uext, lext = umax - umin, lmax - lmin
    ok = (uext < 2 * rho) & (lext < 2 * rho) & (count >= 4)
    if not ok.any():
        return None
    return (bs[starts][ok],
            0.5 * (umin + umax)[ok],
            0.5 * (lmin + lmax)[ok],
            0.5 * np.maximum(uext, lext)[ok],
            slab, tk.min())


def group_runs(clusters):
    """Chain clusters across slabs into runs, jumping gaps up to
    CLUTCH_GAP_MAX. The jump matters: the clutch sits partway along the post and
    would otherwise split it into two short fragments, which is what caused the
    drop sample to pick its dangling chain instead of its post."""
    bins, us, ls, rads, slab, t0 = clusters
    rho = slab / SLAB_FRAC
    max_gap = max(1, int(np.ceil(CLUTCH_GAP_MAX * rho / slab)))
    u_tol = 2.0 * rho

    order = np.argsort(bins)
    bins, us, ls, rads = bins[order], us[order], ls[order], rads[order]
    used = np.zeros(len(bins), bool)
    runs = []

    for i in range(len(bins)):
        if used[i]:
            continue
        used[i] = True
        idx = [i]
        cur_bin, cur_u = bins[i], us[i]
        while True:
            cand = np.flatnonzero((~used)
                                  & (bins > cur_bin)
                                  & (bins - cur_bin <= max_gap)
                                  & (np.abs(us - cur_u) <= u_tol))
            if cand.size == 0:
                break
            j = cand[np.argmin(np.abs(us[cand] - cur_u))]
            used[j] = True
            idx.append(j)
            cur_bin, cur_u = bins[j], us[j]
        idx = np.array(idx)
        if bins[idx].max() - bins[idx].min() + 1 < MIN_RUN_SLABS:
            continue
        runs.append(dict(
            bin_lo=int(bins[idx].min()), bin_hi=int(bins[idx].max()),
            u=float(np.median(us[idx])), l=float(np.median(ls[idx])),
            r=float(np.median(rads[idx])),
            r_std=float(np.std(rads[idx])),
            u_spread=float(us[idx].max() - us[idx].min()),
            n=len(idx), slab=slab, t0=t0,
        ))
    return runs


def score_run(run, t, u, l, rho):
    """Score a run on how much it behaves like an earring post, in its own
    scale units so no absolute length enters."""
    r = max(run["r"], 1e-12)
    slab, t0 = run["slab"], run["t0"]
    t_front = t0 + (run["bin_hi"] + 1) * slab
    t_back = t0 + run["bin_lo"] * slab
    length = t_front - t_back

    # lobe-scale length: a post, not a chain
    ratio = length / r
    if ratio > POST_LEN_MAX:
        s_len = max(0.0, 1.0 - (ratio - POST_LEN_MAX) / 40.0)
    else:
        s_len = min(1.0, ratio / POST_LEN_TARGET)

    # the post must run into something thick -- the ornament / lobe front face
    ahead = (t > t_front) & (t < t_front + 4.0 * r)
    if ahead.sum() > 5:
        rad = np.hypot(u[ahead] - run["u"], l[ahead] - run["l"])
        s_thick = min(1.0, np.percentile(rad, 90) / (THICK_AHEAD * r))
    else:
        s_thick = 0.0

    # a post has constant radius
    s_const = max(0.0, 1.0 - run["r_std"] / r)

    # a post is STRAIGHT: it sits at roughly the same (u, l) at every slab.
    # A curved hook wire drifts steadily in u as it bends around, which
    # otherwise satisfies every other post criterion -- this is what told
    # the reference hook sample's wire loop apart from its actual post.
    s_straight = max(0.0, 1.0 - run["u_spread"] / (3.0 * r))

    # the run should be comfortably inside the trial threshold, not clipped by it
    s_res = 1.0 if r < 0.8 * rho else max(0.0, (rho - r) / (0.2 * rho))

    # NOTE: an earlier "free tip terminates the asset" check was dropped here.
    # It assumed nothing extends past the post's far end, which holds for a
    # stud's blunt post but is actively wrong for a hook/French wire, where
    # the wire legitimately continues past the piercing point as the hook's
    # tail. It was rewarding the wrong end on the hook reference sample.
    # See s_outward in find_attach for the replacement direction signal.
    total = 2.0 * s_len + s_thick + s_const + s_res + 2.0 * s_straight
    return total, dict(length=length, t_front=t_front, t_back=t_back,
                       s_len=s_len, s_thick=s_thick,
                       s_const=s_const, s_res=s_res, s_straight=s_straight)


def find_attach(points, L) -> dict[str, Any] | None:
    """Joint search over ladder rung x frame x run. Returns the best result:
    the post radius r that everything else is measured in, the frame, and the
    attach point."""
    diag = float(np.linalg.norm(points.max(axis=0) - points.min(axis=0)))
    ladder = np.geomspace(LADDER_LO * diag, LADDER_HI * diag, LADDER_N)

    # heterogeneous values (arrays, floats, dicts): annotate so the type
    # checker doesn't collapse them to one inferred value type
    best: dict[str, Any] | None = None
    for F, U in frame_candidates(L):
        t, u, l = points @ F, points @ U, points @ L
        for rho in ladder:
            cl = thin_clusters(t, u, l, rho)
            if cl is None:
                continue
            runs = group_runs(cl)
            if not runs:
                continue
            # the post is the TOPMOST run -- this is the cue that separates it
            # from a dangling chain (reference attach heights are 0.50-0.97 of
            # the bounding box)
            u_max = max(x["u"] for x in runs)
            top = [x for x in runs if x["u"] >= u_max - 2.0 * rho]
            run = max(top, key=lambda x: x["bin_hi"] - x["bin_lo"])
            score, parts = score_run(run, t, u, l, rho)

            # Which end of F is actually "outward" isn't decidable from the
            # post/wire alone -- a curved hook can look equally post-like
            # from either end. What settles it is the earring's own
            # decorative bulk: physically it must sit on the outward side of
            # wherever the asset meets the lobe, occlusion on the other side.
            # Measured off the run's own axis line so the post/wire itself
            # doesn't get counted as "the bulk". This is a PENALTY (not a
            # bonus) applied only once the bulk sits clearly behind the
            # candidate attach point, so it breaks a wrong sign without
            # letting a spuriously bulk-favoring axis outscore a genuinely
            # post-like one on some other axis.
            r = max(run["r"], 1e-12)
            du = u - run["u"]
            dl = l - run["l"]
            off_axis = np.hypot(du, dl) > OUTWARD_MASS_RADIUS * r
            bulk_center = (points[off_axis].mean(axis=0) if off_axis.sum() > 10
                          else points.mean(axis=0))
            outward_margin = (bulk_center @ F - parts["t_front"]) / r
            penalty = OUTWARD_PENALTY_WEIGHT * max(0.0, -outward_margin - OUTWARD_FREE_MARGIN)
            score -= penalty

            # Every hand-authored reference available (8/8: the original 4
            # plus 4 hoops added later) shares one pose convention -- world
            # +Z outward, +Y up. This is a PRIOR, applied as a bonus rather
            # than a hard restriction to just that axis, so a genuinely
            # rotated asset could still win on geometric evidence alone; but
            # weighted enough to resolve real failures the geometry-only
            # scoring got wrong: two hoops flipped to the wrong sign of Z by
            # a hair, and a third picked an internal support wire aligned
            # with Y over the true post entirely.
            score += CANONICAL_BIAS * max(0.0, float(F @ CANONICAL_FRONT))

            better = (best is None or score > best["score"] + 1e-9
                      or (abs(score - best["score"]) <= 1e-9
                          and parts["length"] / max(r, 1e-12)
                          > best["parts"]["length"] / max(best["r"], 1e-12)))
            if better:
                best = dict(score=score, F=F, U=U, L=L, rho=float(rho),
                            r=r, run=run, parts=parts, outward_margin=outward_margin,
                            n_runs=len(runs), diag=diag,
                            rung=int(np.argmin(np.abs(ladder - rho))))
    if best is not None:
        best["ladder_n"] = LADDER_N
        pt = (best["parts"]["t_front"] * best["F"]
              + best["run"]["u"] * best["U"]
              + best["run"]["l"] * best["L"])
        best["attach"] = pt
        best["runner_up"] = None
    return best


def refine_up_sign(points, info: dict[str, Any]) -> dict[str, Any]:
    """An earring hangs below its attach point. Flip U if the bulk of the asset
    sits above rather than below. Uses the attach point as origin, not the
    median -- a median-based test was measured to pick the wrong axis on half
    the reference set."""
    U, a = info["U"], info["attach"]
    du = points @ U - a @ U
    if np.abs(du.min()) < np.abs(du.max()):
        info["U"] = -U
        info["run"]["u"] = -info["run"]["u"]
    info["hang_ratio"] = float(max(np.abs(du.min()), np.abs(du.max()))
                               / max(min(np.abs(du.min()), np.abs(du.max())), 1e-12))
    return info


def refine_attach(points, info: dict[str, Any]) -> dict[str, Any]:
    """Pin the attach point to where the post actually meets the rest of the
    earring, using full-resolution vertices.

    The run's front end is only known to slab resolution, and on the
    subsampled cloud it depends on which of the post's few vertices survived
    subsampling -- measured up to 3r (0.85mm) behind the ornament on a stud.
    It can also overshoot: a hook wire's run follows the wire partway into
    its downward bend.

    So re-centre on the post's straight back half, measure the wire's own
    local radius there, and walk forward: the attach point is the first
    vertex that leaves that tube -- the ornament's back face on a stud, the
    band widening on a hoop, the start of the bend on a hook."""
    F, U, L, r, a = info["F"], info["U"], info["L"], info["r"], info["attach"]
    p = info["parts"]
    t = (points @ F - p["t_front"]) / r
    du = (points @ U - a @ U) / r
    dl = (points @ L - a @ L) / r
    tb = (p["t_back"] - p["t_front"]) / r
    tm = 0.5 * tb
    core = (t >= tb) & (t <= tm) & (np.hypot(du, dl) < 2.0)
    info["tube"] = None
    if core.sum() < 5:
        return info
    u0, l0 = float(np.median(du[core])), float(np.median(dl[core]))
    rad = np.hypot(du - u0, dl - l0)
    rloc = float(np.percentile(rad[core], 90))
    # The tube is elliptical, not round: a flat wire (a hoop band can be
    # 2.4mm wide but under 1mm tall) would otherwise have to drop by its
    # WIDTH before its downward bend registered as leaving the post.
    # Thickness is the MEDIAN over slices of each slice's half-extent about
    # its own centre. Per slice, so a gently curved post (a hoop's top arc)
    # doesn't count its curvature as thickness; median over slices, because
    # the run's back end can reach into thicker body (a hoop's pin sits
    # between two body sections), and those slices carry 5-10x the vertices
    # of the thin pin -- a pooled percentile is dominated by them.
    sl = np.floor(t[core] / 0.5).astype(int)
    ext_u, ext_l = [], []
    for k in np.unique(sl):
        m = sl == k
        if m.sum() < 3:
            continue
        ext_u.append(np.abs(du[core][m] - np.median(du[core][m])).max())
        ext_l.append(np.abs(dl[core][m] - np.median(dl[core][m])).max())
    hu = max(float(np.median(ext_u)), TUBE_MIN) if ext_u else rloc
    hl = max(float(np.median(ext_l)), TUBE_MIN) if ext_l else rloc
    start = max(tm, -FACE_WINDOW)
    # Walk forward slice by slice with the tube FOLLOWING the post's centre,
    # so a post that is itself an arc (a hoop's top pin) is tracked rather
    # than drifting out of a straight tube before it reaches the body. The
    # attach point is the first slice where geometry leaves the tube --
    # a stud's ornament face, a hoop's body widening around its pin, a hook
    # wire turning too steeply to stay inside one slice's tube.
    # Only geometry the post actually runs INTO counts: it must touch the
    # tube, not merely sit within reach -- a charm's bail hanging several r
    # below the post would otherwise drag the attach point back.
    reach = TUBE_K * max(hu, hl) + FACE_ADJ
    cand = (t > start) & (rad < FACE_R_MAX)
    face = 0.0
    cu, cl = u0, l0
    for t0 in np.arange(start, float(t[cand].max()) + TUBE_STEP, TUBE_STEP):
        m = cand & (t >= t0) & (t < t0 + TUBE_STEP)
        if not m.any():
            continue
        su, sl_ = du[m] - cu, dl[m] - cl
        e = np.hypot(su / hu, sl_ / hl)
        out = (e > TUBE_K) & (np.hypot(su, sl_) < reach)
        if out.any():
            face = float(t[m][out].min())
            # The exit test fires once the surroundings are clearly wider
            # than the post, but a body usually flares out of the post over
            # a short fillet first -- back off to where that flare begins,
            # then leave a small gap, so the occlusion front face doesn't
            # clip the start of the non-post part.
            w = cand & (t >= t0 - TUBE_STEP) & (t <= face)
            fu, fl = du[w] - cu, dl[w] - cl
            flare = (np.hypot(fu / hu, fl / hl) > FLARE_K) & (np.hypot(fu, fl) < reach)
            if flare.any():
                face = min(face, float(t[w][flare].min()))
            face -= FRONT_GAP
            break
        cu, cl = cu + float(np.median(su)), cl + float(np.median(sl_))
    info["attach"] = a + face * r * F
    info["tube"] = dict(u0=u0 * r, l0=l0 * r, rloc=rloc * r,
                        start=(start - face) * r, u_face=cu * r)
    return info


def hoop_radius(points, info: dict[str, Any]) -> float | None:
    """If the earring is a hoop -- a ring in the (front, up) plane whose top
    arc is the post -- return its radius, else None.

    Tested on the mirror-plane strip: a hoop wraps EVENLY in front of and
    behind the post's midpoint, and its front-most and back-most points sit
    at the same height, roughly one radius below the post. A hook fails both
    (short front, long back leg hanging far lower), as does a stud."""
    F, U, L, r, a = info["F"], info["U"], info["L"], info["r"], info["attach"]
    p = info["parts"]
    strip = np.abs(points @ L - a @ L) < HOOP_STRIP * r
    if strip.sum() < 20:
        return None
    T = points[strip] @ F
    Uu = points[strip] @ U
    t_lo, t_hi = float(T.min()), float(T.max())
    t_mid = 0.5 * (p["t_front"] + p["t_back"])
    front, back = t_hi - t_mid, t_mid - t_lo
    if min(front, back) <= 0 or min(front, back) / max(front, back) < HOOP_SYM:
        return None
    R = 0.5 * (t_hi - t_lo)
    u_f = float(np.median(Uu[T > t_hi - 0.5 * r]))
    u_b = float(np.median(Uu[T < t_lo + 0.5 * r]))
    drop = float(a @ U) - 0.5 * (u_f + u_b)
    if abs(u_f - u_b) > HOOP_LEVEL * R or not 0.5 * R < drop < 1.5 * R:
        return None
    return R


# ------------------------------------------------------------------- markers

def oriented_box(center, axes, half_extents):
    """Box baked into world space. The reference markers all carry identity
    node transforms with the shape in the vertices, and the rings script does
    the same, so the emitted markers match that convention."""
    box = trimesh.creation.box(extents=(2.0, 2.0, 2.0))
    T = np.eye(4)
    T[:3, :3] = np.column_stack([axes[i] * half_extents[i] for i in range(3)])
    T[:3, 3] = center
    box.apply_transform(T)
    box.fix_normals()
    return box


def build_attach_marker(points, info):
    """A small square marking the piercing point itself. It used to be sized
    from the ornament's footprint ahead of the post, but that measures the
    ornament, not the piercing, and hit the 8r clamp on nearly every asset;
    the references instead use a post-scale square (median ~2.3r half)."""
    F, U, L, r = info["F"], info["U"], info["L"], info["r"]
    a = info["attach"]
    half = ATTACH_HALF_SIZE * r
    info["attach_half"] = half
    return oriented_box(a, [F, U, L],
                        [0.5 * ATTACH_THICKNESS * r, half, half])


def hang_cutoff(du_behind, r, core=2.0, spike_ratio=3.0, min_spike=20):
    """Among points behind the attach plane, the downward (-U) direction is
    where a separate hanging ornament (a charm, a drop) can sit -- close
    enough to the post axis to pass the lobe-radius test, but not actually
    part of the lobe/clutch mass immediately behind the attach point. Bin
    point density by depth below the attach point; if it thins out into a
    low-density "wire" interval and then spikes back up, that spike marks
    the start of a distinct far mass. Returns the depth (positive, in world
    units) at which that spike begins, or None if no such structure is
    found (a single contiguous mass, e.g. an ordinary clutch)."""
    depth = -du_behind[du_behind <= 0]
    if depth.size < 20:
        return None
    bin_w = r
    n_bins = max(1, int(np.ceil(float(depth.max()) / bin_w)))
    edges = np.arange(n_bins + 1) * bin_w
    counts, _ = np.histogram(depth, bins=edges)
    valley_min = None
    for i, c in enumerate(counts):
        if edges[i] < core * r:
            continue
        if valley_min is None or c < valley_min:
            valley_min = c
            continue
        if c > max(spike_ratio * valley_min, min_spike):
            return float(edges[i])
    return None


def clear_bottom(t, du, dl, u_lo, depth, l_half, r):
    """Move the box's bottom face (u = u_lo) out of any geometry it cuts.

    Considers only geometry inside the box's footprint (behind the attach
    plane, within depth and the lateral half-width). The face is "cutting"
    when that geometry lies both just above and just below it. Then the face
    moves up to the middle of the first clear band (>= CUT_GAP r with no
    geometry) above it, staying below the post itself. If there is no such
    band, the face is left alone rather than shrinking the box onto the
    post."""
    foot = (t <= 0) & (t >= -depth) & (np.abs(dl) <= l_half)
    above = foot & (du >= u_lo) & (du < u_lo + CUT_PROBE * r)
    below = foot & (du < u_lo) & (du >= u_lo - CUT_PROBE * r)
    if not (above.any() and below.any()):
        return u_lo
    ceiling = -CUT_POST_CLEAR * r      # never move up into the post itself
    us = np.sort(du[foot & (du >= u_lo) & (du <= ceiling)])
    if us.size < 2:
        return u_lo
    gaps = np.diff(us)
    i = np.flatnonzero(gaps >= CUT_GAP * r)
    if i.size == 0:
        return u_lo
    k = int(i[0])
    return float(0.5 * (us[k] + us[k + 1]))


def build_occlusion_marker(points, info, _pulled=False):
    """A lobe-shaped box whose front face is flush with the attach plane -- the
    single strongest invariant in the reference set, which holds it to 0.11mm --
    extending backward far enough to swallow the post, the clutch, and any rear
    wrap of the ornament."""
    F, U, L, r = info["F"], info["U"], info["L"], info["r"]
    a = info["attach"]
    t = points @ F - a @ F
    du = points @ U - a @ U
    dl = points @ L - a @ L

    # FACE_SHELL: the ornament's back face is rarely perfectly flat, so its
    # outer rim sits a hair behind the exact attach point -- don't let that
    # rim count as geometry the box has to reach around.
    behind = (t <= -FACE_SHELL * r) & (np.hypot(du, dl) < LOBE_NEAR_RADIUS * r)
    floor = LOBE_DEPTH * r
    u_lo = u_hi = 0.0
    data_l_half = None
    real_depth = 0.0
    if behind.sum() > 10:
        real_depth = float(-t[behind].min())
        cutoff = hang_cutoff(du[behind], r)
        du_min = -cutoff if cutoff is not None else float(du[behind].min())
        # Once the downward reach is trimmed to exclude a separate hanging
        # mass, the lateral (L) extent must be measured from that same
        # trimmed set too -- otherwise a wide charm just past the cutoff
        # still blows out the box's width even though its depth was fixed.
        near = behind & (du >= du_min)
        u_lo = du_min - LOBE_PAD * r
        u_hi = float(du[near].max()) + LOBE_PAD * r
        data_l_half = float(np.abs(dl[near]).max()) + LOBE_PAD * r

    # The floor exists so a bare-post stud (whose own rear extent is tiny)
    # still gets a full lobe-sized box. A hook/wire's rear extent is instead
    # small because there's genuinely little to hide back there -- no
    # clutch, just the free continuation of the wire -- so hitting this same
    # floor overshoots. Only shrink the floor when real geometry falls well
    # short of it (a bare-wire signature); leave it alone whenever real
    # geometry is already doing most of the work, so studs are untouched.
    is_short = 0 < real_depth < SHORT_DEPTH_FRAC * floor
    if is_short:
        floor *= SHORT_DEPTH_FLOOR_SCALE
    # BACK_PAD: never end the box exactly on the rearmost vertex -- a flush
    # back face z-fights with it; every reference leaves a margin.
    depth = max(floor, real_depth + BACK_PAD * r)

    # Stud: a lobe-sized floor, since the clutch hardware sits wider than the
    # post. Bare wire / hoop: no such hardware, so the vertical span is just
    # the wire's own measured reach (already padded) -- a 7r floor there
    # pokes the box out above the wire into empty space.
    if not is_short:
        half_floor = LOBE_MIN_HALF_EXT * r
        u_lo = min(u_lo, -half_floor)
        u_hi = max(u_hi, half_floor)

    # LOBE_MIN_HALF_EXT is a clutch/pushback-scale floor -- appropriate for a
    # stud, where real hardware sits noticeably wider than the post. A
    # bare-wire case (hook/hoop) has no such part, so forcing that floor
    # measures the whole earring's lateral reach instead of the post: use
    # the post's own measured width (data_l_half, already padded with
    # LOBE_PAD as its buffer) directly, with only a small floor to avoid a
    # degenerate sliver when there's no usable "behind" data at all.
    if is_short:
        l_half = data_l_half if data_l_half is not None else SHORT_L_HALF_MIN * r
    else:
        l_half = max(LOBE_MIN_HALF_EXT * r, data_l_half or 0.0)

    # The floors above assume r is a small fraction of the earring's own
    # size (true for a slender stud post). When the detected "post" is
    # instead a stout feature on a small earring, r is large relative to
    # the whole asset and floor*r can exceed the earring's actual extent --
    # producing a box bigger than the earring it's meant to sit behind.
    # Clamp every dimension to what the actual geometry spans (plus the
    # usual pad), using the FULL point cloud rather than the near-axis
    # "behind" subset, so the box can never outgrow the object itself.
    max_depth = float(-t.min()) + LOBE_PAD * r
    if max_depth > 0:
        depth = min(depth, max_depth)
    clamp_u_lo = float(du.min()) - LOBE_PAD * r
    clamp_u_hi = float(du.max()) + LOBE_PAD * r
    if clamp_u_lo < clamp_u_hi:
        u_lo = max(u_lo, clamp_u_lo)
        u_hi = min(u_hi, clamp_u_hi)
    max_l_half = float(np.abs(dl).max()) + LOBE_PAD * r
    l_half = min(l_half, max_l_half)

    tube = info.get("tube")
    hoop_R = info.get("hoop_R")

    # Hoop: the box stands in for the lower earlobe hanging in front of the
    # hoop's back half, so it reaches about one hoop radius below the pin
    # (the references: 0.8R and 1.2R) -- not all the way down to wherever a
    # charm hanging inside the hoop happens to end.
    if is_short and hoop_R is not None and tube is not None:
        u_lo = max(u_lo, tube["u_face"] - hoop_R)

    in_foot = (du >= u_lo) & (du <= u_hi) & (np.abs(dl) <= l_half)

    # Bare wire / hoop: the box may hold the post and nothing else (a stud's
    # lobe box, by contrast, legitimately swallows the clutch and whatever
    # else sits behind the ornament). If any non-post geometry
    # (off the post's tube) sits inside the footprint behind the current
    # attach point -- a hook's front loop hanging just below the wire's
    # bend, say -- the front face would cut into it. Pull the attach point
    # back to just behind it and rebuild once from there. The search starts
    # from the post's straight section, so a clutch further back is never
    # mistaken for this. Not for a hoop: what sits in its footprint is the
    # hoop's own ring, which the box is meant to cover.
    if is_short and hoop_R is None and tube is not None and not _pulled:
        rad = np.hypot(du - tube["u0"], dl - tube["l0"])
        other = in_foot & (rad > TUBE_K * tube["rloc"]) & (t > tube["start"])
        if other.any() and float(t[other].min()) < 0:
            shift = float(t[other].min()) - FRONT_GAP * r
            info["attach"] = a + shift * F
            info["tube"] = dict(tube, start=tube["start"] - shift)
            return build_occlusion_marker(points, info, _pulled=True)

    # Bare wire / hoop: there's no clutch to size a lobe-shaped box from, so
    # the box is the post region itself -- extend it exactly until it covers
    # the rearmost geometry inside its footprint (for a hoop, the back of
    # the hoop), plus a small pad. The r-based floors used for studs either
    # fall short of a hoop's back or reach past a hook's wire into free air.
    if is_short:
        back = in_foot & (t <= 0)
        if back.any():
            depth = float(-t[back].min()) + BACK_PAD * r

    # Lobe box (stud): its bottom face must not slice through a part hanging
    # below -- a drop's chain link, say, which is not the post. If geometry
    # inside the footprint straddles the bottom face, raise it into the
    # nearest clear gap above. Not for bare wire or hoops: there what crosses
    # the bottom is the post's own wire/ring continuing, which is expected.
    if not is_short and hoop_R is None:
        u_lo = clear_bottom(t, du, dl, u_lo, depth, l_half, r)

    center = a + (-0.5 * depth) * F + (0.5 * (u_lo + u_hi)) * U
    info["occ_depth"] = depth
    info["occ_half"] = (0.5 * (u_hi - u_lo), l_half)
    return oriented_box(center, [F, U, L],
                        [0.5 * depth, 0.5 * (u_hi - u_lo), l_half])


def fallback_markers(points, L, reasons) -> dict[str, Any]:
    """No recognisable post -- a fused or blobby mesh. Anchor a conservative
    lobe box at the topmost point on the mirror plane, sized from the bounding
    box, and let the caller warn."""
    diag = float(np.linalg.norm(points.max(axis=0) - points.min(axis=0)))
    r = FALLBACK_R_FRAC * diag
    ext = points.max(axis=0) - points.min(axis=0)
    ax = int(np.argmax(np.abs(L)))
    order = [k for k in np.argsort(-ext) if k != ax]
    U = np.eye(3)[order[0]]
    if (points @ U).mean() > (points.max(axis=0) + points.min(axis=0)) @ U / 2:
        U = -U
    F = np.cross(U, L)
    F = F / np.linalg.norm(F)
    near = np.abs(points @ L - np.median(points @ L)) < 3.0 * r
    src = points[near] if near.sum() > 10 else points
    a = src[np.argmax(src @ U)]
    a = a - (LOBE_MIN_HALF_EXT * r) * U
    info = dict(F=F, U=U, L=L, r=r, attach=a, score=0.0, fallback=True,
                reasons=reasons, diag=diag)
    return info


# ---------------------------------------------------------------- orchestration

def generate_markers(scene) -> tuple[trimesh.Trimesh, trimesh.Trimesh, dict[str, Any]]:
    points = world_vertices(scene)
    pts = subsample(points)
    L, mirror_err, mirror_margin = mirror_axis(pts)

    info = find_attach(pts, L)
    reasons = []
    if info is None:
        info = fallback_markers(pts, L, ["no lobe-passable run found"])
    else:
        info = refine_up_sign(pts, info)
        info = refine_attach(points, info)
        info["hoop_R"] = hoop_radius(points, info) if info["tube"] else None
        info["fallback"] = False
        info["mirror_err"] = mirror_err
        info["mirror_margin"] = mirror_margin

        p = info["parts"]
        r = info["r"]
        if p["s_len"] < 0.5:
            reasons.append("post length %.1f r outside [%g, %g] r"
                           % (p["length"] / r, POST_LEN_MIN, POST_LEN_MAX))
        if p["s_thick"] < 0.4:
            reasons.append("no thick ornament ahead of the post")
        if info["outward_margin"] < -OUTWARD_FREE_MARGIN:
            reasons.append("earring's own bulk sits behind the attach point by %.1f r"
                           % -info["outward_margin"])
        if info["rung"] in (0, LADDER_N - 1):
            reasons.append("post radius at the edge of the search ladder")
        if mirror_margin < 0.002:
            reasons.append("mirror axis ambiguous (margin %.4f)" % mirror_margin)
        # attach point should sit in the upper half of the asset
        du = pts @ info["U"] - info["attach"] @ info["U"]
        if np.abs(du.max()) > np.abs(du.min()):
            reasons.append("attach point is in the lower half of the asset")
        info["reasons"] = reasons

    # Occlusion first: it may pull the attach point back (see
    # build_occlusion_marker), and the plane must stay flush with its front
    # face. Both use full-resolution vertices -- the post is sparsely
    # tessellated, so subsampling visibly shifts where it seems to end.
    occ_mesh = build_occlusion_marker(points, info)
    attach_mesh = build_attach_marker(points, info)
    return occ_mesh, attach_mesh, info


def is_unreliable(info):
    return bool(info.get("fallback") or info.get("reasons"))


def surface_center_of_mass(mesh):
    """Area-weighted centroid of the mesh's own triangles -- its centre of
    mass as a uniform surface (not the vertex average, which uneven
    tessellation would skew). Same definition as the rings script."""
    return np.average(mesh.triangles_center, weights=mesh.area_faces, axis=0)


def asset_root(scene) -> tuple[trimesh.Scene, str]:
    """The asset's single top-level node, to parent the markers under.

    The usual case (a joined earring, a fused AI-generated mesh) already has
    exactly one. If there are several independent top-level parts, the scene
    is rebuilt with all of them under one new empty ROOT_NAME node, keeping
    every local transform -- re-parenting in place leaves a stale edge in
    trimesh's export list."""
    base = scene.graph.base_frame
    tops = [n for n in scene.graph.nodes
            if scene.graph.transforms.parents.get(n) == base
            and not n.startswith(MARKER_PREFIX)]
    if len(tops) == 1:
        return scene, tops[0]
    root = ROOT_NAME
    while root in scene.graph.nodes:
        root += "_root"
    new = trimesh.Scene()
    new.graph.update(frame_from=base, frame_to=root, matrix=np.eye(4))
    order, frontier = [], list(tops)
    while frontier:
        node = frontier.pop(0)
        order.append(node)
        frontier.extend(scene.graph.transforms.children.get(node, []))
    for node in order:
        parent = scene.graph.transforms.parents[node]
        local, geom_name = scene.graph.get(node, parent)
        target = root if parent == base else parent
        if geom_name is not None:
            new.add_geometry(scene.geometry[geom_name], node_name=node,
                             geom_name=geom_name, parent_node_name=target,
                             transform=local)
        else:
            new.graph.update(frame_from=target, frame_to=node, matrix=local)
    return new, root


def process_file(in_path, out_path):
    # a .glb always loads as a Scene; the stub only promises Geometry
    scene = cast(trimesh.Scene, trimesh.load(in_path, process=False))
    occ, attach, info = generate_markers(scene)

    # drop any markers already present so nothing leaks into the output
    stale = [n for n in list(scene.graph.nodes_geometry) if n in MARKER_NAMES]
    for node in stale:
        _, geom_name = scene.graph.get(node)
        if geom_name is None:
            continue
        try:
            scene.delete_geometry(str(geom_name))
        except Exception:
            pass

    # Both markers become children of the asset's root node, each with its
    # pivot at its own surface centre of mass -- the reference files' layout.
    # The local transform is chosen so the world placement is unchanged
    # whatever transform the root itself carries.
    scene, root = asset_root(scene)
    root_world = scene.graph.get(root)[0]
    for mesh, name in ((occ, "M__OcclusionMarker"), (attach, "M__AttachPlaneMarker")):
        center = surface_center_of_mass(mesh)
        local = mesh.copy()
        local.apply_translation(-center)
        transform = np.linalg.inv(root_world) @ trimesh.transformations.translation_matrix(center)
        scene.add_geometry(local, node_name=name, geom_name=name + "_geom",
                           parent_node_name=root, transform=transform)
    scene.export(out_path)

    r = info["r"]
    print("  r=%.6g (%.2f%% of bbox diag)  depth=%.1f r  attach_half=%.1f r%s"
          % (r, 100.0 * r / info["diag"], info.get("occ_depth", 0) / r,
             info.get("attach_half", 0) / r,
             "  [FALLBACK]" if info.get("fallback") else ""))
    for reason in info.get("reasons", []):
        print("  WARNING: %s" % reason)
    return info


def main():
    if len(sys.argv) != 3:
        print("usage: generate_markers_earrings.py INPUT.glb OUTPUT.glb", file=sys.stderr)
        print("       generate_markers_earrings.py INPUT_DIR/ OUTPUT_DIR/", file=sys.stderr)
        sys.exit(1)
    in_path, out_path = sys.argv[1], sys.argv[2]

    if not os.path.isdir(in_path):
        # batch mode creates its output folder below; do the same here
        out_dir = os.path.dirname(out_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        process_file(in_path, out_path)
        return

    os.makedirs(out_path, exist_ok=True)
    files = sorted(f for f in os.listdir(in_path) if f.lower().endswith(".glb"))
    flagged, failed = [], []
    for fname in files:
        print(fname)
        stem = os.path.splitext(fname)[0]
        try:
            info = process_file(os.path.join(in_path, fname),
                                os.path.join(out_path, stem + "_markers.glb"))
            if is_unreliable(info):
                flagged.append(fname)
        except Exception as e:
            print("  FAILED: %r" % (e,))
            failed.append(fname)

    print("\n%d/%d written" % (len(files) - len(failed), len(files)))
    if flagged:
        print("needs review: %s" % ", ".join(flagged))
    if failed:
        print("failed: %s" % ", ".join(failed))


if __name__ == "__main__":
    main()
