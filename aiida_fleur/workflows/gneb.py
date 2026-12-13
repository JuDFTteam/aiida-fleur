###############################################################################
# Copyright (c), Forschungszentrum Jülich GmbH, IAS-1/PGI-1, Germany.         #
#                All rights reserved.                                         #
# This file is part of the AiiDA-FLEUR package.                               #
#                                                                             #
# The code is hosted on GitHub at https://github.com/JuDFTteam/aiida-fleur    #
# For further information on the license, see the LICENSE.txt file            #
# For further information please visit http://www.flapw.de or                 #
# http://aiida-fleur.readthedocs.io/en/develop/                               #
###############################################################################
"""
Geodesic nudged elastic band (GNEB) workchain for magnetic transitions with FLEUR.

The minimum-energy path between two magnetic states is computed directly from
constrained noncollinear DFT (Bessarab, Uzdin, Jonsson, Comput. Phys. Commun. 196,
335 (2015)).

* An image is a set of N unit vectors m_i on S^2, one per constrained atom group
  1..N of inp.xml.
* For every image an SCF with constrained moment directions is run
  (l_noco = T, l_mperp = T, l_constrained = T).
* The converged transverse constraining field written by FLEUR to out.xml
  (``constrainingField/BConstraint``, local spin frame) gives the energy gradient,

      F_i = -dE/dm_i = bcon_force_factor * |M_i| * B_con,perp,i ,

  with |M_i| the muffin-tin spin moment. ``DeltaBConstrain`` is only the last SCF
  update of the field and is not used.
* GNEB force: F_perp + k_s (L+ - L-) tau, with the Henkelman-Jonsson tangent and
  geodesic distances. Climbing image: F - 2 (F.tau) tau, no spring.
* Update: m_i <- Exp_{m_i}(eta F_i), a projected steepest-descent step on S^2.
* Endpoints are kept fixed and computed only once.

Units: energies and fields in Hartree, forces in Htr/rad.
"""
from __future__ import annotations

import os
import tempfile
import xml.etree.ElementTree as ET

import numpy as np

from aiida import orm
from aiida.common.exceptions import NotExistent
from aiida.engine import ToContext, WorkChain, while_
from aiida.plugins import DataFactory, WorkflowFactory

from aiida_fleur.data.fleurinpmodifier import FleurinpModifier

FleurinpData = DataFactory('fleur.fleurinp')
FleurScfWorkChain = WorkflowFactory('fleur.scf')

HTR_TO_MEV = 27211.386245988

# Calibrated by finite differences (2-atom bcc Fe, LDA): F = -dE/dtheta = k |M| B_con,x'
# with k = -0.593 (the constraining field opposes the force).
DEFAULT_BCON_FORCE_FACTOR = -0.593

# ============================== geometry on (S^2)^N ==============================


def unit_rows(v) -> np.ndarray:
    """Normalize every row of ``v``."""
    v = np.asarray(v, dtype=float)
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    n[n == 0] = 1.0
    return v / n


def _perp_unit(m, axis=None) -> np.ndarray:
    """A unit vector perpendicular to ``m``, preferably the projection of ``axis``."""
    m = m / np.linalg.norm(m)
    candidates = [] if axis is None else [np.asarray(axis, dtype=float)]
    candidates += [np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0])]
    for a in candidates:
        u = a - np.dot(a, m) * m
        if np.linalg.norm(u) > 1e-6:
            return u / np.linalg.norm(u)
    raise ValueError('could not build a perpendicular vector')


def geodesic_interpolation(m0, m1, n_internal: int, rotation_axis=None) -> list[np.ndarray]:
    """
    Great-circle interpolation of every moment between ``m0`` and ``m1``.

    Returns ``n_internal`` configurations (endpoints excluded). For antiparallel
    moments the great circle is not unique; the rotation then passes through the
    direction perpendicular to m0 given by ``rotation_axis`` (default global x).
    """
    m0, m1 = unit_rows(m0), unit_rows(m1)
    images = []
    for k in range(1, n_internal + 1):
        t = k / (n_internal + 1)
        conf = []
        for a, b in zip(m0, m1):
            c = float(np.clip(np.dot(a, b), -1.0, 1.0))
            theta = np.arccos(c)
            if theta < 1e-10:
                conf.append(a.copy())
                continue
            if np.pi - theta < 1e-6:
                u = _perp_unit(a, rotation_axis)
            else:
                u = (b - c * a) / np.linalg.norm(b - c * a)
            conf.append(np.cos(t * theta) * a + np.sin(t * theta) * u)
        images.append(unit_rows(np.vstack(conf)))
    return images


