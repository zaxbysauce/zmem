"""Exclusion proof, NOT a matrix pass or workflow override.

CI adds --ci to require same-attempt native Windows receipts and checks
producer job results separately. --pending only screens a shard locally.

Use trusted, separately verified artifact downloads from the CI Ubuntu test
job and the three Windows container Python jobs, not PR-head labels. Example:
  python scripts/ci/paired.py SHA LINUX_RUN:ATTEMPT WIN_RUN:ATTEMPT \
    linux-artifact win1/paired win2/paired win3/paired
Each Windows directory is the paired/ child of its own extracted artifact.
Use the tested source tree for shard assignment and inventory.
Only the listed direct unittest files can supply positive proof. Other skip
logs are blockers. Check job outcomes and native receipts separately.
"""
import argparse
import ast
import json
from pathlib import Path
import re
import sys

# Explicit per-case review only: (filename.py.log, full unittest ID, exact reason).
# Source-reviewed platform contracts observed on 179aa1dad0089a7b2910a6e279872de8ee37fc5c.
# This is not evidence: require a fresh ordinary Linux pass for each Windows skip.
# Installer legs require Linux private mounts over /etc/systemd/system, not just sudo.
# Privilege, dependency and dynamic capability gaps remain blockers.
PARENT_CHMOD = ('test_eval_scorecard_output_recovery.py.log',
                '__main__.OutputRecoveryAcceptance.test_injection_report_in_nonwritable_parent_is_unchanged',
                'host cannot establish writable file in non-writable parent')
