"""CLI adapter for the source-backed procedure lifecycle."""
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from storelib.schema import _resolve_skills_dirs


def add_arguments(add_parser):
    parser = add_parser("procedure", help="review, install, and retire evidence-backed procedures")
    actions = parser.add_subparsers(dest="procedure_action", required=True)
    create = actions.add_parser("create")
    for name in ("namespace", "title", "trigger", "verification"):
        create.add_argument(f"--{name}", required=True)
    for name in ("step", "source-memory-id", "counterexample-memory-id"):
        create.add_argument(f"--{name}", action="append", required=True)

    listing = actions.add_parser("list")
    listing.add_argument("--namespace")
    listing.add_argument("--include-revoked", action="store_true")
    for name in ("show", "status", "approve", "install", "revoke"):
        action = actions.add_parser(name)
        action.add_argument("--id", required=True)
        if name == "approve":
            action.add_argument("--sha256", required=True)
        if name == "revoke":
            action.add_argument("--reason", required=True)
        if name == "install":
            action.add_argument("--skills-dir", type=Path, action="append", default=[])
            action.add_argument("--confirm", action="store_true", required=True)

    inventory = actions.add_parser("inventory")
    inventory.add_argument("--skills-dir", type=Path, action="append", default=[])
    retire = actions.add_parser("retire")
    retire.add_argument("--path", type=Path, required=True)
    retire.add_argument("--confirm", action="store_true", required=True)
    reconcile = actions.add_parser("reconcile")
    reconcile.add_argument("--confirm", action="store_true", required=True)
    for action in actions.choices.values():
        action.add_argument("--json", action="store_true", help="emit JSON (the default)")


def _payload(conn, procedure):
    from storelib import procedures

    status, reasons = procedures.procedure_status(conn, procedure.id)
    rendered = procedures.render_procedure_skill(procedure)
    return {
        **asdict(procedure),
        "status": status,
        "status_reasons": reasons,
        "artifact_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
    }


def run(conn, args):
    from storelib import procedures

    action = args.procedure_action
    try:
        if action == "create":
            item = procedures.create_procedure(
                conn, namespace=args.namespace, title=args.title, trigger=args.trigger,
                steps=args.step, verification=args.verification, source_memory_ids=args.source_memory_id,
                counterexample_memory_ids=args.counterexample_memory_id,
            )
            conn.commit()
            result = _payload(conn, item)
        elif action == "list":
            result = [_payload(conn, item) for item in procedures.list_procedures(
                conn, namespace=args.namespace, include_revoked=args.include_revoked)]
        elif action in ("show", "status"):
            item = procedures.get_procedure(conn, args.id)
            result = _payload(conn, item)
            if action == "show":
                result["rendered_skill"] = procedures.render_procedure_skill(item)
        elif action == "approve":
            procedures.approve_procedure(conn, args.id, args.sha256)
            conn.commit()
            result = _payload(conn, procedures.get_procedure(conn, args.id))
        elif action == "install":
            result = procedures.install_procedure(conn, args.id, skills_dirs=args.skills_dir or _resolve_skills_dirs())
        elif action == "inventory":
            result = procedures.inventory_installed_procedures(conn, skills_dirs=args.skills_dir or _resolve_skills_dirs())
        elif action == "revoke":
            item = procedures.revoke_procedure(conn, args.id, args.reason)
            conn.commit()
            result = _payload(conn, item)
            try:
                result["retirement"] = procedures.reconcile_installed_procedures(conn, item.id)
            except (procedures.ProcedureError, OSError, sqlite3.Error) as exc:
                result["retirement_error"] = str(exc)
        elif action == "reconcile":
            result = procedures.reconcile_all_installed_procedures(conn)
            print(json.dumps(result, ensure_ascii=True))
            return 2 if result["failed"] else 0
        else:
            result = {"retired_path": procedures.retire_installed_procedure(conn, args.path)}
        print(json.dumps(result, default=str, ensure_ascii=True))
        return 0
    except (procedures.ProcedureError, OSError, sqlite3.Error) as exc:
        print(f"[zmem] procedure: {exc}", file=sys.stderr)
        return 2


