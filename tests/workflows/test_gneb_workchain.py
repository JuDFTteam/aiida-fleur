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
'''
Tests for the FleurGnebWorkChain.

* Unit tests of the GNEB geometry and forces on (S^2)^N, including a full GNEB run on a
  model energy with a known barrier (no FLEUR needed).
* ``test_fleur_gneb_ferh_fm_afm``: transition between the two magnetic states of B2 FeRh,
  ferromagnetic (FM) and G-type antiferromagnetic (AFM), computed with FLEUR (LDA, spin-orbit
  coupling). The second Fe moment is rotated from parallel to antiparallel through 15 images while
  the induced Rh moments are free. The two states have different energies, so the path has a
  saddle point close to the shallow FM minimum. This test needs a FLEUR executable and is skipped
  unless ``GNEB_FLEUR_EXECUTABLE`` is set, see the docstring of the test.
'''
import json
import os

import numpy as np
import pytest

import aiida_fleur
from aiida_fleur.workflows import gneb as g

aiida_path = os.path.dirname(aiida_fleur.__file__)
FERH_INP_XML_PATH = os.path.join(aiida_path, '../tests/files/inpxml/FeRh_B2_GNEB/inp.xml')


def _polar(theta_deg):
    """Moment in the xz plane at polar angle theta (deg)."""
    t = np.radians(theta_deg)
    return np.array([[np.sin(t), 0.0, np.cos(t)]])


# ------------------------------------------------------------------ geometry


def test_geodesic_interpolation_even_spacing():
    m0, m1 = _polar(0.0), _polar(120.0)
    images = [m0] + g.geodesic_interpolation(m0, m1, 5) + [m1]
    dists = [g.geodesic_distance(images[i], images[i + 1]) for i in range(len(images) - 1)]
    assert np.allclose(dists, np.radians(20.0))
    for m in images:
        assert np.allclose(np.linalg.norm(m, axis=1), 1.0)


def test_geodesic_interpolation_antiparallel():
    """For m1 = -m0 the path goes through the direction given by rotation_axis."""
    m0, m1 = _polar(0.0), _polar(180.0)
    images = g.geodesic_interpolation(m0, m1, 3, rotation_axis=[0.0, 1.0, 0.0])
    assert np.allclose(images[1], [[0.0, 1.0, 0.0]], atol=1e-12)
    theta = [np.degrees(np.arccos(m[0, 2])) for m in images]
    assert np.allclose(theta, [45.0, 90.0, 135.0])


def test_log_exp_maps_are_inverse():
    rng = np.random.default_rng(1)
    m = g.unit_rows(rng.normal(size=(4, 3)))
    n = g.unit_rows(rng.normal(size=(4, 3)))
    v = g.log_map(m, n)
    assert np.allclose(np.sum(v * m, axis=1), 0.0)
    assert np.allclose(g.exp_map(m, v), n)


def test_exp_map_rotation_limit():
    m = _polar(0.0)
    new = g.exp_map(m, np.array([[1.0, 0.0, 0.0]]), max_angle=np.radians(5.0))
    assert np.isclose(np.degrees(np.arccos(new[0, 2])), 5.0)


def test_local_frame_of_fleur():
    """x' is the polar direction e_theta and y' the azimuthal direction e_phi of the moment."""
    m = _polar(30.0)
    assert np.allclose(g.local_to_global([[1.0, 0.0]], m), [[np.cos(np.radians(30)), 0.0, -np.sin(np.radians(30))]])
    assert np.allclose(g.local_to_global([[0.0, 1.0]], m), [[0.0, 1.0, 0.0]])
    alpha, beta = g.to_alpha_beta(m)[0]
    assert np.isclose(alpha, 0.0) and np.isclose(np.degrees(beta), 30.0)


# --------------------------------------------------------------- model GNEB


def _run_model_gneb(energy_and_force, m0, m1, n_images, rotation_axis, steps=400):
    moments = [m0] + g.geodesic_interpolation(m0, m1, n_images - 2, rotation_axis) + [m1]
    # uneven start: push the interior images towards the first endpoint
    moments = [moments[0]] + [g.exp_map(m, -0.15 * g.log_map(m, moments[-1])) for m in moments[1:-1]] + [moments[-1]]
    for step in range(steps):
        energies, forces = zip(*(energy_and_force(m) for m in moments))
        ci = 1 + int(np.argmax(energies[1:-1])) if step >= 10 else None
        f_gneb, _ = g.gneb_forces(moments, np.array(energies), forces, spring_k=0.5, ci_index=ci)
        if ci is not None and max(np.abs(f).max() for f in f_gneb) < 1e-8:
            break
        moments = g.gneb_step(moments, f_gneb, eta=0.2)
    return moments, np.array(energies), ci