def to_alpha_beta(m) -> list[tuple[float, float]]:
    """Cartesian unit vectors -> FLEUR (alpha, beta): azimuthal and polar angle in rad."""
    m = unit_rows(m)
    alpha = np.arctan2(m[:, 1], m[:, 0])
    beta = np.arccos(np.clip(m[:, 2], -1.0, 1.0))
    return list(zip(alpha.tolist(), beta.tolist()))


def follow_direction(moments, follow):
    """
    Start direction of a free atom group that follows the constrained moments ``follow`` (1-based index or list).
    For several moments this is the normalised sum (bisector); if the moments nearly cancel, the first one is used.
    """
    moments = unit_rows(moments)
    idx = [int(follow)] if np.isscalar(follow) or isinstance(follow, str) else [int(i) for i in follow]
    total = np.sum([moments[i - 1] for i in idx], axis=0)
    if np.linalg.norm(total) < 0.2:
        return moments[idx[0] - 1]
    return total / np.linalg.norm(total)


def _zero_rows(f, rows):
    f = np.array(f, dtype=float)
    f[rows] = 0.0
    return f


def log_map(m, n) -> np.ndarray:
    """Per moment: tangent vector at m pointing to n along the geodesic, length = angle."""
    mu, nu = unit_rows(m), unit_rows(n)
    dot = np.clip(np.sum(mu * nu, axis=1), -1.0, 1.0)
    theta = np.arccos(dot)
    out = nu - dot[:, None] * mu
    nrm = np.linalg.norm(out, axis=1)
    big = nrm > 1e-14
    out[big] *= (theta[big] / nrm[big])[:, None]
    out[~big] = 0.0
    return out


def exp_map(m, v, max_angle: float | None = None) -> np.ndarray:
    """Exp_m(v) = cos|v| m + sin|v| v/|v| per moment (v projected on the tangent plane)."""
    m = unit_rows(m)
    v = project_tangent(v, m)
    th = np.linalg.norm(v, axis=1, keepdims=True)
    if max_angle is not None:
        v = v * np.where(th > max_angle, max_angle / np.maximum(th, 1e-300), 1.0)
        th = np.linalg.norm(v, axis=1, keepdims=True)
    out = m.copy()
    big = th[:, 0] > 1e-14
    out[big] = np.cos(th[big]) * m[big] + np.sin(th[big]) * v[big] / th[big]
    return unit_rows(out)


def project_tangent(v, m) -> np.ndarray:
    """Remove the component of every row of ``v`` along the corresponding unit moment."""
    mu = unit_rows(m)
    v = np.asarray(v, dtype=float)
    return v - np.sum(v * mu, axis=1, keepdims=True) * mu


def geodesic_distance(m_a, m_b) -> float:
    """Geodesic distance on (S^2)^N: sqrt(sum_i angle_i^2)."""
    return float(np.linalg.norm(log_map(m_a, m_b)))


def local_to_global(b_local, m) -> np.ndarray:
    """
    Transverse field components (x', y') in the FLEUR local spin frame of the
    moment m -> global Cartesian vectors. The local frame is U = R_z(alpha) R_y(beta):
    e_x' = (cos b cos a, cos b sin a, -sin b), e_y' = (-sin a, cos a, 0), e_z' = m.
    """
    mh = unit_rows(m)
    alpha = np.arctan2(mh[:, 1], mh[:, 0])
    beta = np.arccos(np.clip(mh[:, 2], -1.0, 1.0))
    e_x = np.stack([np.cos(beta) * np.cos(alpha), np.cos(beta) * np.sin(alpha), -np.sin(beta)], axis=1)
    e_y = np.stack([-np.sin(alpha), np.cos(alpha), np.zeros_like(alpha)], axis=1)
    b_local = np.asarray(b_local, dtype=float)
    return b_local[:, 0, None] * e_x + b_local[:, 1, None] * e_y


