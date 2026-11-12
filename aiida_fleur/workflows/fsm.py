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
Workchain for fixed spin moment (FSM) calculations with FLEUR.

Runs a series of SCF calculations with different fixed total spin moments
to map out the free energy vs. magnetisation curve.
"""
from __future__ import annotations

import copy
import io
import re

import numpy as np
from lxml import etree

from aiida import orm
from aiida.common import AttributeDict
from aiida.engine import WorkChain, ToContext, if_, calcfunction as cf

from aiida_fleur.calculation.fleur import FleurCalculation
from aiida_fleur.data.fleurinp import FleurinpData
from aiida_fleur.data.fleurinpmodifier import FleurinpModifier
from aiida_fleur.tools.common_fleur_wf import get_inputs_fleur, get_inputs_inpgen, test_and_get_codenode
from aiida_fleur.workflows.base_fleur import FleurBaseWorkChain
from aiida_fleur.workflows.scf import FleurScfWorkChain


# d-block and f-block atomic number ranges used to decide which l-channel gets LDA+U
_D_BLOCK_Z = set(range(21, 31)) | set(range(39, 49)) | set(range(72, 81)) | set(range(104, 113))
_F_BLOCK_Z = set(range(57, 72)) | set(range(89, 104))


class FleurFsmWorkChain(WorkChain):
    """
    Workchain for fixed spin moment (FSM) calculations.

    Starting from a crystal structure it:
      1. Runs inpgen to generate the FLEUR input with spin polarisation enabled
         (jspins=2) and zero initial magnetic moments (bmu=0).
      2. Creates one modified inp.xml per requested fixed-moment value by setting
         the ``fixed_moment`` attribute and adding zero-cost LDA+U (U=J=0) for
         every d- and f-shell species so that density matrices are produced.
      3. Optionally (slowStart) runs a FLEUR calculation with straight mixing
         for every fixed-moment value to obtain a stable starting density.
      4. Optionally (densityMatrices given) runs a first SCF stage per
         fixed-moment value with the provided density matrices kept fixed
         (U=1 eV, linear density matrix mixing with mixing parameter 0.0,
         density convergence 0.001). Local orbitals in the LDA+U l channel with
         the main quantum number of the LAPW basis or higher are removed in this stage.
      5. Submits the resulting SCF calculations in parallel. If density matrices
         were given, they start from the density of the first stage with U=0,
         linear density matrix mixing with mixing parameter 1.0, the default
         convergence criterion and the original local orbitals.
      6. Collects free energies, both spin Fermi energies, density matrices and
         SCF UUIDs into the ``output_fsm_wc_para`` output node.
      7. If the lowest energy is not at the boundary of the calculated fixed
         moments, fits a 4th degree polynomial to E(M) and adds the fit, its
         quality and the differential spin susceptibility at the fitted minimum
         (from the curvature and from the Fermi energy splitting) as ``fsmFit``.

    Inputs
    ------
    scf.*         : exposed inputs of FleurScfWorkChain
                    Required: scf.structure, scf.inpgen, scf.fleur
                    Optional: scf.calc_parameters (kpt grid etc.), scf.wf_parameters,
                              scf.settings, scf.options
    wf_parameters : Dict, optional
                    Keys:
                      fsmList  – list of fixed spin moment values (mu_B).
                                 Final FSM = magOffset + value.
                      magOffset – float added to every fsmList entry (default 0.0).
                      slowStart – if True, first perform 150 FLEUR iterations with
                                  straight mixing (mixing parameter 0.02) for every
                                  FSM value and only afterwards continue with the
                                  otherwise set mixing scheme (default False).
    inpgenCompRes : Dict, optional
                    Compute resources for the inpgen step (overrides scf.options).
    densityMatrices : Dict, optional
                    Starting density matrices, applied to every fixed-moment value.
                    Same format as one entry of ``densityMatrices`` in
                    ``output_fsm_wc_para``: ``{'densityMatrixSet': [{'densityMatrix':
                    {'element': ..., 'l': ..., 'spin': ..., 'matrix': [...]}}, ...]}``
                    where ``matrix`` holds 2l+1 rows of 2l+1 ``(real,imag)`` tokens.
                    Each matrix is applied to all LDA+U species of the given chemical
                    element. Both spins have to be given for every listed element.
    """

    _workflowversion = '0.7.0'

    _default_wf_para = {
        'fsmList': [-0.1, 0.0, 0.1],
        'magOffset': 0.0,
        'slowStart': False,
    }

    # Mixing setup of the slowStart pre-run
    _slow_start_itmax = 150
    _slow_start_alpha = 0.02

    # Setup of the first SCF stage if density matrices are provided
    _ldau_stage_u = 1.0  # eV
    _ldau_stage_mix_param = 0.0  # density matrix stays fixed
    _ldau_stage_density_converged = 0.001
    # The density matrix is fixed in this stage, so its in/out distance does not
    # converge. Only the charge density convergence is checked.
    _ldau_stage_nmmp_converged = 1.0e10
    # Linear density matrix mixing parameter of the second stage if density matrices are provided
    _final_stage_mix_param = 1.0

    _default_options = {
        'resources': {
            'num_machines': 1,
            'num_mpiprocs_per_machine': 1
        },
        'max_wallclock_seconds': 2 * 60 * 60,
        'queue_name': '',
        'withmpi': False,
    }

    @classmethod
    def define(cls, spec):
        super().define(spec)
        spec.expose_inputs(FleurScfWorkChain,
                           namespace='scf',
                           namespace_options={
                               'required': True,
                               'populate_defaults': False
                           })
        spec.input('wf_parameters', valid_type=orm.Dict, required=False)
        spec.input('inpgenCompRes', valid_type=orm.Dict, required=False)
        spec.input('densityMatrices', valid_type=orm.Dict, required=False)

        spec.outline(
            cls.start,
            cls.run_inpgen,
            cls.adapt_inputs,
            if_(cls.slow_start_needed)(cls.run_slow_start),
            if_(cls.ldau_stage_needed)(cls.run_ldau_stage),
            cls.run_fsm_calcs,
            cls.get_results,
        )

        spec.output('output_fsm_wc_para', valid_type=orm.Dict)

        # exit codes
        spec.exit_code(230, 'ERROR_INVALID_INPUT_PARAM', message='Invalid workchain parameters.')
        spec.exit_code(231, 'ERROR_INVALID_INPUT_CONFIG', message='Invalid input configuration.')
        spec.exit_code(233,
                       'ERROR_INVALID_CODE_PROVIDED',
                       message='Invalid code node specified, check inpgen and fleur code nodes.')
        spec.exit_code(235, 'ERROR_CHANGING_FLEURINPUT_FAILED', message='Input file modification failed.')
        spec.exit_code(236, 'ERROR_INVALID_INPUT_FILE', message='Input file was corrupted after modifications.')
        spec.exit_code(360, 'ERROR_INPGEN_CALCULATION_FAILED', message='Inpgen calculation failed.')
        spec.exit_code(370, 'ERROR_ALL_FSM_CALCS_FAILED', message='All FSM SCF calculations failed.')

    # -------------------------------------------------------------------------
    # Workchain steps
    # -------------------------------------------------------------------------

    def start(self):
        """Initialise context and validate wf_parameters."""
        self.report(f'INFO: started FleurFsmWorkChain version {self._workflowversion}')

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
            error = f'ERROR: input wf_parameters for FleurFsmWorkChain contains extra keys: {extra_keys}'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_PARAM

        for key, val in wf_default.items():
            wf_dict.setdefault(key, val)
        self.ctx.wf_dict = wf_dict

        # Build the actual list of fixed moments to compute
        fsm_list = [wf_dict['magOffset'] + v for v in wf_dict['fsmList']]
        self.ctx.fsm_values = fsm_list

        # Validate codes
        scf_inputs = self.inputs.scf
        if 'inpgen' not in scf_inputs:
            error = 'ERROR: scf.inpgen code is required for the FSM workchain'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_CONFIG
        if 'structure' not in scf_inputs:
            error = 'ERROR: scf.structure is required for the FSM workchain'
            self.report(error)
            return self.exit_codes.ERROR_INVALID_INPUT_CONFIG
        if 'fleur' not in scf_inputs:
            error = 'ERROR: scf.fleur code is required for the FSM workchain'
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

        # Inpgen compute resources: explicit inpgenCompRes beats scf.options
        if 'inpgenCompRes' in self.inputs:
            self.ctx.inpgen_options = self.inputs.inpgenCompRes.get_dict()
        elif 'options' in scf_inputs:
            base_options = scf_inputs.options.get_dict()
            self.ctx.inpgen_options = {
                'resources': base_options.get('resources', self._default_options['resources']),
                'max_wallclock_seconds': base_options.get('max_wallclock_seconds',
                                                          self._default_options['max_wallclock_seconds']),
                'queue_name': base_options.get('queue_name', ''),
                'withmpi': False,
            }
        else:
            self.ctx.inpgen_options = copy.deepcopy(self._default_options)

        # Check the format of the provided density matrices. The species are
        # checked in adapt_inputs once the inp.xml is known.
        if 'densityMatrices' in self.inputs:
            try:
                _read_density_matrix_set(self.inputs.densityMatrices.get_dict())
            except (ValueError, KeyError, TypeError) as exc:
                error = f'ERROR: input densityMatrices is invalid: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_PARAM

    def run_inpgen(self):
        """
        Run the FLEUR input generator.

        Augments the user-provided calc_parameters with:
          - comp.jspins = 2          (activate spin polarisation)
          - atom<i>.z  = <Z>        (atomic number, required by inpgen)
          - atom<i>.bmu = 0.0       (start from a non-magnetic reference density)
        One &atom entry per species is written; for a single-species structure
        the key is 'atom', for multi-species 'atom0', 'atom1', …
        Keeps any kpt specification already present in calc_parameters.
        """
        from masci_tools.util.constants import ATOMIC_NUMBERS

        scf_inputs = self.inputs.scf
        structure = scf_inputs.structure
        inpgen_code = scf_inputs.inpgen

        # Build calc_parameters for inpgen
        if 'calc_parameters' in scf_inputs:
            params_dict = scf_inputs.calc_parameters.get_dict()
        else:
            params_dict = {}

        # Ensure spin-polarised run
        comp = params_dict.setdefault('comp', {})
        comp['jspins'] = 2

        # Build one &atom entry per species with z (required) and bmu=0.0.
        # For a single kind the key is 'atom'; for multiple kinds 'atom0', 'atom1', …
        # Any existing per-species settings from calc_parameters are preserved;
        # z and bmu are always overwritten to ensure correctness.
        kinds = structure.kinds
        n_kinds = len(kinds)
        # Remove a z-less catch-all 'atom' entry if we are about to write per-species ones
        if n_kinds > 1 and 'atom' in params_dict and 'z' not in params_dict['atom']:
            del params_dict['atom']
        for i, kind in enumerate(kinds):
            element = kind.symbols[0]
            z = ATOMIC_NUMBERS.get(element, 0)
            atom_key = 'atom' if n_kinds == 1 else f'atom{i}'
            atom_entry = params_dict.setdefault(atom_key, {})
            atom_entry['z'] = z
            atom_entry['bmu'] = 0.0

        params = orm.Dict(params_dict)

        settings = scf_inputs.get('settings', None)

        label = 'fsm: inpgen'
        description = f'Inpgen for FSM workflow on {structure.get_formula()}'

        inputs_build = get_inputs_inpgen(structure,
                                         inpgen_code,
                                         self.ctx.inpgen_options,
                                         label,
                                         description,
                                         settings=settings,
                                         params=params)

        self.report('INFO: submitting inpgen')
        future = self.submit(inputs_build)
        return ToContext(inpgen=future)

    def adapt_inputs(self):
        """
        Create one FleurinpData per requested FSM value.

        For each value in self.ctx.fsm_values:
          - set ``fixed_moment`` in the magnetism tag
          - add U=J=0 LDA+U for every d-shell species (l=2) and
            every f-shell species (l=3) so that density matrices are written

        The list of species that received LDA+U is stored in
        self.ctx.ldau_species_info for later use in get_results.

        If densityMatrices are provided, a second FleurinpData per FSM value is
        created for the first SCF stage (self.ctx.ldau_fleurinps). It contains
        the density matrices as n_mmp_mat file, U=1 eV for the species with a
        given density matrix and linear density matrix mixing with mixing
        parameter 0.0. For these species the local orbitals in the LDA+U l channel
        with the same or a higher main quantum number than the LAPW basis of that
        channel are removed. For the second stage a third FleurinpData per FSM value
        is created (self.ctx.final_fleurinps): the inp.xml without these changes, i.e.,
        with U=0 and the original local orbitals, but with linear density matrix
        mixing with mixing parameter 1.0.
        """
        if not self.ctx.inpgen.is_finished_ok:
            error = 'ERROR: inpgen calculation failed'
            self.report(error)
            self.ctx.errors.append(error)
            return self.exit_codes.ERROR_INPGEN_CALCULATION_FAILED

        base_fleurinp = self.ctx.inpgen.outputs.fleurinp

        # Determine which species carry d or f electrons
        ldau_species_info = self._get_ldau_species_info(base_fleurinp)
        self.ctx.ldau_species_info = ldau_species_info
        self.report(f'INFO: LDA+U will be added for species: '
                    f'{[s["name"] for s in ldau_species_info]}')

        # LDA+U species (with their l) of the elements for which density matrices are provided
        dm_species = {}
        if 'densityMatrices' in self.inputs:
            density_matrices = _read_density_matrix_set(self.inputs.densityMatrices.get_dict())
            ldau_l = {s['element']: s['l'] for s in ldau_species_info}
            dm_spins = {}
            for entry in density_matrices:
                element = entry['element']
                if element not in ldau_l:
                    error = (f'ERROR: densityMatrices contains element {element}, which is not among '
                             f'the LDA+U elements {list(ldau_l)}')
                    self.report(error)
                    return self.exit_codes.ERROR_INVALID_INPUT_PARAM
                if entry['l'] != ldau_l[element]:
                    error = (f'ERROR: densityMatrices gives l={entry["l"]} for element {element}, '
                             f'but LDA+U is applied to l={ldau_l[element]}')
                    self.report(error)
                    return self.exit_codes.ERROR_INVALID_INPUT_PARAM
                dm_spins.setdefault(element, set()).add(entry['spin'])
            for element, spins in dm_spins.items():
                if spins != {1, 2}:
                    error = f'ERROR: densityMatrices for element {element} has to contain spin 1 and 2'
                    self.report(error)
                    return self.exit_codes.ERROR_INVALID_INPUT_PARAM
            dm_species = {s['name']: s['l'] for s in ldau_species_info if s['element'] in dm_spins}

        fleurinps = {}
        for i, fsm_val in enumerate(self.ctx.fsm_values):
            fleurmode = FleurinpModifier(base_fleurinp)

            # Set the fixed total spin moment (in mu_B)
            try:
                fleurmode.set_inpchanges({'fixed_moment': fsm_val})
            except (ValueError, KeyError) as exc:
                error = (f'ERROR: Setting fixed_moment={fsm_val} failed: {exc}')
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            # Add zero-cost LDA+U so that density matrices are tracked
            for species_info in ldau_species_info:
                try:
                    fleurmode.set_species(
                        species_info['name'],
                        {'ldaU': {
                            'l': species_info['l'],
                            'U': 0.0,
                            'J': 0.0,
                            'l_amf': False,
                        }},
                        create=True,
                    )
                except (ValueError, KeyError) as exc:
                    error = (f'ERROR: Adding LDA+U to species {species_info["name"]} failed: {exc}')
                    self.report(error)
                    return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            # Validate
            try:
                fleurmode.show(display=False, validate=True)
            except etree.DocumentInvalid:
                error = f'ERROR: Modified inp.xml for FSM={fsm_val} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except ValueError as exc:
                error = (f'ERROR: Inp.xml modification for FSM={fsm_val} could not be applied: {exc}')
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            fleurinps[f'fleurinp_{i}'] = fleurmode.freeze()

        self.ctx.fleurinps = fleurinps
        self.report(f'INFO: prepared {len(fleurinps)} FleurinpData nodes for FSM calculations')

        if not dm_species:
            return

        # The n_mmp_mat layout only depends on the LDA+U species, so it is the same for all FSM values
        nmmp_folder = _create_nmmpmat_folder(fleurinps['fleurinp_0'], self.inputs.densityMatrices)

        # Local orbitals to remove in the first stage. They only differ between the FSM values in
        # the fixed moment, so they are determined once.
        xmltree, _ = fleurinps['fleurinp_0'].load_inpxml()
        lo_removals = _get_lapw_shell_los(xmltree, dm_species)
        for removal in lo_removals:
            info = f'INFO: removing local orbital in the density matrix stage: {removal["description"]}'
            self.report(info)
            self.ctx.info.append(info)

        ldau_fleurinps = {}
        for i, fsm_val in enumerate(self.ctx.fsm_values):
            fleurmode = FleurinpModifier(fleurinps[f'fleurinp_{i}'])
            try:
                for name, l_val in sorted(dm_species.items()):
                    fleurmode.set_species(
                        name, {'ldaU': {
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
                error = f'ERROR: inp.xml of the density matrix stage for FSM={fsm_val} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Setting up the density matrix stage for FSM={fsm_val} failed: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            ldau_fleurinps[f'fleurinp_{i}'] = fleurmode.freeze()

        self.ctx.ldau_fleurinps = ldau_fleurinps
        self.report(f'INFO: prepared density matrix stage inputs (U={self._ldau_stage_u} eV) '
                    f'for species {sorted(dm_species)}')

        # Second stage: original inp.xml with linear density matrix mixing
        final_fleurinps = {}
        for i, fsm_val in enumerate(self.ctx.fsm_values):
            fleurmode = FleurinpModifier(fleurinps[f'fleurinp_{i}'])
            try:
                fleurmode.set_inpchanges({'l_linmix': True, 'mixParam': self._final_stage_mix_param})
                fleurmode.show(display=False, validate=True)
            except etree.DocumentInvalid:
                error = f'ERROR: inp.xml of the second stage for FSM={fsm_val} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Setting up the second stage for FSM={fsm_val} failed: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            final_fleurinps[f'fleurinp_{i}'] = fleurmode.freeze()

        self.ctx.final_fleurinps = final_fleurinps

    def slow_start_needed(self):
        """Check whether the straight-mixing pre-runs should be performed."""
        return self.ctx.wf_dict['slowStart']

    def run_slow_start(self):
        """
        Submit one FleurBaseWorkChain per fixed-moment value that performs
        ``_slow_start_itmax`` iterations with straight mixing and mixing
        parameter ``_slow_start_alpha``.

        The resulting charge densities are used as starting point for the
        following SCF stage, which uses the inp.xml without these changes and
        hence the otherwise set mixing scheme. If densityMatrices are provided,
        the slow start is based on the inp.xml of the density matrix stage.
        """
        scf_inputs = self.inputs.scf

        if 'wf_parameters' in scf_inputs:
            scf_wf_dict = scf_inputs.wf_parameters.get_dict()
        else:
            scf_wf_dict = {}
        scf_wf_default = FleurScfWorkChain._default_wf_para
        if self.ldau_stage_needed():
            base_fleurinps = self.ctx.ldau_fleurinps
            density_converged = self._ldau_stage_density_converged
        else:
            base_fleurinps = self.ctx.fleurinps
            density_converged = scf_wf_dict.get('density_converged', scf_wf_default['density_converged'])
        add_comp_para = {**scf_wf_default['add_comp_para'], **scf_wf_dict.get('add_comp_para', {})}

        # Same options handling as in FleurScfWorkChain
        options = copy.deepcopy(FleurScfWorkChain._default_options)
        if 'options' in scf_inputs:
            options.update(scf_inputs.options.get_dict())

        futures = {}
        for i, fsm_val in enumerate(self.ctx.fsm_values):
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
                error = f'ERROR: Slow start inp.xml for FSM={fsm_val} did not validate'
                self.report(error)
                return self.exit_codes.ERROR_INVALID_INPUT_FILE
            except (ValueError, KeyError) as exc:
                error = f'ERROR: Slow start inp.xml modification for FSM={fsm_val} could not be applied: {exc}'
                self.report(error)
                return self.exit_codes.ERROR_CHANGING_FLEURINPUT_FAILED

            inputs_builder = get_inputs_fleur(scf_inputs.fleur,
                                              None,
                                              fleurmode.freeze(),
                                              copy.deepcopy(options),
                                              label=f'fsm_slow_start_{i}',
                                              description=('FSM slow start (straight mixing) for '
                                                           f'fixed_moment={fsm_val:.4f} mu_B'),
                                              add_comp_para=add_comp_para)
            futures[f'slow_start_{i}'] = self.submit(FleurBaseWorkChain, **inputs_builder)

        self.report(f'INFO: submitted {len(futures)} FSM slow start calculations '
                    f'({self._slow_start_itmax} iterations of straight mixing, alpha={self._slow_start_alpha})')
        return ToContext(**futures)

    def ldau_stage_needed(self):
        """Check whether the first SCF stage with fixed density matrices should be performed."""
        return 'densityMatrices' in self.inputs

    def run_ldau_stage(self):
        """
        Submit the first SCF stage with fixed density matrices: one
        FleurScfWorkChain per fixed-moment value with U=1 eV for the species
        with given density matrices, linear density matrix mixing with mixing
        parameter 0.0 and a density convergence criterion of 0.001.

        If slowStart is set, each SCF starts from the charge density of the
        corresponding slow start calculation.
        """
        scf_inputs = self._get_scf_run_inputs()

        if 'wf_parameters' in scf_inputs:
            ldau_wf_dict = scf_inputs.wf_parameters.get_dict()
        else:
            ldau_wf_dict = {}
        ldau_wf_dict.update({
            'mode': 'density',
            'density_converged': self._ldau_stage_density_converged,
            'nmmp_converged': self._ldau_stage_nmmp_converged,
        })
        ldau_wf_parameters = orm.Dict(_keep_linear_density_matrix_mixing(ldau_wf_dict))

        futures = {}
        for i, fsm_val in enumerate(self.ctx.fsm_values):
            scf_run_inputs = AttributeDict(scf_inputs)
            scf_run_inputs.fleurinp = self.ctx.ldau_fleurinps[f'fleurinp_{i}']
            scf_run_inputs.wf_parameters = ldau_wf_parameters

            if self.ctx.wf_dict['slowStart']:
                remote = self._get_previous_stage_remote('slow_start', i, fsm_val)
                if remote is None:
                    continue
                scf_run_inputs.remote_data = remote

            future = self.submit(FleurScfWorkChain, **scf_run_inputs)
            future.label = f'fsm_ldau_stage_{i}'
            future.description = (f'FSM SCF with fixed density matrices (U={self._ldau_stage_u} eV) '
                                  f'for fixed_moment={fsm_val:.4f} mu_B')
            futures[f'ldau_stage_{i}'] = future

        self.report(f'INFO: submitted {len(futures)} FSM SCF calculations with fixed density matrices')
        return ToContext(**futures)

    def run_fsm_calcs(self):
        """
        Submit one FleurScfWorkChain per fixed-moment value in parallel.

        If densityMatrices are provided, each SCF starts from the charge
        density of the corresponding density matrix stage and uses linear
        density matrix mixing with mixing parameter 1.0, otherwise if
        slowStart is set from the corresponding slow start calculation.
        FSM values whose previous stage failed are skipped.
        """
        scf_inputs = self._get_scf_run_inputs()

        if self.ldau_stage_needed():
            previous_stage = 'ldau_stage'
            fleurinps = self.ctx.final_fleurinps
            if 'wf_parameters' in scf_inputs:
                final_wf_dict = scf_inputs.wf_parameters.get_dict()
            else:
                final_wf_dict = {}
            scf_inputs.wf_parameters = orm.Dict(_keep_linear_density_matrix_mixing(final_wf_dict))
        elif self.ctx.wf_dict['slowStart']:
            previous_stage = 'slow_start'
            fleurinps = self.ctx.fleurinps
        else:
            previous_stage = None
            fleurinps = self.ctx.fleurinps

        futures = {}
        for i, fsm_val in enumerate(self.ctx.fsm_values):
            scf_run_inputs = AttributeDict(scf_inputs)
            scf_run_inputs.fleurinp = fleurinps[f'fleurinp_{i}']

            if previous_stage is not None:
                remote = self._get_previous_stage_remote(previous_stage, i, fsm_val)
                if remote is None:
                    continue
                # Only the charge density (and density matrix) is taken over,
                # the mixing setup and U values come from fleurinp
                scf_run_inputs.remote_data = remote

            future = self.submit(FleurScfWorkChain, **scf_run_inputs)
            future.label = f'fsm_scf_{i}'
            future.description = f'FSM SCF for fixed_moment={fsm_val:.4f} mu_B'
            futures[f'scf_{i}'] = future

        self.report(f'INFO: submitted {len(futures)} FSM SCF calculations')
        return ToContext(**futures)

    def get_results(self):
        """
        Collect results from all FSM SCF calculations into output_fsm_wc_para.

        For each calculation extracts:
          - free energy (eV) from the last FleurCalculation output_parameters
          - spin-up and spin-down Fermi energies (eV) by re-parsing out.xml
          - density matrices from the n_mmp_mat file in the retrieved folder
          - the UUID of the FleurScfWorkChain node

        If the lowest energy lies between the boundaries of the calculated fixed
        moments, E(M) is fitted and the differential spin susceptibility at the
        fitted minimum is added (``fsmFit``, see _analyze_fsm_curve).
        """
        n_calcs = len(self.ctx.fsm_values)

        fsm_list_out = []
        free_energies = []
        fermi_energies_up = []
        fermi_energies_down = []
        density_matrices = []
        scf_uuids = []
        slow_start_uuids = []
        ldau_stage_uuids = []

        num_failed = 0

        for i, fsm_val in enumerate(self.ctx.fsm_values):
            if self.ctx.wf_dict['slowStart']:
                slow_start_uuids.append(self.ctx[f'slow_start_{i}'].uuid)
            if self.ldau_stage_needed():
                ldau_stage = self.ctx.get(f'ldau_stage_{i}')
                ldau_stage_uuids.append(ldau_stage.uuid if ldau_stage is not None else None)

            if f'scf_{i}' not in self.ctx:
                # Not submitted because a previous stage failed
                scf_uuids.append(None)
                num_failed += 1
                continue

            scf_wc = self.ctx[f'scf_{i}']
            scf_uuids.append(scf_wc.uuid)

            if not scf_wc.is_finished_ok:
                warning = (f'WARNING: FSM SCF for fixed_moment={fsm_val:.4f} did not finish '
                           f'successfully (exit_status={scf_wc.exit_status}). '
                           'Skipping this point.')
                self.report(warning)
                self.ctx.warnings.append(warning)
                num_failed += 1
                continue

            # --- Free energy ---
            free_energy = None
            try:
                out_params = scf_wc.outputs.last_calc.output_parameters.get_dict()
                # 'energy' is the free energy in eV (converted from Hartree by the parser)
                free_energy = out_params.get('energy', None)
                if free_energy is None:
                    # Fall back to Hartree value and convert manually
                    energy_htr = out_params.get('energy_hartree', None)
                    if energy_htr is not None:
                        free_energy = energy_htr * 27.21138602
            except Exception as exc:  # pylint: disable=broad-except
                self.report(f'WARNING: Could not extract free energy for FSM={fsm_val:.4f}: {exc}')

            retrieved = scf_wc.outputs.last_calc.retrieved

            # Parse out.xml once with lxml; use XPath for Fermi energies and density matrices.
            outxml_tree = None
            try:
                with retrieved.open(FleurCalculation._OUTXML_FILE_NAME, 'rb') as outxml_file:
                    outxml_tree = etree.parse(outxml_file)
            except Exception as exc:  # pylint: disable=broad-except
                self.report(f'WARNING: Could not parse out.xml for FSM={fsm_val:.4f}: {exc}')

            # --- Fermi energies for both spin channels ---
            # For FSM calculations FLEUR writes a FixedTotalMoment element inside each
            # iteration block with fermiEnergyUp and fermiEnergyDown attributes (in Htr).
            # masci-tools has no dedicated parse task for this element.
            ef_up = None
            ef_down = None
            if outxml_tree is not None:
                try:
                    htr_to_ev = 27.21138602
                    last_ftm = outxml_tree.xpath('//iteration[last()]/FixedTotalMoment')
                    if last_ftm:
                        ef_up = float(last_ftm[0].get('fermiEnergyUp')) * htr_to_ev
                        ef_down = float(last_ftm[0].get('fermiEnergyDown')) * htr_to_ev
                    else:
                        self.report(f'WARNING: FixedTotalMoment element not found in out.xml '
                                    f'for FSM={fsm_val:.4f}')
                except Exception as exc:  # pylint: disable=broad-except
                    self.report(f'WARNING: Could not extract Fermi energies for FSM={fsm_val:.4f}: {exc}')

            # --- Density matrices from ldaUDensityMatrix in last iteration ---
            density_matrix_set = []
            if outxml_tree is not None:
                try:
                    density_matrix_set = _extract_density_matrix_set(outxml_tree,
                                                                      self.ctx.ldau_species_info)
                except Exception as exc:  # pylint: disable=broad-except
                    self.report(f'WARNING: Could not extract density matrices for FSM={fsm_val:.4f}: {exc}')

            # Collect
            fsm_list_out.append(fsm_val)
            free_energies.append(free_energy)
            fermi_energies_up.append(ef_up)
            fermi_energies_down.append(ef_down)
            density_matrices.append({'densityMatrixSet': density_matrix_set})

        if num_failed == n_calcs:
            error = 'ERROR: All FSM SCF calculations failed'
            self.report(error)
            self.ctx.errors.append(error)
            return self.exit_codes.ERROR_ALL_FSM_CALCS_FAILED

        fsm_fit = _analyze_fsm_curve(fsm_list_out, free_energies, fermi_energies_up, fermi_energies_down)
        if fsm_fit['status'] == 'fitted':
            self.report(f'INFO: E(M) fit minimum at M={fsm_fit["minimumMagnetization"]:.4f} mu_B, relative RMS '
                        f'residual {fsm_fit["relativeRmsResidual"]:.2e}, susceptibility '
                        f'{fsm_fit.get("differentialSusceptibilityFromCurvature")} (curvature), '
                        f'{fsm_fit.get("differentialSusceptibilityFromFermiSplitting")} (Fermi energies) mu_B/T')
            if ('differentialSusceptibilityFromCurvature' not in fsm_fit or
                    'differentialSusceptibilityFromFermiSplitting' not in fsm_fit):
                warning = ('WARNING: E(M) or Fermi energy splitting fit of insufficient quality, '
                           'susceptibilities are only given for good fits')
                self.report(warning)
                self.ctx.warnings.append(warning)
        else:
            info = f'INFO: no E(M) fit performed: {fsm_fit["status"]}'
            self.report(info)
            self.ctx.info.append(info)

        out_dict = {
            'workflow_name': self.__class__.__name__,
            'workflow_version': self._workflowversion,
            'fsmList': fsm_list_out,
            'freeEnergiesList': free_energies,
            'fermiEnergiesUp': fermi_energies_up,
            'fermiEnergiesDown': fermi_energies_down,
            'fsmFit': fsm_fit,
            'densityMatrices': density_matrices,
            'scfUUIDs': scf_uuids,
            'slowStart': self.ctx.wf_dict['slowStart'],
            'slowStartUUIDs': slow_start_uuids,
            'densityMatricesProvided': self.ldau_stage_needed(),
            'ldauStageUUIDs': ldau_stage_uuids,
            'info': self.ctx.info,
            'warnings': self.ctx.warnings,
            'errors': self.ctx.errors,
        }

        out_node = _save_fsm_output_node(orm.Dict(out_dict))
        output_node = out_node['output_fsm_wc_para']
        output_node.label = 'output_fsm_wc_para'
        output_node.description = ('Results of a FleurFsmWorkChain run: free energies, '
                                   'Fermi energies and density matrices vs. fixed spin moment.')
        self.out('output_fsm_wc_para', output_node)
        self.report(f'INFO: FleurFsmWorkChain finished. '
                    f'{n_calcs - num_failed}/{n_calcs} FSM calculations succeeded.')

    # -------------------------------------------------------------------------
    # Helper methods
    # -------------------------------------------------------------------------

    def control_end_wc(self, errormsg):
        """Controlled shutdown: log the error and append to ctx.errors."""
        self.report(errormsg)
        self.ctx.errors.append(errormsg)

    def _get_scf_run_inputs(self) -> AttributeDict:
        """Exposed scf inputs without the inpgen related ones – a fleurinp is provided instead."""
        scf_inputs = AttributeDict(self.exposed_inputs(FleurScfWorkChain, namespace='scf'))
        scf_inputs.pop('structure', None)
        scf_inputs.pop('inpgen', None)
        scf_inputs.pop('calc_parameters', None)
        scf_inputs.pop('settings', None)
        return scf_inputs

    def _get_previous_stage_remote(self, stage: str, index: int, fsm_val: float) -> orm.RemoteData | None:
        """
        Return the remote folder of the previous stage ``<stage>_<index>`` to start from.

        Returns None if that stage was not submitted (because an earlier stage failed)
        or did not finish successfully. In the latter case a warning is recorded.
        """
        node = self.ctx.get(f'{stage}_{index}')
        if node is None:
            return None
        if not node.is_finished_ok:
            stage_name = {'slow_start': 'slow start', 'ldau_stage': 'density matrix stage'}[stage]
            warning = (f'WARNING: FSM {stage_name} for fixed_moment={fsm_val:.4f} did not finish '
                       f'successfully (exit_status={node.exit_status}). Skipping this point.')
            self.report(warning)
            self.ctx.warnings.append(warning)
            return None
        if stage == 'slow_start':
            return node.outputs.remote_folder
        return node.outputs.last_calc.remote_folder

    @staticmethod
    def _get_ldau_species_info(fleurinp: FleurinpData) -> list[dict]:
        """
        Inspect the FleurinpData to find species that carry d or f electrons
        and return the information needed to add LDA+U and later parse
        density matrices.

        Returns a list of dicts with keys: name, element, l, atom_type_index.
        """
        from masci_tools.util.constants import ATOMIC_NUMBERS

        inp_dict = fleurinp.inp_dict
        atom_species_block = inp_dict.get('atomSpecies', {})
        if isinstance(atom_species_block, list):
            # masci-tools returns atomSpecies as a flat list of atomType dicts
            atom_types = atom_species_block
        else:
            atom_types = atom_species_block.get('atomType', [])
            if isinstance(atom_types, dict):
                atom_types = [atom_types]

        ldau_species = []
        for idx, atom_type in enumerate(atom_types):
            name = atom_type.get('name', '')
            element = atom_type.get('element', '')
            z = ATOMIC_NUMBERS.get(element, 0)

            if z in _F_BLOCK_Z:
                l_channel = 3
            elif z in _D_BLOCK_Z:
                l_channel = 2
            else:
                continue  # not a d- or f-block element

            ldau_species.append({
                'name': name,
                'element': element,
                'l': l_channel,
                'atom_type_index': idx + 1,  # 1-based, matches FLEUR convention
            })

        return ldau_species


# ---------------------------------------------------------------------------
# Module-level helpers and calcfunctions
# ---------------------------------------------------------------------------


def _extract_density_matrix_set(tree, ldau_species_info: list[dict]) -> list[dict]:
    """
    Extract density matrices from the last SCF iteration of an already-parsed out.xml tree.

    FLEUR writes the density matrices as ``ldaUDensityMatrix/densityMatrixFor``
    elements inside each iteration block.  Each ``densityMatrixFor`` element
    carries ``spin``, ``atomType``, ``uIndex``, ``l``, ``U``, ``J`` attributes
    and n² space-separated ``(real,imag)`` complex numbers as text content
    (the n×n density matrix in row-major order, where n = 2*l+1).

    Returns an empty list if no density matrix data is found.
    """
    # Build maps from atom-type index to species name and element for the output dict
    atom_type_to_species = {s['atom_type_index']: s['name'] for s in ldau_species_info}
    atom_type_to_element = {s['atom_type_index']: s['element'] for s in ldau_species_info}

    # densityMatrixFor elements from the last iteration only
    dm_elements = tree.xpath('//iteration[last()]/ldaUDensityMatrix/densityMatrixFor')

    if not dm_elements:
        return []

    density_matrix_set = []
    for elem in dm_elements:
        spin = int(elem.get('spin'))
        atom_type = int(elem.get('atomType'))
        l_val = int(elem.get('l'))
        species_name = atom_type_to_species.get(atom_type, f'atomType{atom_type}')

        # Text contains n×n "(real,imag)" tokens where n = 2*l+1
        n = 2 * l_val + 1
        tokens = (elem.text or '').split()
        matrix_rows = [' '.join(tokens[row * n:(row + 1) * n]) for row in range(n)]

        density_matrix_set.append({
            'densityMatrix': {
                'atomTypeIndex': atom_type,
                'element': atom_type_to_element.get(atom_type),
                'l': l_val,
                'matrix': matrix_rows,
                'species': species_name,
                'spin': spin,
            }
        })

    return density_matrix_set


def _keep_linear_density_matrix_mixing(scf_wf_dict: dict) -> dict:
    """
    Adapt FleurScfWorkChain wf_parameters such that the linear density matrix mixing
    set in the inp.xml is kept for all FLEUR runs of the SCF.

    ``initial_ldau_straight_mixing`` would overwrite the mixing parameter for the first
    run and switch the linear density matrix mixing off for the following runs.
    """
    scf_wf_dict = dict(scf_wf_dict)
    scf_wf_dict['initial_ldau_straight_mixing'] = False
    if not scf_wf_dict.get('initial_straight_mixing', False):
        # Only allowed by FleurScfWorkChain together with a straight mixing option
        scf_wf_dict['straight_iterations'] = None
    return scf_wf_dict


# Bohr magneton in eV/T
_MU_B_EV_PER_T = 5.7883818060e-5
# Polynomial degree for the E(M) fit; the Fermi energy splitting (dE/dM) is fitted one degree lower
_FSM_FIT_DEGREE = 4
# A fit is considered good if its RMS residual is at most this fraction of the range of the fitted
# values. Smooth FSM curves give <= 3e-3, curves with outliers or jumps between solutions >= 1.3e-2.
_FSM_FIT_MAX_RELATIVE_RMS = 1.0e-2


def _analyze_fsm_curve(magnetizations: list, energies: list, fermi_up: list, fermi_down: list) -> dict:
    """
    Analyse the E(M) curve of an FSM series.

    If the lowest energy lies between the boundaries of the calculated fixed moments,
    a 4th degree polynomial E(M) = sum_k c_k (M - M_ref)^k is fitted to all points and
    the differential spin susceptibility chi = dM/dB at the minimum of the fit within the
    calculated range is obtained in two ways:

      - from the curvature of the fit: chi = mu_B / E''(M_min)
      - from the Fermi energy splitting, which equals the derivative of the energy,
        dE/dM = (E_F,up - E_F,down) / 2. A 3rd degree polynomial is fitted to it and
        chi = mu_B / [d/dM (E_F,up - E_F,down) / 2] at M_min.

    The susceptibilities are only added if the fits are good, i.e., if the RMS residual is
    at most _FSM_FIT_MAX_RELATIVE_RMS of the range of the fitted values. The curvature-based
    value needs a good E(M) fit, the Fermi-based value good E(M) and Fermi splitting fits.

    :param magnetizations: fixed total moments in mu_B per cell
    :param energies: total energies in eV per cell (None for missing values)
    :param fermi_up: spin-up Fermi energies in eV (None for missing values)
    :param fermi_down: spin-down Fermi energies in eV (None for missing values)

    :returns: dict with the status of the analysis and, if fitted, the fit parameters,
              fit quality, fitted minimum and susceptibilities
    """
    poly = np.polynomial.polynomial
    result = {
        'status': None,
        'polynomialDegree': _FSM_FIT_DEGREE,
        'units': {
            'magnetization': 'mu_B/cell',
            'energy': 'eV/cell',
            'coefficients': 'eV/cell, polynomial in (M - referenceMagnetization), ascending order',
            'curvature': 'eV/mu_B^2',
            'fermiSplitting': 'eV/mu_B',
            'equivalentField': 'T',
            'susceptibility': 'mu_B/T per cell',
        },
    }

    points = sorted((m, e) for m, e in zip(magnetizations, energies) if e is not None)
    # One point more than coefficients, so that the fit quality is meaningful
    if len(points) < _FSM_FIT_DEGREE + 2:
        result['status'] = f'insufficient_points ({len(points)} points for a degree {_FSM_FIT_DEGREE} fit)'
        return result
    mags = np.array([p[0] for p in points])
    ens = np.array([p[1] for p in points])
    i_low = int(np.argmin(ens))
    if i_low in (0, len(points) - 1):
        result['status'] = 'minimum_at_boundary'
        return result

    m_ref = float(mags.mean())
    h = mags - m_ref
    coeffs = poly.polyfit(h, ens, _FSM_FIT_DEGREE)
    residuals = ens - poly.polyval(h, coeffs)
    loo_errors = [
        ens[k] - poly.polyval(h[k], poly.polyfit(np.delete(h, k), np.delete(ens, k), _FSM_FIT_DEGREE))
        for k in range(len(h))
    ]
    result.update({
        'referenceMagnetization': m_ref,
        'coefficients': [float(c) for c in coeffs],
        'numberOfPoints': len(points),
        'rmsResidual': float(np.sqrt(np.mean(residuals**2))),
        'maxAbsResidual': float(np.abs(residuals).max()),
        'rSquared': float(1.0 - np.sum(residuals**2) / np.sum((ens - ens.mean())**2)),
        'leaveOneOutRmsError': float(np.sqrt(np.mean(np.square(loo_errors)))),
    })

    # Minimum of the fit within the calculated range
    d1 = poly.polyder(coeffs)
    d2 = poly.polyder(coeffs, 2)
    stationary = [r.real for r in poly.polyroots(d1) if abs(r.imag) < 1e-10]
    minima = [r for r in stationary if h[0] <= r <= h[-1] and poly.polyval(r, d2) > 0]
    if not minima:
        result['status'] = 'no_minimum_of_fit_in_range'
        return result
    h_min = min(minima, key=lambda r: poly.polyval(r, coeffs))
    curvature = float(poly.polyval(h_min, d2))
    relative_rms = _relative_rms(residuals, ens)
    fit_good = relative_rms <= _FSM_FIT_MAX_RELATIVE_RMS
    result.update({
        'status': 'fitted',
        'minimumMagnetization': float(h_min + m_ref),
        'minimumEnergy': float(poly.polyval(h_min, coeffs)),
        'curvatureAtMinimum': curvature,
        'relativeRmsResidual': relative_rms,
        'maxRelativeRmsResidual': _FSM_FIT_MAX_RELATIVE_RMS,
        'fitQualityGood': fit_good,
    })
    # The susceptibilities are only given for a good fit
    if fit_good:
        result['differentialSusceptibilityFromCurvature'] = _MU_B_EV_PER_T / curvature

    # Fermi energy splitting (E_F,up - E_F,down)/2 = dE/dM, fitted one degree lower than E(M)
    fermi_points = sorted((m, (up - down) / 2)
                          for m, up, down in zip(magnetizations, fermi_up, fermi_down)
                          if up is not None and down is not None)
    fermi_degree = _FSM_FIT_DEGREE - 1
    fermi_result = {'polynomialDegree': fermi_degree, 'numberOfPoints': len(fermi_points)}
    result['fermiSplittingFit'] = fermi_result
    if len(fermi_points) < fermi_degree + 2:
        fermi_result['status'] = 'insufficient_points'
        return result
    f_h = np.array([p[0] for p in fermi_points]) - m_ref
    splitting = np.array([p[1] for p in fermi_points])
    f_coeffs = poly.polyfit(f_h, splitting, fermi_degree)
    f_residuals = splitting - poly.polyval(f_h, f_coeffs)
    f_relative_rms = _relative_rms(f_residuals, splitting)
    fermi_good = f_relative_rms <= _FSM_FIT_MAX_RELATIVE_RMS
    value_at_min = float(poly.polyval(h_min, f_coeffs))
    slope_at_min = float(poly.polyval(h_min, poly.polyder(f_coeffs)))
    # Minimum according to the Fermi energies: zero of the splitting closest to the energy minimum
    zeros = [r.real for r in poly.polyroots(f_coeffs) if abs(r.imag) < 1e-10 and f_h[0] <= r.real <= f_h[-1]]
    fermi_result.update({
        'status': 'fitted',
        'coefficients': [float(c) for c in f_coeffs],
        'rmsResidual': float(np.sqrt(np.mean(f_residuals**2))),
        'maxAbsResidual': float(np.abs(f_residuals).max()),
        'relativeRmsResidual': f_relative_rms,
        'fitQualityGood': fermi_good,
        # Ideally zero: field needed to hold the moment at the minimum of the E(M) fit
        'valueAtMinimum': value_at_min,
        'equivalentFieldAtMinimum': value_at_min / _MU_B_EV_PER_T,
        'slopeAtMinimum': slope_at_min,
        'minimumMagnetization': float(min(zeros, key=lambda r: abs(r - h_min)) + m_ref) if zeros else None,
    })
    # Needs both fits to be good: the minimum position comes from the E(M) fit
    if fit_good and fermi_good and slope_at_min > 0:
        chi_fermi = _MU_B_EV_PER_T / slope_at_min
        result['differentialSusceptibilityFromFermiSplitting'] = chi_fermi
        # Consistency of both approaches
        result['differentialSusceptibilityRelativeDifference'] = (
            chi_fermi / result['differentialSusceptibilityFromCurvature'] - 1)
    return result


def _relative_rms(residuals: np.ndarray, values: np.ndarray) -> float:
    """RMS of the fit residuals relative to the range covered by the fitted values."""
    value_range = float(values.max() - values.min())
    if value_range == 0.0:
        # Constant values are described exactly by the fit
        return 0.0
    return float(np.sqrt(np.mean(residuals**2))) / value_range


# One "(real,imag)" token of a density matrix as written by _extract_density_matrix_set
_COMPLEX_TOKEN_RE = re.compile(r'\(\s*([^,()\s]+)\s*,\s*([^,()\s]+)\s*\)')


def _read_density_matrix_set(density_matrices: dict) -> list[dict]:
    """
    Read density matrices given in the format of one ``densityMatrices`` entry
    of ``output_fsm_wc_para``, i.e. ``{'densityMatrixSet': [{'densityMatrix': {...}}, ...]}``.

    The density matrices are assigned by the chemical element: a matrix is applied to
    all LDA+U species of the given element.

    Returns a list of dicts with keys element, l, spin and denmat, where denmat
    is a complex (2l+1)x(2l+1) numpy array.

    :raises ValueError: if the input is incomplete or a matrix has the wrong shape
    """
    entries = density_matrices['densityMatrixSet']
    if not entries:
        raise ValueError('densityMatrixSet is empty')

    result = []
    seen = set()
    for entry in entries:
        dm = entry['densityMatrix']
        element = dm['element']
        l_val = int(dm['l'])
        spin = int(dm['spin'])
        if l_val not in (2, 3):
            raise ValueError(f'l={l_val} for element {element} is not supported, only l=2 and l=3')
        if spin not in (1, 2):
            raise ValueError(f'spin={spin} for element {element} has to be 1 or 2')
        if (element, spin) in seen:
            raise ValueError(f'Density matrix for element {element} and spin {spin} is given twice')
        seen.add((element, spin))

        n = 2 * l_val + 1
        tokens = _COMPLEX_TOKEN_RE.findall(' '.join(dm['matrix']))
        if len(tokens) != n * n:
            raise ValueError(f'Density matrix for element {element} and spin {spin} has {len(tokens)} '
                             f'entries, expected {n * n} for l={l_val}')
        denmat = np.array([complex(float(real), float(imag)) for real, imag in tokens]).reshape(n, n)
        result.append({'element': element, 'l': l_val, 'spin': spin, 'denmat': denmat})

    return result


def _get_lapw_shell_los(xmltree, ldau_species: dict[str, int]) -> list[dict]:
    """
    Find the local orbitals of the given species that are set up for the LDA+U l channel
    and the same or a higher main quantum number than the LAPW basis in that channel.

    Local orbitals and energy parameters are considered on the species level and
    on the level of atom groups of these species. For an atom group without own
    energy parameters the ones of its species are used.

    :param xmltree: inp.xml as lxml tree
    :param ldau_species: dict mapping species name to the l channel of LDA+U

    :returns: list of dicts with an ``xpath`` selecting the lo tags to remove and a ``description``
    """
    l_names = 'spdf'
    removals = []
    for name, l_val in sorted(ldau_species.items()):
        species_xpath = f'/fleurInput/atomSpecies/species[@name="{name}"]'
        species_n = xmltree.xpath(f'{species_xpath}/energyParameters/@{l_names[l_val]}')
        species_n = int(species_n[0]) if species_n else None
        parents = [(species_xpath, f'species {name}', species_n)]

        for index, group in enumerate(xmltree.xpath('/fleurInput/atomGroups/atomGroup'), start=1):
            if group.get('species') != name:
                continue
            group_n = group.xpath(f'energyParameters/@{l_names[l_val]}')
            group_n = int(group_n[0]) if group_n else species_n
            parents.append((f'/fleurInput/atomGroups/atomGroup[{index}]', f'atom group {index} ({name})', group_n))

        for parent_xpath, parent_name, n_lapw in parents:
            if n_lapw is None:
                continue
            lo_xpath = f'{parent_xpath}/lo[@l={l_val} and @n>={n_lapw}]'
            los = xmltree.xpath(lo_xpath)
            if los:
                attributes = '; '.join(' '.join(f'{k}={v}' for k, v in lo.attrib.items()) for lo in los)
                removals.append({
                    'xpath': lo_xpath,
                    'description': f'{parent_name}, l={l_val}, n>={n_lapw}: {len(los)} lo tag(s) ({attributes})',
                })
    return removals


@cf
def _create_nmmpmat_folder(fleurinp: FleurinpData, density_matrices: orm.Dict) -> orm.FolderData:
    """
    Create a FolderData containing the n_mmp_mat file for the given density matrices.

    The block layout of n_mmp_mat follows the LDA+U procedures in the inp.xml of
    ``fleurinp``. Each density matrix is set for all species of its element.
    Blocks without a given density matrix are set to zero.
    """
    from masci_tools.util.xml.xml_setters_nmmpmat import set_nmmpmat

    xmltree, schema_dict = fleurinp.load_inpxml()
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
                                    denmat=entry['denmat'])

    folder = orm.FolderData()
    folder.base.repository.put_object_from_filelike(io.BytesIO('\n'.join(nmmplines).encode()), 'n_mmp_mat')
    return folder


@cf
def _save_fsm_output_node(out: orm.Dict) -> dict:
    """
    Calcfunction wrapper to create the output node with proper provenance.
    """
    output_node = out.clone()
    output_node.label = 'output_fsm_wc_para'
    output_node.description = 'Output parameters of FleurFsmWorkChain.'
    return {'output_fsm_wc_para': output_node}
