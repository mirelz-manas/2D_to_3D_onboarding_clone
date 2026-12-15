"""
Generate M__OcclusionMarker and M__AttachPlaneMarker nodes for a RING GLB
that lacks them, by inferring the ring geometry directly from the mesh.
(Bracelets have their own fork: generate_markers_bracelets.py.)

Approach
--------
1. Merge every mesh node's geometry into one world-space point cloud.
2. PCA on that cloud: the smallest-variance eigenvector is the "hole axis" N
   (the direction the wrist passes through)
3. Project all vertices into the plane perpendicular to N (basis e1, e2) and
   bin them by angle around the ring center. Per-angle low/high percentiles
   of radius give a robust inner-surface and outer-surface profile.
4. M__OcclusionMarker: an elliptical cylinder along N, fit (via least-squares
   conic fit of the inner-surface boundary points) to touch the inner profile
   at its single closest-approach angle without poking through anywhere else.
   Its height hugs the detected HEAD's (gem/prong setting) own local axial
   thickness closely (HEAD_HEIGHT_MARGIN) rather than a generous buffer, since
   the head is found first (see find_head_direction) specifically so the
   occlusion box can be sized to it; when no head is confidently detected,
   falls back to the raw band-thickness extent overshot by OCCLUSION_HEIGHT_MARGIN.
5. M__AttachPlaneMarker: a thin flat box placed on the inner surface (the
   wrist-facing side) at the "front" angle, normal pointing inward. Front
   faces toward a detected head (see find_head_direction) when one exists;
   otherwise falls back to the ring's own elliptical shape, then to the ring
   point closest to global +Z. There is no name-based front-direction cue --
   input is a single fused AI-generated mesh with no separately-named parts,
   so "front" can only ever be inferred geometrically.

Standard pose
-------------
Whatever orientation the input comes in, the output is rotated about the
ring's centre into one pose (standard_rotation): lying flat with the hole
axis along +Y and the front (head) toward +Z, the attach plane on the inner
wall facing -Z -- the same convention as the bracelets. A ring already in
that pose (or within ORIENT_SNAP_DEG of it) is left untouched.

Output hierarchy
-----------------
The output nests everything -- original geometry AND both markers -- under a
single top-level node named "ring".
Both markers' own local origins are additionally moved to their surfaces'
area-weighted center of mass (see recenter_origin/surface_center_of_mass),
rather than left at wherever world-space (0, 0, 0) happens to fall relative to
it, so the object's pivot in Blender or any other DCC tool sits on the object
itself.

Usage
-----
    python3 generate_markers_rings.py INPUT.glb OUTPUT.glb
    python3 generate_markers_rings.py INPUT_DIR/ OUTPUT_DIR/
        # batch: every .glb in INPUT_DIR
"""
import os
import sys
import numpy as np
import trimesh
from scipy.spatial import ConvexHull

MARKER_NAMES = {"M__OcclusionMarker", "M__OcclusionMarker_Back", "M__AttachPlaneMarker"}

OCCLUSION_TOUCH_FACTOR = 0.995   # how close the ellipse's single closest-approach angle gets
                                  # to the true inner wall (applied adaptively -- see
                                  # build_occlusion_marker -- so it never pokes through the
                                  # irregular boundary at other angles, only hugs it at the
                                  # tightest point)
OCCLUSION_HEIGHT_MARGIN = 1.6    # fallback overshoot when no head is detected and the
                                  # raw band-thickness extent is all there is to go on
HEAD_HEIGHT_MARGIN = 1.08        # when a head IS detected, hug its own local thickness
                                  # closely instead of the fallback buffer -- just enough
                                  # padding to stay contained at the window edges
ATTACH_NORMAL_FRAC = 0.15        # thin (radial) half-extent, as fraction of band radial width
ATTACH_TANGENT_FRAC = 0.6        # circumferential half-extent, as fraction of band radial width
ATTACH_AXIAL_MARGIN = 0.5        # half-extent along N, as fraction of local band thickness
ANGLE_WINDOW_DEG = 10.0          # local window used to size the attach plaque
N_BINS = 360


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
    return np.vstack(pts)


def area_weighted_sample(scene, exclude_names=MARKER_NAMES, n_samples=100000):
    """Sample the merged surface uniformly by area, not by raw vertex count.
    A finely-tessellated decorative part (a prong/gem cluster) can carry far
    more vertices than its physical size warrants, which gives it outsized
    leverage in a vertex-based PCA. Area-weighted sampling makes each part's
    influence proportional to how much surface it actually has, regardless of
    how it happens to be tessellated. Used only for axis-finding -- the fine
    original vertices are still used everywhere else (boundary profiling,
    ellipse fitting), where the extra detail is exactly what's wanted."""
    parts, areas = [], []
    for node_name in scene.graph.nodes_geometry:
        if node_name in exclude_names:
            continue
        transform, geom_name = scene.graph.get(node_name)
        geom = scene.geometry[geom_name].copy()
        geom.apply_transform(transform)
        parts.append(geom)
        areas.append(geom.area)
    total_area = sum(areas) or 1.0
    pts = []
    for geom, area in zip(parts, areas):
        n = max(1, int(n_samples * area / total_area))        
        samp = trimesh.sample.sample_surface(geom, n, seed=0)[0]
        pts.append(samp)
    return np.vstack(pts)