def path_tangent(m_prev, m_curr, m_next, e_prev, e_curr, e_next) -> np.ndarray:
    """Henkelman-Jonsson upwinding tangent on (S^2)^N, normalized over all moments."""
    t_plus = log_map(m_curr, m_next)
    t_minus = -log_map(m_curr, m_prev)
    if e_next > e_curr > e_prev:
        tau = t_plus
    elif e_next < e_curr < e_prev:
        tau = t_minus
    else:
        d_max = max(abs(e_next - e_curr), abs(e_prev - e_curr))
        d_min = min(abs(e_next - e_curr), abs(e_prev - e_curr))
        tau = t_plus * d_max + t_minus * d_min if e_next > e_prev else t_plus * d_min + t_minus * d_max
    tau = project_tangent(tau, m_curr)
    nrm = np.linalg.norm(tau)
    if nrm < 1e-14:
        tau = project_tangent(t_plus + t_minus, m_curr)
        nrm = np.linalg.norm(tau) + 1e-300
    return tau / nrm


def gneb_forces(moments, energies, forces, spring_k: float, ci_index: int | None = None):
    """
    GNEB forces of all images (endpoints get zero force).

    :param moments: list of (N,3) unit moments per image
    :param energies: energies per image
    :param forces: list of (N,3) forces -dE/dm per image (endpoints may be None)
    :param spring_k: spring constant
    :param ci_index: index of the climbing image or None
    :returns: (list of GNEB forces, list of tangents)
    """
    n_img = len(moments)
    f_gneb = [np.zeros_like(moments[0]) for _ in range(n_img)]
    taus = [None] * n_img
    for n in range(1, n_img - 1):
        tau = path_tangent(moments[n - 1], moments[n], moments[n + 1], energies[n - 1], energies[n],
                           energies[n + 1])
        taus[n] = tau
        f = project_tangent(forces[n], moments[n])
        f_par = float(np.sum(f * tau))
        if ci_index is not None and n == ci_index:
            f_gneb[n] = f - 2.0 * f_par * tau
        else:
            l_plus = geodesic_distance(moments[n], moments[n + 1])
            l_minus = geodesic_distance(moments[n], moments[n - 1])
            f_gneb[n] = f - f_par * tau + spring_k * (l_plus - l_minus) * tau
    return f_gneb, taus


def gneb_step(moments, f_gneb, eta: float, max_angle: float | None = None) -> list[np.ndarray]:
    """Rotate the moments of all interior images by Exp_m(eta F); endpoints are fixed."""
    new = [moments[0]]
    for n in range(1, len(moments) - 1):
        new.append(exp_map(moments[n], eta * f_gneb[n], max_angle=max_angle))
    new.append(moments[-1])
    return new


# ================================= FLEUR I/O ===================================


def parse_outxml_constrained(root, n_atoms: int) -> dict:
    """
    Read from the last SCF iteration of out.xml for atom types 1..n_atoms: total energy
    (Htr), global spin moments (N,3) and the constraining field BConstraint (N,2) in the
    local frame (Htr).
    """
    iterations = root.findall('.//scfLoop/iteration') or root.findall('.//iteration')
    if not iterations:
        raise ValueError('no SCF iteration found in out.xml')
    it = iterations[-1]
    te = it.find('.//totalEnergy')
    if te is None or 'value' not in te.attrib:
        raise ValueError('no totalEnergy in the last iteration')
    mm = it.find('.//magneticMomentsInMTSpheres')
    if mm is None:
        raise ValueError('no magneticMomentsInMTSpheres in the last iteration')
    glob = {int(e.get('atomType')): [float(x) for x in e.get('vec').split()] for e in mm.findall('globalMagMoment')}
    if not glob:
        raise ValueError('no globalMagMoment entries (are l_noco and l_mperp set?)')
    cf = it.find('.//constrainingField')
    if cf is None:
        raise ValueError('no constrainingField in the last iteration (is l_constrained set?)')
    bcon = {int(e.get('atomType')): [float(e.get('BConX')), float(e.get('BConY'))] for e in cf.findall('BConstraint')}
    types = list(range(1, n_atoms + 1))
    for t in types:
        if t not in glob or t not in bcon:
            raise ValueError(f'atom type {t} missing in the moments or the constraining field of out.xml')
    dist = root.findall('.//densityConvergence/chargeDensity')
    return {
        'energy': float(te.get('value')),
        'moments_global': np.array([glob[t] for t in types]),
        'bcon_local': np.array([bcon[t] for t in types]),
        'charge_distance': float(dist[-1].get('distance')) if dist else None,
        'n_iterations': len(iterations),
    }