def reconcile_after_source_change(conn, memory_id=None, preserved=None, moved=None):
    """Retire installed procedures; False when that is incomplete. The paths
    of edited copies, which are kept, are added to the list ``preserved``; the
    caller then reports them, and nothing is printed here. The new paths of the
    copies that were moved are added to the list ``moved``."""
    from redaction import mask_namespace
    from storelib import procedures

    try:
        result = (
            procedures.reconcile_all_installed_procedures(
                conn, quiet=preserved is not None)
            if memory_id is None
            else procedures.reconcile_for_memory(
                conn, memory_id, quiet=preserved is not None)
        )
    except (procedures.ProcedureError, OSError, sqlite3.Error) as exc:
        # The path comes from a title, which can quote a credential (#772).
        print("[zmem] evidence updated; procedure retirement incomplete: "
              f"{mask_namespace(str(exc))}", file=sys.stderr)
        return False
    for failure in result["failed"]:
        print("[zmem] evidence updated; procedure retirement incomplete: "
              f"{mask_namespace(str(failure))}", file=sys.stderr)
    if preserved is not None:
        preserved.extend(result["preserved"])
    if moved is not None:
        moved.extend(result["retired"])
    return not result["failed"]


def reconcile_after_rescan(conn) -> "tuple[bool, dict]":
    """Reconcile every installed procedure after ``rescan-secrets --apply``, and
    say on stderr which copies can still hold a secret (issue #772).

    Returns whether all was done, and the extra fields for the reply. It does
    not raise: the redaction is committed already, and an error would tell the
    caller that nothing was changed."""
    from redaction import mask_namespace
    from storelib import procedures

    def _masked_names(paths):
        return ", ".join(map(mask_namespace, paths))

    fields: dict = {}
    moved: list = []
    preserved: list = []
    active: list = []
    outdated: list = []
    unchecked: list = []
    try:
        retired = reconcile_after_source_change(
            conn, preserved=preserved, moved=moved)
        active = procedures.kept_active_skills(conn, {"preserved": preserved})
        outdated, unchecked = procedures.promoted_skills_to_check(
            conn, _resolve_skills_dirs())
    except Exception as exc:  # noqa: BLE001 - see the docstring
        print("[zmem] evidence updated; procedure retirement incomplete: "
              f"{mask_namespace(str(exc))}", file=sys.stderr)
        retired = False
    if moved:
        print("[zmem] rescan-secrets: moved an installed procedure out of use. Its "
              "text is not deleted, and it can still hold a secret: "
              + _masked_names(moved) + ". Check it, and delete it if it has a secret",
              file=sys.stderr)
    if outdated:
        fields["promoted_skills_outdated"] = list(map(mask_namespace, outdated))
        print("[zmem] rescan-secrets: WARNING - the memory of a promoted skill "
              "is no longer live in this store (changed, redacted, withdrawn or "
              "purged). The skill is still active and can still hold a secret: " + _masked_names(outdated)
              + ". Check it, and delete it if it has a secret", file=sys.stderr)
    if unchecked:
        fields["promoted_skills_not_checked"] = list(map(mask_namespace, unchecked))
        print("[zmem] rescan-secrets: WARNING - could not find out which memory "
              "these skills came from, so they were not checked: "
              + _masked_names(unchecked), file=sys.stderr)
    if preserved:
        print("[zmem] rescan-secrets: WARNING - an edited copy of an installed "
              "procedure was kept and can still hold a secret: "
              + _masked_names(preserved)
              + ". Unless it is in a '-retired' directory, it is still active. "
              "Check it, and delete it if it has a secret", file=sys.stderr)
    if not retired:
        print("[zmem] rescan-secrets: the memories were checked, but an "
              "installed procedure can still be active, and its file can still "
              "hold a secret. Fix the cause above, then run the same command "
              "again", file=sys.stderr)
        fields["procedure_retirement_error"] = "procedure_retirement_incomplete"
    elif active:
        fields["procedure_retirement_error"] = (
            "edited skill kept active: " + _masked_names(active))
    return retired, fields