def test_gneb_macrospin_barrier():
    """Uniaxial macrospin E = -K mz^2 + Kh mx^2: the saddle is at m = +-y and the barrier is K."""
    K, Kh = 1.0, 0.3

    def energy_and_force(m):
        e = -K * m[0, 2]**2 + Kh * m[0, 0]**2
        grad = np.array([[2 * Kh * m[0, 0], 0.0, -2 * K * m[0, 2]]])
        return e, g.project_tangent(-grad, m)

    moments, energies, ci = _run_model_gneb(energy_and_force, _polar(0.0), _polar(180.0), 9, [1.0, 0.2, 0.0])
    assert ci is not None
    assert np.isclose(energies[ci] - energies[0], K, atol=1e-8)
    assert np.allclose(np.abs(moments[ci][0]), [0.0, 1.0, 0.0], atol=1e-4)


def test_gneb_forces_climbing_image():
    """The climbing image gets no spring force and an inverted parallel force."""
    moments = [_polar(t) for t in (0.0, 40.0, 90.0, 140.0, 180.0)]
    energies = np.array([0.0, 0.5, 1.0, 0.4, 0.0])
    forces = [np.array([[1.0, 0.5, 0.0]])] * 5
    f_gneb, taus = g.gneb_forces(moments, energies, forces, spring_k=1.0, ci_index=2)
    f = g.project_tangent(forces[2], moments[2])
    assert np.allclose(f_gneb[2], f - 2 * np.sum(f * taus[2]) * taus[2])
    assert np.allclose(f_gneb[0], 0.0) and np.allclose(f_gneb[-1], 0.0)


def test_parse_outxml_constrained():
    import xml.etree.ElementTree as ET
    xml = '''<fleurOutput><scfLoop><iteration numberForCurrentRun="1">
      <totalEnergy value="-1.5"/>
      <magneticMomentsInMTSpheres>
        <globalMagMoment atomType="1" vec="0.0 0.0 2.0"/><globalMagMoment atomType="2" vec="0.0 0.0 0.3"/>
      </magneticMomentsInMTSpheres>
      <constrainingField><BConstraint atomType="1" BConX="0.01" BConY="-0.02"/></constrainingField>
      <densityConvergence><chargeDensity distance="1e-6"/></densityConvergence>
    </iteration></scfLoop></fleurOutput>'''
    res = g.parse_outxml_constrained(ET.fromstring(xml), 1)
    assert res['energy'] == -1.5
    assert np.allclose(res['moments_global'], [[0.0, 0.0, 2.0]])
    assert np.allclose(res['bcon_local'], [[0.01, -0.02]])
    assert res['charge_distance'] == 1e-6


def test_follow_direction():
    """Free atoms start along one constrained moment or along the bisector of several."""
    from aiida_fleur.workflows.gneb import follow_direction
    m = np.array([[0.0, 0.0, 1.0], [1.0, 0.0, 0.0]])
    assert np.allclose(follow_direction(m, 2), [1.0, 0.0, 0.0])
    assert np.allclose(follow_direction(m, [1, 2]), np.array([1.0, 0.0, 1.0]) / np.sqrt(2))
    anti = np.array([[0.0, 0.0, 1.0], [0.0, 0.0, -1.0]])
    assert np.allclose(follow_direction(anti, [1, 2]), [0.0, 0.0, 1.0])


# ------------------------------------------------------------ FeRh with FLEUR


def _env(name, default=None):
    return os.environ.get(name, default)