REVIEWED = frozenset({
    ('test_audit_operator_channel.py.log',
     '__main__._ShellChannelCase.test_posix_shell_delivers_the_content',
     'the POSIX control leg runs only on non-Windows'),
    ('test_audit_operator_channel_edges.py.log',
     '__main__._OperatorEdgeCase.test_posix_shell_delivers_content_and_source_ref',
     'the POSIX control leg runs only on non-Windows'),
    ('test_audit_x_store_recovery_supp.py.log',
     '__main__.RestoreOutputEscapingTest.test_esc_bearing_snapshot_filename_is_escaped',
     'Windows forbids ASCII control characters in a file name, so an ESC-bearing snapshot '
     'file cannot exist on this platform (the ubuntu CI lane runs it)'),
    ('test_capture_backlog_bounds.py.log',
     '__main__.BoundsContract.test_sidecar_files_are_private_on_posix',
     'Windows ACL validation requires a platform-specific harness'),
    ('test_capture_backlog_runtime.py.log',
     '__main__.BacklogRuntimeContract.test_group_readable_queue_is_refused_without_losing_custody',
     'POSIX file modes'),
    ('test_correction_queue.py.log',
     '__main__.TestAtomicity.test_queue_file_is_owner_only_on_posix',
     'POSIX file mode only'),
    ('test_correction_queue.py.log',
     '__main__.TestStoreSubcommands.test_queue_clear_all_reports_failure_not_false_clear',
     'POSIX dir-permission semantics only'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_endpoint_fd_lifetime',
     'POSIX inode ownership'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_failed_publication_releases_fd',
     'POSIX inode ownership'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_failed_rollback_releases_fd',
     'POSIX inode ownership'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_mismatch_retains_fd_until_close',
     'POSIX inode ownership'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_partial_publish_rolls_back_owned_endpoint',
     'POSIX hard-link publication'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_posix_owner_modes_and_weak_permissions_refused',
     'POSIX modes and uid'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_posix_symlink_ancestor_refused',
     'POSIX symlinks'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_posix_symlink_directory_and_endpoint_refused',
     'POSIX symlinks'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_posix_wrong_owner_refused',
     'POSIX uid ownership'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_remove_preserves_replacement_endpoint',
     'POSIX inode ownership'),
    ('test_eval_replay.py.log',
     '__main__.ReplayActionGeneratorTest.test_generator_rejects_dangling_leaf_symlink_before_writing',
     'POSIX symlinks are platform-specific'),
    ('test_eval_replay.py.log',
     '__main__.ReplayActionGeneratorTest.test_generator_rejects_symlink_parent_and_leaves_outside_untouched',
     'POSIX symlinks are exercised separately'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_broken_injection_report_link_route_is_rejected',
     'POSIX missing-component symlink traversal'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_existing_row_and_replay_report_remain_private',
     'POSIX private writer modes'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_injection_rejects_special_report_sink',
     'POSIX non-regular sink'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_injection_report_accepts_exactly_40_links',
     'POSIX symlink chain boundary'),
    # chmod(0555) and os.access(directory, W_OK) require POSIX mode semantics.
    PARENT_CHMOD,
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_missing_component_in_row_parent_is_rejected',
     'POSIX missing-component traversal'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_new_and_existing_file_modes',
     'POSIX output modes and umask'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_read_only_existing_row_can_be_replaced',
     'POSIX replacement permission fixture'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_readable_report_without_hardlinks_uses_copy_backup',
     'POSIX permission-bit fixture'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_report_below_row_link_target_without_traversal_is_allowed',
     'POSIX directory symlink replacement'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_write_only_existing_injection_report',
     'POSIX permission-bit fixture'),
    ('test_eval_scorecard_output_recovery.py.log',
     '__main__.OutputRecoveryAcceptance.test_write_only_report_without_hardlinks_fails_before_publication',
     'POSIX permission-bit fixture'),
    ('test_exec_bit.py.log',
     '__main__.ShebangLineGuardTest.test_store_py_direct_exec_posix',
     'POSIX-only: shebang dispatch does not exist on Windows'),
    ('test_host.py.log',
     '__main__.TestSetOwnerOnlyPermsPosix.test_directory_becomes_owner_only',
     'POSIX chmod path; Windows uses icacls'),
    ('test_host.py.log',
     '__main__.TestSetOwnerOnlyPermsPosix.test_file_becomes_owner_only',
     'POSIX chmod path; Windows uses icacls'),
    ('test_host.py.log',
     '__main__.TestSetOwnerOnlyPermsPosix.test_hardens_even_when_USER_is_unset',
     'POSIX chmod path; Windows uses icacls'),
    ('test_host.py.log',
     '__main__.TestSetOwnerOnlyPermsPosix.test_never_raises_on_a_missing_path',
     'POSIX chmod path; Windows uses icacls'),
    ('test_installer_e2e.py.log',
     '__main__.IdempotentRerunTest.test_sh_rerun_repoints_serve_idempotently',
     'sh happy-path legs run only inside a private mount namespace (issue #433 forbids real'
     ' host mutations: the unit write to the hardcoded /etc/systemd/system/zmem-hub.service'
     ' is bind-mounted onto a temp dir) - unavailable on this host: no sudo on PATH'),
    ('test_installer_e2e.py.log',
     '__main__.ReorderMutantTest.test_sh_serve_before_health_mutant_is_detected',
     'sh happy-path legs run only inside a private mount namespace (issue #433 forbids real'
     ' host mutations: the unit write to the hardcoded /etc/systemd/system/zmem-hub.service'
     ' is bind-mounted onto a temp dir) - unavailable on this host: no sudo on PATH'),
    ('test_pages_purge_feedback.py.log',
     '__main__.PagesPurgeFeedback.test_posix_symlink_counterpart_is_refused_and_not_cleaned',
     'POSIX symlink counterpart'),
    ('test_refresh_feedback_contract.py.log',
     '__main__.RefreshFeedbackContractTest.test_registry_preserves_existing_mode_before_atomic_replace',
     'POSIX mode bits are not portable on Windows'),
    ('test_refresh_hosts.py.log',
     '__main__.HostRefreshFixtureTest.test_transaction_preserves_existing_registry_modes',
     'POSIX mode bits are not portable on Windows'),
    ('test_sweep.py.log',
     '__main__.SweepUnionChainTest.test_unreadable_dir_fail_open',
     'POSIX-only: Windows chmod does not deny the owner'),
    ('test_t13_map_perms_supp.py.log',
     '__main__.SighupRefusalTest.test_sighup_drift_terminates_nonzero',
     'SIGHUP wiring is POSIX-only'),
    ('test_t371_principal_hardening.py.log',
     '__main__.LoaderGuardTest.test_sighup_handler_reloads_map',
     'SIGHUP is POSIX-only'),
    ('test_timeout_budget.py.log',
     '__main__.TimeoutBudgetTest.test_posix_timeout_kills_descendant_process_group',
     'POSIX process-group branch'),
})