def _load_outxml_root(calc_node):
    """Parse out.xml of a FleurCalculation (retrieved folder first, then remote folder)."""
    text = None
    try:
        with calc_node.outputs.retrieved.open('out.xml', 'r') as handle:
            text = handle.read()
    except (NotExistent, AttributeError, OSError, FileNotFoundError):
        text = None
    if text is None:
        try:
            remote = calc_node.outputs.remote_folder
            with tempfile.TemporaryDirectory() as tmpdir:
                local = os.path.join(tmpdir, 'out.xml')
                with remote.computer.get_transport() as transport:
                    transport.get(os.path.join(remote.get_remote_path(), 'out.xml'), local)
                with open(local, encoding='utf-8') as handle:
                    text = handle.read()
        except Exception:  # pylint: disable=broad-except
            return None
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


# ================================= WorkChain ===================================


class FleurGnebWorkChain(WorkChain):
    """
    Minimum-energy path between two magnetic states with the geodesic nudged elastic band
    method, using constrained noncollinear FLEUR SCF calculations for every image.
    """

    _workflowversion = '0.3.0'

    _default_wf_para = {
        'total_images': 7,
        'max_steps': 20,
        'eta': 20.0,  # step length, rad per (Htr/rad)
        'spring_k': 1e-3,  # Htr/rad^2
        'f_tol': 1e-4,  # Htr/rad, on max |F_GNEB| of all moments
        'max_rotation_deg': None,  # optional limit of the rotation per step (no limit by default)
        'ci_enabled': True,
        'ci_start_step': 2,
        'bcon_force_factor': DEFAULT_BCON_FORCE_FACTOR,
        'rotation_axis': None,  # path for antiparallel endpoint moments
        # start direction of free atom groups: {'atom group (1-based)': constrained moment (1-based) or a list of
        # them; for a list the free group starts along the normalised sum (bisector) of these moments}
        'follow_moments': {},
        # constrained moments (1-based) kept fixed along the whole path, e.g. to remove the nearly free global rotation
        # of all moments when spin-orbit coupling is weak; they must be equal in the initial and final state
        'frozen_moments': [],
        'itmax': 200,
        'fleur_runmax': 2,
        'density_converged': 1e-5,
        'constraint_tol_deg': 1.0,  # report if an output moment deviates more from its constraint
    }

    @classmethod
    def define(cls, spec):
        super().define(spec)
        spec.input('fleur', valid_type=orm.AbstractCode, help='FLEUR code.')
        spec.input('fleurinp', valid_type=FleurinpData, help='Base input (atom groups 1..N are constrained).')
        spec.input('initial_moments', valid_type=orm.ArrayData, help='Array "moms" (N,3): first endpoint.')
        spec.input('final_moments', valid_type=orm.ArrayData, help='Array "moms" (N,3): second endpoint.')
        spec.input('initial_path',
                   valid_type=orm.ArrayData,
                   required=False,
                   help='Optional array "path" (n_images,N,3) of the starting path, endpoints included. '
                   'Replaces the geodesic interpolation.')
        spec.input('wf_parameters', valid_type=orm.Dict, required=False)
        spec.input('options', valid_type=orm.Dict, required=False, help='Scheduler options of the SCF runs.')
        spec.input('settings', valid_type=orm.Dict, required=False, help='FleurCalculation settings.')

        spec.outline(
            cls.start,
            cls.create_images,
            while_(cls.not_converged)(
                cls.run_scf_images,
                cls.update_images,
            ),
            cls.return_results,
        )

        spec.output('output_gneb_wc_para', valid_type=orm.Dict, help='Summary and minimum-energy path.')
        spec.output('gneb_energies', valid_type=orm.ArrayData, help='Energies (Htr) per step and image.')
        spec.output('gneb_moments', valid_type=orm.ArrayData, help='Unit moments of the final path.')

        spec.exit_code(230, 'ERROR_INVALID_INPUT', message='Invalid input: {message}')
        spec.exit_code(360, 'ERROR_SCF_FAILED', message='An image SCF failed or produced no usable out.xml.')
        spec.exit_code(361, 'ERROR_NOT_CONVERGED', message='GNEB did not converge within max_steps.')

    # ------------------------------------------------------------------ setup

    def start(self):
        self.report(f'FleurGnebWorkChain v{self._workflowversion}: start')
        wf = dict(self._default_wf_para)
        if 'wf_parameters' in self.inputs:
            unknown = set(self.inputs.wf_parameters.get_dict()) - set(wf)
            if unknown:
                return self.exit_codes.ERROR_INVALID_INPUT.format(message=f'unknown wf_parameters {sorted(unknown)}')
            wf.update(self.inputs.wf_parameters.get_dict())
        self.ctx.wf = wf
        self.ctx.step = 0
        self.ctx.converged = False
        self.ctx.energies_per_step = []
        self.ctx.max_force_per_step = []
        self.ctx.endpoint_data = {}
        self.ctx.last = None

    def create_images(self):
        m0 = unit_rows(self.inputs.initial_moments.get_array('moms'))
        m1 = unit_rows(self.inputs.final_moments.get_array('moms'))
        if m0.shape != m1.shape or m0.shape[1] != 3:
            return self.exit_codes.ERROR_INVALID_INPUT.format(message='initial/final moments must both be (N,3)')
        n_groups = len(self.inputs.fleurinp.inp_dict.get('atomGroups', []))
        if m0.shape[0] > n_groups:
            return self.exit_codes.ERROR_INVALID_INPUT.format(
                message=f'{m0.shape[0]} moments given but inp.xml has {n_groups} atom groups')
        self.ctx.n_atoms = int(m0.shape[0])
        for k in self.ctx.wf.get('frozen_moments') or []:
            if not 1 <= int(k) <= m0.shape[0] or np.linalg.norm(m0[int(k) - 1] - m1[int(k) - 1]) > 1e-8:
                return self.exit_codes.ERROR_INVALID_INPUT.format(
                    message=f'frozen moment {k} must exist and be equal in the initial and final state')

        if 'initial_path' in self.inputs:
            path = unit_rows(self.inputs.initial_path.get_array('path'))
            if path.ndim != 3 or path.shape[1:] != m0.shape or path.shape[0] < 3:
                return self.exit_codes.ERROR_INVALID_INPUT.format(message='initial_path must be (n_images>=3,N,3)')
            moments = [m0] + [p for p in path[1:-1]] + [m1]
        else:
            n_img = int(self.ctx.wf['total_images'])
            if n_img < 3:
                return self.exit_codes.ERROR_INVALID_INPUT.format(message='total_images must be >= 3')
            moments = [m0] + geodesic_interpolation(m0, m1, n_img - 2, self.ctx.wf['rotation_axis']) + [m1]
        self.ctx.moments = moments
        self.ctx.num_images = len(moments)
        length = sum(geodesic_distance(moments[i], moments[i + 1]) for i in range(len(moments) - 1))
        self.report(f'{self.ctx.num_images} images, {self.ctx.n_atoms} constrained atom groups, '
                    f'initial path length {length:.4f} rad')

    # -------------------------------------------------------------------- SCF

    def _image_fleurinp(self, idx: int):
        """FleurinpData of image ``idx``: constrained directions of atom groups 1..N."""
        wf = self.ctx.wf
        angles = to_alpha_beta(self.ctx.moments[idx])
        fm = FleurinpModifier(self.inputs.fleurinp)
        fm.set_inpchanges({'l_noco': True, 'ctail': False})
        fm.set_attrib_value('l_mperp', True, contains='mtNocoParams')
        fm.set_attrib_value('l_constrained', True, contains='mtNocoParams')
        for group, (alpha, beta) in enumerate(angles, start=1):
            fm.set_atomgroup({'nocoParams': {'alpha': alpha, 'beta': beta, 'l_constrained': True}}, position=group)
        for group, moment in (wf.get('follow_moments') or {}).items():
            alpha, beta = to_alpha_beta(follow_direction(self.ctx.moments[idx], moment)[None, :])[0]
            fm.set_atomgroup({'nocoParams': {'alpha': alpha, 'beta': beta}}, position=int(group))
        return fm.freeze()

    def _images_to_run(self):
        if self.ctx.step == 0:
            return list(range(self.ctx.num_images))
        return list(range(1, self.ctx.num_images - 1))

    def run_scf_images(self):
        images = self._images_to_run()
        self.report(f'GNEB step {self.ctx.step}: SCF of images {images}')
        futures = {}
        for idx in images:
            builder = FleurScfWorkChain.get_builder()
            builder.fleur = self.inputs.fleur
            builder.fleurinp = self._image_fleurinp(idx)
            builder.wf_parameters = orm.Dict({
                'fleur_runmax': int(self.ctx.wf['fleur_runmax']),
                'density_converged': float(self.ctx.wf['density_converged']),
                'itmax_per_run': int(self.ctx.wf['itmax']),
                'mode': 'density',
            })
            if 'options' in self.inputs:
                builder.options = self.inputs.options
            if 'settings' in self.inputs:
                builder.settings = self.inputs.settings
            builder.metadata.label = f'gneb_step{self.ctx.step}_image{idx}'
            futures[f'scf_{self.ctx.step}_{idx}'] = self.submit(builder)
        return ToContext(**futures)

    @staticmethod
    def _last_fleur_calc(scf_wc):
        calcs = [
            n for n in scf_wc.called_descendants
            if isinstance(n, orm.CalcJobNode) and (n.process_type or '').endswith('fleur.fleur')
        ]
        finished = [c for c in calcs if c.is_finished_ok]
        calcs = finished or calcs
        return sorted(calcs, key=lambda n: n.ctime)[-1] if calcs else None

    def _collect(self):
        """Energies, moment magnitudes and forces -dE/dm of all images."""
        wf = self.ctx.wf
        n_img, n_atoms = self.ctx.num_images, self.ctx.n_atoms
        factor = float(wf['bcon_force_factor'])
        tol = np.deg2rad(float(wf['constraint_tol_deg']))
        energies, mags, forces, info = [], [], [], []
        for i in range(n_img):
            if self.ctx.step > 0 and i in (0, n_img - 1):
                data = self.ctx.endpoint_data[i]
            else:
                scf = self.ctx[f'scf_{self.ctx.step}_{i}']
                if not scf.is_finished_ok:
                    self.report(f'SCF of image {i} (pk {scf.pk}) failed with exit status {scf.exit_status}')
                    return None
                calc = self._last_fleur_calc(scf)
                root = _load_outxml_root(calc) if calc is not None else None
                if root is None:
                    self.report(f'no out.xml for image {i} (SCF pk {scf.pk})')
                    return None
                try:
                    data = parse_outxml_constrained(root, n_atoms)
                except ValueError as exc:
                    self.report(f'image {i}: cannot read out.xml of calculation {calc.pk}: {exc}')
                    return None
                data['calc_pk'] = calc.pk
                if self.ctx.step == 0 and i in (0, n_img - 1):
                    self.ctx.endpoint_data[i] = data
            target = self.ctx.moments[i]
            mvec = data['moments_global']
            mag = np.linalg.norm(mvec, axis=1)
            dev = np.arccos(np.clip(np.sum(unit_rows(mvec) * target, axis=1), -1.0, 1.0))
            if np.max(dev) > tol:
                self.report(f'WARNING image {i}: output moment deviates by {np.rad2deg(dev.max()):.2f} deg '
                            'from its constrained direction')
            b_glob = local_to_global(data['bcon_local'], target)
            energies.append(data['energy'])
            mags.append(mag)
            forces.append(project_tangent(factor * mag[:, None] * b_glob, target))
            info.append({
                'calc_pk': data['calc_pk'],
                'max_deviation_deg': float(np.rad2deg(dev.max())),
                'charge_distance': data['charge_distance'],
                'scf_iterations': data['n_iterations'],
            })
        return np.array(energies), mags, forces, info

    # ----------------------------------------------------------------- update

    def update_images(self):
        data = self._collect()
        if data is None:
            return self.exit_codes.ERROR_SCF_FAILED
        energies, mags, forces, info = data
        wf = self.ctx.wf
        moments = self.ctx.moments
        n_img = self.ctx.num_images
        self.ctx.energies_per_step.append(energies.tolist())

        ci_index = None
        if wf['ci_enabled'] and self.ctx.step >= int(wf['ci_start_step']):
            ci_index = 1 + int(np.argmax(energies[1:-1]))
        frozen = [int(k) - 1 for k in wf.get('frozen_moments') or []]
        forces = [f if f is None else _zero_rows(f, frozen) for f in forces]
        f_gneb, taus = gneb_forces(moments, energies, forces, float(wf['spring_k']), ci_index)
        f_gneb = [_zero_rows(f, frozen) for f in f_gneb]
        max_f = max(float(np.max(np.linalg.norm(f_gneb[n], axis=1))) for n in range(1, n_img - 1))
        self.ctx.max_force_per_step.append(max_f)
        f_par = [None] + [float(np.sum(forces[n] * taus[n])) for n in range(1, n_img - 1)] + [None]
        self.ctx.last = {
            'energies': energies,
            'moments': [m.copy() for m in moments],
            'mags': mags,
            'info': info,
            'ci_index': ci_index,
            'f_par': f_par,
        }
        rel = (energies - energies[0]) * HTR_TO_MEV
        self.report(f'step {self.ctx.step}: E - E_1 (meV) = {np.round(rel, 3).tolist()}')
        self.report(f'step {self.ctx.step}: max |F_GNEB| = {max_f:.4e} Htr/rad (f_tol {wf["f_tol"]}), CI = {ci_index}')

        ci_ready = not wf['ci_enabled'] or ci_index is not None
        if max_f < float(wf['f_tol']) and ci_ready:
            self.report('GNEB converged')
            self.ctx.converged = True
            return
        max_rot = wf.get('max_rotation_deg')
        max_rot = None if max_rot is None else np.deg2rad(float(max_rot))
        self.ctx.moments = gneb_step(moments, f_gneb, float(wf['eta']), max_rot)
        self.ctx.step += 1

    def not_converged(self):
        return not self.ctx.converged and self.ctx.step < int(self.ctx.wf['max_steps'])

    # ---------------------------------------------------------------- results

    def return_results(self):
        last = self.ctx.last
        energies = np.array(last['energies'])
        rc = [0.0]
        for i in range(len(last['moments']) - 1):
            rc.append(rc[-1] + geodesic_distance(last['moments'][i], last['moments'][i + 1]))
        i_max = int(np.argmax(energies))
        out = {
            'workflow_name': self.__class__.__name__,
            'workflow_version': self._workflowversion,
            'converged': bool(self.ctx.converged),
            'num_images': int(self.ctx.num_images),
            'num_steps': len(self.ctx.energies_per_step),
            'wf_parameters': dict(self.ctx.wf),
            'mep_energies': energies.tolist(),
            'mep_energies_rel_meV': ((energies - energies[0]) * HTR_TO_MEV).tolist(),
            'reaction_coordinate_rad': rc,
            'saddle_index': i_max,
            'barrier_forward_meV': float((energies[i_max] - energies[0]) * HTR_TO_MEV),
            'barrier_backward_meV': float((energies[i_max] - energies[-1]) * HTR_TO_MEV),
            'climbing_image': last['ci_index'],
            'force_parallel': last['f_par'],
            'max_force_per_step': self.ctx.max_force_per_step,
            'spin_moments': [m.tolist() for m in last['mags']],
            'image_info': last['info'],
            'units': 'energies Htr, forces Htr/rad, barriers meV',
        }
        e_node = orm.ArrayData()
        e_node.set_array('energies', np.array(self.ctx.energies_per_step))
        m_node = orm.ArrayData()
        m_node.set_array('moments', np.stack(last['moments'], axis=0))
        for node in (e_node, m_node):
            node.store()
        para = orm.Dict(out).store()
        self.out('output_gneb_wc_para', para)
        self.out('gneb_energies', e_node)
        self.out('gneb_moments', m_node)
        self.report(f"GNEB finished: converged = {out['converged']}, barrier {out['barrier_forward_meV']:.3f} meV "
                    f'at image {i_max}')
        if not self.ctx.converged:
            return self.exit_codes.ERROR_NOT_CONVERGED