def hole_axis(points, centroid, snap_tol_deg=8.0):
    X = points - centroid
    cov = (X.T @ X) / len(X)
    eigval, eigvec = np.linalg.eigh(cov)  # ascending
    N = eigvec[:, 0]
    N = N / np.linalg.norm(N)

    # Snap to the nearest global axis if we're close -- these assets are
    # canonically posed, and snapping avoids numerical wobble in the cylinder.
    # best_axis defaults to a concrete array rather than None: N is unit
    # length, so its three dot products with the standard basis can't all be
    # exactly zero, meaning the loop always overwrites this -- but stating it
    # as a real array (not Optional) is what lets a type checker see that.
    best_axis, best_dot = np.array([1., 0, 0]), 0.0
    for axis in (np.array([1., 0, 0]), np.array([0, 1., 0]), np.array([0, 0, 1.])):
        d = abs(np.dot(N, axis))
        if d > best_dot:
            best_dot, best_axis = d, axis
    if best_dot > np.cos(np.radians(snap_tol_deg)):
        N = best_axis * np.sign(np.dot(N, best_axis))
    return N, eigval


def inplane_basis(N):
    ref = np.array([0., 0., 1.]) if abs(N[2]) < 0.9 else np.array([1., 0., 0.])
    e1 = ref - np.dot(ref, N) * N
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(N, e1)
    return e1, e2


def angular_profile(points, C, N, e1, e2, n_bins=N_BINS):
    rel = points - C
    x = rel @ e1
    y = rel @ e2
    n = rel @ N
    r = np.hypot(x, y)
    theta = np.arctan2(y, x)
    bin_idx = ((theta + np.pi) / (2 * np.pi) * n_bins).astype(int) % n_bins

    inner_r = np.full(n_bins, np.nan)
    outer_r = np.full(n_bins, np.nan)
    n_mid = np.full(n_bins, np.nan)
    n_thickness = np.full(n_bins, np.nan)
    for b in range(n_bins):
        mask = bin_idx == b
        if not np.any(mask):
            continue
        rb = r[mask]
        nb = n[mask]
        inner_r[b] = np.percentile(rb, 3)
        outer_r[b] = np.percentile(rb, 97)
        n_mid[b] = np.median(nb)
        n_thickness[b] = nb.max() - nb.min()

    # fill any empty bins by circular linear interpolation
    def fill(arr):
        valid = ~np.isnan(arr)
        idx = np.arange(n_bins)
        arr_filled = arr.copy()
        arr_filled[~valid] = np.interp(
            idx[~valid], idx[valid], arr[valid], period=n_bins
        )
        return arr_filled

    return fill(inner_r), fill(outer_r), fill(n_mid), fill(n_thickness)


def sample_at_angle(theta, thetas, values):
    return np.interp(theta, thetas, values, period=2 * np.pi)


def refine_center(points, C0, N, e1, e2, iters=3):
    """Raw vertex centroid gets pulled off-center by asymmetric embellishments
    (charms, gems, connectors). The inner/outer boundary profile is far less
    sensitive to a handful of outlying vertices, so use it to correct the
    in-plane and axial center iteratively."""
    C = C0.copy()
    for _ in range(iters):
        inner_r, outer_r, n_mid, _ = angular_profile(points, C, N, e1, e2)
        theta = np.linspace(-np.pi, np.pi, N_BINS, endpoint=False)
        mid_r = (inner_r + outer_r) / 2
        correction_x = np.mean(mid_r * np.cos(theta))
        correction_y = np.mean(mid_r * np.sin(theta))
        C = C + correction_x * e1 + correction_y * e2
        C = C + (np.mean(n_mid)) * N
    return C


BULGE_FACTOR = 1.05       # angular bins whose outer radius exceeds median*this
                          # are treated as a decorative bulge, not shank
MIN_SHANK_FRACTION = 0.3  # never trust an axis fit from less than this much of the ring


def _refit_axis_excluding_bulge(axis_points, N, bulge_factor, iters, snap_tol_deg):
    """Iteratively refit the axis using `axis_points`, alternately excluding
    whichever angular arc balloons out past the ring's typical outer radius."""
    shank_axis_points = axis_points

    for _ in range(iters):
        e1, e2 = inplane_basis(N)
        C = refine_center(shank_axis_points, shank_axis_points.mean(axis=0), N, e1, e2)
        _, outer_r, _, _ = angular_profile(axis_points, C, N, e1, e2)
        median_outer = np.median(outer_r)
        shank_bins = outer_r <= median_outer * bulge_factor

        if shank_bins.mean() < MIN_SHANK_FRACTION:
            break  # bulge detection looks unreliable here; keep what we have

        rel = axis_points - C
        theta = np.arctan2(rel @ e2, rel @ e1)
        bin_idx = ((theta + np.pi) / (2 * np.pi) * N_BINS).astype(int) % N_BINS
        mask = shank_bins[bin_idx]
        if mask.sum() < 50:
            break
        shank_axis_points = axis_points[mask]
        N, _ = hole_axis(shank_axis_points, shank_axis_points.mean(axis=0), snap_tol_deg)

    return N


