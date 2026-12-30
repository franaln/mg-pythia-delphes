#!/bin/bash

run_name=$1
input_file=$2
outputs=$3
output_name=$4

output_file=${output_name}.tar.gz

echo -e ">>> Running run_mgpd_condor.sh with the following configuration:\n"
echo "date          = "$(date)
echo "hostname      = "$HOSTNAME
echo "current dir   = "$PWD
echo ""
echo "run_name      = "${run_name}
echo "input_file    = "${input_file}
echo "outputs       = "${outputs}
echo "output_name   = "${output_name}
echo "output_file   = "${output_file}
echo "seed          = "${5:-}
echo "slot cpus     = "${6:-}
echo "copy output to= "${7:-}
echo ""

job_dir=$PWD

# HTCondor sets NVIDIA_VISIBLE_DEVICES=none in containers. MadGraph 3.8 takes any
# value of these variables for a GPU list and then fails in loop-induced processes
# (TypeError: unexpected keyword argument 'env'). These jobs only use CPUs.
unset NVIDIA_VISIBLE_DEVICES ROCR_VISIBLE_DEVICES MG5_GPU_VISIBLE_DEVICES

# Optional seventh argument: the production directory on the shared filesystem
# (the job's Iwd). The job then copies its archive there itself instead of
# returning it through the scheduler, and fails if the copy fails. The copy is
# staged and published with a hard link, so it never replaces an existing file.
publish_dir=${7:-}
publish_output() {
    local status=$? target pending
    trap - EXIT
    target=${publish_dir}/${output_file}
    pending=${target}.pending
    if [ ! -f "${job_dir}/${output_file}" ]; then
        if [ "${status}" = 0 ]; then
            echo "ERROR: no output archive ${output_file} to copy to ${publish_dir}" >&2
            status=1
        fi
    elif cp -f -- "${job_dir}/${output_file}" "${pending}" &&
         [ "$(stat -c %s -- "${pending}")" = "$(stat -c %s -- "${job_dir}/${output_file}")" ] &&
         ln -- "${pending}" "${target}"; then
        rm -f -- "${pending}" || echo "WARNING: could not remove ${pending}" >&2
        rm -f -- "${job_dir}/${output_file}"
        echo "Copied ${output_file} to ${publish_dir}, $(date)"
    else
        echo "ERROR: could not copy ${output_file} to ${publish_dir}" >&2
        rm -f -- "${pending}"
        status=1
    fi
    exit "${status}"
}
if [ -n "${publish_dir}" ]; then
    if [[ "${publish_dir}" != /* ]] || [ ! -d "${publish_dir}" ] || [ ! -w "${publish_dir}" ]; then
        echo "ERROR: output directory is not a writable absolute directory on this worker: ${publish_dir}" >&2
        exit 1
    fi
    if [ -e "${publish_dir}/${output_file}" ]; then
        echo "ERROR: output already exists, not overwriting: ${publish_dir}/${output_file}" >&2
        exit 1
    fi
    trap publish_output EXIT
fi

echo "> Preparing input files "
tar -xzmf "${input_file}" || exit 1
seed=${5:-}
cpus=${6:-}
if [ "${cpus}" = - ]; then  # placeholder when the output directory follows
    cpus=
fi
if [[ ! "$seed" =~ ^[1-9][0-9]{0,4}$ ]] || (( seed > 30080 )); then
    echo "ERROR: seed must be an integer from 1 to 30080" >&2
    exit 1
fi
# The frozen input selects the stage: a standard run, gridpack creation or
# event production from a gridpack (which has no run.mg5).
mgpd_mode=standard
if [ -e mgpd_mode ]; then
    mgpd_mode=$(cat mgpd_mode)
fi
case "${mgpd_mode}" in
    standard|gridpack-create|gridpack-run) ;;
    *) echo "ERROR: unknown mgpd_mode: ${mgpd_mode}" >&2; exit 1 ;;
esac
# MGPD_NB_CORE asks for the CPU count of the matched slot (sixth argument).
check_cpus() {
    if [[ ! "$cpus" =~ ^[1-9][0-9]{0,2}$ ]] || (( cpus > 256 )); then
        echo "ERROR: slot CPU count must be an integer from 1 to 256" >&2
        exit 1
    fi
}
if [ "${mgpd_mode}" != gridpack-run ]; then
    if [ "$(grep -Eic '^[[:space:]]*set[[:space:]]+iseed([[:space:]]|=)' run.mg5)" != 1 ] ||
       [ "$(grep -c '^set iseed = XXXX$' run.mg5)" != 1 ]; then
        echo "ERROR: expected exactly one seed command: set iseed = XXXX" >&2
        exit 1
    fi
    sed "s/^set iseed = XXXX$/set iseed = ${seed}/" run.mg5 > run.mg5.tmp || exit 1
    mv -- run.mg5.tmp run.mg5 || exit 1
    if grep -q 'MGPD_NB_CORE' run.mg5; then
        check_cpus
        # One nb_core command, at most one survey_splitting command, nothing else.
        n_all=$(grep -c 'MGPD_NB_CORE' run.mg5)
        n_core=$(grep -c '^set nb_core MGPD_NB_CORE$' run.mg5)
        n_split=$(grep -c '^set survey_splitting MGPD_NB_CORE$' run.mg5)
        if [ "${n_core}" != 1 ] || [ "${n_split}" -gt 1 ] || [ "${n_all}" != $((n_core + n_split)) ]; then
            echo "ERROR: expected exactly one command: set nb_core MGPD_NB_CORE" \
                 "(and at most one: set survey_splitting MGPD_NB_CORE)" >&2
            exit 1
        fi
        sed -e "s/^set nb_core MGPD_NB_CORE$/set nb_core ${cpus}/" \
            -e "s/^set survey_splitting MGPD_NB_CORE$/set survey_splitting ${cpus}/" run.mg5 > run.mg5.tmp || exit 1
        mv -- run.mg5.tmp run.mg5 || exit 1
    fi
else
    gp_nevents=$(sed -n 's/^nevents=\([1-9][0-9]*\)$/\1/p' gridpack_run.cfg)
    if [ -z "${gp_nevents}" ] || [ "$(grep -c '^nb_core=' gridpack_run.cfg)" != 1 ] ||
       ! grep -Eq '^nb_core=(MGPD_NB_CORE|[1-9][0-9]*|)$' gridpack_run.cfg; then
        echo "ERROR: malformed gridpack_run.cfg" >&2
        exit 1
    fi
    gp_cores=$(sed -n 's/^nb_core=//p' gridpack_run.cfg)
    if [ "${gp_cores}" = MGPD_NB_CORE ]; then
        check_cpus
        gp_cores=${cpus}
    fi
    # Optional: parallel gridruns per job, each with its own seed (frozen in the plan).
    gp_runs=1
    if grep -q '^gridruns=' gridpack_run.cfg; then
        gp_runs=$(sed -n 's/^gridruns=\([1-9][0-9]\{0,2\}\)$/\1/p' gridpack_run.cfg)
        if [ "$(grep -c '^gridruns=' gridpack_run.cfg)" != 1 ] || [ -z "${gp_runs}" ] ||
           (( gp_runs > gp_nevents )) || [ ! -f merge_lhe.py ]; then
            echo "ERROR: malformed gridpack_run.cfg (gridruns)" >&2
            exit 1
        fi
    fi
fi
rm "${input_file}"
ls


echo "> Runnning MG+Pythia+Delphes "

# MadGraph reports a MadSpin failure but continues with the undecayed events
# (and may leave an empty *_decayed_1 directory), so check it explicitly.
check_madspin() {
    local decayed=$1
    shift
    if [ ! -f "${decayed}/unweighted_events.lhe.gz" ]; then
        echo "ERROR: MadSpin was requested but produced no decayed events (missing ${decayed#"${job_dir}"/}/unweighted_events.lhe.gz); check the MadSpin card and the MadGraph output" >&2
        tar -czf "${output_file}" "$@"
        exit 1
    fi
}

if [ -z ${MG_DIR+x} ] ; then
    source /setup_mg_pythia_delphes.sh
fi

# gridrun arguments after the events and seed: granularity, processes and maximum
# events per job. MadGraph 3.8.1 requires all of them; older versions read only
# the granularity. The last one is MadGraph's default, unused with one process.
gridrun_options=(1 1 2500)

# A gridrun leaves GridRun_<seed>/unweighted_events.lhe.gz, but when the gridpack
# runs MadSpin (MG 3.5.6) the undecayed file is left uncompressed. Compress it,
# so later steps find it in one form.
compress_gridrun_events() {
    local events=$1/unweighted_events.lhe
    if [ ! -f "${events}.gz" ] && [ -f "${events}" ]; then
        gzip -- "${events}"
    fi
}

# MadGraph runs gridpack event generation on one core, so run_parallel_gridruns
# starts gridruns copies of the gridpack, each with nevents/gridruns events and
# its own seed (job seed + i, as frozen in the plan), and merges their LHE files
# (and MadSpin-decayed LHE files) into the first copy before the shower, with
# the gridpack's merge.pl (each gridrun has its own cross-section estimate). The
# first copy uses the job seed, so its directories keep their usual names.
# Failures return the gridrun logs and events for diagnosis.
extra_log_paths=()
gridruns_failed() {
    echo "ERROR: $1; preserving the gridrun logs and events for diagnosis" >&2
    tar -czf "${output_file}" gridpack*/madevent/Events gridpack/madevent/Cards cards gridpack_run.cfg gridrun_*.log
    exit 1
}
run_parallel_gridruns() {
    local i dir nevents_i seed_i failed=0 merged_runs=() decayed_runs=() pids=()
    echo "INFO: Running ${gp_runs} parallel gridruns of ${gp_nevents} events in total"
    for (( i = 1; i < gp_runs; i++ )); do
        cp -a gridpack "gridpack_${i}" || exit 1
    done
    for (( i = 0; i < gp_runs; i++ )); do
        dir=gridpack
        (( i > 0 )) && dir=gridpack_${i}
        nevents_i=$(( gp_nevents / gp_runs + (i < gp_nevents % gp_runs ? 1 : 0) ))
        seed_i=$(( (seed - 1 + i) % 30080 + 1 ))
        echo "  gridrun ${i}: ${nevents_i} events, seed ${seed_i}, log gridrun_${i}.log"
        (cd "${dir}" &&
         export LD_LIBRARY_PATH=${LD_LIBRARY_PATH}:${PWD}/madevent/lib:${PWD}/HELAS/lib &&
         ./madevent/bin/gridrun "${nevents_i}" "${seed_i}" "${gridrun_options[@]}") > "gridrun_${i}.log" 2>&1 < /dev/null &
        pids+=($!)
        extra_log_paths+=("${job_dir}/gridrun_${i}.log")
        (( i > 0 )) && extra_log_paths+=("${job_dir}/${dir}/madevent")
    done
    for (( i = 0; i < gp_runs; i++ )); do
        if ! wait "${pids[$i]}"; then
            echo "ERROR: gridrun ${i} failed (see gridrun_${i}.log)" >&2
            failed=1
        fi
    done
    for (( i = 0; i < gp_runs; i++ )); do
        echo "----- gridrun ${i} -----"
        cat "gridrun_${i}.log"
    done
    echo "----- end of gridruns -----"
    if (( failed )); then
        gridruns_failed "running the gridpack failed"
    fi
    for (( i = 0; i < gp_runs; i++ )); do
        dir=${job_dir}/gridpack
        (( i > 0 )) && dir=${job_dir}/gridpack_${i}
        seed_i=$(( (seed - 1 + i) % 30080 + 1 ))
        compress_gridrun_events "${dir}/madevent/Events/GridRun_${seed_i}"
        if [ ! -f "${dir}/madevent/Events/GridRun_${seed_i}/unweighted_events.lhe.gz" ]; then
            gridruns_failed "gridrun ${i} produced no events in Events/GridRun_${seed_i}"
        fi
        merged_runs+=("${dir}/madevent/Events/GridRun_${seed_i}/unweighted_events.lhe.gz")
        if [ -f cards/madspin_card.dat ]; then
            check_madspin "${dir}/madevent/Events/GridRun_${seed_i}_decayed_1" \
                gridpack*/madevent/Events gridpack/madevent/Cards cards gridpack_run.cfg gridrun_*.log
            decayed_runs+=("${dir}/madevent/Events/GridRun_${seed_i}_decayed_1/unweighted_events.lhe.gz")
        fi
    done
    echo "INFO: Merging the LHE files of ${gp_runs} gridruns"
    python3 merge_lhe.py merged.lhe.gz "${gp_nevents}" "${run_dir}/bin/internal/merge.pl" "${merged_runs[@]}" &&
        mv -- merged.lhe.gz "${merged_runs[0]}" || gridruns_failed "merging the gridrun events failed"
    if [ "${#decayed_runs[@]}" -gt 0 ]; then
        python3 merge_lhe.py merged.lhe.gz "${gp_nevents}" "${run_dir}/bin/internal/merge.pl" "${decayed_runs[@]}" &&
            mv -- merged.lhe.gz "${decayed_runs[0]}" || gridruns_failed "merging the decayed gridrun events failed"
    fi
    # Keep the other copies' logs; their events are now in the first copy.
    for (( i = 1; i < gp_runs; i++ )); do
        rm -rf -- "gridpack_${i}/madevent/Events/"GridRun_* || exit 1
    done
}

if [ "${mgpd_mode}" = gridpack-run ]; then
    # Stage 2: generate from the frozen gridpack (single-core in MadGraph),
    # then shower/simulate inside its process directory.
    mkdir gridpack && tar -xzmf gridpack.tar.gz -C gridpack || exit 1
    rm -f gridpack.tar.gz
    run_dir=${job_dir}/gridpack/madevent
    if [ ! -x "${run_dir}/bin/gridrun" ]; then
        echo "ERROR: gridpack.tar.gz is not a MadGraph LO gridpack" >&2
        exit 1
    fi
    for card in madspin_card.dat pythia8_card.dat delphes_card.dat; do
        rm -f "${run_dir}/Cards/${card}"
        if [ -f "cards/${card}" ]; then
            cp "cards/${card}" "${run_dir}/Cards/${card}" || exit 1
        fi
    done
    if [ -n "${gp_cores}" ]; then
        # Later entries override earlier ones; used by the Pythia8 shower.
        printf '\nrun_mode = 2\nnb_core = %s\n' "${gp_cores}" >> "${run_dir}/Cards/me5_configuration.txt" || exit 1
    fi
    base_dir_name=GridRun_${seed}
    if (( gp_runs == 1 )); then
        if ! (cd gridpack &&
              export LD_LIBRARY_PATH=${LD_LIBRARY_PATH}:${PWD}/madevent/lib:${PWD}/HELAS/lib &&
              ./madevent/bin/gridrun "${gp_nevents}" "${seed}" "${gridrun_options[@]}"); then
            echo "ERROR running the gridpack; returning its events and cards for diagnosis" >&2
            tar -czf "${output_file}" gridpack/madevent/Events gridpack/madevent/Cards cards gridpack_run.cfg
            exit 1
        fi
        compress_gridrun_events "${run_dir}/Events/${base_dir_name}"
        if [ ! -f "${run_dir}/Events/${base_dir_name}/unweighted_events.lhe.gz" ]; then
            echo "ERROR: gridpack produced no events in Events/${base_dir_name}; returning its events and cards for diagnosis" >&2
            # Without an output archive Condor would hold the job.
            tar -czf "${output_file}" gridpack/madevent/Events gridpack/madevent/Cards cards gridpack_run.cfg
            exit 1
        fi
    else
        run_parallel_gridruns
    fi
    output_dir_name=${base_dir_name}
    if [ -f cards/madspin_card.dat ]; then
        check_madspin "${run_dir}/Events/${base_dir_name}_decayed_1" \
            gridpack/madevent/Events gridpack/madevent/Cards cards gridpack_run.cfg
        output_dir_name=${base_dir_name}_decayed_1
    elif [ -d "${run_dir}/Events/${base_dir_name}_decayed_1" ]; then
        output_dir_name=${base_dir_name}_decayed_1
    fi
    if [ -f "${run_dir}/Cards/pythia8_card.dat" ]; then
        echo "pythia8 --no_default ${output_dir_name}" > shower.cmd
        if ! (cd "${run_dir}" && ./bin/madevent "${job_dir}/shower.cmd"); then
            echo "ERROR running Pythia8/Delphes; preserving working directory for diagnosis" >&2
            exit 1
        fi
    fi
    # Native files use the run tag frozen in the gridpack; use this sample's name.
    gp_output_dir=${run_dir}/Events/${output_dir_name}
    for kind in delphes_events.root pythia8_events.hepmc.gz; do
        matches=("${gp_output_dir}"/*_"${kind}")
        if [ "${#matches[@]}" = 1 ] && [ -f "${matches[0]}" ] &&
           [ "${matches[0]}" != "${gp_output_dir}/${run_name}_${kind}" ]; then
            mv -- "${matches[0]}" "${gp_output_dir}/${run_name}_${kind}"
        fi
    done
    matches=("${gp_output_dir}/${output_dir_name}"_*_banner.txt)
    if [ "${#matches[@]}" = 1 ] && [ -f "${matches[0]}" ] &&
       [ "${matches[0]}" != "${gp_output_dir}/${output_dir_name}_${run_name}_banner.txt" ]; then
        cp -- "${matches[0]}" "${gp_output_dir}/${output_dir_name}_${run_name}_banner.txt"
    fi
else
    run_dir=${job_dir}/RUN
    base_dir_name=run_01

    if ! mg5_aMC run.mg5; then
        echo "ERROR running MadGraph; preserving working directory for diagnosis" >&2
        exit 1
    fi

    if grep -Eiq '^[[:space:]]*madspin[[:space:]]*=[[:space:]]*(on|onshell|full)[[:space:]]*$' run.mg5; then
        check_madspin "${run_dir}/Events/run_01_decayed_1" RUN run.mg5
        output_dir_name=run_01_decayed_1
    elif [ -d ${run_dir}/Events/run_01_decayed_1 ] ; then
        output_dir_name=run_01_decayed_1
    elif  [ -d ${run_dir}/Events/run_01 ] ; then
        output_dir_name=run_01
    fi
fi

output_dir=${run_dir}/Events/${output_dir_name}

if [ -z "${output_dir_name}" ] || [ ! -d "${output_dir}" ]; then
    echo "ERROR: MadGraph output directory is missing" >&2
    tar -czf "${output_file}" RUN run.mg5
    exit 1
fi

ls ${output_dir}

echo "Finished running MG+Pythia+Delphes, $(date)"


# Outputs
echo "> Preparing outputs"

all_output_files=()

# A format failure must not prevent returning other files. Keep the original
# name if renaming fails; result validation still checks the requested contract.
prepare_output() {
    local source=$1 target=$2
    prepared_output=""
    if [ ! -f "${output_dir}/${source}" ]; then
        echo "WARNING: missing output ${source}; keeping other requested outputs" >&2
    elif mv -- "${output_dir}/${source}" "${output_dir}/${target}"; then
        prepared_output=$target
    else
        echo "WARNING: could not rename ${source}; returning original file" >&2
        if [ -f "${output_dir}/${source}" ]; then
            prepared_output=$source
        fi
    fi
}

root_file="${output_dir}/${run_name}_delphes_events.root"
if [[ "${outputs}" =~ root|lhco|all ]]; then
    prepare_output "${run_name}_delphes_events.root" "${output_name}_delphes_events.root"
    if [ -n "${prepared_output}" ]; then
        root_file="${output_dir}/${prepared_output}"
        if [[ "${outputs}" =~ "root" ]]; then
            all_output_files+=("${prepared_output}")
        fi
    fi
fi

## logs
if [[ "${outputs}" =~ "log" ]]; then
    output_file_logs=${output_name}_logs.tar
    if (set -o pipefail
        find "${run_dir}" "${extra_log_paths[@]}" -iname '*.log' -print0 |
            tar -cvf "${output_dir}/${output_file_logs}.pending" --null -T -
       ) && mv -- "${output_dir}/${output_file_logs}.pending" "${output_dir}/${output_file_logs}"; then
        all_output_files+=("${output_file_logs}")
    else
        echo "WARNING: could not prepare logs; keeping other requested outputs" >&2
    fi
    rm -f -- "${output_dir}/${output_file_logs}.pending" || echo "WARNING: could not remove temporary logs" >&2
fi

## HEPMC (Pythia8 output)
if [[ "${outputs}" =~ "hepmc" ]]; then
    prepare_output "${run_name}_pythia8_events.hepmc.gz" "${output_name}_pythia8_events.hepmc.gz"
    if [ -n "${prepared_output}" ]; then
        all_output_files+=("${prepared_output}")
    fi
fi

## LHE
if [[ "${outputs}" =~ "lhe" ]]; then
    prepare_output unweighted_events.lhe.gz "${output_name}_unweighted_events.lhe.gz"
    if [ -n "${prepared_output}" ]; then
        all_output_files+=("${prepared_output}")
    fi

    # Gridpack runs keep the pre-decay events compressed.
    lhe_before=${run_dir}/Events/${base_dir_name}/unweighted_events.lhe
    compress_before="gzip -c"
    if [ ! -f "${lhe_before}" ] && [ -f "${lhe_before}.gz" ]; then
        lhe_before=${lhe_before}.gz
        compress_before=cat
    fi
    if [[ "${output_dir_name}" =~ "decayed" && -f "${lhe_before}" ]]; then
        output_file_lhe_before=${output_name}_unweighted_events_before_decay.lhe.gz
        if ${compress_before} "${lhe_before}" > "${output_dir}/${output_file_lhe_before}.pending" &&
           mv -- "${output_dir}/${output_file_lhe_before}.pending" "${output_dir}/${output_file_lhe_before}"; then
            all_output_files+=("${output_file_lhe_before}")
        else
            echo "WARNING: could not prepare pre-decay LHE; keeping other requested outputs" >&2
        fi
        rm -f -- "${output_dir}/${output_file_lhe_before}.pending" || echo "WARNING: could not remove temporary pre-decay LHE" >&2
    fi
fi

## LHCO (Delphes output)
if [[ "${outputs}" =~ "lhco" ]] ; then

    echo "> Creating lhco output "

    output_file_tmp_lhco=${output_name}_delphes_events_tmp.lhco
    output_file_lhco=${output_name}_delphes_events.lhco
    output_file_banner=${output_dir_name}_${run_name}_banner.txt

    if [ ! -s "${root_file}" ]; then
        echo "WARNING: ROOT input unavailable for LHCO; keeping other requested outputs" >&2
    elif ! root2lhco "${root_file}" "${output_dir}/${output_file_tmp_lhco}"; then
        echo "WARNING: root2lhco failed; omitting LHCO and keeping other requested outputs" >&2
    elif [ ! -s "${output_dir}/${output_file_tmp_lhco}" ]; then
        echo "WARNING: root2lhco produced no LHCO output; keeping other requested outputs" >&2
    else
        # Stage banner and events; publish only if every LHCO step succeeds.
        staged_lhco="${output_dir}/${output_file_lhco}.pending"
        if { sed -e "s/^/# /g" "${output_dir}/${output_file_banner}" &&
             echo "" &&
             cat "${output_dir}/${output_file_tmp_lhco}"; } > "${staged_lhco}" &&
           mv -- "${staged_lhco}" "${output_dir}/${output_file_lhco}"; then
            all_output_files+=("${output_file_lhco}")
        else
            echo "WARNING: LHCO assembly failed; omitting LHCO and keeping other requested outputs" >&2
        fi
        rm -f -- "${staged_lhco}" || echo "WARNING: could not remove staged LHCO" >&2
    fi
    rm -f -- "${output_dir}/${output_file_tmp_lhco}" || echo "WARNING: could not remove temporary LHCO" >&2
fi

## Gridpack (stage 1 of a gridpack production)
if [[ "${outputs}" =~ "gridpack" ]]; then
    if [ -f "${run_dir}/run_01_gridpack.tar.gz" ] &&
       mv -- "${run_dir}/run_01_gridpack.tar.gz" "${output_dir}/${output_name}_gridpack.tar.gz"; then
        all_output_files+=("${output_name}_gridpack.tar.gz")
    else
        echo "WARNING: missing gridpack RUN/run_01_gridpack.tar.gz; keeping other requested outputs" >&2
    fi
fi

# The outputs are mostly already compressed (ROOT, .gz): fast gzip level.
fast_gzip=(--use-compress-program 'gzip -1')
if [[ "${outputs}" =~ "all" ]] ; then
    tar -cf "${output_file}" "${fast_gzip[@]}" -C "${output_dir}" . || exit 1
elif [ "${#all_output_files[@]}" -eq 0 ]; then
    # All requested formats may be unavailable; return a valid empty archive.
    tar -cf "${output_file}" "${fast_gzip[@]}" --files-from /dev/null || exit 1
else
    tar -cvf "${output_file}" "${fast_gzip[@]}" -C "${output_dir}" "${all_output_files[@]}" || exit 1
fi

echo "Finished OK, $(date)"