# Reverse direction: Linux can omit a Windows-only case only when the same
# identity ran normally on Windows. No runtime capability or dependency rules.
LINUX_REVIEWED = frozenset({
    ('test_audit_operator_channel.py.log',
     '__main__._ShellChannelCase.test_spaced_paths_offer_both_shells',
     'the shell channel legs are Windows shell legs'),
    ('test_audit_operator_channel.py.log',
     '__main__._ShellChannelCase.test_hostile_proof_ref_survives_both_shells',
     'the shell channel legs are Windows shell legs'),
    ('test_audit_operator_channel.py.log',
     '__main__._ShellChannelCase.test_long_content_survives_both_shells',
     'the shell channel legs are Windows shell legs'),
    ('test_audit_operator_channel_edges.py.log',
     '__main__._OperatorEdgeCase.test_hostile_non_ascii_source_ref_survives_both_shells',
     'the shell channel legs are Windows shell legs'),
    ('test_audit_operator_channel_edges.py.log',
     '__main__._OperatorEdgeCase.test_non_ascii_report_directory_survives_both_shells',
     'the shell channel legs are Windows shell legs'),
    ('test_audit_operator_channel_edges.py.log',
     '__main__._OperatorEdgeCase.test_full_cap_content_with_crlf_survives_both_shells',
     'the shell channel legs are Windows shell legs'),
    ('test_audit_x_store_recovery_supp.py.log',
     '__main__.SwapSharingViolationTest.test_a_locked_destination_takes_the_pre_swap_failure_path',
     'the sharing violation is a Windows file-sharing behaviour; POSIX replaces an open destination'),
    ('test_capture_backlog_runtime.py.log',
     '__main__.BacklogRuntimeContract.test_existing_queue_with_additional_reader_is_refused',
     'Windows DACLs'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_windows_validation_failure_cleans_only_created_file',
     'Windows handle ownership'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_windows_owner_and_protected_dacl',
     'Windows DACLs'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_windows_weak_directory_and_file_dacls_refused',
     'Windows DACLs'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_windows_junction_directory_refused',
     'Windows junctions'),
    ('test_embedding_worker_runtime_dir.py.log',
     '__main__.RuntimeDirectoryTests.test_windows_junction_ancestor_refused',
     'Windows junctions'),
    ('test_eval_replay.py.log',
     '__main__.ReplayActionGeneratorTest.test_generator_rejects_nested_existing_leaf_below_junction',
     'Windows junctions are platform-specific'),
    ('test_eval_replay.py.log',
     '__main__.ReplayActionGeneratorTest.test_generator_rechecks_parent_after_validation_before_publication',
     'Windows junctions are platform-specific'),
    ('test_host.py.log',
     '__main__.TestLocalFsGuard.test_rejects_unc_path',
     'UNC paths are a Windows-only concept'),
    ('test_host.py.log',
     '__main__.TestSetOwnerOnlyPerms.test_file_created_after_hardening_is_still_readable',
     'icacls is Windows-only'),
    ('test_host.py.log',
     '__main__.TestSetOwnerOnlyPerms.test_never_raises_on_missing_username',
     'icacls is Windows-only'),
    ('test_host_canary.py.log',
     '__main__.CanarySelfTestTest.test_override_extensionless_path_resolves_via_pathext',
     'Windows PATHEXT repro only'),
    ('test_installer_e2e.py.log',
     '__main__.OccupancyRefusalTest.test_ps1_refuses_occupied_default_443_before_any_side_effect',
     'ps1 installer legs are Windows-only; covered by the windows-latest CI leg'),
    ('test_installer_e2e.py.log',
     '__main__.OccupancyRefusalTest.test_ps1_refuses_occupied_explicit_9443_before_any_side_effect',
     'ps1 installer legs are Windows-only; covered by the windows-latest CI leg'),
    ('test_installer_e2e.py.log',
     '__main__.IdempotentRerunTest.test_ps1_rerun_repoints_serve_idempotently',
     'ps1 installer legs are Windows-only; covered by the windows-latest CI leg'),
    ('test_installer_e2e.py.log',
     '__main__.ReorderMutantTest.test_ps1_reorder_mutant_is_detected',
     'ps1 installer legs are Windows-only; covered by the windows-latest CI leg'),
    ('test_installer_e2e.py.log',
     '__main__.ReorderMutantTest.test_ps1_serve_before_health_mutant_is_detected',
     'ps1 installer legs are Windows-only; covered by the windows-latest CI leg'),
    ('test_pages_purge_feedback.py.log',
     '__main__.PagesPurgeFeedback.test_native_windows_junction_is_refused_and_not_followed',
     'Windows junction contract'),
    ('test_refresh_feedback_contract.py.log',
     '__main__.RefreshFeedbackContractTest.test_registry_rejects_windows_junction_parent',
     'junctions are Windows-specific'),
    ('test_refresh_hosts.py.log',
     '__main__.HostRefreshFixtureTest.test_directory_junction_inside_cache_is_never_unchanged',
     'directory junctions are Windows-only'),
    ('test_t13_map_perms_supp.py.log',
     '__main__.RealDaclTest.test_owner_only_temp_file_loads',
     'real-DACL legs are Windows-only'),
    ('test_t13_map_perms_supp.py.log',
     '__main__.RealDaclTest.test_everyone_ace_refuses',
     'real-DACL legs are Windows-only'),
    ('test_t13_map_perms_supp.py.log',
     '__main__.RealDaclTest.test_doctor_lane_fails_everyone_ace',
     'real-DACL legs are Windows-only'),
    ('test_t13_map_perms_supp.py.log',
     '__main__.RealDaclTest.test_inspection_error_refuses_fail_closed',
     'real-DACL legs are Windows-only'),
    ('test_t13_map_perms_supp.py.log',
     '__main__.DoctorVerdictTest.test_null_dacl_refused',
     'NULL-DACL leg is nt-only'),
    ('test_timeout_budget.py.log',
     '__main__.TimeoutBudgetTest.test_terminate_child_tree',
     'win32 taskkill branch'),
})