def find_shank_points(points, axis_points=None, iters=3, bulge_factor=BULGE_FACTOR, snap_tol_deg=8.0):
    """Rings with a large decorative front (a big gem/prong cluster) throw off
    a plain whole-cloud PCA: the bulge concentrates a lot of extra bulk at one
    narrow arc and drags the fitted axis toward it, tilting/off-centering the
    occlusion cylinder. The plain circular shank -- the rest of the band --
    has a roughly constant outer radius all the way around, while the
    decorative front balloons outward well past that. So: find the ring's
    typical (median) outer radius, treat any angular arc that balloons past
    it as a bulge, drop its points, and refit the axis from the remainder.
    Iterate a few times since the axis/center improve each round, which
    sharpens the bulge/shank split for the next round.

    This handles a decorative bulge that's baked into the same fused mesh --
    the expected case for a single-mesh AI-generated asset, where there's no
    separately-named clasp/charm node to exclude by name in the first place.

    `axis_points` -- typically an area-weighted resample (see
    area_weighted_sample) -- is used only to fit the axis, so a densely
    tessellated bulge doesn't out-vote the plain shank just by vertex count.
    The returned shank subset is drawn from the original `points`, so
    downstream boundary profiling still gets full detail.
    """
    if axis_points is None:
        axis_points = points

    centroid = axis_points.mean(axis=0)
    N, _ = hole_axis(axis_points, centroid, snap_tol_deg)
    N = _refit_axis_excluding_bulge(axis_points, N, bulge_factor, iters, snap_tol_deg)

    # classify the ORIGINAL full-detail points using the final, clean axis
    e1, e2 = inplane_basis(N)
    C = refine_center(points, points.mean(axis=0), N, e1, e2)
    _, outer_r, _, _ = angular_profile(points, C, N, e1, e2)
    median_outer = np.median(outer_r)
    shank_bins = outer_r <= median_outer * bulge_factor
    if shank_bins.mean() < MIN_SHANK_FRACTION:
        return N, points

    rel = points - C
    theta = np.arctan2(rel @ e2, rel @ e1)
    bin_idx = ((theta + np.pi) / (2 * np.pi) * N_BINS).astype(int) % N_BINS
    mask = shank_bins[bin_idx]
    if mask.sum() < 50:
        return N, points

    return N, points[mask]


OCCLUSION_SMOOTH_WINDOW = 41  # bins (~41 degrees at N_BINS=360); circular moving-average
                              # window used to smooth the inner-boundary profile


def smooth_lower_envelope(r, window=OCCLUSION_SMOOTH_WINDOW):
    """Smooth a circular profile while guaranteeing the result never exceeds
    the raw signal anywhere. The raw per-angle boundary measurement is noisy
    -- each angle bin is an independent percentile estimate of a handful of
    mesh vertices -- which makes a cross-section built straight from it look
    spiky. A moving average removes that jaggedness, but could push the
    smoothed curve past the true boundary at some angles; clamping back down
    to the raw value wherever that happens keeps containment exact at the
    genuinely tight points, and smooth everywhere else."""
    n = len(r)
    w = min(window, n)
    kernel = np.ones(w) / w
    r_ext = np.concatenate([r[-w:], r, r[:w]])
    smoothed = np.convolve(r_ext, kernel, mode="same")[w:w + n]
    return np.minimum(smoothed, r)


def max_inscribed_convex_polygon(r, theta):
    """The largest CONVEX region contained within a star-shaped boundary
    r(theta), touching it only at the 'peaks' -- the angles where material
    intrudes closest to the center -- with straight edges cutting directly
    across any outward bulge in between, rather than following it.

    This is NOT the same as the ordinary convex hull of the boundary points:
    the ordinary hull wraps the OUTSIDE of a point set and would ignore an
    inward dent entirely (it's an interior point relative to the surrounding
    circle), which is exactly backwards from what containment requires here
    -- the region must stay inside r(theta) at every angle, so it is
    necessarily pulled in by every dent, not just the deepest one.

    Solved via polar duality instead: the region satisfying, for every
    sample i, x . (cos theta_i, sin theta_i) <= r_i is the intersection of
    those half-planes. A classical LP-duality fact says that intersection
    equals the polar dual of the convex hull of the dual points
    (cos theta_i, sin theta_i) / r_i -- i.e. take the ordinary convex hull in
    the dual space, then un-dualize each hull edge back into a vertex by
    intersecting it with its neighbor. Returns local 2D (e1, e2) coordinates.
    """
    n_vec = np.stack([np.cos(theta), np.sin(theta)], axis=1)
    dual = n_vec / r[:, None]
    hull = ConvexHull(dual)
    idx = hull.vertices  # CCW order
    ns, rs = n_vec[idx], r[idx]
    m = len(idx)
    poly = np.zeros((m, 2))
    for i in range(m):
        A = np.array([ns[i], ns[(i + 1) % m]])
        b = np.array([rs[i], rs[(i + 1) % m]])
        poly[i] = np.linalg.solve(A, b)
    return poly


def build_occlusion_marker(points, C, N, e1, e2, inner_r, n_mid, head_thickness=None):
    # Follow the true per-angle inner boundary and the result is spiky
    # (measurement noise) and, worse, non-convex wherever the ring's inner
    # surface has its own up/down texture -- the cylinder would fit snugly
    # but visibly follow that ripple. Instead, build the largest CONVEX
    # region inscribed in the (smoothed) boundary: touches only the tightest
    # "peak" points, straight edges cut directly across everything else, so
    # it's guaranteed both fully contained and genuinely convex. See
    # max_inscribed_convex_polygon for how.
    theta_fine = np.linspace(-np.pi, np.pi, N_BINS, endpoint=False)
    r_smooth = smooth_lower_envelope(inner_r)
    poly2d = max_inscribed_convex_polygon(r_smooth, theta_fine) * OCCLUSION_TOUCH_FACTOR
    n = len(poly2d)

    rel = points - C
    n_coord = rel @ N
    n_min, n_max = n_coord.min(), n_coord.max()

    if head_thickness is not None:
        # Hug the head cluster's own local axial thickness instead of the
        # raw whole-object extent -- the global (n_max - n_min) span mixes
        # in whatever angle the band happens to be tallest/shortest at,
        # which isn't necessarily the head and made the old margin-based
        # box taller than the feature it's meant to hide.
        half_height = HEAD_HEIGHT_MARGIN * head_thickness / 2
        n_center = (n_min + n_max) / 2
    else:
        # No confidently-detected head: fall back to the raw extent with a
        # more generous buffer, since there's no localized signal to trust.
        n_center = (n_min + n_max) / 2
        half_height = OCCLUSION_HEIGHT_MARGIN * (n_max - n_min) / 2
    center = C + n_center * N

    ring_xy = poly2d[:, 0:1] * e1[None, :] + poly2d[:, 1:2] * e2[None, :]
    bottom_pts = center + ring_xy - half_height * N
    top_pts = center + ring_xy + half_height * N
    bottom_c = center - half_height * N
    top_c = center + half_height * N

    vertices = np.vstack([bottom_pts, top_pts, bottom_c[None, :], top_c[None, :]])
    bottom_c_idx, top_c_idx = 2 * n, 2 * n + 1

    i = np.arange(n)
    i2 = (i + 1) % n
    side_faces = np.vstack([
        np.stack([i, i2, n + i2], axis=1),
        np.stack([i, n + i2, n + i], axis=1),
    ])
    bottom_faces = np.stack([np.full(n, bottom_c_idx), i2, i], axis=1)
    top_faces = np.stack([np.full(n, top_c_idx), n + i, n + i2], axis=1)
    faces = np.vstack([side_faces, bottom_faces, top_faces])

    prism = trimesh.Trimesh(vertices=vertices, faces=faces, process=True)
    prism.fix_normals()

    poly_r = np.hypot(poly2d[:, 0], poly2d[:, 1])
    return prism, dict(center=center, N=N, half_height=half_height,
                        a=poly_r.max(), b=poly_r.min())