@pytest.mark.skipif(not _env('GNEB_FLEUR_EXECUTABLE'), reason='needs a FLEUR executable (GNEB_FLEUR_EXECUTABLE)')
@pytest.mark.timeout(24 * 3600, method='thread')
def test_fleur_gneb_ferh_fm_afm(aiida_profile, tmp_path):
    """
    GNEB between the FM and the G-type AFM state of B2 FeRh (a = 3.05 A, LDA, spin-orbit coupling,
    8x8x8 k-points, no symmetry), 15 images.

    The FM state (both Fe moments along +z) is a shallow local minimum, the AFM state (second Fe moment
    along -z) is about 100 meV per cell lower. Both Fe moments are constrained, the first one is kept along +z
    (frozen_moments) because spin-orbit coupling is weak and a global rotation is nearly free. The induced Rh moments
    are free and start along the bisector of the Fe moments: about 1 muB in the FM state and zero in the AFM state.

    The FLEUR calculations run on a Slurm cluster through a local transport, configured with:
      GNEB_FLEUR_EXECUTABLE  absolute path of fleur_MPI (required, FLEUR with HDF5)
      GNEB_PREPEND_TEXT      shell lines executed before FLEUR, e.g. to set up the compiler environment
      GNEB_MPIRUN            mpirun command (default 'mpirun -np {tot_num_mpiprocs}')
      GNEB_QUEUE             Slurm partition
      GNEB_NUM_MPIPROCS      MPI ranks per image (default 16)
      GNEB_NUM_THREADS       OpenMP threads per rank (default 4)
      GNEB_WORKDIR           work directory of the calculations
      GNEB_RESULTS_DIR       if set, the MEP is written there as gneb_ferh_mep.json/.pdf/.png
    """
    from aiida import orm
    from aiida.engine import run_get_node
    from aiida_fleur.data.fleurinp import FleurinpData
    from aiida_fleur.workflows.gneb import FleurGnebWorkChain

    threads = int(_env('GNEB_NUM_THREADS', '4'))
    computer = orm.Computer(label='gneb-test-cluster',
                            hostname='localhost',
                            transport_type='core.local',
                            scheduler_type='core.slurm',
                            workdir=_env('GNEB_WORKDIR', str(tmp_path / 'work'))).store()
    computer.set_mpirun_command(_env('GNEB_MPIRUN', 'mpirun -np {tot_num_mpiprocs}').split())
    computer.set_default_mpiprocs_per_machine(int(_env('GNEB_NUM_MPIPROCS', '16')))
    computer.configure()
    code = orm.InstalledCode(label='fleur',
                             computer=computer,
                             filepath_executable=_env('GNEB_FLEUR_EXECUTABLE'),
                             default_calc_job_plugin='fleur.fleur',
                             prepend_text=_env('GNEB_PREPEND_TEXT', '')).store()

    options = {
        'resources': {
            'num_machines': 1,
            'num_mpiprocs_per_machine': int(_env('GNEB_NUM_MPIPROCS', '16')),
            'num_cores_per_mpiproc': threads,
        },
        'withmpi': True,
        'max_wallclock_seconds': 2 * 3600,
        'environment_variables': {
            'OMP_NUM_THREADS': str(threads)
        },
    }
    if _env('GNEB_QUEUE'):
        options['queue_name'] = _env('GNEB_QUEUE')

    def moms(v):
        node = orm.ArrayData()
        node.set_array('moms', np.array(v, dtype=float))
        return node

    builder = FleurGnebWorkChain.get_builder()
    builder.metadata.label = 'FleurGneb_test_FeRh_FM_AFM'
    builder.fleur = code
    builder.fleurinp = FleurinpData(files=[FERH_INP_XML_PATH])
    builder.initial_moments = moms([[0.0, 0.0, 1.0], [0.0, 0.0, 1.0]])  # FM
    builder.final_moments = moms([[0.0, 0.0, 1.0], [0.0, 0.0, -1.0]])  # G-type AFM
    builder.options = orm.Dict(options)
    builder.wf_parameters = orm.Dict({
        'total_images': 15,
        'max_steps': 30,
        'eta': 30.0,
        'spring_k': 1e-2,
        'f_tol': 1e-4,
        'ci_enabled': True,
        'ci_start_step': 2,
        'bcon_force_factor': -0.49,
        'rotation_axis': [1.0, 0.0, 0.0],
        'frozen_moments': [1],
        'follow_moments': {
            '3': [1, 2],
            '4': [1, 2]
        },
        'density_converged': 1e-5,
        'itmax': 250,
    })

    out, node = run_get_node(builder)
    res = out['output_gneb_wc_para'].get_dict()
    moments = out['gneb_moments'].get_array('moments')
    energies = np.array(res['mep_energies_rel_meV'])
    fe_angle = [float(np.degrees(np.arccos(np.clip(np.dot(m[0], m[1]), -1, 1)))) for m in moments]

    if _env('GNEB_RESULTS_DIR'):
        _write_mep(_env('GNEB_RESULTS_DIR'), 'gneb_ferh_mep', res, {'fe_fe_angle_deg': fe_angle})

    assert node.is_finished_ok, node.exit_message
    assert res['converged']
    assert len(energies) == 15
    ci = res['climbing_image']
    assert ci is not None and 0 < ci < 14 and ci == res['saddle_index']
    assert -150.0 < energies[-1] < -60.0  # E(AFM) - E(FM) per cell, meV
    assert 0.5 < res['barrier_forward_meV'] < 15.0  # FM -> AFM
    assert 10.0 < fe_angle[ci] < 60.0  # saddle close to the FM state
    assert abs(res['force_parallel'][ci]) < 1e-4


def _write_mep(directory, name, res, extra):
    """Energy along the minimum-energy path against the image number."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    os.makedirs(directory, exist_ok=True)
    energies = np.array(res['mep_energies_rel_meV'])
    images = np.arange(1, len(energies) + 1)
    with open(os.path.join(directory, f'{name}.json'), 'w', encoding='utf-8') as handle:
        json.dump({'image': images.tolist(), **extra, **res}, handle, indent=1)

    ci = res['climbing_image']
    fig, ax = plt.subplots(figsize=(4.6, 3.2))
    ax.plot(images, energies, '-', color='#2F6690', lw=1.6, zorder=1)
    ax.plot(images, energies, 'o', color='#2F6690', ms=5.5, mfc='white', mew=1.4, zorder=2)
    if ci is not None:
        ax.plot(images[ci], energies[ci], '*', color='#E76F51', ms=13, zorder=3)
    ax.set_xlabel('Image number')
    ax.set_ylabel(r'$E - E_{1}$ (meV)')
    ax.set_xticks(images)
    ax.set_xlim(0.5, len(images) + 0.5)
    ax.tick_params(direction='in', top=True, right=True)
    fig.tight_layout()
    for ext in ('pdf', 'png'):
        fig.savefig(os.path.join(directory, f'{name}.{ext}'), dpi=200)
    plt.close(fig)
