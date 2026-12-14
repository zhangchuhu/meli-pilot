"""Behavior tests for the argv-safe lark-cli Base transport."""

from __future__ import annotations

import json
import os
import tempfile
import traceback
import unittest
from pathlib import Path

from scripts.lark_runner import LarkBaseClient, LarkRunnerError, RecordPage


class LarkBaseClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.task_dir = self.root / "record-task"
        self.task_dir.mkdir()
        self.trace = self.root / "calls.ndjson"
        self.executable = self.root / "fake-lark-cli"
        self.executable.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "trace = pathlib.Path(os.environ['LARK_TEST_TRACE'])\n"
            "call = {'argv': sys.argv[1:], 'cwd': os.getcwd()}\n"
            "if '--json' in sys.argv and os.environ.get('LARK_TEST_SWAP_UPDATE'):\n"
            "    payload_arg = sys.argv[sys.argv.index('--json') + 1]\n"
            "    payload = pathlib.Path(payload_arg.removeprefix('@'))\n"
            "    replacement = pathlib.Path(os.environ['LARK_TEST_SWAP_UPDATE'])\n"
            "    call['payload_mode'] = oct(payload.stat().st_mode & 0o777)\n"
            "    call['directory_mode'] = oct(pathlib.Path.cwd().stat().st_mode & 0o777)\n"
            "    try:\n"
            "        replacement.replace(payload)\n"
            "        call['replacement_succeeded'] = True\n"
            "    except OSError as error:\n"
            "        call['replacement_succeeded'] = False\n"
            "        call['replacement_errno'] = error.errno\n"
            "    call['payload_bytes'] = payload.read_bytes().hex()\n"
            "trace.open('a', encoding='utf-8').write(json.dumps(call) + '\\n')\n"
            "if os.environ.get('LARK_TEST_TIMEOUT') == '1':\n"
            "    import time\n"
            "    time.sleep(1)\n"
            "if os.environ.get('LARK_TEST_FAIL') == '1':\n"
            "    print(os.environ['LARK_TEST_SECRET'], file=sys.stderr)\n"
            "    raise SystemExit(7)\n"
            "for flag in ('--output',):\n"
            "    if flag in sys.argv:\n"
            "        pathlib.Path(sys.argv[sys.argv.index(flag) + 1].lstrip('@')).write_text('artifact')\n"
            "print(os.environ.get('LARK_TEST_STDOUT', json.dumps({'ok': True})))\n",
            encoding="utf-8",
        )
        self.executable.chmod(0o755)
        self.old_trace = os.environ.get("LARK_TEST_TRACE")
        os.environ["LARK_TEST_TRACE"] = str(self.trace)
        self.client = LarkBaseClient(task_dir=self.task_dir, executable=self.executable)

    def tearDown(self) -> None:
        if self.old_trace is None:
            os.environ.pop("LARK_TEST_TRACE", None)
        else:
            os.environ["LARK_TEST_TRACE"] = self.old_trace
        self.tempdir.cleanup()

    def _calls(self) -> list[dict]:
        return [json.loads(line) for line in self.trace.read_text().splitlines()]

    def test_file_backed_commands_use_bare_relative_arguments_and_parent_cwd(self) -> None:
        """Fails if a file-backed command can leak a local path into argv."""
        candidate = self.task_dir / "candidate.png"
        payload = self.task_dir / "update.json"
        candidate.write_bytes(b"candidate")
        payload.write_text('{"update_records":{"rec123":{}}}', encoding="utf-8")
        filter_payload = self.task_dir / "status-filter.json"
        filter_payload.write_text(
            '{"logic":"and","conditions":[["任务状态","intersects",["未开始"]]]}',
            encoding="utf-8",
        )

        self.assertEqual(
            self.client.upload_attachment(
                file=Path("candidate.png"), app_token="app-token", table_id="tbl123",
                record_id="rec123", field_id="fld-output",
            ),
            {"ok": True},
        )
        self.assertEqual(
            self.client.download_attachment(
                app_token="app-token", table_id="tbl123", record_id="rec123",
                token="attachment-token", output=Path("download.png"),
            ),
            self.task_dir.resolve() / "download.png",
        )
        self.assertEqual(
            self.client.update_record(
                app_token="app-token", table_id="tbl123", record_id="rec123",
                payload=Path("update.json"),
            ),
            {"ok": True},
        )
        self.assertEqual(
            self.client.list_records(
                app_token="app-token", table_id="tbl123", view_id="vew123",
                field_ids=["fld-source", "fld-target", "fld-output", "fld-status", "fld-detail"],
                filter_payload=Path("status-filter.json"), limit=2000, offset=4000,
                output=Path("records.ndjson"),
            ),
            self.task_dir.resolve() / "records.ndjson",
        )

        calls = self._calls()
        task_cwd = str(self.task_dir.resolve())
        self.assertEqual(
            [calls[index]["cwd"] for index in (0, 1, 3)],
            [task_cwd] * 3,
        )
        self.assertNotEqual(calls[2]["cwd"], task_cwd)
        self.assertFalse(Path(calls[2]["cwd"]).exists())
        self.assertEqual(calls[0]["argv"], [
            "base", "+record-upload-attachment", "--base-token", "app-token",
            "--table-id", "tbl123", "--record-id", "rec123", "--field-id", "fld-output",
            "--file", "./candidate.png", "--as", "user",
        ])
        self.assertEqual(calls[1]["argv"], [
            "base", "+record-download-attachment", "--base-token", "app-token",
            "--table-id", "tbl123", "--record-id", "rec123", "--file-token",
            "attachment-token", "--output", "./download.png", "--as", "user",
        ])
        self.assertEqual(calls[2]["argv"], [
            "base", "+record-batch-update", "--base-token", "app-token",
            "--table-id", "tbl123", "--json", "@./record-update.json", "--as", "user",
        ])
        self.assertEqual(calls[3]["argv"], [
            "base", "+record-list", "--base-token", "app-token", "--table-id", "tbl123",
            "--view-id", "vew123", "--field-id", "fld-source", "--field-id", "fld-target",
            "--field-id", "fld-output", "--field-id", "fld-status", "--field-id", "fld-detail",
            "--filter-json", "@./status-filter.json", "--format", "ndjson", "--limit", "2000",
            "--offset", "4000", "--output", "./records.ndjson", "--minimal-stdout", "--as", "user",
        ])

    def test_rejects_unsafe_or_missing_file_inputs_before_cli_execution(self) -> None:
        """Fails if traversal, escape, or absent input can reach lark-cli."""
        escaped = self.root / "outside.png"
        escaped.write_bytes(b"outside")
        (self.task_dir / "escaped.png").symlink_to(escaped)
        (self.task_dir / "candidate.png").write_bytes(b"candidate")

        unsafe_inputs = [
            Path("/tmp/candidate.png"),
            Path("../candidate.png"),
            Path("nested/candidate.png"),
            Path("missing.png"),
            Path("escaped.png"),
        ]
        for unsafe in unsafe_inputs:
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(LarkRunnerError):
                    self.client.upload_attachment(
                        file=unsafe, app_token="app-token", table_id="tbl123",
                        record_id="rec123", field_id="fld-output",
                    )
        self.assertFalse(self.trace.exists())

    def test_failure_is_sanitized_of_attachment_tokens_and_file_contents(self) -> None:
        """Fails if child diagnostics expose sensitive command data to callers."""
        secret = "attachment-token-secret-local-file-content"
        payload = self.task_dir / "update.json"
        payload.write_text('{"update_records":{"rec123":{}}}', encoding="utf-8")
        old_fail = os.environ.get("LARK_TEST_FAIL")
        old_secret = os.environ.get("LARK_TEST_SECRET")
        os.environ["LARK_TEST_FAIL"] = "1"
        os.environ["LARK_TEST_SECRET"] = secret
        try:
            with self.assertRaises(LarkRunnerError) as raised:
                self.client.update_record(
                    app_token="app-token", table_id="tbl123", record_id="rec123",
                    payload=Path("update.json"),
                )
        finally:
            if old_fail is None:
                os.environ.pop("LARK_TEST_FAIL", None)
            else:
                os.environ["LARK_TEST_FAIL"] = old_fail
            if old_secret is None:
                os.environ.pop("LARK_TEST_SECRET", None)
            else:
                os.environ["LARK_TEST_SECRET"] = old_secret

        self.assertNotIn(secret, str(raised.exception))
        self.assertNotIn("app-token", str(raised.exception))
        self.assertEqual(str(raised.exception), "lark-cli command failed with status 7")

    def test_update_rejects_a_payload_that_does_not_target_exactly_one_requested_record(self) -> None:
        """Fails if an update can write a record other than the caller selected."""
        payload = self.task_dir / "update.json"
        payload.write_text(
            '{"update_records":{"rec123":{},"rec456":{}}}', encoding="utf-8",
        )

        with self.assertRaisesRegex(LarkRunnerError, "record update payload is invalid"):
            self.client.update_record(
                app_token="app-token", table_id="tbl123", record_id="rec123",
                payload=Path("update.json"),
            )
        self.assertFalse(self.trace.exists())

    def test_canonical_update_locks_actual_downstream_entry_against_substitution(self) -> None:
        """Fails if the subprocess can reopen caller-replaceable validated bytes."""
        allowed = b'{"update_records":{"rec123":{"detail":"allowed"}}}\n'
        replacement = self.root / "forbidden.json"
        replacement.write_bytes(
            b'{"update_records":{"rec123":{"output":[]}}}\n',
        )
        old_swap = os.environ.get("LARK_TEST_SWAP_UPDATE")
        os.environ["LARK_TEST_SWAP_UPDATE"] = str(replacement)
        try:
            self.assertEqual(
                self.client.update_record_canonical(
                    app_token="app-token", table_id="tbl123", record_id="rec123",
                    canonical_payload=allowed,
                ),
                {"ok": True},
            )
        finally:
            if old_swap is None:
                os.environ.pop("LARK_TEST_SWAP_UPDATE", None)
            else:
                os.environ["LARK_TEST_SWAP_UPDATE"] = old_swap

        call = self._calls()[-1]
        staging = Path(call["cwd"])
        self.assertNotEqual(staging, self.task_dir.resolve())
        self.assertEqual(call["argv"], [
            "base", "+record-batch-update", "--base-token", "app-token",
            "--table-id", "tbl123", "--json", "@./record-update.json", "--as", "user",
        ])
        self.assertEqual(call["directory_mode"], "0o500")
        self.assertEqual(call["payload_mode"], "0o400")
        self.assertFalse(call["replacement_succeeded"])
        self.assertEqual(bytes.fromhex(call["payload_bytes"]), allowed)
        self.assertTrue(replacement.exists())
        self.assertFalse(staging.exists())

    def test_canonical_update_rejects_mutable_noncanonical_or_cross_record_bytes(self) -> None:
        """Fails if the trusted transport stages bytes outside its typed contract."""
        invalid_payloads = (
            bytearray(b'{"update_records":{"rec123":{}}}\n'),
            b'{ "update_records": {"rec123": {}} }\n',
            b'{"update_records":{"rec456":{}}}\n',
            b'{"update_records":{"rec123":{}},"update_records":{"rec123":{}}}\n',
        )
        for supplied in invalid_payloads:
            with self.subTest(supplied=supplied):
                with self.assertRaisesRegex(
                        LarkRunnerError, "canonical record update payload is invalid",
                ):
                    self.client.update_record_canonical(
                        app_token="app-token", table_id="tbl123", record_id="rec123",
                        canonical_payload=supplied,  # type: ignore[arg-type]
                    )
        self.assertFalse(self.trace.exists())

    def test_canonical_update_cleans_private_entry_after_transport_exception(self) -> None:
        """Fails if a failed subprocess leaves canonical Base-update bytes behind."""
        allowed = b'{"update_records":{"rec123":{"detail":"allowed"}}}\n'
        replacement = self.root / "forbidden.json"
        replacement.write_bytes(
            b'{"update_records":{"rec123":{"output":[]}}}\n',
        )
        old_swap = os.environ.get("LARK_TEST_SWAP_UPDATE")
        old_fail = os.environ.get("LARK_TEST_FAIL")
        old_secret = os.environ.get("LARK_TEST_SECRET")
        os.environ["LARK_TEST_SWAP_UPDATE"] = str(replacement)
        os.environ["LARK_TEST_FAIL"] = "1"
        os.environ["LARK_TEST_SECRET"] = "must-not-escape"
        try:
            with self.assertRaisesRegex(
                    LarkRunnerError, "lark-cli command failed with status 7",
            ):
                self.client.update_record_canonical(
                    app_token="app-token", table_id="tbl123", record_id="rec123",
                    canonical_payload=allowed,
                )
        finally:
            for name, old in (
                    ("LARK_TEST_SWAP_UPDATE", old_swap),
                    ("LARK_TEST_FAIL", old_fail),
                    ("LARK_TEST_SECRET", old_secret),
            ):
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old

        call = self._calls()[-1]
        self.assertFalse(call["replacement_succeeded"])
        self.assertEqual(bytes.fromhex(call["payload_bytes"]), allowed)
        self.assertTrue(replacement.exists())
        self.assertFalse(Path(call["cwd"]).exists())

    def test_list_rejects_filter_outside_the_selected_status_scope(self) -> None:
        """Fails if a listing can include records outside pending or retry-failed scope."""
        invalid_filters = [
            '{"logic":"and","conditions":[]}',
            '{"logic":"and","conditions":[["任务状态","intersects",["成功"]]]}',
            ('{"logic":"and","conditions":[["任务状态","intersects",["未开始"]],'
             '["任务状态","intersects",["失败"]]]}'),
            '{"logic":"and","conditions":[["错误字段","intersects",["未开始"]]]}',
            '{"logic":"and","conditions":[["任务状态","intersects",["未开始","失败"]]]}',
            ('{"logic":"and","conditions":[["任务状态","intersects",["未开始"]]],'
             '"conditions":[["任务状态","intersects",["未开始"]]]}'),
        ]
        filter_payload = self.task_dir / "status-filter.json"
        for contents in invalid_filters:
            with self.subTest(contents=contents):
                filter_payload.write_text(contents, encoding="utf-8")
                with self.assertRaisesRegex(LarkRunnerError, "record list filter is invalid"):
                    self.client.list_records(
                        app_token="app-token", table_id="tbl123", field_ids=["fld-status"],
                        filter_payload=Path("status-filter.json"), output=Path("records.ndjson"),
                    )
        self.assertFalse(self.trace.exists())

    def test_list_accepts_only_the_status_filter_matching_explicit_retry_intent(self) -> None:
        """Fails if retry-failed intent can use the pending status filter or vice versa."""
        filter_payload = self.task_dir / "status-filter.json"
        filter_payload.write_text(
            '{"logic":"and","conditions":[["任务状态","intersects",["失败"]]]}',
            encoding="utf-8",
        )

        with self.assertRaisesRegex(LarkRunnerError, "record list filter is invalid"):
            self.client.list_records(
                app_token="app-token", table_id="tbl123", field_ids=["fld-status"],
                filter_payload=Path("status-filter.json"), output=Path("records.ndjson"),
            )
        self.assertEqual(
            self.client.list_records(
                app_token="app-token", table_id="tbl123", field_ids=["fld-status"],
                filter_payload=Path("status-filter.json"), output=Path("records.ndjson"),
                retry_failed=True,
            ),
            self.task_dir.resolve() / "records.ndjson",
        )
        argv = self._calls()[0]["argv"]
        self.assertIn("@./status-filter.json", argv)
        self.assertEqual(argv[-4:], ["./records.ndjson", "--minimal-stdout", "--as", "user"])

    def test_timeout_failure_has_no_exception_chain_or_sensitive_formatting(self) -> None:
        """Fails if a timeout retains subprocess argv through an exception chain."""
        payload = self.task_dir / "update.json"
        payload.write_text('{"update_records":{"rec123":{}}}', encoding="utf-8")
        old_timeout = os.environ.get("LARK_TEST_TIMEOUT")
        os.environ["LARK_TEST_TIMEOUT"] = "1"
        client = LarkBaseClient(
            task_dir=self.task_dir, executable=self.executable, timeout_seconds=0.01,
        )
        try:
            with self.assertRaises(LarkRunnerError) as raised:
                client.update_record(
                    app_token="app-token-secret", table_id="tbl123", record_id="rec123",
                    payload=Path("update.json"),
                )
        finally:
            if old_timeout is None:
                os.environ.pop("LARK_TEST_TIMEOUT", None)
            else:
                os.environ["LARK_TEST_TIMEOUT"] = old_timeout

        rendered = "".join(traceback.format_exception(raised.exception))
        self.assertEqual(str(raised.exception), "lark-cli command timed out")
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.assertNotIn("app-token-secret", rendered)

    def test_invalid_json_has_no_exception_chain_or_stdout_formatting(self) -> None:
        """Fails if invalid child JSON remains available through its decode exception."""
        secret = "attachment-token-secret-stdout"
        old_stdout = os.environ.get("LARK_TEST_STDOUT")
        os.environ["LARK_TEST_STDOUT"] = secret
        try:
            with self.assertRaises(LarkRunnerError) as raised:
                self.client.get_record(
                    app_token="app-token-secret", table_id="tbl123", record_id="rec123",
                )
        finally:
            if old_stdout is None:
                os.environ.pop("LARK_TEST_STDOUT", None)
            else:
                os.environ["LARK_TEST_STDOUT"] = old_stdout

        rendered = "".join(traceback.format_exception(raised.exception))
        self.assertEqual(str(raised.exception), "lark-cli returned invalid JSON")
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)
        self.assertNotIn(secret, rendered)
        self.assertNotIn("app-token-secret", rendered)

    def test_block_resolver_confirms_table_and_exact_view(self):
        from unittest.mock import patch
        url = "https://example.feishu.cn/base/app123?table=tbl123&view=vew123"
        modern = {"ok": True, "data": {"base_token": "app123", "block_id": "tbl123", "resource_type": "bitable"}}
        blocks = {"ok": True, "data": {"blocks": [{"id": "tbl123", "type": "table"}]}}
        view = {"ok": True, "data": {"view": {"view_id": "vew123"}}}
        with patch.object(self.client, "_json", side_effect=[modern, blocks, view]) as call:
            result = self.client.resolve_base(url)
        self.assertEqual(result["data"]["view_id"], "vew123")
        self.assertEqual(result["data"]["table_id"], "tbl123")
        self.assertEqual(call.call_args_list[2].args[0], [
            "base", "+view-get", "--base-token", "app123", "--table-id", "tbl123",
            "--view-id", "vew123", "--as", "user"])

    def test_block_resolver_rejects_unverified_or_changed_scope(self):
        from unittest.mock import patch
        url = "https://example.feishu.cn/base/app123?table=tbl123&view=vew123"
        modern = {"ok": True, "data": {"base_token": "app123", "block_id": "tbl123", "resource_type": "bitable"}}
        cases = [
            [modern, {"data": {"blocks": [{"id": "tbl123", "type": "dashboard"}]}}],
            [modern, {"data": {"blocks": []}}],
            [modern, {"data": {"blocks": [{"id": "tbl123", "type": "table"}]}}, {"data": {"view": {"view_id": "other"}}}],
            [{"data": {"base_token": "other", "block_id": "tbl123"}}],
            [modern, {"ok": False, "error": {"type": "authentication"}}],
        ]
        for responses in cases:
            with self.subTest(responses=responses), patch.object(self.client, "_json", side_effect=responses):
                with self.assertRaises(LarkRunnerError):
                    self.client.resolve_base(url)
        for bad in [url + "&view=vew456", url.replace("&view=vew123", ""), url + "&record_id=rec123"]:
            with patch.object(self.client, "_json", return_value=modern):
                with self.assertRaises(LarkRunnerError):
                    self.client.resolve_base(bad)

    def test_non_file_calls_return_json_from_the_cli(self) -> None:
        """Fails if typed read commands do not parse the CLI's JSON response."""
        self.assertEqual(
            self.client.resolve_base("https://example.larkoffice.com/base/app-token?table=tbl123"),
            {"ok": True},
        )
        self.assertEqual(
            self.client.get_record(
                app_token="app-token", table_id="tbl123", record_id="rec123",
                field_ids=["fld-output", "fld-detail"],
            ),
            {"ok": True},
        )
        self.assertEqual(self._calls()[-1]["argv"], [
            "base", "+record-get", "--base-token", "app-token", "--table-id",
            "tbl123", "--record-id", "rec123", "--field-id", "fld-output",
            "--field-id", "fld-detail", "--format", "json", "--as", "user",
        ])

    def test_schema_commands_are_typed_and_field_creation_is_pinned(self) -> None:
        self.assertEqual(self.client.list_fields(
            app_token="app-token", table_id="tbl123", limit=200, offset=400,
        ), {"ok": True})
        self.assertEqual(self.client.create_field(
            app_token="app-token", table_id="tbl123",
            definition={
                "name": "处理明细", "type": "text",
                "style": {"type": "plain"},
            },
        ), {"ok": True})
        calls = self._calls()
        self.assertEqual(calls[-2]["argv"], [
            "base", "+field-list", "--base-token", "app-token", "--table-id",
            "tbl123", "--limit", "200", "--offset", "400", "--as", "user",
        ])
        self.assertEqual(calls[-1]["argv"][:6], [
            "base", "+field-create", "--base-token", "app-token", "--table-id",
            "tbl123",
        ])
        self.assertIn("--json", calls[-1]["argv"])

    def test_record_page_returns_validated_minimal_summary(self) -> None:
        (self.task_dir / "status-filter.json").write_text(
            '{"logic":"and","conditions":[["任务状态","intersects",["未开始"]]]}',
            encoding="utf-8",
        )
        old_stdout = os.environ.get("LARK_TEST_STDOUT")
        os.environ["LARK_TEST_STDOUT"] = json.dumps({
            "records_count": 1, "has_more": False,
        })
        try:
            page = self.client.list_records_page(
                app_token="app-token", table_id="tbl123", view_id="vew123",
                field_ids=["fld-source"],
                filter_payload=Path("status-filter.json"),
                output=Path("page.ndjson"),
            )
        finally:
            if old_stdout is None:
                os.environ.pop("LARK_TEST_STDOUT", None)
            else:
                os.environ["LARK_TEST_STDOUT"] = old_stdout
        self.assertEqual(page, RecordPage(
            path=(self.task_dir / "page.ndjson").resolve(),
            records_count=1, has_more=False,
        ))


if __name__ == "__main__":
    unittest.main()