def build_attach_marker(C, N, e1, e2, thetas, inner_r, outer_r, n_mid, front_dir):
    theta_front = np.arctan2(np.dot(front_dir, e2), np.dot(front_dir, e1))

    window = np.radians(ANGLE_WINDOW_DEG)
    diffs = np.angle(np.exp(1j * (thetas - theta_front)))
    mask = np.abs(diffs) <= window
    if not np.any(mask):
        mask = np.abs(diffs) == np.abs(diffs).min()

    local_inner = inner_r[mask].mean()
    local_outer = outer_r[mask].mean()
    local_n = n_mid[mask].mean()
    band_radial_width = max(local_outer - local_inner, 1e-9)

    # Inner surface (wrist-facing side of the band), at the same "front" angle.
    surf_r = local_inner
    P = C + surf_r * (np.cos(theta_front) * e1 + np.sin(theta_front) * e2) + local_n * N

    radial_out = np.cos(theta_front) * e1 + np.sin(theta_front) * e2
    radial_out /= np.linalg.norm(radial_out)
    # The inner wall faces back toward the ring center (into the hole/wrist),
    # so the marker's normal points inward -- the opposite of the outer-surface case.
    normal = -radial_out
    tangent = np.cross(normal, N)
    tangent /= np.linalg.norm(tangent)

    half_thin = ATTACH_NORMAL_FRAC * band_radial_width
    half_tangent = ATTACH_TANGENT_FRAC * band_radial_width
    half_axial = ATTACH_AXIAL_MARGIN * band_radial_width

    box = trimesh.creation.box(extents=(2, 2, 2))
    Rmat = np.column_stack([normal * half_thin, N * half_axial, tangent * half_tangent])
    T = np.eye(4)
    T[:3, :3] = Rmat
    T[:3, 3] = P
    box.apply_transform(T)
    return box, dict(center=P, normal=normal, N=N, tangent=tangent,
                      half_thin=half_thin, half_axial=half_axial, half_tangent=half_tangent)


HEAD_WINDOW_DEG = 30       # angular window for smoothing the axial-thickness profile
HEAD_CONFIDENCE_RATIO = 1.4  # peak/median thickness ratio needed to trust a detected head

# A hinge/clasp tab on a bangle rises along the hole axis just like a real
# head does (see below), so axial thickness alone can't always tell them
# apart -- e.g. a clasp mechanism with no separate named node measured
# almost identically to a confirmed real head on every thickness signal we
# tried. What DOES separate them, empirically, across every case checked
# (several confirmed heads vs. one confirmed unnamed clasp): a real head
# either doesn't bulge past the band's own outer radius at all (it rises
# axially, not outward -- ratio <= ~1.03) or bulges out dramatically (an
# obvious large gem/cluster -- ratio >= ~1.15). A clasp/hinge tab lands in
# the mild middle band -- it sticks out *a little* past the band edge, not
# enough to read as a deliberate statement piece. Reject (fall through to
# the next convention) when the peak sits in that ambiguous middle zone.
HEAD_RADIAL_BULGE_LOW = 1.03
HEAD_RADIAL_BULGE_HIGH = 1.15


def circular_moving_average(a, window_deg, n_bins=N_BINS):
    w = max(1, int(round(window_deg / 360 * n_bins)))
    kernel = np.ones(w) / w
    ext = np.concatenate([a[-w:], a, a[:w]])
    return np.convolve(ext, kernel, mode="same")[w:w + n_bins]