def pending(receipt):
    # Not a verdict. The caller must still require the other platform's pass.
    skipped = {(receipt.name, identity, reason)
               for identity, reason in parse(receipt.read_text(encoding='utf-8')).items()
               if reason is not None}
    if not skipped or skipped - REVIEWED:
        raise ValueError(f'unclassified skip: {receipt.name}: {skipped - REVIEWED}')


def native(path, suite, sha, attempt):
    # Windows PowerShell 5 writes a UTF-8 BOM. Never coerce null/false to 0.
    receipt = json.loads(path.read_text(encoding='utf-8-sig'))
    run, number = attempt.split(':')
    expected = dict(suite=suite, commit=sha, run_id=run, run_attempt=number, status='passed')
    code = receipt.get('native_exit_code')
    if type(code) is not int or code != 0 or any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError(f'{path}: wrong provenance or unsuccessful native exit: {code!r}')


def read(root, lane, sha, attempt, *, errors=None):
    lines = (root / "manifest").read_text(encoding="utf-8").splitlines()
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[1-9]\d*:[1-9]\d*", attempt):
        raise ValueError("expected full checkout SHA and run:attempt")
    if not lines or lines[0] != f"{lane} {sha} {attempt.replace(':', ' ')}":
        raise ValueError(f"{root}: wrong provenance")
    if lines[-1] != "END 0":
        if errors is None or lines[-1] != "END 1":
            raise ValueError(f"{root}: incomplete loop or native failure")
        # Surface other blockers in the same invocation, never clear the failure.
        errors.append(f"{root}: END 1; failed loop, diagnostic results only")
    logs = {}
    for line in lines[1:-1]:
        m = re.fullmatch(r"(test_[\w.-]+\.py\.log) 0", line)
        if not m or m[1] in logs:
            raise ValueError(f"{root}: bad, failed or duplicate receipt: {line!r}")
        logs[m[1]] = (root / m[1]).read_text(encoding="utf-8")
    if not logs or set(logs) != {f.name for f in root.glob("*.log")}:
        raise ValueError(f"{root}: missing or unindexed logs")
    return logs


def parse(log):
    # unittest -v: identity, optionally a first docstring line, then result.
    # Never guess attribution through noisy output, subtests or a partial footer.
    log = log.replace("\r\n", "\n")
    footer = re.search(r"\n-{6,}\nRan ([1-9]\d*) tests? in [0-9.]+s\n\n"
                       r"OK(?: \(skipped=([1-9]\d*)\))?\n(?:CHECK-PASS\n)?\Z", log)
    if not footer:
        raise ValueError("no complete ordinary unittest footer")
    body = log[:footer.start()].strip("\n")
    rows = {}
    while body:
        m = re.match(r"(test\w*) \((__main__\.[\w.]+\.\1)\)(?:\n[^\n]*)? \.\.\. "
                     r"(ok|skipped [^\n]+)(?:\n|\Z)", body)
        if not m or m[2] in rows:
            raise ValueError(f"ambiguous or duplicate result near {body[:120]!r}")
        reason = None
        if m[3] != "ok":
            reason = ast.literal_eval(m[3][8:])
            if not isinstance(reason, str) or not reason:
                raise ValueError("missing reason")
        rows[m[2]] = reason
        body = body[m.end():]
    if len(rows) != int(footer[1]) or sum(x is not None for x in rows.values()) != int(footer[2] or 0):
        raise ValueError("identity count or skip count disagrees with footer")
    return rows


