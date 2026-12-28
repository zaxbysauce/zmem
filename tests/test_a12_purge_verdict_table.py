"""Issue #711: every purge verdict, next to the verdict before the change.

    python tests/test_a12_purge_verdict_table.py

BEFORE is the exit code that commit 6ae6d1c4 gives for the same store. A case
that failed there and passes now is a word that purge excuses: it needs a
reason here, and its excuse must be printed. Only a word that no cell holds
can be excused, so every row with a kept word keeps its old verdict.
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import shutil
import sys
import unicodedata

import _store_guard  # noqa: F401  (issue #244 isolation guard)
from _purge_cli_support import PurgeStore, purge_store, run_checks

SHARED = "The zebraquux database checklist"  # "databases" holds one word
NAME = "Harbour99-Bluefin"  # no detector knows it
LOGIN = "The staging login for alice is %s until friday" % NAME
UMLAUT = "kennwort für büro"
NOON = "Meet zebraquux at noon today"
PHRASE = 'zebraquux "marzipane"\nsnorkelwump gribblenock'
LONG = "zebraquux %s snorkelwump" % " ".join(
    "lex%05dword" % n for n in range(700))
SEVERAL = "alice bravocharlie uses hunterbluefin"  # not consecutive
EVIDENCE = "00000000-0000-4000-8000-00000000e11e"


def row(text, column="content"):
    return lambda box, kept: box.sql(
        "UPDATE memory SET %s=? WHERE id=?" % column, (text, kept))


def evidence(text):
    return lambda box, kept: box.share_evidence(EVIDENCE, text, kept)


def sql(*statements):
    def setup(box, kept):
        for statement in statements:
            box.sql(statement)
    return setup


def both(*setups):
    def setup(box, kept):
        for part in setups:
            part(box, kept)
    return setup


def sidecar(document):
    def setup(box, kept):
        box.ops.mkdir(exist_ok=True)
        (box.ops / "s.session-receipts").write_text(
            json.dumps({"receipts": [document]}), encoding="utf-8")
    return setup


def in_backup(setup, live_too=False):
    """The same finding, but in a snapshot (only)."""
    def run(box, kept):
        live = box.store.read_bytes()
        setup(box, kept)
        box.sql("PRAGMA wal_checkpoint(TRUNCATE)")
        box.backups.mkdir()
        shutil.copy(box.store, box.backups / "store-1.sqlite")
        if not live_too:
            box.store.write_bytes(live)
    return run


def entity(box, kept):
    mid = "00000000-0000-4000-8000-0000000000aa"
    box.sql("INSERT INTO entity (id, kind, canonical_name, created_at, "
            "updated_at) VALUES (?, 'other', 'databases', 'x', 'x')", (mid,))
    box.sql("INSERT INTO memory_entity (memory_id, entity_id) VALUES (?, ?)",
            (kept, mid))


OBSERVATION = (
    "CREATE TABLE IF NOT EXISTS training_capture_observation (observation_id "
    "TEXT PRIMARY KEY, capture_id TEXT, observation_kind TEXT, payload TEXT, "
    "payload_sha256 TEXT, observed_at TEXT)",
    "INSERT INTO training_capture_observation (observation_id, capture_id, "
    "observation_kind, payload, observed_at) "
    "VALUES ('o', 'c', 'k', 'two databases', 'x')")
RECEIPT = (
    "CREATE TABLE IF NOT EXISTS reservation_receipt_v1 (reservation_id TEXT, "
    "incarnation TEXT, session_key TEXT, entries_json TEXT, ingested_at REAL, "
    "cleared INTEGER)",
    "INSERT INTO reservation_receipt_v1 "
    "VALUES ('r', 'i', 'two databases', '[]', 0, 0)")

# name: (purged text, setup, BEFORE, now, reason for a new pass)
CASES = {
    # -- excused: only the schema text holds the word
    "schema_word": ("The zebraquux ingestion checklist", sql(), 5, 0,
                    "a word of the schema text only (ingestion_ts)"),
    "meta_key": ("The zebraquux successful checklist",
                 sql("INSERT OR REPLACE INTO meta VALUES "
                     "('last_successful_index', '1')"), 5, 0,
                 "a fixed key of the store (last_successful_index)"),
    "migration_key": (  # the client stores JSON under this key
        "The zebraquux migration checklist",
        sql("INSERT OR REPLACE INTO meta VALUES ('ns_migration_v5', '{}')"),
        5, 0, "a fixed key of the store (ns_migration_v5)"),
    # -- residue: the same words, and a cell holds them too. The old search
    #    already stopped at the schema of the live store: 5 for a backup
    "schema_word_in_row": (
        "The zebraquux ingestion checklist", row("the ingestions stay"),
        5, 5, ""),
    "schema_word_in_backup": (
        "The zebraquux ingestion checklist",
        in_backup(evidence("the ingestions stay")), 5, 6, ""),
    "schema_word_in_fixed_value": (  # every row has taint trusted_internal
        "The zebraquux internal checklist", sql(), 5, 5, ""),
    "meta_key_and_value": (
        "The zebraquux successful checklist",
        sql("INSERT OR REPLACE INTO meta VALUES "
            "('last_successful_index', 'unsuccessful')"), 5, 5, ""),
    # -- residue: the purged text is one word, with or without punctuation
    "one_word_in_schema_and_row": (
        "ingestion", evidence("x=<b>ingestion</b>;"), 5, 5, ""),
    "one_word_bullet": (
        "- ingestion", evidence("x=<b>ingestion</b>;"), 5, 5, ""),
    "one_word_bullet_json": (
        "- ingestion", evidence('{"x":"ingestions"} %C3'), 5, 5, ""),
    "one_word_bullet_in_backup": (
        "- ingestion", in_backup(evidence("x=<b>ingestion</b>;")), 5, 6, ""),
    "one_word_full_stop": (
        "ingestion.", evidence("x=<b>ingestion</b>;"), 0, 5, ""),
    "one_word_quoted": (
        '"zebraquux"', evidence("x=<b>zebraquux</b>;"), 0, 5, ""),
    "one_word_in_schema_kept_whole": (
        "ingestion", evidence("one ingestion here"), 0, 5, ""),
    "part_of_a_column_in_json": (
        "Low ingestion zebraquux note", evidence('{"ingestion":0.9}'),
        5, 5, ""),
    "other_word_in_json": (
        "Low reliability zebraquux note", evidence('{"reliability":0.9}'),
        5, 5, ""),
    "combining_mark_after_the_word": (
        "The zebraquux ingestion checklist", evidence("x=ingestion\u0303;"),
        5, 5, ""),
    # -- residue: one word in kept text or in the store's own values
    "longer_word": (SHARED, row("two databases stay here"), 5, 5, ""),
    "punctuation": (SHARED, row("one database. stays here"), 5, 5, ""),
    "tag": (SHARED, row("databases", "tags"), 5, 5, ""),
    "source_ref": (SHARED, row("file:databases", "source_ref"), 5, 5, ""),
    "evidence_word": (SHARED, evidence("two databases stay here"), 5, 5, ""),
    "entity_name": (SHARED, entity, 5, 5, ""),
    "namespace": (SHARED, row("project:databases", "namespace"), 5, 5, ""),
    "row_type": ("The zebraquux preference checklist",
                 row("preference", "type"), 5, 5, ""),
    "sidecar_field": ("The zebraquux citation checklist",
                      sidecar({"citations": []}), 5, 5, ""),
    "date_in_text": (
        "The zebraquux database of 2026-01 checklist",
        both(row("two databases stay here"),
             row("2026-01-05T00:00:00Z", "ingestion_ts")), 5, 5, ""),
    "backup_word": (SHARED, in_backup(row("two databases stay here")),
                    6, 6, ""),
    "singular_and_plural": (
        "The zebraquux database of databases",
        row("two databases. stay here"), 5, 5, ""),
    "word_and_namespace": (
        SEVERAL, both(row("hunterbluefins stay here"),
                      row("project:bravocharlies", "namespace")), 5, 5, ""),
    "namespace_pair": (
        "The zaxbysauce zmem database",
        both(row("two databases stay here"),
             row("project:github.com/zaxbysauce/zmem", "namespace")), 5, 5, ""),
    "meta_key_pair": (
        "The schema version of the database", row("two databases stay here"),
        5, 5, ""),
    "words_in_two_rows": (
        SEVERAL, both(row("bravocharlies stay here"),
                      evidence("hunterbluefins stay here")), 5, 5, ""),
    # -- residue: several different words of the text in one kept row
    "several_words_in_cell": (
        SEVERAL, row("bravocharlie, hunterbluefin."), 5, 5, ""),
    "several_words_one_whole": (
        SEVERAL, row("bravocharlie hunterbluefin."), 5, 5, ""),
    "several_words_glued": (
        SEVERAL, row("bravocharliehunterbluefin"), 5, 5, ""),
    "several_words_in_row": (
        SEVERAL, both(row("bravocharlies stay here"),
                      row("hunterbluefins", "tags")), 5, 5, ""),
    "several_words_in_evidence": (
        SEVERAL, evidence('{"user":"bravocharlie","pass":"hunterbluefin"}'),
        5, 5, ""),
    "several_words_in_namespace": (
        SEVERAL, row("project:bravocharlie-hunterbluefin", "namespace"),
        5, 5, ""),
    "several_words_in_backup": (
        SEVERAL, in_backup(row("bravocharlie, hunterbluefin.")), 6, 6, ""),
    # -- residue: not one plain word
    "code_in_row": ("The staging code is hunter42x today",
                    row("rotate hunter42x, soon"), 5, 5, ""),
    "name_in_evidence": (LOGIN, evidence('{"command":"login %s"}' % NAME),
                         5, 5, ""),
    "name_in_row": (LOGIN, row("rotate %s, soon" % NAME), 5, 5, ""),
    "name_in_reason": (LOGIN, row("moved off %s." % NAME, "supersede_reason"),
                       5, 5, ""),
    "name_in_backup": (LOGIN, in_backup(row("rotate %s, soon" % NAME)),
                       6, 6, ""),
    "name_in_backup_as_whole_word": (
        LOGIN, in_backup(row("rotate %s soon" % NAME)), 6, 6, ""),
    "one_word_memory": ("zebraquux", row("the zebraquuxes"), 5, 5, ""),
    "no_word_spaces": ("数据库的密码是小猫咪 today",
                       row("(数据库的密码是小猫咪)"), 5, 5, ""),
    # -- residue: a credential, also when it occurs twice
    "credential_twice": ("password: correcthorse and again correcthorse used",
                         row("rotate correcthorse, soon"), 5, 5, ""),
    # -- residue: a copy, in any encoding, whole or cut off
    "whole_copy": (PHRASE, row("He said: %s!" % PHRASE), 5, 5, ""),
    "short_words_in_json": ('say "no" to it', evidence(
        json.dumps({"c": 'say "no" to it'})), 0, 5, ""),
    "double_json": (PHRASE, evidence(json.dumps(
        {"a": json.dumps({"c": PHRASE})})), 5, 5, ""),
    "url_encoded": (PHRASE, evidence(
        "q=zebraquux%20%22marzipane%22%0Asnorkelwump"), 5, 5, ""),
    "other_whitespace": (PHRASE, row(
        '"zebraquux  marzipane\n\n> snorkelwump."'), 5, 5, ""),
    "decomposed_letters": (
        "zebraquux Übergröße marzipane", row(unicodedata.normalize(
            "NFD", '"zebraquux Übergröße marzipane"')), 5, 5, ""),
    "decomposed_word": ("Übergrößen hier", evidence(unicodedata.normalize(
        "NFD", "(Übergrößen)")), 0, 5, ""),
    "letters_without_accents": (  # the search index has no accents
        "zwei Prioritäten hier", row("(prioritaten)"), 0, 5, ""),
    "url_encoded_pair": (
        "Meet zebraquux at noon today",
        evidence("q=zebraquux%20at%20noon&x=1"), 5, 5, ""),
    # Other text beside the word does not matter.
    "percent_sign": (SHARED, row("50% of the databases"), 5, 5, ""),
    "code_in_text": (SHARED, row("two `databases` stay here"), 5, 5, ""),
    "json_in_sidecar": ("The zebraquux citation checklist",
                        sidecar({"citations": ["a&uuml;b"]}), 5, 5, ""),
    "entity_in_purged_text": (
        "kennwort f&uuml;r", evidence('"kennwort für"'), 5, 5, ""),
    "sign_in_purged_text": (
        "kennwort &amp; geld", evidence('"kennwort & geld"'), 5, 5, ""),
    "python_long_escape": (
        UMLAUT, evidence('"kennwort f\\U000000fcr"'), 5, 5, ""),
    "python_name_escape": (UMLAUT, evidence(
        '"kennwort f\\N{LATIN SMALL LETTER U WITH DIAERESIS}r"'), 5, 5, ""),
    "half_letter": (UMLAUT, evidence('"kennwort f\\udcfcr"'), 5, 5, ""),
    "html_without_end": (UMLAUT, evidence('"kennwort f&uumlr"'), 5, 5, ""),
    "escape_cut_at_front": (UMLAUT, evidence('00fcr kennwort"'), 5, 5, ""),
    "perl_escape": (UMLAUT, evidence('"kennwort f\\x{fc}r"'), 5, 5, ""),
    "mark_that_does_not_join": ("kennwort menü heute", evidence(
        "kennworter menu\u034f\u0308 heute"), 5, 5, ""),
    "markup": (UMLAUT, evidence('"kennwort <b>für</b>"'), 5, 5, ""),
    "html_in_tags": (UMLAUT, both(
        row("kennworter hier"), row("f&uuml;r b&uuml;ro", "tags")), 5, 5, ""),
    "html_in_backup": (UMLAUT, in_backup(both(
        row("kennworter hier"), evidence("f&uuml;r b&uuml;ro"))), 6, 6, ""),
    # The rest of the text is in a row that is not attached to the memory.
    "url_pair_elsewhere": (
        NOON, both(row("zebraquuxes here"),
                   sql("INSERT INTO meta VALUES ('x', 'q=1%20at%20noon')")),
        5, 5, ""),
    "utf8_pair_elsewhere": (
        UMLAUT, both(row("kennworter hier"), sql(
            "INSERT INTO meta VALUES ('x', 'f%C3%BCr%FF%20b%C3%BCro')",
            "INSERT INTO meta VALUES ('y', 'x%20f%C3%BCr%20b%C3%BCro')")),
        5, 5, ""),
    "json_pair_elsewhere": (
        NOON, both(row("zebraquuxes here"),
                   sql("INSERT INTO meta VALUES ('x', '\"at\\nnoon\"')")),
        5, 5, ""),
    # Escapes beside the word.
    "percent_encoded_letters": (
        UMLAUT, evidence("kennwort%20f%C3%BCr%20b%C3%BCro"), 5, 5, ""),
    "percent_encoded_bad_byte": (
        UMLAUT, evidence("kennwort%FFf%C3%BCr"), 5, 5, ""),
    "percent_encoded_latin1": (
        UMLAUT, evidence("kennwort%20f%FCr%20b%FCro"), 5, 5, ""),
    "percent_encoded_other_charset": (
        "kennwort \u3042\u304b", evidence("kennwort%20%82%A0%82%A9"),
        5, 5, ""),
    "percent_encoded_twice": (
        NOON, evidence("q=zebraquux%2520at%2520noon"), 5, 5, ""),
    "percent_encoded_three_times": (
        NOON, evidence("q=zebraquux%252520at%252520noon"), 5, 5, ""),
    "percent_encoded_four_times": (
        NOON, evidence("q=zebraquux%25252520at%25252520noon"), 5, 5, ""),
    "percent_u_letters": (
        UMLAUT, evidence("kennwort%20f%u00FCr"), 5, 5, ""),
    "percent_cut": (UMLAUT, evidence("kennwort%20f%C"), 5, 5, ""),
    "json_escaped_letters": (
        UMLAUT, evidence(json.dumps(json.dumps("kennwort für"))), 5, 5, ""),
    "json_surrogates": (
        "kennwort \U00020bb7 heute",
        evidence(json.dumps("kennwort \U00020bb7")), 5, 5, ""),
    "json_cut": (UMLAUT, evidence('"kennwort f\\u00f'), 5, 5, ""),
    "python_escapes": (UMLAUT, evidence('"kennwort f\\xfcr"'), 5, 5, ""),
    "octal_escapes": (
        UMLAUT, evidence('"kennwort f\\303\\274r"'), 5, 5, ""),
    "html_escapes": (
        UMLAUT, evidence("<b>kennwort&nbsp;f&uuml;r</b>"), 5, 5, ""),
    # The word is in one row and the escaped rest of the text in another.
    "latin1_rest_elsewhere": (
        UMLAUT, both(row("kennworter hier"), evidence("f%FCr%20b%FCro")),
        5, 5, ""),
    "percent_u_rest_elsewhere": (
        UMLAUT, both(row("kennworter hier"), evidence("f%u00FCr%20b%u00FCro")),
        5, 5, ""),
    "python_rest_elsewhere": (
        UMLAUT, both(row("kennworter hier"), evidence("f\\xfcr b\\xfcro")),
        5, 5, ""),
    "twice_encoded_rest_elsewhere": (
        UMLAUT, both(row("kennworter hier"),
                     evidence("f%25C3%25BCr%2520b%25C3%25BCro")), 5, 5, ""),
    "three_times_encoded_rest_elsewhere": (
        UMLAUT, both(row("kennworter hier"),
                     evidence("f%2525C3%2525BCr%252520b%2525C3%2525BCro")),
        5, 5, ""),
    "json_encoded_pair": (
        "Meet zebraquux\nat noon today",
        evidence(json.dumps({"c": "zebraquux\nat noon"})), 5, 5, ""),
    "decomposed_pair": (
        "zebraquux für alle heute", row(unicodedata.normalize(
            "NFD", '"zebraquux für" jetzt')), 5, 5, ""),
    "cut_copy": (PHRASE, evidence('{"c":"zebraquux marzipane'), 5, 5, ""),
    "cut_in_second_word": (PHRASE, evidence('He said "zebraquux marz'),
                           5, 5, ""),
    "cut_in_first_word": ("the zebraquux marzipane",
                          evidence('quux marzipane.'), 5, 5, ""),
    "copy_of_codes": (
        "The zebraquux checklist has 8f3k 2j9d 7x1m",
        row('zebraquuxes "8f3k 2j9d"'), 5, 5, ""),
    "copy_of_numbers": (
        "The zebraquux order is 48213 77310",
        row('zebraquuxes "48213 77310"'), 5, 5, ""),
    "number_in_longer_number": (
        "The account number is 48213077 today", row("call 482130775 now"),
        5, 5, ""),
    "copy_without_the_word": (
        "staging alice logs the database",
        both(row("two databases stay here"),
             sql("INSERT INTO meta VALUES ('x', '(staging alice')")),
        5, 5, ""),
    "long_copy": (LONG, row('He said: "%s"' % LONG), 5, 5, ""),
    "long_copy_of_common_words": (LONG, row("He said %s here" % LONG),
                                  0, 5, ""),
    "long_copy_in_backup": (
        LONG, in_backup(row('He said: "%s"' % LONG)), 6, 6, ""),
    # The letters of the rest are changed, moved or spelled out.
    "short_secret": ("kennwort lautet 4711 heute", row("kennworter ist 4711"),
                     5, 5, ""),
    "other_order": (UMLAUT, row("büro für kennworter"), 5, 5, ""),
    "spread_over_columns": (UMLAUT, both(
        row("kennworter hier"), row("für", "tags"),
        row("büro", "source_ref")), 5, 5, ""),
    "transliterated": (UMLAUT, row("kennworter fuer buero"), 5, 5, ""),
    "spelled_with_hyphens": (UMLAUT, row("kennworter f-ü-r b-ü-r-o"),
                             5, 5, ""),
    "spelled_with_dots": (UMLAUT, row("kennworter f.ü.r b.ü.r.o"), 5, 5, ""),
    "spelled_with_spaces": (UMLAUT, row("kennworter f ü r b ü r o"),
                            5, 5, ""),
    "line_break_in_word": (UMLAUT, row("kennworter fü\nr bü\nro"), 5, 5, ""),
    "slug": (UMLAUT, row("kennworter_f_c3_bc_r_b_c3_bc_ro", "source_ref"),
             5, 5, ""),
    "decimal_codes": (UMLAUT, row("kennworter 102 252 114"), 5, 5, ""),
    "look_alike_letters": (UMLAUT, row("kennworter für b\u03cbr\u043e"),
                           5, 5, ""),
    "modifier_letters": (UMLAUT, row("kennworter \u1da0\u1d58\u02b3"),
                         5, 5, ""),
    "belief_head_evidence": (UMLAUT, both(
        row("kennworter hier"), sql(
            "INSERT INTO belief_head (id, namespace, topic_identity, content, "
            "head_state, head_source_id, support_count, refresh_watermark, "
            "generator_revision) SELECT 'bbbbbbbb', 'project:x', 't', 'x', "
            "'active', id, 1, 'w', 'g' FROM memory LIMIT 1",
            "INSERT INTO evidence (id, session_id, lane, moment, kind, ts, "
            "hash, excerpt, ref_path, ref_offset) VALUES ('cccccccc', 's', "
            "'claude', 'user_prompt', 'tool_call', 'x', 'aa', "
            "'f&uuml;r b&uuml;ro', 'x.py', 1)",
            "INSERT INTO belief_head_evidence (head_id, source_id, "
            "evidence_id) SELECT 'bbbbbbbb', id, 'cccccccc' FROM memory "
            "LIMIT 1")), 5, 5, ""),
    # -- residue: other places
    "word_in_reason": (SHARED, row("two databases", "supersede_reason"),
                       5, 5, ""),
    "word_in_meta_value": (SHARED, sql(
        "INSERT OR REPLACE INTO meta VALUES "
        "('last_successful_index', 'databases')"), 5, 5, ""),
    "word_in_meta_key": (SHARED, sql(
        "INSERT INTO meta VALUES ('family:databases', '1')"), 5, 5, ""),
    "word_in_receipt": (SHARED, sql(*RECEIPT), 5, 5, ""),
    "word_in_training": (SHARED, sql(*OBSERVATION), 5, 5, ""),
    "word_in_unknown_table": (SHARED, sql(
        "CREATE TABLE copied (body TEXT)",
        "INSERT INTO copied VALUES ('two databases')"), 5, 5, ""),
    "word_in_blob": ("The zebraquux ingestion checklist", sql(
        "CREATE TABLE copied (body BLOB)",
        "INSERT INTO copied VALUES (CAST('two ingestions' AS BLOB))"),
        5, 5, ""),
    "stale_index_term": (SHARED, both(row("two databases stay here"), sql(
        "INSERT INTO memory_fts(rowid, content, tags, namespace) "
        "VALUES (99999, 'database', '', '')")), 5, 5, ""),
    "word_in_sidecar_value": (
        "The zebraquux citation checklist",
        sidecar({"citations": [], "status": "one citation"}), 5, 5, ""),
    "word_in_unknown_field": (SHARED, sidecar({"database-of-alice": []}),
                              5, 5, ""),
    # -- passes before and now, with a warning: a kept row holds the whole
    #    word, so purge does not count it as residue
    "name_as_whole_word": (LOGIN, row("rotate %s soon" % NAME), 0, 0, ""),
    "name_as_whole_word_with_backup": (
        LOGIN, in_backup(row("rotate %s soon" % NAME), live_too=True),
        0, 0, ""),
    "name_before_punctuation": (
        "The staging login is Harbour99Bluefin.",
        row("rotate Harbour99Bluefin soon"), 0, 0, ""),
    "name_in_markdown": (
        "The staging login is _Harbour99Bluefin_ today",
        row("rotate Harbour99Bluefin soon"), 0, 0, ""),
    "credential_in_other_quotes": (
        'password="correcthorse" is set', row("rotate correcthorse, soon"),
        0, 0, ""),
    "watched_inner_word": (
        "The staging login=zebraquux; today and so on",
        row("rotate zebraquux soon"), 0, 0, ""),
    "watched_joined_name": (
        "The staging login is (ab-12-cd-34) today",
        row("rotate ab-12-cd-34 soon"), 0, 0, ""),
    "part_in_row": (
        "zebraquux marzipane gribblenock wobbleton flibberty snorkelwump",
        row("note zebraquux marzipane gribblenock wobbleton"), 0, 0, ""),
    "part_in_row_with_every_long_word": (
        "zebraquux marzipane of it",
        row("note zebraquux marzipane stays"), 0, 0, ""),
    "part_in_row_with_backup": (
        "zebraquux marzipane gribblenock wobbleton flibberty snorkelwump",
        in_backup(row("note zebraquux marzipane gribblenock wobbleton"),
                  live_too=True), 0, 0, ""),
    "short_word_with_sign": (
        "the login is hunter2!", evidence("use hunter2! now"), 0, 0, ""),
    "same_word_in_row": (SHARED, row("one database stays"), 0, 0, ""),
    "same_word_in_evidence": (
        "The zebraquux namespace checklist", evidence("one namespace stays"),
        0, 0, ""),
    # -- passes before and now, with a warning: a whole word of the schema SQL
    "column_in_cell": (
        "The zebraquux namespace checklist", evidence("x=<b>namespace</b>;"),
        0, 0, ""),
    "column_in_json": (
        "Low confidence zebraquux note", evidence('{"confidence":0.9}'),
        0, 0, ""),
    "column_in_backup": (
        "The zebraquux namespace checklist",
        in_backup(evidence("x=<b>namespace</b>;")), 0, 0, ""),
    "one_word_that_is_a_column": (
        "namespace", evidence("x=<b>namespace</b>;"), 0, 0, ""),
    "one_word_column_bullet": (
        "- namespace", evidence("x=<b>namespace</b>;"), 0, 0, ""),
    "short_column_type": ("text", row("some text here"), 0, 0, ""),
    # -- passes before and now, with a warning: no cell holds the word
    "one_word_that_is_only_a_column": ("namespace", sql(), 0, 0, ""),
    "column_in_text": ("The zebraquux namespace checklist", sql(), 0, 0, ""),
    # -- known gap, before and now: the quote makes `marzipane"` another word
    "cut_copy_without_a_whole_word": (
        PHRASE, evidence('quux marzipane"}'), 0, 0, ""),
    # -- clean before and now
    "nothing_left": (SHARED, sql(), 0, 0, ""),
    "date_before_punctuation": (
        "The zebraquux release was on 2026-01-05.",
        row("2026-01-05T00:00:00Z", "ingestion_ts"), 0, 0, ""),
}
EXCUSED = {"schema_word", "meta_key", "migration_key"}
WARNED = EXCUSED | {
    "name_as_whole_word", "name_as_whole_word_with_backup",
    "name_before_punctuation", "name_in_markdown", "credential_in_other_quotes",
    "part_in_row", "part_in_row_with_every_long_word",
    "part_in_row_with_backup", "same_word_in_row", "same_word_in_evidence",
    "column_in_cell", "column_in_json", "column_in_backup",
    "one_word_that_is_a_column", "one_word_column_bullet", "short_column_type",
    "one_word_that_is_only_a_column", "column_in_text", "short_word_with_sign",
    "watched_inner_word",
    "watched_joined_name",
    "cut_copy_without_a_whole_word"}


@contextlib.contextmanager
def _template():
    with purge_store() as box:
        yield box, box.add("an unrelated note"), box.add("placeholder text")


def _run(template, name):
    source, kept, target = template
    text, setup = CASES[name][:2]
    root = source.root.parent / (source.root.name + "-" + name)
    shutil.copytree(source.root, root)
    try:
        box = PurgeStore(root)
        box.sql("UPDATE memory SET content=? WHERE id=?", (text, target))
        setup(box, kept)
        assert box.sql("SELECT content FROM memory WHERE id=?",
                       (target,)) == [(text,)], "%s: the setup" % name
        extra = (["--scrub-backups", "--out-dir", str(box.backups)]
                 if box.backups.exists() else [])
        return box.purge(target, extra=extra)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_every_verdict():
    wrong = []
    with _template() as template:
        for name, (text, _, _, expected, _) in CASES.items():
            result = _run(template, name)
            output = result.stdout + result.stderr
            if result.returncode != expected:
                wrong.append((name, result.returncode, expected, output[-600:]))
            if name in WARNED and not (
                    "WARNING - surviving" in output
                    or "WARNING - a word" in output
                    or "WARNING - 1 snapshot(s)" in output):
                wrong.append((name, "the excuse is not printed", output))
            clean = ("no residue" if "backup" in name
                     else "byte-verified clean")
            if name in WARNED and clean in output:
                wrong.append((name, "a clean claim beside an excuse", output))
            if expected == 5 and "byte-verified" in output:
                wrong.append((name, "a clean claim beside residue", output))
            if expected == 0 and name not in WARNED and (
                    "WARNING -" in output
                    or "byte-verified clean" not in output):
                wrong.append((name, "a warning for nothing", output))
            for line in output.splitlines():
                if "byte-verified" in line and "live store" not in line:
                    wrong.append((name, "a clean claim for everything", line))
            for word in ("zebraquux", "harbour99", "hunter42x", "bravocharl",
                         "hunterbl", "correcthorse", "databas", "ab-12-cd",
                         "hunter2"):
                if word in output.lower():
                    wrong.append((name, "the output quotes the text", output))
    assert not wrong, "\n".join(map(repr, wrong))


def test_a_cell_is_never_excused():
    """A pass must not come from anything but the schema text."""
    with _template() as template:
        for name in sorted(EXCUSED):
            output = _run(template, name).stdout
            assert "schema text of the store" in output, output
            assert "surviving" not in output, output


def test_every_new_pass_has_a_reason():
    passes = {name for name, (_, _, before, now, _) in CASES.items()
              if before and not now}
    assert passes == EXCUSED
    for name, (_, _, _, _, reason) in CASES.items():
        assert bool(reason) == (name in EXCUSED), name


def print_verdicts():
    """Print the exit codes, to record BEFORE against another purge.py."""
    with _template() as template:
        for name, case in CASES.items():
            code = _run(template, name).returncode
            print("VERDICT %s rc=%d before=%d now=%d" % (
                name, code, case[2], case[3]), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--print"]:
        print_verdicts()
        sys.exit(0)
    sys.exit(run_checks(globals()))