def find_head_direction(n_thickness, outer_r, e1, e2, window_deg=HEAD_WINDOW_DEG,
                         confidence_ratio=HEAD_CONFIDENCE_RATIO):
    """Find 'the head' of a ring/bracelet -- the gem/prong setting or other
    focal design element -- using how much the mesh rises along the hole
    axis N at each angle around the ring. This works even for a single
    monolithic mesh with no separate named parts (unlike keyword matching),
    and is far more robust than raw vertex density: a small densely
    tessellated accent stone or the main band's own uneven tessellation can
    swamp a density-based signal, but a true head is physically bulkier
    along the hole axis than the plain band, which vertex count doesn't
    reliably track.

    A high thickness peak alone isn't sufficient, though -- see
    HEAD_RADIAL_BULGE_LOW/HIGH -- so the peak's radial bulge is also
    checked to filter out hinge/clasp hardware that happens to be axially
    thick too.

    Returns (direction, confidence) -- direction is None if no angular
    region stands out enough above the rest of the ring to trust as a head
    (e.g. a plain bead/chain bracelet with no focal point, or a peak that
    looks more like hardware than a head), in which case the caller should
    fall back to a different convention.
    """
    thetas = np.linspace(-np.pi, np.pi, len(n_thickness), endpoint=False)
    smoothed = circular_moving_average(n_thickness, window_deg, len(n_thickness))
    peak_bin = np.argmax(smoothed)
    median = np.median(smoothed)
    ratio = smoothed[peak_bin] / median if median > 0 else 0.0
    if ratio < confidence_ratio:
        return None, ratio

    outer_smooth = circular_moving_average(outer_r, window_deg, len(outer_r))
    median_outer = np.median(outer_r)
    bulge_ratio = outer_smooth[peak_bin] / median_outer if median_outer > 0 else 1.0
    if HEAD_RADIAL_BULGE_LOW < bulge_ratio < HEAD_RADIAL_BULGE_HIGH:
        return None, ratio

    direction = np.cos(thetas[peak_bin]) * e1 + np.sin(thetas[peak_bin]) * e2
    return direction / np.linalg.norm(direction), ratio


ELLIPSE_ECCENTRICITY_MIN = 1.06  # major/minor eigenvalue ratio needed to trust the
                                  # ring has a real "long side" at all -- below this
                                  # it's close enough to circular that the fitted axis
                                  # is just picking a direction out of numerical noise
                                  # (a genuine circle has ratio 1.0; a small mesh-noise
                                  # wobble can flip which direction "wins"), so the
                                  # caller should fall back to the plain +Z convention
                                  # instead of trusting it.


def ellipse_minor_axis_direction(inner_r, outer_r, thetas, e1, e2, N):
    """Fallback for a plain ring/bracelet with no detectable head (a uniform
    bead or chain loop): place front at the center of the SHORTER side of
    the ring's own elliptical shape (e.g. for a bracelet's elongated oval,
    that's the short end, not the long side it's worn along), rather than an
    arbitrary global convention. Found via 2D PCA of the boundary midline;
    sign disambiguated by whichever end sits closer to global +Z, since a
    symmetric ellipse gives no other cue for which of its two short ends is
    'front'. Returns None (caller should fall back further) if the ring
    isn't elongated enough for a 'long side' to be a meaningful concept --
    see ELLIPSE_ECCENTRICITY_MIN."""
    mid_r = (inner_r + outer_r) / 2
    boundary_2d = np.stack([mid_r * np.cos(thetas), mid_r * np.sin(thetas)], axis=1)
    boundary_2d = boundary_2d - boundary_2d.mean(axis=0)
    cov = (boundary_2d.T @ boundary_2d) / len(boundary_2d)
    eigval, eigvec = np.linalg.eigh(cov)  # ascending -> minor axis is first column
    if eigval[0] <= 0 or eigval[-1] / eigval[0] < ELLIPSE_ECCENTRICITY_MIN:
        return None
    minor_2d = eigvec[:, 0]
    direction = minor_2d[0] * e1 + minor_2d[1] * e2
    direction /= np.linalg.norm(direction)

    z_axis = np.array([0., 0., 1.])
    z_inplane = z_axis - np.dot(z_axis, N) * N
    if np.linalg.norm(z_inplane) > 1e-6 and np.dot(direction, z_inplane) < 0:
        direction = -direction
    return direction


# Standard output pose -- the same convention as the bracelets: lying flat
# with the hole axis along +Y, the front (head) toward +Z, where the attach
# plane sits on the inner wall facing inward (-Z).
STANDARD_UP = np.array([0.0, 1.0, 0.0])
STANDARD_FRONT = np.array([0.0, 0.0, 1.0])
ORIENT_SNAP_DEG = 8.0    # a rotation this close to an exact quarter-turn one is snapped to it


def standard_rotation(N, front_dir):
    """Rotation (3x3) taking this ring into the standard pose: front_dir ->
    STANDARD_FRONT, its hole axis -> STANDARD_UP.

    A ring has nothing that hangs, so there's no physical cue for which face
    is "up": take whichever of +N / -N needs the smaller turn from the
    current pose, so a ring already posed correctly is left as it is."""
    def rotation(up):
        front = front_dir - np.dot(front_dir, up) * up
        front /= np.linalg.norm(front)
        src = np.column_stack([np.cross(up, front), up, front])
        dst = np.column_stack([np.cross(STANDARD_UP, STANDARD_FRONT), STANDARD_UP, STANDARD_FRONT])
        return dst @ src.T

    return snap_rotation(max((rotation(u) for u in (N, -N)), key=lambda R: np.trace(R)))


def snap_rotation(R, tol_deg=ORIENT_SNAP_DEG):
    """Snap R to the nearest of the 24 axis-aligned rotations (every entry
    0 or +-1) when it is within tol_deg of it: the front is estimated from
    angle bins, so a ring that is already square to the axes can come out a
    few degrees off -- not worth turning the whole asset for. Same tolerance
    as the hole-axis snap in hole_axis."""
    best, best_angle = R, np.inf
    for perm in ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0)):
        for signs in np.ndindex(2, 2, 2):
            Q = np.zeros((3, 3))
            for row, col in enumerate(perm):
                Q[row, col] = 1.0 if signs[row] else -1.0
            if np.linalg.det(Q) < 0:
                continue
            angle = np.degrees(np.arccos(np.clip((np.trace(Q.T @ R) - 1) / 2, -1.0, 1.0)))
            if angle < best_angle:
                best, best_angle = Q, angle
    return best if best_angle <= tol_deg else R