def check(linux, windows, reviewed):
    errors = []
    for name, log in sorted(windows.items()):
        try:
            rows = parse(log)
            peer = parse(linux.get(name, ""))
            if rows.keys() != peer.keys():
                errors.append(f"{name}: differing identities: {sorted(rows.keys() ^ peer.keys())}")
            for identity, reason in peer.items():
                if reason is not None and ((name, identity, reason) not in LINUX_REVIEWED
                                           or identity not in rows or rows[identity] is not None):
                    errors.append(f'unproven Linux exclusion: {(name, identity, reason)!r}')
            for identity, reason in rows.items():
                if reason is None:
                    continue
                key = name, identity, reason
                passed = identity in peer and peer[identity] is None
                print(f"{key!r} ordinary_linux_pass={passed} reviewed={key in reviewed}")
                if not passed or key not in reviewed:
                    errors.append(f"unproven exclusion: {key!r}")
        except (ValueError, SyntaxError) as exc:
            errors.append(f"{name}: {exc}")
    return errors


def verify_shard(index, logs, files):
    # run-model-absent.sh assigns indices before any per-file command routing.
    allowed = {Path(path).name + '.log' for path in files[index - 1::3]}
    misplaced = set(logs) - allowed
    if misplaced:
        raise ValueError(f'python-{index}: wrong shard or unknown file: {sorted(misplaced)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    if sys.argv[1:2] == ['--pending'] and len(sys.argv) == 3:
        pending(Path(sys.argv[2]))
        return 0
    parser.add_argument('--ci', action='store_true', help='require one run and native receipts')
    parser.add_argument("sha")
    parser.add_argument("linux_attempt")
    parser.add_argument("windows_attempt")
    parser.add_argument("linux", type=Path)
    parser.add_argument("windows", type=Path, nargs=3)
    args = parser.parse_args()
    if args.ci and args.linux_attempt != args.windows_attempt:
        raise ValueError('CI requires the same run and attempt')
    linux = read(args.linux, "linux", args.sha, args.linux_attempt)
    windows = {}
    errors = []
    if args.ci:
        # A partially rerun matrix need not reproduce these other two jobs.
        # Require current native receipts too, not just a green rollup.
        for suite in ('embeddings', 'model-absent-pre-post'):
            native(args.linux.parent / suite / 'native-exit.json', suite,
                   args.sha, args.windows_attempt)
    tests = Path(__file__).resolve().parents[2] / 'tests'
    files = sorted(tests.glob('test_*.py'))
    for i, root in enumerate(args.windows, 1):
        if args.ci:
            try:
                native(root.parent / 'native-exit.json', f'model-absent-python-{i}',
                       args.sha, args.windows_attempt)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))  # Still diagnose the logs; never grant a pass.
        shard = read(root, f"python-{i}", args.sha, args.windows_attempt, errors=errors)
        verify_shard(i, shard, files)
        if windows.keys() & shard.keys():
            raise ValueError("duplicate file across Windows shards")
        windows.update(shard)
    inventory = Path(__file__).with_name("paired-files.txt").read_text().splitlines()
    expected = {Path(f).name + ".log" for f in inventory}
    if not expected or len(expected) != len(inventory) or linux.keys() != expected or windows.keys() != expected:
        raise ValueError(f"missing files or unclassified skips: Linux {linux.keys() ^ expected}, "
                         f"Windows {windows.keys() ^ expected}")
    errors.extend(check(linux, windows, REVIEWED))
    # Equal per-file inventories cannot detect a case omitted by both sides.
    if not errors:
        name, identity, _ = PARENT_CHMOD
        if parse(linux[name]).get(identity, 'missing') is not None:
            errors.append(f'{name}: required ordinary Linux pass missing: {identity}')
    for error in errors:
        print(error, file=sys.stderr)
    print(f"{len(expected)} paired files; {len(errors)} blockers")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        sys.exit(str(error))
