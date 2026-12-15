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
Workchain for equation of state (EOS) calculations with FLEUR that optionally
steers the SCF calculations into a given LDA+U density matrix configuration.

Without density matrices it yields the same total energies as the
``EquationOfStateWorkChain`` of aiida-common-workflows with the FLEUR
implementation (given equivalent inputs), but it runs the input generator only
once, for the smallest volume, and derives the FLEUR inputs of all other volumes
from that one.
"""
from __future__ import annotations

import copy
import io

import numpy as np
from lxml import etree

from aiida import orm
from aiida.common import AttributeDict
from aiida.engine import WorkChain, ToContext, if_, calcfunction as cf

from aiida_fleur.calculation.fleur import FleurCalculation
from aiida_fleur.data.fleurinp import FleurinpData
from aiida_fleur.data.fleurinpmodifier import FleurinpModifier
from aiida_fleur.tools.common_fleur_wf import get_inputs_fleur, get_inputs_inpgen, test_and_get_codenode
from aiida_fleur.tools.common_fleur_wf_util import check_eos_energies
from aiida_fleur.tools.create_kpoints_from_distance import create_kpoints_from_distance_parameter
from aiida_fleur.workflows.base_fleur import FleurBaseWorkChain
from aiida_fleur.workflows.eos import birch_murnaghan_fit, eos_structures
from aiida_fleur.workflows.fsm import (FleurFsmWorkChain, _COMPLEX_TOKEN_RE, _extract_density_matrix_set,
                                       _get_lapw_shell_los, _keep_linear_density_matrix_mixing,
                                       _read_density_matrix_set)
from aiida_fleur.workflows.scf import FleurScfWorkChain

# eV/A^3 -> GPa
_EV_PER_A3_TO_GPA = 160.21766208
# Relative deviation between the cell volume of a derived inp.xml and of the
# corresponding StructureData above which a warning is issued
_VOLUME_MISMATCH_TOLERANCE = 1.0e-6


class FleurEosDenMatWorkChain(WorkChain):
    """
    Equation of state workchain with optional density matrix steering.

    Starting from a crystal structure (3D periodic) it:
      1. Creates the rescaled structures for all requested volume scale factors
         (volume = scale factor * input volume, as in aiida-common-workflows).
      2. Runs inpgen only for the smallest volume. If ``kpoints_distance`` is set in
         ``scf.wf_parameters``, the k-point mesh is determined for this structure.
      3. Creates the inp.xml of every other volume by rescaling the lattice of the
         smallest-volume inp.xml (``scale`` attribute of ``bulkLattice``), i.e. all
         volumes share muffin-tin radii, cutoffs, local orbitals and k-point set.
         Zero-cost LDA+U (U=J=0) is added for every d- and f-shell species so that
         density matrices are produced.
      4. Optionally (slowStart) runs a FLEUR calculation with straight mixing for
         every volume to obtain a stable starting density.
      5. Optionally (densityMatrices given) runs a first SCF stage per volume with
         the provided density matrices kept fixed (U=1 eV, linear density matrix
         mixing with mixing parameter 0.0, density convergence 0.001). Local orbitals
         in the LDA+U l channel with the main quantum number of the LAPW basis or
         higher are removed in this stage.
      6. Submits one SCF per volume in parallel. If density matrices were given, they
         start from the density of the first stage with U=0, linear density matrix
         mixing with mixing parameter 1.0, the default convergence criterion and the
         original local orbitals.
      7. Collects total energies, magnetic moments, density matrices and UUIDs into
         ``output_eos_denmat_wc_para`` and fits a Birch-Murnaghan equation of state.
         Structures, total energies (eV) and total magnetizations are in addition
         returned in the ``structures``, ``total_energies`` and
         ``total_magnetizations`` namespaces, as by the common-workflows EOS. Their
         keys are the indices into ``scaleFactors``.
      8. If the calculation of any volume failed, the workchain finishes with exit
         code 400 (ERROR_SUB_PROCESS_FAILED), like the common-workflows EOS. A volume
         counts as failed if one of its stages did not finish successfully, which
         includes SCF calculations that did not converge. The results of the other
         volumes are still returned, and the failed volumes are listed in
         ``failedScaleFactors`` of ``output_eos_denmat_wc_para``.

    Inputs
    ------
    scf.*         : exposed inputs of FleurScfWorkChain
                    Required: scf.structure, scf.inpgen, scf.fleur
                    Optional: scf.calc_parameters, scf.settings_inpgen (inpgen),
                              scf.wf_parameters, scf.settings, scf.options (FLEUR),
                              scf.options_inpgen
    wf_parameters : Dict, optional
                    Keys:
                      scaleFactors – list of volume scale factors (at least 3, default
                                     0.94, 0.96, ..., 1.06 as in aiida-common-workflows).
                      slowStart    – if True, first perform 150 FLEUR iterations with
                                     straight mixing (mixing parameter 0.02) for every
                                     volume and only afterwards continue with the
                                     otherwise set mixing scheme (default False).
    inpgenCompRes : Dict, optional
                    Compute resources for the inpgen step (overrides scf.options).
    densityMatrices : Dict, optional
                    Starting density matrices, applied to every volume. Same format
                    as one entry of ``densityMatrices`` in ``output_eos_denmat_wc_para``
                    (and in ``output_fsm_wc_para`` of FleurFsmWorkChain):
                    ``{'densityMatrixSet': [{'densityMatrix': {'element': ..., 'l': ...,
                    'spin': ..., 'matrix': [...]}}, ...]}`` where ``matrix`` holds 2l+1
                    rows of 2l+1 ``(real,imag)`` tokens. Each matrix is applied to all
                    LDA+U species of the given chemical element. For spin-polarized
                    calculations both spins have to be given for every listed element,
                    otherwise only spin 1.
                    All density matrices refer to a single spin channel. For nonmagnetic
                    calculations (jspins=1) FLEUR works with the spin-summed density matrix,
                    so the given spin-1 matrix is multiplied by 2 when it is written to
                    n_mmp_mat. Likewise, the density matrices in the output are the ones of
                    FLEUR divided by 2 for jspins=1, so they can be passed on directly.

    Reproducing aiida-common-workflows
    ----------------------------------
    The common-workflows EOS (``relax_type='none'``) runs, for every volume, one
    FleurScfWorkChain in ``density`` mode, with inpgen settings and SCF parameters
    taken from its FLEUR protocol. To obtain the same energies, pass the equivalent
    inputs, e.g. for a protocol with ``inpgen-protocol: P`` and ``scf`` block S:

      scf.settings_inpgen = {'significant_figures_cell': 9, 'significant_figures_position': 9,
                             'profile': P}
      scf.wf_parameters   = {'fleur_runmax': S['fleur_runmax'], 'itmax_per_run': S['itmax_per_run'],
                             'kpoints_distance': S['kpoints_distance'],
                             'kpoints_force_gamma': S['kpoints_force_gamma'], 'mode': 'density'}
      scf.calc_parameters = {'comp': {'jspins': 1 or 2}, 'exco': {'xctyp': ...} (if set in the protocol),
                             'atom<i>': {...'bmu': ...} (initial magnetization, if wanted)}
      wf_parameters       = {'scaleFactors': <the common-workflows scale factors>}

    The energies agree within the SCF convergence criteria. They are not bit-identical
    because of the zero-cost LDA+U blocks for d/f species, which change the mixing
    path (and add the density matrix to the convergence check) but not the
    converged solution.
    """

    _workflowversion = '0.1.0'

    _default_wf_para = {
        'scaleFactors': [0.94, 0.96, 0.98, 1.00, 1.02, 1.04, 1.06],
        'slowStart': False,
    }

    # Same staging parameters as in FleurFsmWorkChain
    _slow_start_itmax = FleurFsmWorkChain._slow_start_itmax
    _slow_start_alpha = FleurFsmWorkChain._slow_start_alpha
    _ldau_stage_u = FleurFsmWorkChain._ldau_stage_u
    _ldau_stage_mix_param = FleurFsmWorkChain._ldau_stage_mix_param
    _ldau_stage_density_converged = FleurFsmWorkChain._ldau_stage_density_converged
    _ldau_stage_nmmp_converged = FleurFsmWorkChain._ldau_stage_nmmp_converged
    _final_stage_mix_param = FleurFsmWorkChain._final_stage_mix_param

    @classmethod
    def define(cls, spec):
        super().define(spec)
        spec.expose_inputs(FleurScfWorkChain,
                           namespace='scf',
                           exclude=('fleurinp', 'remote_data'),
                           namespace_options={
                               'required': True,
                               'populate_defaults': False
                           })
        spec.input('wf_parameters', valid_type=orm.Dict, required=False)
        spec.input('inpgenCompRes', valid_type=orm.Dict, required=False)
        spec.input('densityMatrices', valid_type=orm.Dict, required=False)

        spec.outline(
            cls.start,
            cls.create_structures,
            cls.run_inpgen,
            cls.adapt_inputs,
            if_(cls.slow_start_needed)(cls.run_slow_start),
            if_(cls.ldau_stage_needed)(cls.run_ldau_stage),
            cls.run_eos_calcs,
            cls.get_results,
        )

        spec.output('output_eos_denmat_wc_para', valid_type=orm.Dict)
        spec.output_namespace('structures',
                              valid_type=orm.StructureData,
                              dynamic=True,
                              required=False,
                              help='The structure of each successful volume, keyed by its index in scaleFactors.')
        spec.output_namespace('total_energies',
                              valid_type=orm.Float,
                              dynamic=True,
                              required=False,
                              help='Total energy (eV) of each successful volume, keyed by its index in scaleFactors.')
        spec.output_namespace('total_magnetizations',
                              valid_type=orm.Float,
                              dynamic=True,
                              required=False,
                              help='Total magnetic moment of the cell (mu_B) of each successful spin-polarized '
                              'volume, keyed by its index in scaleFactors.')

        # exit codes
        spec.exit_code(230, 'ERROR_INVALID_INPUT_PARAM', message='Invalid workchain parameters.')
        spec.exit_code(231, 'ERROR_INVALID_INPUT_CONFIG', message='Invalid input configuration.')
        spec.exit_code(233,
                       'ERROR_INVALID_CODE_PROVIDED',
                       message='Invalid code node specified, check inpgen and fleur code nodes.')
        spec.exit_code(235, 'ERROR_CHANGING_FLEURINPUT_FAILED', message='Input file modification failed.')
        spec.exit_code(236, 'ERROR_INVALID_INPUT_FILE', message='Input file was corrupted after modifications.')
        spec.exit_code(360, 'ERROR_INPGEN_CALCULATION_FAILED', message='Inpgen calculation failed.')
        spec.exit_code(370, 'ERROR_ALL_EOS_CALCS_FAILED', message='All EOS SCF calculations failed.')
        spec.exit_code(400,
                       'ERROR_SUB_PROCESS_FAILED',
                       message='At least one of the EOS SCF calculations did not finish successfully.')

    # -------------------------------------------------------------------------
    # Workchain steps
    # -------------------------------------------------------------------------

    def start(self):
        """Initialise context and validate the inputs."""
        self.report(f'INFO: started FleurEosDenMatWorkChain version {self._workflowversion}')

        self.ctx.info = []
        self.ctx.warnings = []
        self.ctx.errors = []

        wf_default = copy.deepcopy(self._default_wf_para)
        if 'wf_parameters' in self.inputs:
            wf_dict = self.inputs.wf_parameters.get_dict()
        else:
            wf_dict = wf_default

        extra_keys = [k for k in wf_dict if k not in wf_default]
        if extra_keys:
            error = f'ERROR: input wf_parameters for FleurEosDenMatWorkChain contains extra keys: {extra_keys}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM

        for key, val in wf_default.items():
            wf_dict.setdefault(key, val)
        self.ctx.wf_dict = wf_dict

        try:
            scale_factors = [float(s) for s in wf_dict['scaleFactors']]
        except (TypeError, ValueError):
            error = f'ERROR: scaleFactors has to be a list of numbers, got {wf_dict["scaleFactors"]}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM
        if len(scale_factors) < 3:
            error = f'ERROR: at least 3 scaleFactors are needed, got {scale_factors}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM
        if any(s <= 0.0 for s in scale_factors):
            error = f'ERROR: scaleFactors have to be positive, got {scale_factors}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM
        if len({_scale_label(s) for s in scale_factors}) != len(scale_factors):
            error = f'ERROR: scaleFactors contains duplicates: {scale_factors}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM
        self.ctx.scale_factors = scale_factors
        # inpgen is only run for the smallest volume
        self.ctx.ref_index = int(np.argmin(scale_factors))

        # Validate structure and codes
        scf_inputs = self.inputs.scf
        for name in ('structure', 'inpgen', 'fleur'):
            if name not in scf_inputs:
                error = f'ERROR: scf.{name} is required for the FleurEosDenMatWorkChain'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_CONFIG
        if not all(scf_inputs.structure.pbc):
            error = f'ERROR: scf.structure has to be periodic in all directions, pbc={scf_inputs.structure.pbc}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_CONFIG

        try:
            test_and_get_codenode(scf_inputs.inpgen, 'fleur.inpgen')
        except ValueError:
            error = 'The code provided for inpgen does not use the plugin fleur.inpgen'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_CODE_PROVIDED
        try:
            test_and_get_codenode(scf_inputs.fleur, 'fleur.fleur')
        except ValueError:
            error = 'The code provided for FLEUR does not use the plugin fleur.fleur'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_CODE_PROVIDED

        # SCF wf_parameters with the FleurScfWorkChain defaults (needed for the k-point setup)
        scf_wf_dict = scf_inputs.wf_parameters.get_dict() if 'wf_parameters' in scf_inputs else {}
        extra_keys = [k for k in scf_wf_dict if k not in FleurScfWorkChain._default_wf_para]
        if extra_keys:
            error = f'ERROR: input scf.wf_parameters contains extra keys: {extra_keys}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM
        self.ctx.scf_wf_dict = {**copy.deepcopy(FleurScfWorkChain._default_wf_para), **scf_wf_dict}

        # Inpgen compute resources: explicit inpgenCompRes beats the FleurScfWorkChain logic
        if 'inpgenCompRes' in self.inputs:
            self.ctx.inpgen_options = self.inputs.inpgenCompRes.get_dict()
        else:
            options = copy.deepcopy(FleurScfWorkChain._default_options)
            if 'options' in scf_inputs:
                options.update(scf_inputs.options.get_dict())
            inpgen_options = {
                'max_wallclock_seconds': int(options['max_wallclock_seconds']),
                'resources': options['resources'],
                'queue_name': options.get('queue_name', ''),
            }
            if 'options_inpgen' in scf_inputs:
                inpgen_options.update(scf_inputs.options_inpgen.get_dict())
            self.ctx.inpgen_options = inpgen_options

        # Check the format of the provided density matrices. The species are
        # checked in adapt_inputs once the inp.xml is known.
        if 'densityMatrices' in self.inputs:
            try:
                _read_density_matrix_set(self.inputs.densityMatrices.get_dict())
            except (ValueError, KeyError, TypeError) as exc:
                error = f'ERROR: input densityMatrices is invalid: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_PARAM

    def create_structures(self):
        """
        Create the rescaled structures for all volumes (with provenance).

        Each cell is scaled by scale_factor**(1/3), so that the volume is scaled by
        scale_factor, with the atoms at the same relative positions.
        """
        scale_factors = self.ctx.scale_factors
        struct_dict = eos_structures(self.inputs.scf.structure, orm.List(list=scale_factors))
        self.ctx.structures = [struct_dict[_scale_label(s)] for s in scale_factors]
        self.report(f'INFO: created structures for the volume scale factors {scale_factors}; inpgen is run '
                    f'for the smallest one ({scale_factors[self.ctx.ref_index]})')

    def run_inpgen(self):
        """
        Run the FLEUR input generator for the smallest volume.

        Uses scf.calc_parameters and scf.settings_inpgen as given. If
        ``kpoints_distance`` is set in scf.wf_parameters, the corresponding k-point
        mesh for the smallest volume is added to the parameters, as FleurScfWorkChain does.
        """
        scf_inputs = self.inputs.scf
        structure = self.ctx.structures[self.ctx.ref_index]
        params = scf_inputs.get('calc_parameters', None)

        wf_dict = self.ctx.scf_wf_dict
        if wf_dict['kpoints_distance'] is not None:
            cf_para_kpt = orm.Dict({
                'distance': wf_dict['kpoints_distance'],
                'force_parity': wf_dict['kpoints_force_parity'],
                'force_even': wf_dict['kpoints_force_even'],
                'force_odd': wf_dict['kpoints_force_odd'],
                'include_gamma': wf_dict['kpoints_force_gamma']
            })
            kpt_inputs = {
                'structure': structure,
                'cf_para': cf_para_kpt,
                'metadata': {
                    'call_link_label': 'create_kpoints_from_distance'
                }
            }
            if params is not None:
                kpt_inputs['calc_parameters'] = params
            params = create_kpoints_from_distance_parameter(**kpt_inputs)

        inputs_build = get_inputs_inpgen(structure,
                                         scf_inputs.inpgen,
                                         copy.deepcopy(self.ctx.inpgen_options),
                                         'eos_denmat: inpgen',
                                         f'Inpgen for the smallest EOS volume of {structure.get_formula()}',
                                         settings=scf_inputs.get('settings_inpgen', None),
                                         params=params)

        self.report('INFO: submitting inpgen')
        future = self.submit(inputs_build)
        return ToContext(inpgen=future)

    def adapt_inputs(self):
        """
        Create the FleurinpData nodes for all volumes.

        For each volume:
          - rescale the lattice of the inp.xml of the smallest volume
          - add U=J=0 LDA+U for every d-shell species (l=2) and every f-shell
            species (l=3) so that density matrices are written

        If densityMatrices are provided, a second FleurinpData per volume is created
        for the first SCF stage (self.ctx.ldau_fleurinps) and a third one for the
        second stage (self.ctx.final_fleurinps), as in FleurFsmWorkChain.
        """
        if not self.ctx.inpgen.is_finished_ok:
            error = 'ERROR: inpgen calculation failed'
            self.report(error)
            self.ctx.errors.append(error)
            return self.exit_codes.ERROR_INPGEN_CALCULATION_FAILED

        base_fleurinp = self.ctx.inpgen.outputs.fleurinp
        xmltree, schema_dict = base_fleurinp.load_inpxml()
        try:
            ref_lattice_scale = _get_bulk_lattice_scale(xmltree, schema_dict)
        except ValueError as exc:
            error = f'ERROR: the lattice of the inp.xml cannot be rescaled: {exc}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_CONFIG
        self.ctx.jspins = _get_jspins(xmltree, schema_dict)

        # Determine which species carry d or f electrons
        ldau_species_info = FleurFsmWorkChain._get_ldau_species_info(base_fleurinp)
        self.ctx.ldau_species_info = ldau_species_info
        self.report(f'INFO: LDA+U (U=J=0) will be added for species: {[s["name"] for s in ldau_species_info]}')

        # LDA+U species (with their l) of the elements for which density matrices are provided
        dm_species = {}
        if 'densityMatrices' in self.inputs:
            density_matrices = _read_density_matrix_set(self.inputs.densityMatrices.get_dict())
            message = _check_density_matrices(density_matrices, ldau_species_info, self.ctx.jspins)
            if message:
                error = f'ERROR: {message}'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_PARAM
            dm_elements = {entry['element'] for entry in density_matrices}
            dm_species = {s['name']: s['l'] for s in ldau_species_info if s['element'] in dm_elements}

        ref_scale = self.ctx.scale_factors[self.ctx.ref_index]
        fleurinps = {}
        for i, scale in enumerate(self.ctx.scale_factors):
            fleurmode = FleurinpModifier(base_fleurinp)
            try:
                if i != self.ctx.ref_index:
                    # Lattice vectors scale with the cube root of the volume ratio. A string is
                    # passed to keep full precision (floats are written with 10 digits).
                    lattice_scale = ref_lattice_scale * (scale / ref_scale)**(1.0 / 3.0)
                    fleurmode.set_attrib_value('scale',
                                               f'{lattice_scale:.16g}',
                                               contains='bulkLattice',
                                               not_contains=['/a', 'c/'])
                for species_info in ldau_species_info:
                    fleurmode.set_species(species_info['name'],
                                          {'ldaU': {
                                              'l': species_info['l'],
                                              'U': 0.0,
                                              'J': 0.0,
                                              'l_amf': False,
                                          }},
                                          create=True)
                if not fleurmode.changes():
                    # Smallest volume without d/f species: the inpgen output is used as is
                    fleurinps[f'fleurinp_{i}'] = base_fleurinp
                    continue
                fleurmode.show(display=False, validate=True)
            except etree.DocumentInvalid:
                error = f'ERROR: Modified inp.xml for scale factor {scale} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Inp.xml modification for scale factor {scale} could not be applied: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            fleurinps[f'fleurinp_{i}'] = fleurmode.freeze()

        # The inp.xml cells have to match the structures that are returned
        for i, scale in enumerate(self.ctx.scale_factors):
            inp_volume = fleurinps[f'fleurinp_{i}'].get_structuredata_ncf().get_cell_volume()
            struc_volume = self.ctx.structures[i].get_cell_volume()
            if abs(inp_volume / struc_volume - 1.0) > _VOLUME_MISMATCH_TOLERANCE:
                warning = (f'WARNING: cell volume of the inp.xml for scale factor {scale} ({inp_volume} A^3) '
                           f'deviates from the one of the structure ({struc_volume} A^3)')
                self.report(warning)
                self.ctx.warnings.append(warning)

        self.ctx.fleurinps = fleurinps
        self.report(f'INFO: prepared {len(fleurinps)} FleurinpData nodes for the EOS calculations')

        if not dm_species:
            return

        # The n_mmp_mat layout only depends on the LDA+U species, so it is the same for all volumes
        ref_fleurinp = fleurinps[f'fleurinp_{self.ctx.ref_index}']
        nmmp_folder = _create_eos_nmmpmat_folder(ref_fleurinp, self.inputs.densityMatrices)

        # Local orbitals to remove in the first stage. The volumes only differ in the
        # lattice, so they are determined once.
        ref_xmltree, _ = ref_fleurinp.load_inpxml()
        lo_removals = _get_lapw_shell_los(ref_xmltree, dm_species)
        for removal in lo_removals:
            info = f'INFO: removing local orbital in the density matrix stage: {removal["description"]}'
            self.report(info)
            self.ctx.info.append(info)

        ldau_fleurinps = {}
        final_fleurinps = {}
        for i, scale in enumerate(self.ctx.scale_factors):
            # First stage: density matrices fixed with U > 0
            fleurmode = FleurinpModifier(fleurinps[f'fleurinp_{i}'])
            try:
                for name, l_val in sorted(dm_species.items()):
                    fleurmode.set_species(name,
                                          {'ldaU': {
                                              'l': l_val,
                                              'U': self._ldau_stage_u,
                                              'J': 0.0,
                                              'l_amf': False,
                                          }})
                for removal in lo_removals:
                    fleurmode.xml_delete_tag(removal['xpath'])
                fleurmode.set_inpchanges({'l_linmix': True, 'mixParam': self._ldau_stage_mix_param})
                fleurmode.set_file('n_mmp_mat', node=nmmp_folder)
                fleurmode.show(display=False, validate=True)
            except etree.DocumentInvalid:
                error = f'ERROR: inp.xml of the density matrix stage for scale factor {scale} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Setting up the density matrix stage for scale factor {scale} failed: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED
            ldau_fleurinps[f'fleurinp_{i}'] = fleurmode.freeze()

            # Second stage: original inp.xml with linear density matrix mixing
            fleurmode = FleurinpModifier(fleurinps[f'fleurinp_{i}'])
            try:
                fleurmode.set_inpchanges({'l_linmix': True, 'mixParam': self._final_stage_mix_param})
                fleurmode.show(display=False, validate=True)
            except etree.DocumentInvalid:
                error = f'ERROR: inp.xml of the second stage for scale factor {scale} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Setting up the second stage for scale factor {scale} failed: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED
            final_fleurinps[f'fleurinp_{i}'] = fleurmode.freeze()

        self.ctx.ldau_fleurinps = ldau_fleurinps
        self.ctx.final_fleurinps = final_fleurinps
        self.report(f'INFO: prepared density matrix stage inputs (U={self._ldau_stage_u} eV) '
                    f'for species {sorted(dm_species)}')

    def slow_start_needed(self):
        """Check whether the straight-mixing pre-runs should be performed."""
        return self.ctx.wf_dict['slowStart']

    def run_slow_start(self):
        """
        Submit one FleurBaseWorkChain per volume that performs ``_slow_start_itmax``
        iterations with straight mixing and mixing parameter ``_slow_start_alpha``.

        The resulting charge densities are used as starting point for the following
        SCF stage. If densityMatrices are provided, the slow start is based on the
        inp.xml of the density matrix stage.
        """
        scf_inputs = self.inputs.scf
        scf_wf_dict = self.ctx.scf_wf_dict
        if self.ldau_stage_needed():
            base_fleurinps = self.ctx.ldau_fleurinps
            density_converged = self._ldau_stage_density_converged
        else:
            base_fleurinps = self.ctx.fleurinps
            density_converged = scf_wf_dict['density_converged']

        # Same options handling as in FleurScfWorkChain
        options = copy.deepcopy(FleurScfWorkChain._default_options)
        if 'options' in scf_inputs:
            options.update(scf_inputs.options.get_dict())
        settings = scf_inputs.settings.get_dict() if 'settings' in scf_inputs else None

        futures = {}
        for i, scale in enumerate(self.ctx.scale_factors):
            fleurmode = FleurinpModifier(base_fleurinps[f'fleurinp_{i}'])
            try:
                fleurmode.set_inpchanges({
                    'imix': 'straight',
                    'itmax': self._slow_start_itmax,
                    'minDistance': density_converged
                })
                fleurmode.set_attrib_value('alpha', self._slow_start_alpha, tag_name='scfLoop')
                fleurmode.show(display=False, validate=True)
            except etree.DocumentInvalid:
                error = f'ERROR: Slow start inp.xml for scale factor {scale} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Slow start inp.xml modification for scale factor {scale} could not be applied: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            inputs_builder = get_inputs_fleur(scf_inputs.fleur,
                                              None,
                                              fleurmode.freeze(),
                                              copy.deepcopy(options),
                                              label=f'eos_denmat_slow_start_{i}',
                                              description=('EOS slow start (straight mixing) for '
                                                           f'volume scale factor {scale}'),
                                              settings=copy.deepcopy(settings),
                                              add_comp_para=scf_wf_dict['add_comp_para'])
            futures[f'slow_start_{i}'] = self.submit(FleurBaseWorkChain, **inputs_builder)

        self.report(f'INFO: submitted {len(futures)} EOS slow start calculations '
                    f'({self._slow_start_itmax} iterations of straight mixing, alpha={self._slow_start_alpha})')
        return ToContext(**futures)

    def ldau_stage_needed(self):
        """Check whether the first SCF stage with fixed density matrices should be performed."""
        return 'densityMatrices' in self.inputs

    def run_ldau_stage(self):
        """
        Submit the first SCF stage with fixed density matrices: one FleurScfWorkChain
        per volume with U=1 eV for the species with given density matrices, linear
        density matrix mixing with mixing parameter 0.0 and a density convergence
        criterion of 0.001.

        If slowStart is set, each SCF starts from the charge density of the
        corresponding slow start calculation.
        """
        scf_inputs = self._get_scf_run_inputs()

        ldau_wf_dict = scf_inputs.wf_parameters.get_dict() if 'wf_parameters' in scf_inputs else {}
        ldau_wf_dict.update({
            'mode': 'density',
            'density_converged': self._ldau_stage_density_converged,
            'nmmp_converged': self._ldau_stage_nmmp_converged,
        })
        ldau_wf_parameters = orm.Dict(_keep_linear_density_matrix_mixing(ldau_wf_dict))

        futures = {}
        for i, scale in enumerate(self.ctx.scale_factors):
            scf_run_inputs = AttributeDict(scf_inputs)
            scf_run_inputs.fleurinp = self.ctx.ldau_fleurinps[f'fleurinp_{i}']
            scf_run_inputs.wf_parameters = ldau_wf_parameters

            if self.ctx.wf_dict['slowStart']:
                remote = self._get_previous_stage_remote('slow_start', i)
                if remote is None:
                    continue
                scf_run_inputs.remote_data = remote

            future = self.submit(FleurScfWorkChain, **scf_run_inputs)
            future.label = f'eos_denmat_ldau_stage_{i}'
            future.description = (f'EOS SCF with fixed density matrices (U={self._ldau_stage_u} eV) '
                                  f'for volume scale factor {scale}')
            futures[f'ldau_stage_{i}'] = future

        self.report(f'INFO: submitted {len(futures)} EOS SCF calculations with fixed density matrices')
        return ToContext(**futures)

    def run_eos_calcs(self):
        """
        Submit one FleurScfWorkChain per volume in parallel.

        If densityMatrices are provided, each SCF starts from the charge density of
        the corresponding density matrix stage and uses linear density matrix mixing
        with mixing parameter 1.0, otherwise if slowStart is set from the
        corresponding slow start calculation. Volumes whose previous stage failed
        are skipped.
        """
        scf_inputs = self._get_scf_run_inputs()

        if self.ldau_stage_needed():
            previous_stage = 'ldau_stage'
            fleurinps = self.ctx.final_fleurinps
            final_wf_dict = scf_inputs.wf_parameters.get_dict() if 'wf_parameters' in scf_inputs else {}
            scf_inputs.wf_parameters = orm.Dict(_keep_linear_density_matrix_mixing(final_wf_dict))
        elif self.ctx.wf_dict['slowStart']:
            previous_stage = 'slow_start'
            fleurinps = self.ctx.fleurinps
        else:
            previous_stage = None
            fleurinps = self.ctx.fleurinps

        futures = {}
        for i, scale in enumerate(self.ctx.scale_factors):
            scf_run_inputs = AttributeDict(scf_inputs)
            scf_run_inputs.fleurinp = fleurinps[f'fleurinp_{i}']

            if previous_stage is not None:
                remote = self._get_previous_stage_remote(previous_stage, i)
                if remote is None:
                    continue
                # Only the charge density (and density matrix) is taken over,
                # the mixing setup and U values come from fleurinp
                scf_run_inputs.remote_data = remote

            future = self.submit(FleurScfWorkChain, **scf_run_inputs)
            future.label = f'eos_denmat_scf_{i}'
            future.description = f'EOS SCF for volume scale factor {scale}'
            futures[f'scf_{i}'] = future

        self.report(f'INFO: submitted {len(futures)} EOS SCF calculations')
        return ToContext(**futures)

    def get_results(self):
        """
        Collect the results of all EOS SCF calculations and fit the equation of state.

        For each volume extracts:
          - the total energy (eV) and the total magnetic moment of the cell from the
            output parameters of the last FleurCalculation
          - the density matrices of the last iteration from out.xml
          - the UUIDs of the structure and the FleurScfWorkChain

        All per-volume lists are ordered like scaleFactors, with None for volumes
        whose calculation failed. If any volume failed, the outputs of the other
        volumes are returned and ERROR_SUB_PROCESS_FAILED is returned as exit code.
        """
        n_calcs = len(self.ctx.scale_factors)

        volumes = []
        total_energies = []
        total_magnetizations = []
        distances = []
        density_matrices = []
        scf_uuids = []
        slow_start_uuids = []
        ldau_stage_uuids = []
        output_parameters = {}
        failed_scale_factors = []

        for i, scale in enumerate(self.ctx.scale_factors):
            volumes.append(self.ctx.structures[i].get_cell_volume())
            if self.ctx.wf_dict['slowStart']:
                slow_start_uuids.append(self.ctx[f'slow_start_{i}'].uuid)
            if self.ldau_stage_needed():
                ldau_stage = self.ctx.get(f'ldau_stage_{i}')
                ldau_stage_uuids.append(ldau_stage.uuid if ldau_stage is not None else None)

            total_energies.append(None)
            total_magnetizations.append(None)
            distances.append(None)
            density_matrices.append(None)

            scf_wc = self.ctx.get(f'scf_{i}')
            scf_uuids.append(scf_wc.uuid if scf_wc is not None else None)
            if scf_wc is None:
                # Not submitted because a previous stage failed (error recorded in _get_previous_stage_remote)
                failed_scale_factors.append(scale)
                continue
            if not scf_wc.is_finished_ok:
                self._record_error(f'ERROR: EOS SCF for scale factor {scale} did not finish successfully '
                                   f'(exit_status={scf_wc.exit_status})')
                failed_scale_factors.append(scale)
                continue

            last_calc_parameters = scf_wc.outputs.last_calc.output_parameters
            out_params = last_calc_parameters.get_dict()
            if out_params.get('energy') is None:
                self._record_error(f'ERROR: no total energy found for scale factor {scale}')
                failed_scale_factors.append(scale)
                continue
            output_parameters[f'parameters_{i}'] = last_calc_parameters
            total_energies[i] = out_params['energy']
            total_magnetizations[i] = out_params.get('total_magnetic_moment_cell')
            distances[i] = scf_wc.outputs.output_scf_wc_para.get_dict().get('distance_charge')

            density_matrix_set = []
            try:
                with scf_wc.outputs.last_calc.retrieved.open(FleurCalculation._OUTXML_FILE_NAME, 'rb') as outxml:
                    outxml_tree = etree.parse(outxml)
                density_matrix_set = _extract_density_matrix_set(outxml_tree, self.ctx.ldau_species_info)
                # FLEUR gives the spin-summed density matrix for jspins=1, the output refers to one spin channel
                density_matrix_set = _scale_density_matrix_set(density_matrix_set,
                                                               1.0 / _spin_channel_factor(self.ctx.jspins))
            except Exception as exc:  # pylint: disable=broad-except
                self.report(f'WARNING: Could not extract density matrices for scale factor {scale}: {exc}')
            density_matrices[i] = {'densityMatrixSet': density_matrix_set}

        num_ok = len(output_parameters)
        if num_ok == 0:
            error = 'ERROR: All EOS SCF calculations failed'
            self.report(error)
            self.ctx.errors.append(error)
            return self.exit_codes.ERROR_ALL_EOS_CALCS_FAILED

        natoms = len(self.inputs.scf.structure.sites)
        eos_fit = _fit_eos(volumes, total_energies, natoms, self.inputs.scf.structure.get_cell_volume())
        if eos_fit['status'] == 'fitted':
            self.report(f'INFO: Birch-Murnaghan fit: V0={eos_fit["volume"]:.4f} A^3, '
                        f'B={eos_fit["bulkModulus"]:.2f} GPa, B\'={eos_fit["bulkDeriv"]:.3f}')
            for warning in eos_fit.pop('warnings'):
                self.report(f'WARNING: {warning}')
                self.ctx.warnings.append(f'WARNING: {warning}')
        else:
            eos_fit.pop('warnings')
            info = f'INFO: no equation of state fit: {eos_fit["status"]}'
            self.report(info)
            self.ctx.info.append(info)

        out_dict = {
            'workflow_name': self.__class__.__name__,
            'workflow_version': self._workflowversion,
            'scaleFactors': self.ctx.scale_factors,
            'referenceScaleFactor': self.ctx.scale_factors[self.ctx.ref_index],
            'initialStructure': self.inputs.scf.structure.uuid,
            'natoms': natoms,
            'jspins': self.ctx.jspins,
            'volumes': volumes,
            'volumeUnits': 'A^3',
            'totalEnergies': total_energies,
            'totalEnergyUnits': 'eV',
            'totalMagnetizations': total_magnetizations,
            'totalMagnetizationUnits': 'muBohr',
            'distanceCharge': distances,
            'distanceChargeUnits': 'me/bohr^3',
            'eosFit': eos_fit,
            'failedScaleFactors': failed_scale_factors,
            'densityMatrices': density_matrices,
            'densityMatrixNormalization': 'single spin channel',
            'structureUUIDs': [structure.uuid for structure in self.ctx.structures],
            'inpgenUUID': self.ctx.inpgen.uuid,
            'scfUUIDs': scf_uuids,
            'slowStart': self.ctx.wf_dict['slowStart'],
            'slowStartUUIDs': slow_start_uuids,
            'densityMatricesProvided': self.ldau_stage_needed(),
            'ldauStageUUIDs': ldau_stage_uuids,
            'info': self.ctx.info,
            'warnings': self.ctx.warnings,
            'errors': self.ctx.errors,
        }

        outputs = _create_eos_denmat_outputs(results=orm.Dict(out_dict), **output_parameters)
        output_node = outputs['output_eos_denmat_wc_para']
        self.out('output_eos_denmat_wc_para', output_node)
        for key in output_parameters:
            index = key.split('_')[-1]
            self.out(f'structures.{index}', self.ctx.structures[int(index)])
            self.out(f'total_energies.{index}', outputs[f'total_energy_{index}'])
            if f'total_magnetization_{index}' in outputs:
                self.out(f'total_magnetizations.{index}', outputs[f'total_magnetization_{index}'])

        self.report(f'INFO: FleurEosDenMatWorkChain finished. {num_ok}/{n_calcs} EOS calculations succeeded.')
        if failed_scale_factors:
            return self.exit_codes.ERROR_SUB_PROCESS_FAILED

    # -------------------------------------------------------------------------
    # Helper methods
    # -------------------------------------------------------------------------

    def _get_scf_run_inputs(self) -> AttributeDict:
        """Exposed scf inputs without the inpgen related ones – a fleurinp is provided instead."""
        scf_inputs = AttributeDict(self.exposed_inputs(FleurScfWorkChain, namespace='scf'))
        for key in ('structure', 'inpgen', 'calc_parameters', 'settings_inpgen', 'options_inpgen'):
            scf_inputs.pop(key, None)
        return scf_inputs

    def _record_error(self, error: str) -> None:
        """Report an error and add it to the errors of the output node."""
        self.report(error)
        self.ctx.errors.append(error)

    def _get_previous_stage_remote(self, stage: str, index: int) -> orm.RemoteData | None:
        """
        Return the remote folder of the previous stage ``<stage>_<index>`` to start from.

        Returns None if that stage was not submitted (because an earlier stage failed)
        or did not finish successfully. In the latter case an error is recorded.
        """
        node = self.ctx.get(f'{stage}_{index}')
        if node is None:
            return None
        if not node.is_finished_ok:
            stage_name = {'slow_start': 'slow start', 'ldau_stage': 'density matrix stage'}[stage]
            self._record_error(f'ERROR: EOS {stage_name} for scale factor {self.ctx.scale_factors[index]} did not '
                               f'finish successfully (exit_status={node.exit_status}), the volume is skipped')
            return None
        if stage == 'slow_start':
            return node.outputs.remote_folder
        return node.outputs.last_calc.remote_folder


# ---------------------------------------------------------------------------
# Module-level helpers and calcfunctions
# ---------------------------------------------------------------------------


def _scale_label(scale: float) -> str:
    """Link label under which eos_structures returns the structure for ``scale``."""
    return f'scale_{scale}'.replace('.', '_')


def _get_bulk_lattice_scale(xmltree, schema_dict) -> float:
    """
    Return the ``scale`` attribute of the bulk lattice of an inp.xml.

    :raises ValueError: if the inp.xml does not describe a bulk system with relative
                        atom positions, i.e. if rescaling the lattice would not
                        rescale the whole structure
    """
    from masci_tools.util.schema_dict_util import evaluate_attribute

    if not xmltree.xpath('/fleurInput/cell/bulkLattice'):
        raise ValueError('only bulk systems (bulkLattice) are supported')
    if xmltree.xpath('/fleurInput/atomGroups/atomGroup/absPos'):
        raise ValueError('absolute atom positions (absPos) are not supported')
    return float(evaluate_attribute(xmltree, schema_dict, 'scale', contains='bulkLattice', not_contains=['/a', 'c/']))


def _get_jspins(xmltree, schema_dict) -> int:
    """Return the number of spins of an inp.xml."""
    from masci_tools.util.schema_dict_util import evaluate_attribute

    return int(evaluate_attribute(xmltree, schema_dict, 'jspins'))


def _spin_channel_factor(jspins: int) -> float:
    """
    Factor between the density matrix FLEUR works with and the density matrix of a single
    spin channel, as used in the inputs and outputs of the workchain. For jspins=1 FLEUR
    uses the spin-summed density matrix.
    """
    return 2.0 if jspins == 1 else 1.0


def _scale_density_matrix_set(density_matrix_set: list[dict], factor: float) -> list[dict]:
    """
    Return a copy of a density matrix set (as created by _extract_density_matrix_set) with all
    matrices multiplied by ``factor``.

    The entries are written with 6 decimals, which keeps halving the 5-decimal values of
    out.xml exact.
    """
    if factor == 1.0:
        return density_matrix_set
    scaled = copy.deepcopy(density_matrix_set)
    for entry in scaled:
        dm = entry['densityMatrix']
        dm['matrix'] = [
            ' '.join(f'({float(real) * factor:+.6f},{float(imag) * factor:+.6f})'
                     for real, imag in _COMPLEX_TOKEN_RE.findall(row))
            for row in dm['matrix']
        ]
    return scaled


def _check_density_matrices(density_matrices: list[dict], ldau_species_info: list[dict], jspins: int) -> str | None:
    """
    Check that the density matrices (as read by _read_density_matrix_set) fit to the
    LDA+U species of the inp.xml.

    :returns: an error message or None if the density matrices are fine
    """
    ldau_l = {s['element']: s['l'] for s in ldau_species_info}
    dm_spins: dict[str, set] = {}
    for entry in density_matrices:
        element = entry['element']
        if element not in ldau_l:
            return (f'densityMatrices contains element {element}, which is not among '
                    f'the LDA+U elements {list(ldau_l)}')
        if entry['l'] != ldau_l[element]:
            return f'densityMatrices gives l={entry["l"]} for element {element}, but LDA+U is applied to l={ldau_l[element]}'
        dm_spins.setdefault(element, set()).add(entry['spin'])
    required_spins = {1, 2} if jspins == 2 else {1}
    for element, spins in dm_spins.items():
        if spins != required_spins:
            return (f'densityMatrices for element {element} has to contain exactly the spins '
                    f'{sorted(required_spins)} (jspins={jspins}), got {sorted(spins)}')
    return None


def _fit_eos(volumes: list, energies: list, natoms: int, initial_volume: float) -> dict:
    """
    Fit a Birch-Murnaghan equation of state to the successful points.

    :param volumes: cell volumes in A^3
    :param energies: total energies in eV per cell (None for failed points)
    :param natoms: number of atoms in the cell
    :param initial_volume: volume of the input structure in A^3

    :returns: dict with the fit status and, if fitted, the equilibrium volume (per cell),
              bulk modulus, its pressure derivative and the residuals. The key
              ``warnings`` holds a list of warnings about the fit.
    """
    points = sorted((v, e) for v, e in zip(volumes, energies) if e is not None)
    result = {
        'status': None,
        'type': 'Birch-Murnaghan',
        'numberOfPoints': len(points),
        'units': {
            'volume': 'A^3/cell',
            'bulkModulus': 'GPa'
        },
        'warnings': [],
    }
    # The fit is a cubic polynomial in V^(-2/3) and needs one point more than coefficients
    if len(points) < 5:
        result['status'] = f'insufficient_points ({len(points)} points, at least 5 needed)'
        return result

    vol_per_atom = np.array([p[0] for p in points]) / natoms
    en_per_atom = np.array([p[1] for p in points]) / natoms

    not_ok, indices = check_eos_energies(list(en_per_atom))
    if not_ok:
        result['warnings'].append(f'Abnormality in the total energies detected at the points {indices} '
                                  '(ordered by volume). Consider refining the basis set.')

    volume0, bulk_modulus0, bulk_deriv0, residuals0 = birch_murnaghan_fit(en_per_atom, vol_per_atom)
    if volume0 is None or any(isinstance(x, complex) for x in (volume0, bulk_modulus0, bulk_deriv0)):
        result['status'] = 'no_minimum_found'
        return result

    volume = float(volume0) * natoms
    result.update({
        'status': 'fitted',
        'volume': volume,
        'scaleFactor': volume / initial_volume,
        'bulkModulus': float(bulk_modulus0) * _EV_PER_A3_TO_GPA,
        'bulkDeriv': float(bulk_deriv0),
        'residuals': np.atleast_1d(residuals0).tolist(),
    })
    if not points[0][0] <= volume <= points[-1][0]:
        result['warnings'].append(f'Equilibrium volume {volume} A^3 lies outside the calculated range. '
                                  f'Consider rerunning around the scale factor {volume / initial_volume}.')
    return result


@cf
def _create_eos_nmmpmat_folder(fleurinp: FleurinpData, density_matrices: orm.Dict) -> orm.FolderData:
    """
    Create a FolderData containing the n_mmp_mat file for the given density matrices.

    The density matrices refer to a single spin channel. For jspins=1 they are multiplied
    by 2, since FLEUR uses the spin-summed density matrix in this case.

    The block layout of n_mmp_mat follows the LDA+U procedures in the inp.xml of
    ``fleurinp``. Each density matrix is set for all species of its element.
    Blocks without a given density matrix are set to zero.
    """
    from masci_tools.util.xml.xml_setters_nmmpmat import set_nmmpmat

    xmltree, schema_dict = fleurinp.load_inpxml()
    factor = _spin_channel_factor(_get_jspins(xmltree, schema_dict))
    nmmplines = None
    for entry in _read_density_matrix_set(density_matrices.get_dict()):
        species_names = xmltree.xpath('//atomSpecies/species[@element=$element]/@name', element=entry['element'])
        for species_name in species_names:
            nmmplines = set_nmmpmat(xmltree,
                                    nmmplines,
                                    schema_dict,
                                    species_name,
                                    entry['l'],
                                    entry['spin'],
                                    denmat=factor * entry['denmat'])

    folder = orm.FolderData()
    folder.base.repository.put_object_from_filelike(io.BytesIO('\n'.join(nmmplines).encode()), 'n_mmp_mat')
    return folder


@cf
def _create_eos_denmat_outputs(results: orm.Dict, **output_parameters) -> dict:
    """
    Create the output nodes of FleurEosDenMatWorkChain with provenance.

    :param results: the content of output_eos_denmat_wc_para
    :param output_parameters: output parameters of the last FLEUR calculation of each
                              successful volume, keyed by ``parameters_<index>`` with the
                              index of the volume

    :returns: output_eos_denmat_wc_para and the total energy (eV) and total magnetic
              moment (if available) of every volume as Float nodes with the keys
              ``total_energy_<index>`` and ``total_magnetization_<index>``
    """
    outputs = {'output_eos_denmat_wc_para': results.clone()}
    outputs['output_eos_denmat_wc_para'].label = 'output_eos_denmat_wc_para'
    outputs['output_eos_denmat_wc_para'].description = (
        'Results of a FleurEosDenMatWorkChain run: total energies, magnetic moments and '
        'density matrices vs. volume and the equation of state fit.')
    for key, parameters in output_parameters.items():
        index = key.split('_')[-1]
        outputs[f'total_energy_{index}'] = orm.Float(parameters['energy'])
        magnetization = parameters.get('total_magnetic_moment_cell')
        if magnetization is not None:
            outputs[f'total_magnetization_{index}'] = orm.Float(magnetization)
    return outputs