def generate_markers(scene) -> tuple[trimesh.Trimesh, trimesh.Trimesh, dict]:
    # Return type is annotated explicitly (plain `dict`, not inferred):
    # the info dict below mixes ndarrays, floats, strings, and two nested
    # dicts (occlusion/attach) as values. Type checkers infer dict(key=val,
    # ...) call syntax as dict[str, V] for some narrow common V across all
    # values -- here that collapses to "NDArray", which then makes every
    # info["occlusion"]["center"]-style access in process_file look like
    # indexing an array with a string and impossible.
    # AI-generated input is a single fused mesh with no separately-named
    # parts, so there's nothing to exclude by node name here -- a decorative
    # bulge that would otherwise be excluded as a named clasp/charm node is
    # instead handled purely geometrically, by find_shank_points below.
    ring_points = world_vertices(scene, exclude_names=MARKER_NAMES)

    # Exclude a geometric bulge (a large gem/statement front) so a plain PCA
    # over the whole ring doesn't get dragged off-axis by it. Axis-fitting
    # uses an area-weighted resample so a densely tessellated bulge doesn't
    # out-vote the shank purely on vertex count; the returned shank subset is
    # still drawn from the original full-detail ring_points.
    axis_points = area_weighted_sample(scene, exclude_names=MARKER_NAMES)
    if len(axis_points) < 100:
        axis_points = ring_points
    # shank_points exists ONLY to find a clean axis, uncontaminated by a
    # decorative bulge. Everything downstream -- center, boundary profile,
    # marker placement -- must use the FULL ring_points instead: the bulge
    # is still real geometry the occlusion/attach markers have to respect,
    # and computing their shape from the trimmed subset would silently
    # interpolate a guess across the bulge's angular gap instead of reading
    # its true (possibly tighter) inner surface there -- exactly the kind of
    # gap that let the occlusion prism poke through the ring at some angles.
    N, shank_points = find_shank_points(ring_points, axis_points=axis_points)
    e1, e2 = inplane_basis(N)

    C = refine_center(ring_points, ring_points.mean(axis=0), N, e1, e2)

    # Confidence must be measured against the FULL cloud, not the shank
    # subset: iteratively trimming toward "whatever's flat" can carve an
    # artificially clean-looking flat cluster out of a fundamentally
    # non-ring object (an earring, a pendant), which would otherwise report
    # a misleadingly high confidence for a meaningless axis. Measuring how
    # much of the *original* cloud's spread is perpendicular to N (in-plane)
    # vs along N (axial) catches that: a real ring stays thin along N even
    # including its decorative bulge, but a non-ring object doesn't.
    rel_full = ring_points - C
    axial_var = np.var(rel_full @ N)
    inplane_var = np.var(rel_full @ e1) + np.var(rel_full @ e2)
    ring_confidence = 1.0 - axial_var / (axial_var + inplane_var) if (axial_var + inplane_var) > 0 else 0.0

    thetas = np.linspace(-np.pi, np.pi, N_BINS, endpoint=False)
    inner_r, outer_r, n_mid, n_thickness = angular_profile(ring_points, C, N, e1, e2)

    # Front-direction priority:
    # 1. A detected head (gem/prong setting or other focal point) -- front
    #    faces TOWARD it, since that's the visually prominent side. Works
    #    on a single fused mesh with no named parts, which is the only kind
    #    of input this script sees (AI-generated single-mesh assets).
    # 2. A plain ring/bracelet with no detectable head: center of the shorter
    #    side of its own elliptical shape, tie-broken toward global +Z.
    # 3. Ultimate fallback: global +Z.
    # Found ahead of the occlusion marker (not just the attach marker) so the
    # occlusion box can be sized to the head's own local thickness instead of
    # the whole object's raw extent.
    front_dir = None
    used_feature = None
    head_dir, head_ratio = find_head_direction(n_thickness, outer_r, e1, e2)

    head_thickness = None
    if head_dir is not None:
        front_dir = head_dir
        used_feature = "head (thickness peak)"
        head_theta = np.arctan2(np.dot(head_dir, e2), np.dot(head_dir, e1))
        window = np.radians(HEAD_WINDOW_DEG)
        diffs = np.angle(np.exp(1j * (thetas - head_theta)))
        head_mask = np.abs(diffs) <= window
        if np.any(head_mask):
            head_thickness = float(n_thickness[head_mask].max())

    occ_mesh, occ_info = build_occlusion_marker(ring_points, C, N, e1, e2, inner_r, n_mid,
                                                head_thickness=head_thickness)

    # Second, more reliable check: flatness alone can't tell a real ring from
    # a flat earring/pendant (both can be thin) -- what actually distinguishes
    # a ring is that it has a hole (empty space at the center). A flat
    # non-ring object still gets *some* ellipse fit out of build_occlusion_marker,
    # but that "hole" ends up tiny relative to the object's overall size,
    # since it's really just fitting to whatever small flat cluster the
    # bulge-trimming happened to converge on, not a real structural hole.
    overall_extent = np.linalg.norm(ring_points.max(axis=0) - ring_points.min(axis=0))
    hole_size_ratio = min(occ_info["a"], occ_info["b"]) / overall_extent if overall_extent > 0 else 0.0

    if front_dir is None:
        front_dir = ellipse_minor_axis_direction(inner_r, outer_r, thetas, e1, e2, N)
        if front_dir is not None:
            used_feature = "ellipse minor axis"

    if front_dir is None:
        used_feature = "+Z fallback"
        z_axis = np.array([0., 0., 1.])
        front_dir = z_axis - np.dot(z_axis, N) * N
        if np.linalg.norm(front_dir) < 1e-6:
            x_axis = np.array([1., 0., 0.])
            front_dir = x_axis - np.dot(x_axis, N) * N
        front_dir /= np.linalg.norm(front_dir)

    attach_mesh, attach_info = build_attach_marker(C, N, e1, e2, thetas, inner_r, outer_r, n_mid, front_dir)

    return occ_mesh, attach_mesh, dict(
        N=N, e1=e1, e2=e2, centroid=C,
        occlusion=occ_info, attach=attach_info,
        front_feature=used_feature, ring_confidence=ring_confidence,
        hole_size_ratio=hole_size_ratio, head_ratio=head_ratio,
        orient=standard_rotation(N, front_dir),
    )


RING_CONFIDENCE_WARN = 0.5   # below this, the shape isn't clearly flat/thin anywhere
HOLE_SIZE_RATIO_WARN = 0.08  # below this, whatever "hole" was fit is too small to be
                              # a real structural hole -- likely a flat earring/pendant,
                              # not a ring/bracelet (flatness alone can't tell them apart)


def is_unreliable(info):
    return info["ring_confidence"] < RING_CONFIDENCE_WARN or info["hole_size_ratio"] < HOLE_SIZE_RATIO_WARN


def surface_center_of_mass(mesh):
    """Area-weighted centroid of the mesh's own triangles -- its center of
    mass as a (zero-thickness, uniform-density) surface, as opposed to the
    plain vertex average, which a non-uniformly tessellated primitive (more
    verts on the caps than the sides, say) would skew."""
    return np.average(mesh.triangles_center, weights=mesh.area_faces, axis=0)


def recenter_origin(mesh):
    """Return (local_mesh, translation) with the mesh's own origin moved to
    its surface center of mass: vertices become local (relative to that
    point), and translation places it back at the original world position.
    Without this the marker's object-space origin sits wherever the
    generator's math happened to put world-space (0, 0, 0) -- typically far
    outside the object itself -- which is awkward to work with downstream in
    Blender or any other DCC tool."""
    center = surface_center_of_mass(mesh)
    local = mesh.copy()
    local.apply_translation(-center)
    return local, center


def restructure_under_parent(scene, parent_name):
    """Rebuild the scene so every node sits under a single top-level object
    named parent_name, matching the reference hierarchy convention (e.g.
    ks_196088062068.glb's "bracelet" node): one shared parent directly under
    world, everything else -- including the markers -- nested inside it.

    If the input already has exactly one top-level node (the common case for
    a single fused AI-generated mesh), that node is renamed onto parent_name
    directly, preserving its own geometry, exactly like the reference file
    where "bracelet" itself carries the main body mesh. If there are several
    independent top-level parts, they're all reparented under a new empty
    parent_name node instead, since renaming one of several onto that role
    would be arbitrary.
    """
    # Pre-existing markers (e.g. hand-authored ones in a reference file run
    # through for comparison) are dropped here, so the freshly generated
    # markers don't end up alongside same-named stale copies.
    top_level = [n for n in scene.graph.nodes
                if scene.graph.transforms.parents.get(n) == "world"
                and n not in MARKER_NAMES]
    if not top_level:
        raise ValueError("scene has no top-level nodes under world")

    wrapping = len(top_level) > 1
    rename = {} if wrapping else {n: parent_name for n in top_level}

    new_scene = trimesh.Scene()
    if wrapping:
        new_scene.graph.update(frame_to=parent_name, frame_from="world", matrix=np.eye(4))

    # BFS from world so every parent is added to new_scene before its
    # children reference it.
    order = []
    frontier = list(top_level)
    seen = set(frontier)
    while frontier:
        node = frontier.pop(0)
        order.append(node)
        for child in scene.graph.transforms.children.get(node, []):
            if child not in seen and child not in MARKER_NAMES:
                seen.add(child)
                frontier.append(child)

    for node in order:
        parent = scene.graph.transforms.parents.get(node)
        if parent == "world":
            # a top-level node: stays under world in the renaming case (it
            # simply BECOMES parent_name), or moves under the new wrapper
            # node in the wrapping case
            target_parent = parent_name if wrapping else "world"
        else:
            target_parent = rename.get(parent, parent)
        target_name = rename.get(node, node)
        local, geom_name = scene.graph.get(node, parent)
        if geom_name is not None:
            new_scene.add_geometry(scene.geometry[geom_name], node_name=target_name,
                                   geom_name=geom_name, parent_node_name=target_parent,
                                   transform=local)
        else:
            new_scene.graph.update(frame_to=target_name, frame_from=target_parent, matrix=local)

    return new_scene


def normalize_vertex_colors(scene):
    """Make per-vertex colour attributes exportable by trimesh's GLB writer.

    Blender can emit COLOR_0 as float RGB in [0, 1]. trimesh loads that into
    visual.vertex_attributes["color"] as an (n, 3) float array, but its
    exporter assumes (n, 4) and casts straight to uint8 -- so it either
    crashes on the reshape or, for RGBA floats, silently writes every channel
    as 0 or 1 (near-black). Convert such attributes to uint8 RGBA in 0-255,
    which round-trips correctly."""
    for geom in scene.geometry.values():
        attrs = getattr(geom.visual, "vertex_attributes", None)
        if not attrs or "color" not in attrs:
            continue
        c = np.asarray(attrs["color"])
        if c.ndim != 2 or c.shape[1] not in (3, 4):
            continue
        if np.issubdtype(c.dtype, np.floating):
            c = np.clip(np.round(c * 255.0), 0, 255)
        if c.shape[1] == 3:
            c = np.hstack([c, np.full((len(c), 1), 255)])
        attrs["color"] = c.astype(np.uint8)


def process_file(in_path, out_path, parent_name):
    scene = trimesh.load(in_path, process=False)
    occ_mesh, attach_mesh, info = generate_markers(scene)

    print("hole axis N:", info["N"], " ring_confidence:", round(info["ring_confidence"], 3),
          " hole_size_ratio:", round(info["hole_size_ratio"], 3))
    if is_unreliable(info):
        print("  WARNING: doesn't look ring/bracelet-shaped (either no clear thin axis, or "
              "no real hole relative to the object's size) -- e.g. an earring or pendant; "
              "results are unreliable.")
    print("front feature used:", info["front_feature"])
    print("occlusion center:", info["occlusion"]["center"],
          "a,b:", info["occlusion"]["a"], info["occlusion"]["b"],
          "half_height:", info["occlusion"]["half_height"])
    print("attach center:", info["attach"]["center"],
          "half extents (thin,axial,tangent):",
          info["attach"]["half_thin"], info["attach"]["half_axial"], info["attach"]["half_tangent"])

    new_scene = restructure_under_parent(scene, parent_name)

    # Both marker meshes are built with vertices already in WORLD orientation
    # and scale (occ_local recentered but not reoriented; attach_mesh fully
    # baked). parent_name may itself carry a non-identity world transform
    # (rotation and/or scale) -- e.g. an AI-generated mesh's single top node
    # commonly carries a 90-degree glTF-axis-convention rotation -- so each
    # marker's LOCAL transform relative to parent_name has to be worked out
    # as inverse(parent_world) @ marker_world, not just the raw world
    # translation, or the marker would land in the wrong place (or the wrong
    # orientation entirely) once parent_name's own transform is applied on
    # top of it.
    parent_world, _ = new_scene.graph.get(parent_name, "world")
    inv_parent = np.linalg.inv(parent_world)

    occ_local, occ_center = recenter_origin(occ_mesh)
    occ_world_transform = np.eye(4)
    occ_world_transform[:3, 3] = occ_center
    new_scene.add_geometry(occ_local, node_name="M__OcclusionMarker",
                           geom_name="M__OcclusionMarker_geom",
                           parent_node_name=parent_name,
                           transform=inv_parent @ occ_world_transform)
    # Same for the plane marker: pivot at its own surface centre of mass,
    # not at the parent's origin.
    attach_local, attach_center = recenter_origin(attach_mesh)
    attach_world_transform = np.eye(4)
    attach_world_transform[:3, 3] = attach_center
    new_scene.add_geometry(attach_local, node_name="M__AttachPlaneMarker",
                           geom_name="M__AttachPlaneMarker_geom",
                           parent_node_name=parent_name,
                           transform=inv_parent @ attach_world_transform)

    # Turn the whole ring -- asset and markers together, since the markers are
    # children of parent_name -- into the standard pose, about the ring's own
    # centre so it rotates in place. Only parent_name's transform changes.
    R = info["orient"]
    turn = np.degrees(np.arccos(np.clip((np.trace(R) - 1) / 2, -1.0, 1.0)))
    print("reoriented to standard pose (hole axis +Y, front +Z): rotated %.1f deg" % turn)
    if not np.allclose(R, np.eye(3), atol=1e-9):
        pivot = info["centroid"]
        W = np.eye(4)
        W[:3, :3] = R
        W[:3, 3] = pivot - R @ pivot
        parent_parent = new_scene.graph.transforms.parents[parent_name]
        local, _ = new_scene.graph.get(parent_name, parent_parent)
        new_scene.graph.update(frame_from=parent_parent, frame_to=parent_name,
                               matrix=W @ local)

    normalize_vertex_colors(new_scene)
    new_scene.export(out_path)
    print("wrote", out_path)
    return info


PARENT_NAME = "ring"   # this script only handles rings, so it's fixed


def main():
    if len(sys.argv) != 3:
        print("usage: generate_markers_rings.py INPUT.glb OUTPUT.glb", file=sys.stderr)
        print("       generate_markers_rings.py INPUT_DIR/ OUTPUT_DIR/  (batch: every .glb in INPUT_DIR)",
              file=sys.stderr)
        sys.exit(1)
    in_path, out_path = sys.argv[1], sys.argv[2]
    parent_name = PARENT_NAME

    if os.path.isdir(in_path):
        os.makedirs(out_path, exist_ok=True)
        glb_files = sorted(f for f in os.listdir(in_path) if f.lower().endswith(".glb"))
        if not glb_files:
            print(f"no .glb files found in {in_path}", file=sys.stderr)
            sys.exit(1)

        results, failures = [], []
        for fname in glb_files:
            stem = os.path.splitext(fname)[0]
            print(f"\n=== {fname} ===")
            try:
                info = process_file(os.path.join(in_path, fname),
                                     os.path.join(out_path, f"{stem}_markers.glb"),
                                     parent_name)
                results.append((fname, info))
            except Exception as e:
                print(f"  FAILED: {e!r}")
                failures.append((fname, e))

        print(f"\n{len(results)}/{len(glb_files)} succeeded.")
        unreliable = [f for f, i in results if is_unreliable(i)]
        if unreliable:
            print(f"likely not ring/bracelet-shaped (unreliable results): {', '.join(unreliable)}")
        if failures:
            print(f"failed: {', '.join(f for f, _ in failures)}")
    else:
        # batch mode creates its output folder above; do the same here
        out_dir = os.path.dirname(out_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        process_file(in_path, out_path, parent_name)


if __name__ == "__main__":
    main()
